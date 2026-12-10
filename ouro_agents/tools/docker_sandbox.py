"""Docker-backed Python execution session for ``run_python``."""

from __future__ import annotations

import json
import logging
import os
import queue
import re
import subprocess
import threading
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional

from ..config import SandboxConfig
from .workspace_layout import DOCKER_WORKER_LAYOUT_GUARD
from .workspace_paths import ensure_protected_dir

logger = logging.getLogger(__name__)


@dataclass
class PythonExecutionResult:
    """Small result object matching the attributes used from LocalPythonExecutor."""

    logs: str = ""
    output: Any = None
    stderr: str = ""


@dataclass
class ShellExecutionResult:
    """Captured shell command result from the Docker sandbox."""

    stdout: str = ""
    stderr: str = ""
    exit_code: int | None = None
    timed_out: bool = False


_WORKER_CODE = (
    r"""
import ast
import contextlib
import io
import json
import os
import subprocess
import sys
import traceback

WORKSPACE_ROOT = os.environ.get("WORKSPACE_ROOT", "/workspace")
os.chdir(WORKSPACE_ROOT)

"""
    + DOCKER_WORKER_LAYOUT_GUARD
    + r"""

_globals = {
    "__name__": "__main__",
    "WORKSPACE_ROOT": WORKSPACE_ROOT,
}
_ouro_client = None


def get_ouro_client():
    global _ouro_client
    if _ouro_client is None:
        from ouro import Ouro

        _ouro_client = Ouro()
    return _ouro_client


_globals["get_ouro_client"] = get_ouro_client


def run_coil(name, params=None, context=None):
    # Run a saved coil handler in-process; returns the handler's dict.
    import re as _re

    if not isinstance(name, str) or not _re.match(r"^[a-z0-9][a-z0-9-]{1,63}$", name):
        raise ValueError("invalid coil name: %r" % (name,))
    params = dict(params or {})
    base = None
    for dirname in ("coils", "routes"):
        candidate = os.path.join(WORKSPACE_ROOT, dirname, name)
        if os.path.isdir(candidate):
            base = candidate
            break
    if base is None:
        raise FileNotFoundError("unknown coil: %s (no coils/%s/)" % (name, name))
    manifest_path = None
    for filename in ("coil.json", "route.json"):
        candidate = os.path.join(base, filename)
        if os.path.isfile(candidate):
            manifest_path = candidate
            break
    if manifest_path is not None:
        with open(manifest_path, "r", encoding="utf-8") as fh:
            manifest = json.load(fh)
        required = (manifest.get("inputs") or {}).get("required") or []
        missing = [key for key in required if key not in params]
        if missing:
            raise ValueError(
                "coil %s missing required params: %s" % (name, ", ".join(missing))
            )
    handler_path = os.path.join(base, "handler.py")
    with open(handler_path, "r", encoding="utf-8") as fh:
        source = fh.read()
    namespace = {"get_ouro_client": get_ouro_client, "__name__": "ouro_coil"}
    exec(compile(source, handler_path, "exec"), namespace, namespace)
    handler = namespace.get("handler")
    if not callable(handler):
        raise RuntimeError("coil %s handler.py must define handler(params, context)" % name)
    base_context = {"route_name": name, "source": "run_python"}
    base_context.update(context or {})
    return handler(params, base_context)


_globals["run_coil"] = run_coil


def _json_safe(value):
    try:
        json.dumps(value)
        return value
    except TypeError:
        return repr(value)


def _truncate(value, limit):
    if value is None:
        return ""
    text = str(value)
    if len(text) <= limit:
        return text
    return text[:limit] + f"\n... truncated to {limit} chars ..."


def _truncate_result(value, max_output_chars):
    # Truncate the JSON-safe result field the same way as stdout/stderr.
    if value is None:
        return None
    if isinstance(value, str):
        return _truncate(value, max_output_chars)
    try:
        text = json.dumps(value, default=str)
    except Exception:
        text = str(value)
    if len(text) <= max_output_chars:
        return value
    return _truncate(text, max_output_chars)


def _execute(code, max_output_chars):
    stdout = io.StringIO()
    stderr = io.StringIO()
    result = None
    try:
        tree = ast.parse(code, mode="exec")
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            if tree.body and isinstance(tree.body[-1], ast.Expr):
                prefix = ast.Module(body=tree.body[:-1], type_ignores=[])
                expression = ast.Expression(body=tree.body[-1].value)
                ast.fix_missing_locations(prefix)
                ast.fix_missing_locations(expression)
                if prefix.body:
                    exec(compile(prefix, "<run_python>", "exec"), _globals, _globals)
                result = eval(compile(expression, "<run_python>", "eval"), _globals, _globals)
            else:
                exec(compile(tree, "<run_python>", "exec"), _globals, _globals)
        return {
            "ok": True,
            "stdout": _truncate(stdout.getvalue(), max_output_chars),
            "stderr": _truncate(stderr.getvalue(), max_output_chars),
            "result": _truncate_result(_json_safe(result), max_output_chars),
        }
    except BaseException as exc:
        return {
            "ok": False,
            "stdout": _truncate(stdout.getvalue(), max_output_chars),
            "stderr": _truncate(stderr.getvalue(), max_output_chars),
            "error_type": type(exc).__name__,
            "error": str(exc),
            "traceback": _truncate(traceback.format_exc(), max_output_chars),
        }


def _execute_shell(command, max_output_chars, timeout_seconds):
    try:
        completed = subprocess.run(
            command,
            shell=True,
            executable="/bin/sh",
            cwd=WORKSPACE_ROOT,
            capture_output=True,
            text=True,
            timeout=timeout_seconds,
        )
        return {
            "ok": True,
            "stdout": _truncate(completed.stdout, max_output_chars),
            "stderr": _truncate(completed.stderr, max_output_chars),
            "exit_code": completed.returncode,
            "timed_out": False,
        }
    except subprocess.TimeoutExpired as exc:
        return {
            "ok": True,
            "stdout": _truncate(exc.stdout or "", max_output_chars),
            "stderr": _truncate(exc.stderr or "", max_output_chars),
            "exit_code": None,
            "timed_out": True,
        }
    except BaseException as exc:
        return {
            "ok": False,
            "stdout": "",
            "stderr": "",
            "error_type": type(exc).__name__,
            "error": str(exc),
            "traceback": _truncate(traceback.format_exc(), max_output_chars),
        }


print(json.dumps({"type": "ready"}), flush=True)
for line in sys.stdin:
    try:
        request = json.loads(line)
        request_id = request.get("id")
        if request.get("kind") == "shell":
            response = _execute_shell(
                request.get("command", ""),
                int(request.get("max_output_chars", 50000)),
                int(request.get("timeout_seconds", 30)),
            )
        else:
            response = _execute(
                request.get("code", ""),
                int(request.get("max_output_chars", 50000)),
            )
        response["id"] = request_id
        print(json.dumps(response), flush=True)
    except BaseException as exc:
        print(
            json.dumps(
                {
                    "id": request.get("id") if "request" in locals() else None,
                    "ok": False,
                    "error_type": type(exc).__name__,
                    "error": str(exc),
                    "traceback": traceback.format_exc(),
                }
            ),
            flush=True,
        )
"""
)

