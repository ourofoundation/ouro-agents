import json
import os
import shutil
import unittest
from types import SimpleNamespace
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from ouro_agents.config import SandboxConfig
from ouro_agents.tools import docker_sandbox
from ouro_agents.tools.docker_sandbox import (
    DockerSandboxSession,
    PythonExecutionResult,
    validate_python_packages_in_docker,
)


class TestWorkerRunCoil(unittest.TestCase):
    """The worker-side run_coil helper (available inside run_python)."""

    def _worker_ns(self, workspace: str) -> dict:
        # Execute the worker definitions without entering the stdin loop, and
        # skip the layout guard so it does not monkeypatch this test process's
        # builtins (in production it runs inside the container).
        from ouro_agents.tools.workspace_layout import DOCKER_WORKER_LAYOUT_GUARD

        head = docker_sandbox._WORKER_CODE.split(
            'print(json.dumps({"type": "ready"})'
        )[0].replace(DOCKER_WORKER_LAYOUT_GUARD, "\n")
        namespace: dict = {}
        with patch.dict(os.environ, {"WORKSPACE_ROOT": workspace}):
            exec(head, namespace)
        return namespace

    def test_run_coil_executes_handler(self):
        with TemporaryDirectory() as tmp:
            coil_dir = Path(tmp) / "coils" / "demo"
            coil_dir.mkdir(parents=True)
            (coil_dir / "coil.json").write_text(
                json.dumps(
                    {"name": "demo", "inputs": {"type": "object", "required": ["x"]}}
                )
            )
            (coil_dir / "handler.py").write_text(
                "def handler(params, context):\n"
                "    return {'x2': params['x'] * 2, 'src': context['source']}\n"
            )
            run_coil = self._worker_ns(tmp)["run_coil"]
            self.assertEqual(run_coil("demo", {"x": 21}), {"x2": 42, "src": "run_python"})
            with self.assertRaises(ValueError):
                run_coil("demo", {})
            with self.assertRaises(FileNotFoundError):
                run_coil("missing", {})
            with self.assertRaises(ValueError):
                run_coil("../escape", {})

    def test_run_coil_reads_legacy_routes_layout(self):
        with TemporaryDirectory() as tmp:
            coil_dir = Path(tmp) / "routes" / "legacy"
            coil_dir.mkdir(parents=True)
            (coil_dir / "route.json").write_text(
                json.dumps({"name": "legacy", "inputs": {"type": "object"}})
            )
            (coil_dir / "handler.py").write_text(
                "def handler(params, context):\n    return {'ok': True}\n"
            )
            run_coil = self._worker_ns(tmp)["run_coil"]
            self.assertEqual(run_coil("legacy"), {"ok": True})


