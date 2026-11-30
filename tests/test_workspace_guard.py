from pathlib import Path

import pytest

from ouro_agents.config import SandboxConfig
from ouro_agents.memory import dream_git
from ouro_agents.security.workspace_guard import guard_workspace, unguard_workspace
from ouro_agents.tools import docker_sandbox


@pytest.fixture
def workspace(tmp_path: Path):
    root = tmp_path / "workspace"
    data = tmp_path / "data"
    root.mkdir()
    data.mkdir()
    (tmp_path / "secret").write_text("secret")
    (data / "state").write_text("state")
    guard_workspace(root, data)
    yield root
    unguard_workspace(root)


def test_links_out_of_the_workspace_are_refused(workspace: Path):
    (workspace / "SOUL.md").symlink_to(workspace.parent / "secret")
    (workspace / "skills").symlink_to(workspace.parent)
    for path in (workspace / "SOUL.md", workspace / "skills" / "secret"):
        with pytest.raises(PermissionError):
            path.read_text()
    with pytest.raises(PermissionError):
        (workspace / "SOUL.md").write_text("overwritten")
    assert (workspace.parent / "secret").read_text() == "secret"


def test_ordinary_files_and_allowed_links_still_open(workspace: Path):
    (workspace / "a.md").write_text("a")
    (workspace / "b.md").symlink_to("a.md")
    (workspace / "state").symlink_to(workspace.parent / "data" / "state")
    assert (workspace / "b.md").read_text() == "a"
    assert (workspace / "state").read_text() == "state"


def test_git_in_a_sandboxed_workspace_never_runs_on_the_host(
    workspace: Path, monkeypatch: pytest.MonkeyPatch
):
    (workspace / ".git").mkdir()
    calls = []
    monkeypatch.setattr(
        docker_sandbox,
        "run_sandboxed_git",
        lambda config, root, *args, check=True: calls.append(args),
    )
    monkeypatch.setattr(
        dream_git.subprocess, "run", lambda *a, **k: pytest.fail("git ran on the host")
    )
    dream_git.configure_sandboxed_git(workspace, SandboxConfig(mode="docker"))
    try:
        assert dream_git.find_git_root(workspace) == workspace.resolve()
        dream_git.run_git(workspace, "status")
    finally:
        dream_git.configure_sandboxed_git(workspace, SandboxConfig(mode="local"))
    assert calls == [("status",)]