def _docker_name(value: str) -> str:
    cleaned = re.sub(r"[^a-zA-Z0-9_.-]+", "-", value).strip("-").lower()
    return cleaned[:120] or "ouro-sandbox"


def _package_import_code(packages: list[str]) -> str:
    return (
        "import importlib, json\n"
        "results = {}\n"
        f"packages = {packages!r}\n"
        "for pkg in packages:\n"
        "    import_target = pkg[:-2] if pkg.endswith('.*') else pkg\n"
        "    top_level = import_target.split('.')[0]\n"
        "    try:\n"
        "        mod = importlib.import_module(import_target)\n"
        "        version = getattr(mod, '__version__', None)\n"
        "        if version is None:\n"
        "            try:\n"
        "                from importlib.metadata import version as _meta_version\n"
        "                version = _meta_version(top_level)\n"
        "            except Exception:\n"
        "                version = 'unknown'\n"
        "        results[pkg] = version\n"
        "    except ImportError:\n"
        "        results[pkg] = None\n"
        "results"
    )


# What a container CLI needs from its caller. The agent's own secrets are not
# on the list: only ``env_allowlist`` names are added, and only those reach the
# container.
_ENGINE_ENV = ("PATH", "HOME", "USER", "LOGNAME", "LANG", "TMPDIR")
_ENGINE_ENV_PREFIXES = ("DOCKER_", "CONTAINER", "XDG_", "LC_")