class TestDockerSandboxSession(unittest.TestCase):
    def test_docker_run_args_mount_only_workspace_and_include_limits(self):
        with TemporaryDirectory() as tmpdir:
            config = SandboxConfig(
                mode="docker",
                image="test-image:latest",
                workspace_mount="/workspace",
                network="none",
                memory="512m",
                cpus=0.5,
                pids_limit=64,
                timeout_seconds=5,
                env_allowlist=["OURO_API_KEY", "SHOULD_NOT_PASS"],
                user="1000:1000",
            )
            session = DockerSandboxSession(
                config=config,
                workspace=Path(tmpdir),
                agent_name="test-agent",
                run_id="run-1",
            )

            with patch.dict("os.environ", {"OURO_API_KEY": "secret"}, clear=True):
                args = session._docker_run_args()

            mount_value = f"type=bind,source={Path(tmpdir).resolve()},target=/workspace"
            protected_mount = (
                f"type=bind,source={Path(tmpdir).resolve() / 'protected'},"
                f"target=/workspace/protected,readonly"
            )
            self.assertEqual(args.count("--mount"), 2)
            self.assertIn(mount_value, args)
            self.assertIn(protected_mount, args)
            self.assertTrue((Path(tmpdir) / "protected").is_dir())
            self.assertIn("--security-opt", args)
            self.assertIn("no-new-privileges", args)
            self.assertIn("--cap-drop", args)
            self.assertIn("ALL", args)
            self.assertIn("--memory", args)
            self.assertIn("512m", args)
            self.assertIn("--cpus", args)
            self.assertIn("0.5", args)
            self.assertIn("--pids-limit", args)
            self.assertIn("64", args)
            self.assertIn("--network", args)
            self.assertIn("none", args)
            self.assertIn("OURO_API_KEY", args)
            self.assertNotIn("SHOULD_NOT_PASS", args)
            self.assertEqual(args[-5:-1], ["test-image:latest", "python", "-u", "-c"])

    def _args(self, workspace, **config):
        session = DockerSandboxSession(
            config=SandboxConfig(mode="docker", user="1000:1000", **config),
            workspace=Path(workspace),
        )
        return session._docker_run_args()

    def test_config_and_env_files_in_the_workspace_are_sealed(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            (root / "services").mkdir()
            for name in (".env", "agent.json", "services/.env"):
                (root / name).write_text("x")
            args = self._args(
                tmp,
                config_file=root / "agent.json",
                # One file under several spellings must be mounted once.
                env_files=[root / ".env", root / "services/../.env", root / "missing.env"],
                hidden_paths=["services/.env", ".env"],
            )
        targets = [a.split("target=")[1] for a in args if "target=" in a]
        self.assertEqual(len(targets), len(set(targets)))
        null = f"type=bind,source={root}/protected/.sealed,target=/workspace/"
        self.assertIn(f"{null}.env,readonly", args)
        self.assertIn(f"{null}services/.env,readonly", args)
        self.assertIn(
            f"type=bind,source={root}/agent.json,target=/workspace/agent.json,readonly",
            args,
        )
        self.assertFalse(any("missing.env" in arg for arg in args))

    def test_files_outside_the_workspace_need_no_seal(self):
        with TemporaryDirectory() as tmp, TemporaryDirectory() as etc:
            config_file = Path(etc) / "agent.json"
            config_file.write_text("{}")
            args = self._args(tmp, config_file=config_file)
        self.assertEqual(args.count("--mount"), 2)

    def test_podman_runs_rootless_without_a_route_to_the_host(self):
        with TemporaryDirectory() as tmp:
            session = DockerSandboxSession(
                config=SandboxConfig(mode="docker", engine="podman"),
                workspace=Path(tmp),
            )
            args = session._docker_run_args()
        self.assertEqual(args[0], "podman")
        self.assertEqual(args[args.index("--user") + 1], "0:0")
        self.assertNotIn("--memory", args)
        self.assertNotIn("--userns", args)
        self.assertEqual(args[args.index("--pull") + 1], "never")
        self.assertEqual(
            args[args.index("--network") + 1], "pasta:--map-guest-addr,none"
        )

    def test_engine_process_does_not_inherit_agent_secrets(self):
        env = {"PATH": "/bin", "XDG_RUNTIME_DIR": "/run/user/1", "OURO_API_KEY": "k",
               "OPENROUTER_API_KEY": "secret"}
        config = SandboxConfig(env_allowlist=["OURO_API_KEY"])
        with patch.dict("os.environ", env, clear=True):
            self.assertEqual(
                set(docker_sandbox._engine_env(config)),
                {"PATH", "XDG_RUNTIME_DIR", "OURO_API_KEY"},
            )

    def test_sandboxed_git_has_no_network_and_no_secrets(self):
        config = SandboxConfig(mode="docker", image="img:1", env_allowlist=["OURO_API_KEY"])
        with TemporaryDirectory() as tmp, patch.object(
            docker_sandbox.subprocess, "run"
        ) as run:
            docker_sandbox.run_sandboxed_git(config, Path(tmp), "status")
        args = run.call_args.args[0]
        self.assertEqual(args[args.index("--network") + 1], "none")
        self.assertNotIn("OURO_API_KEY", args)
        self.assertEqual(args[-3:], ["img:1", "git", "status"])

    def test_package_validation_uses_docker_session(self):
        class FakeSession:
            def __init__(self, **kwargs):
                self.kwargs = kwargs
                calls.append(("init", kwargs))

            def execute(self, code):
                calls.append(("execute", code))
                return PythonExecutionResult(output={"xml.dom": "unknown"})

            def close(self):
                calls.append(("close", None))

        calls = []
        config = SandboxConfig(mode="docker", image="test-image:latest")

        with TemporaryDirectory() as tmpdir:
            with patch.object(docker_sandbox, "DockerSandboxSession", FakeSession):
                result = validate_python_packages_in_docker(
                    ["xml.dom"],
                    config=config,
                    workspace=Path(tmpdir),
                    agent_name="test-agent",
                )

        self.assertEqual(result, {"xml.dom": "unknown"})
        self.assertEqual(calls[0][0], "init")
        self.assertEqual(calls[1][0], "execute")
        self.assertIn("importlib.import_module", calls[1][1])
        self.assertEqual(calls[2][0], "close")

    def test_execute_shell_sends_shell_request_and_parses_result(self):
        class FakeStdin:
            def __init__(self):
                self.writes = []

            def write(self, value):
                self.writes.append(value)

            def flush(self):
                pass

        with TemporaryDirectory() as tmpdir:
            config = SandboxConfig(
                mode="docker",
                timeout_seconds=12,
                max_output_chars=1234,
            )
            session = DockerSandboxSession(
                config=config,
                workspace=Path(tmpdir),
                agent_name="test-agent",
                run_id="run-1",
            )
            fake_stdin = FakeStdin()
            session._process = SimpleNamespace(stdin=fake_stdin)

            with (
                patch.object(session, "_ensure_started"),
                patch.object(
                    session,
                    "_wait_for_response",
                    return_value={
                        "ok": True,
                        "stdout": "hello\n",
                        "stderr": "",
                        "exit_code": 0,
                        "timed_out": False,
                    },
                ),
            ):
                result = session.execute_shell("printf hello")

            payload = json.loads(fake_stdin.writes[0])
            self.assertEqual(payload["kind"], "shell")
            self.assertEqual(payload["command"], "printf hello")
            self.assertEqual(payload["timeout_seconds"], 12)
            self.assertEqual(payload["max_output_chars"], 1234)
            self.assertEqual(result.stdout, "hello\n")
            self.assertEqual(result.exit_code, 0)
            self.assertFalse(result.timed_out)

    def test_timeout_resets_worker_instead_of_permanently_closing(self):
        with TemporaryDirectory() as tmpdir:
            config = SandboxConfig(mode="docker", timeout_seconds=1)
            session = DockerSandboxSession(
                config=config,
                workspace=Path(tmpdir),
                agent_name="test-agent",
                run_id="run-timeout",
            )
            original_name = session.container_name
            session._process = SimpleNamespace(
                stdin=SimpleNamespace(close=lambda: None),
                poll=lambda: 0,
                wait=lambda timeout=None: None,
                terminate=lambda: None,
                kill=lambda: None,
            )

            with patch("subprocess.run") as docker_rm:
                with self.assertRaises(TimeoutError) as ctx:
                    session._wait_for_response("missing-request")

            self.assertIn("Worker reset", str(ctx.exception))
            self.assertFalse(session._closed)
            self.assertIsNone(session._process)
            self.assertNotEqual(session.container_name, original_name)
            docker_rm.assert_called()
            self.assertEqual(docker_rm.call_args.args[0][:3], ["docker", "rm", "-f"])

            # Next ensure_started must be allowed to reopen (not "session is closed").
            ensure_calls = []

            def fake_ensure():
                ensure_calls.append(True)
                session._process = SimpleNamespace(
                    stdin=SimpleNamespace(
                        write=lambda *_: None,
                        flush=lambda: None,
                        close=lambda: None,
                    ),
                    poll=lambda: None,
                    wait=lambda timeout=None: None,
                    terminate=lambda: None,
                    kill=lambda: None,
                )

            with (
                patch.object(session, "_ensure_started", side_effect=fake_ensure),
                patch.object(
                    session,
                    "_wait_for_response",
                    return_value={"ok": True, "stdout": "ok", "stderr": "", "result": None},
                ),
            ):
                result = session.execute("print(1)")

            self.assertEqual(ensure_calls, [True])
            self.assertEqual(result.logs, "ok")

            session.close()
            self.assertTrue(session._closed)
            with self.assertRaisesRegex(RuntimeError, "session is closed"):
                session._ensure_started()

    def test_wait_for_response_requeues_unmatched_messages(self):
        with TemporaryDirectory() as tmpdir:
            config = SandboxConfig(mode="docker", timeout_seconds=5)
            session = DockerSandboxSession(
                config=config,
                workspace=Path(tmpdir),
                agent_name="test-agent",
                run_id="run-requeue",
            )
            session._messages.put({"id": "stale", "ok": True, "result": "old"})
            session._messages.put({"id": "wanted", "ok": True, "result": "new"})

            response = session._wait_for_response("wanted")
            self.assertEqual(response["result"], "new")
            leftover = session._messages.get_nowait()
            self.assertEqual(leftover["id"], "stale")

    @unittest.skipUnless(
        os.environ.get("RUN_DOCKER_SANDBOX_TESTS") == "1" and shutil.which("docker"),
        "set RUN_DOCKER_SANDBOX_TESTS=1 with Docker available to run",
    )
    def test_real_container_writes_workspace_and_cannot_see_host_sibling(self):
        with TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            workspace = root / "workspace"
            host_secret = root / "host-secret.txt"
            host_secret.write_text("not mounted")
            config = SandboxConfig(
                mode="docker",
                image="python:3.11-slim",
                network="none",
                timeout_seconds=10,
            )
            session = DockerSandboxSession(
                config=config,
                workspace=workspace,
                agent_name="integration",
                run_id="integration",
            )
            try:
                result = session.execute(
                    "from pathlib import Path\n"
                    "Path('scratch').mkdir(exist_ok=True)\n"
                    "Path('scratch/created.txt').write_text('hello')\n"
                    f"Path({str(host_secret)!r}).exists()"
                )
            finally:
                session.close()

            self.assertEqual((workspace / "scratch" / "created.txt").read_text(), "hello")
            self.assertFalse(result.output)


if __name__ == "__main__":
    unittest.main()