def _engine_env(config: SandboxConfig) -> dict[str, str]:
    allowed = {*_ENGINE_ENV, *config.env_allowlist}
    return {
        key: value
        for key, value in os.environ.items()
        if key in allowed or key.startswith(_ENGINE_ENV_PREFIXES)
    }


def _network(config: SandboxConfig) -> str:
    if config.engine == "podman" and config.network == "bridge":
        # Rootless networking without the default route back to the host.
        return "pasta:--map-guest-addr,none"
    return config.network


def _blank_file(workspace: Path) -> Path:
    """An empty regular file to mount over secrets (git rejects ``/dev/null``)."""
    path = ensure_protected_dir(workspace) / ".sealed"
    if not path.exists():
        path.touch()
    return path


def _seal_args(config: SandboxConfig, workspace: Path) -> list[str]:
    """Mounts that hide secrets and freeze config inside the writable workspace.

    The sandbox runs as the user that owns these files, so file modes do not
    protect them. A mounted-over file can be neither read, replaced nor removed.
    """
    mount = config.workspace_mount.rstrip("/")
    args: list[str] = []

    def target(path: Path) -> str | None:
        # Resolve the directory only: a symlinked file is sealed at its own name.
        real = path.parent.resolve() / path.name
        try:
            return f"{mount}/{real.relative_to(workspace).as_posix()}"
        except ValueError:
            return None

    hidden = [*config.env_files, *(workspace / p for p in config.hidden_paths)]
    sealed: set[str] = set()
    for path in hidden:
        inside = target(path) if path.is_file() else None
        # The same file can arrive under two spellings; engines refuse two
        # mounts on one target.
        if inside and inside not in sealed:
            sealed.add(inside)
            blank = _blank_file(workspace)
            args += ["--mount", f"type=bind,source={blank},target={inside},readonly"]
    # The variables the agent's controllers gave it on Ouro. Only the names in
    # ``env_allowlist`` reach the sandbox, through its environment.
    # Likewise the access tokens for the tool servers they signed in to.
    for kept in ("variables.json", "connections.json"):
        if (ensure_protected_dir(workspace) / kept).is_file():
            blank = _blank_file(workspace)
            args += [
                "--mount",
                f"type=bind,source={blank},target={mount}/protected/{kept},readonly",
            ]
    config_file = config.config_file
    if config_file and config_file.is_file() and (inside := target(config_file)):
        args += ["--mount", f"type=bind,source={config_file},target={inside},readonly"]
    return args


def _container_base_args(
    config: SandboxConfig, workspace: Path, name: str
) -> list[str]:
    """Everything up to resource limits, shared by workers and sandboxed git."""
    mount = config.workspace_mount
    protected = ensure_protected_dir(workspace)
    args = [
        config.engine,
        "run",
        "--rm",
        "-i",
        "--name",
        name,
        "--workdir",
        mount,
        "--mount",
        f"type=bind,source={workspace},target={mount}",
        "--mount",
        f"type=bind,source={protected},target={mount}/protected,readonly",
        *_seal_args(config, workspace),
        "--label",
        "ouro.sandbox=true",
        "-e",
        f"WORKSPACE_ROOT={mount}",
        "-e",
        "PYTHONUNBUFFERED=1",
        "-e",
        "HOME=/tmp",
        "-e",
        "GIT_TERMINAL_PROMPT=0",
    ]
    if config.no_new_privileges:
        args += ["--security-opt", "no-new-privileges"]
    if config.drop_capabilities:
        args += ["--cap-drop", "ALL"]
    user = config.user
    if config.engine == "podman":
        # Only the agent's own uid exists in the container, as "root" without
        # capabilities. That needs no setuid helper and no subordinate uids, so
        # the agent can run with NoNewPrivileges. Resource limits come from the
        # agent's systemd unit.
        args += ["--pull", "never", "--cgroups", "disabled"]
        user = user or "0:0"
    if user is None and hasattr(os, "getuid") and hasattr(os, "getgid"):
        user = f"{os.getuid()}:{os.getgid()}"
    if user:
        args += ["--user", user]
    return args


def run_sandboxed_git(
    config: SandboxConfig, workspace: Path, *git_args: str, check: bool = True
) -> subprocess.CompletedProcess[str]:
    """Run git on the workspace in a one-shot container with no network or secrets.

    The sandbox controls the repository's config, hooks and filters, and git
    executes commands named there. Running git on the host would run them as
    the agent's user, outside the sandbox.
    """
    workspace = workspace.resolve()
    name = _docker_name(f"ouro-git-{workspace.name}-{uuid.uuid4().hex[:8]}")
    args = [
        *_container_base_args(config, workspace, name),
        "--network",
        "none",
        config.image,
        "git",
        *git_args,
    ]
    return subprocess.run(
        args,
        check=check,
        capture_output=True,
        text=True,
        stdin=subprocess.DEVNULL,
        timeout=config.timeout_seconds,
        env=_engine_env(config),
    )


class DockerSandboxSession:
    """A persistent Python worker running inside a Docker container."""

    def __init__(
        self,
        *,
        config: SandboxConfig,
        workspace: Path,
        agent_name: str = "agent",
        run_id: str = "",
    ) -> None:
        self.config = config
        self.workspace = workspace.resolve()
        self.agent_name = agent_name
        self.run_id = run_id or uuid.uuid4().hex
        self.container_name = _docker_name(
            f"ouro-sandbox-{self.agent_name}-{self.run_id}-{uuid.uuid4().hex[:8]}"
        )
        self._process: Optional[subprocess.Popen[str]] = None
        self._messages: "queue.Queue[dict[str, Any]]" = queue.Queue()
        self._stderr_lines: list[str] = []
        self._lock = threading.RLock()
        self._closed = False

    def __call__(self, code: str) -> PythonExecutionResult:
        return self.execute(code)

    def execute(self, code: str) -> PythonExecutionResult:
        with self._lock:
            self._ensure_started()
            assert self._process is not None and self._process.stdin is not None
            request_id = uuid.uuid4().hex
            payload = {
                "id": request_id,
                "code": code,
                "max_output_chars": self.config.max_output_chars,
            }
            try:
                self._process.stdin.write(json.dumps(payload) + "\n")
                self._process.stdin.flush()
            except BrokenPipeError as exc:
                raise RuntimeError(self._startup_error("Docker sandbox stopped")) from exc

            response = self._wait_for_response(request_id)
            if not response.get("ok"):
                stderr = response.get("stderr") or response.get("traceback") or ""
                raise RuntimeError(
                    f"{response.get('error_type', 'ExecutionError')}: "
                    f"{response.get('error', '')}\n{stderr}".strip()
                )
            return PythonExecutionResult(
                logs=str(response.get("stdout") or ""),
                stderr=str(response.get("stderr") or ""),
                output=response.get("result"),
            )

    def execute_shell(self, command: str) -> ShellExecutionResult:
        """Execute a shell command inside the sandbox container workspace."""

        with self._lock:
            self._ensure_started()
            assert self._process is not None and self._process.stdin is not None
            request_id = uuid.uuid4().hex
            payload = {
                "id": request_id,
                "kind": "shell",
                "command": command,
                "max_output_chars": self.config.max_output_chars,
                "timeout_seconds": self.config.timeout_seconds,
            }
            try:
                self._process.stdin.write(json.dumps(payload) + "\n")
                self._process.stdin.flush()
            except BrokenPipeError as exc:
                raise RuntimeError(self._startup_error("Docker sandbox stopped")) from exc

            response = self._wait_for_response(request_id)
            if not response.get("ok"):
                stderr = response.get("stderr") or response.get("traceback") or ""
                raise RuntimeError(
                    f"{response.get('error_type', 'ShellExecutionError')}: "
                    f"{response.get('error', '')}\n{stderr}".strip()
                )
            return ShellExecutionResult(
                stdout=str(response.get("stdout") or ""),
                stderr=str(response.get("stderr") or ""),
                exit_code=response.get("exit_code"),
                timed_out=bool(response.get("timed_out", False)),
            )

    def close(self) -> None:
        """Permanently shut down this sandbox session (end of run)."""
        with self._lock:
            if self._closed:
                return
            self._closed = True
            self._teardown_worker(regenerate_name=False)

    def _reset_worker(self) -> None:
        """Kill the current worker so the next call can start a fresh one.

        Used after a per-call timeout. Workspace files persist; in-memory Python
        state does not. Unlike ``close()``, this leaves the session reopenable.
        """
        # Caller already holds ``self._lock`` (from execute / execute_shell).
        self._teardown_worker(regenerate_name=True)

    def _teardown_worker(self, *, regenerate_name: bool) -> None:
        """Stop the container and clear process state. Caller holds ``_lock``."""
        process = self._process
        container_name = self.container_name
        self._process = None
        self._stderr_lines = []
        while True:
            try:
                self._messages.get_nowait()
            except queue.Empty:
                break

        if process is not None:
            try:
                stdin = getattr(process, "stdin", None)
                if stdin is not None:
                    stdin.close()
            except OSError:
                pass
            try:
                process.wait(timeout=2)
            except subprocess.TimeoutExpired:
                process.terminate()
                try:
                    process.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    process.kill()
            except Exception:
                # Fake / already-dead process objects in tests
                pass

        try:
            subprocess.run(
                [self.config.engine, "rm", "-f", container_name],
                stdin=subprocess.DEVNULL,
                env=_engine_env(self.config),
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                check=False,
            )
        except FileNotFoundError:
            pass

        if regenerate_name:
            self.container_name = _docker_name(
                f"ouro-sandbox-{self.agent_name}-{self.run_id}-{uuid.uuid4().hex[:8]}"
            )

    def _ensure_started(self) -> None:
        if self._closed:
            raise RuntimeError("Docker sandbox session is closed")
        if self._process is not None and self._process.poll() is None:
            return
        # Stale dead process (crash / prior teardown race): clear before restart.
        if self._process is not None:
            self._teardown_worker(regenerate_name=True)
        self.workspace.mkdir(parents=True, exist_ok=True)
        args = self._docker_run_args()
        logger.info("Starting Docker sandbox %s", self.container_name)
        try:
            self._process = subprocess.Popen(
                args,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                bufsize=1,
                env=_engine_env(self.config),
            )
        except FileNotFoundError as exc:
            raise RuntimeError(
                f"{self.config.engine} executable not found for sandbox mode"
            ) from exc

        assert self._process.stdout is not None
        assert self._process.stderr is not None
        threading.Thread(
            target=self._read_stdout,
            args=(self._process.stdout,),
            daemon=True,
        ).start()
        threading.Thread(
            target=self._read_stderr,
            args=(self._process.stderr,),
            daemon=True,
        ).start()
        self._wait_until_ready()

    def _docker_run_args(self) -> list[str]:
        args = [
            *_container_base_args(self.config, self.workspace, self.container_name),
            "--label",
            f"ouro.agent={self.agent_name}",
            "--label",
            f"ouro.run_id={self.run_id}",
            "--label",
            f"ouro.workspace={self.workspace}",
            "--network",
            _network(self.config),
        ]
        if self.config.engine != "podman":
            if self.config.memory:
                args += ["--memory", self.config.memory]
            if self.config.cpus is not None:
                args += ["--cpus", str(self.config.cpus)]
            if self.config.pids_limit is not None:
                args += ["--pids-limit", str(self.config.pids_limit)]
        for name in self.config.env_allowlist:
            if name in os.environ:
                args += ["-e", name]
        if "GH_TOKEN" in self.config.env_allowlist and os.environ.get("GH_TOKEN", "").strip():
            # HOME is a throwaway /tmp, so configure git through the environment.
            args += [
                "-e",
                "GIT_CONFIG_COUNT=1",
                "-e",
                "GIT_CONFIG_KEY_0=credential.https://github.com.helper",
                "-e",
                "GIT_CONFIG_VALUE_0=!gh auth git-credential",
            ]
        args += [self.config.image, "python", "-u", "-c", _WORKER_CODE]
        return args

    def _wait_until_ready(self) -> None:
        timeout = min(max(self.config.timeout_seconds, 1), 30)
        while True:
            try:
                message = self._messages.get(timeout=timeout)
            except queue.Empty as exc:
                raise RuntimeError(self._startup_error("Docker sandbox did not start")) from exc
            if message.get("type") == "ready":
                return
            self._messages.put(message)

    def _wait_for_response(self, request_id: str) -> dict[str, Any]:
        timeout = self.config.timeout_seconds
        deadline = time.monotonic() + timeout
        skipped: list[dict[str, Any]] = []
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                self._reset_worker()
                raise TimeoutError(
                    f"Docker sandbox timed out after {timeout} seconds. "
                    "Worker reset — the next run_python/run_shell call starts a "
                    "fresh session (workspace files persist; in-memory variables "
                    "do not). Paginate or checkpoint to disk and continue in a "
                    "shorter call."
                )
            try:
                message = self._messages.get(timeout=remaining)
            except queue.Empty as exc:
                # Reset (do not permanently close) so the next run_python call
                # can start a fresh worker. Bulk jobs should paginate/checkpoint
                # across calls rather than holding one call open indefinitely.
                self._reset_worker()
                raise TimeoutError(
                    f"Docker sandbox timed out after {timeout} seconds. "
                    "Worker reset — the next run_python/run_shell call starts a "
                    "fresh session (workspace files persist; in-memory variables "
                    "do not). Paginate or checkpoint to disk and continue in a "
                    "shorter call."
                ) from exc
            if message.get("id") == request_id:
                # Re-queue non-matching messages (e.g. a late response from a
                # prior timed-out call) so they are not silently dropped.
                for msg in skipped:
                    self._messages.put(msg)
                return message
            skipped.append(message)

    def _read_stdout(self, stream) -> None:
        for line in stream:
            try:
                self._messages.put(json.loads(line))
            except json.JSONDecodeError:
                logger.debug("Ignoring non-protocol sandbox stdout: %s", line.rstrip())

    def _read_stderr(self, stream) -> None:
        for line in stream:
            self._stderr_lines.append(line.rstrip())

    def _startup_error(self, prefix: str) -> str:
        process = self._process
        exit_part = ""
        if process is not None and process.poll() is not None:
            exit_part = f" (exit code {process.returncode})"
        stderr = "\n".join(self._stderr_lines[-20:])
        return f"{prefix}{exit_part}: {stderr}".strip()


def validate_python_packages_in_docker(
    packages: list[str],
    *,
    config: SandboxConfig,
    workspace: Path,
    agent_name: str = "agent",
) -> dict[str, str | None]:
    """Validate package imports inside the configured Docker image."""

    if not packages:
        return {}
    session = DockerSandboxSession(
        config=config,
        workspace=workspace,
        agent_name=agent_name,
        run_id="package-validation",
    )
    try:
        result = session.execute(_package_import_code(packages))
        if isinstance(result.output, dict):
            return {
                str(k): (None if v is None else str(v))
                for k, v in result.output.items()
            }
        raise RuntimeError(f"Unexpected package validation result: {result.output!r}")
    finally:
        session.close()

