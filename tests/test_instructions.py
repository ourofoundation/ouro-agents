"""Soul and heartbeat pulled from Ouro (ouro_agents.instructions)."""

from pathlib import Path
from types import SimpleNamespace

from ouro_agents.instructions import (
    effective_text,
    managed_text,
    sync_instructions,
)


class FakeOuro:
    """Stands in for the SDK client: records the report, returns `managed`."""

    def __init__(self, managed=None, status=200, raises=False):
        self.managed = managed or []
        self.status = status
        self.raises = raises
        self.reported = None
        self.client = SimpleNamespace(post=self._post)

    def _post(self, path, json):
        assert path == "/agents/instructions/sync"
        if self.raises:
            raise RuntimeError("offline")
        self.reported = json
        ok = 200 <= self.status < 300
        body = {"data": self.managed, "error": None} if ok else {"error": "no"}
        return SimpleNamespace(
            is_success=ok, status_code=self.status, json=lambda: body
        )


def workspace(tmp_path: Path) -> Path:
    (tmp_path / "SOUL.md").write_text("local soul")
    return tmp_path


def test_reports_local_files_and_runs_on_them_when_nothing_is_managed(tmp_path):
    ws = workspace(tmp_path)
    ouro = FakeOuro()

    assert sync_instructions(ouro, ws) is True
    assert ouro.reported["soul"] == "local soul"
    assert ouro.reported["heartbeat"] is None
    assert managed_text(ws, "soul") is None
    assert effective_text(ws, "soul") == "local soul"


def test_a_managed_document_replaces_the_local_one_without_touching_it(tmp_path):
    ws = workspace(tmp_path)
    ouro = FakeOuro([{"kind": "soul", "text": "managed soul"}])

    sync_instructions(ouro, ws)

    assert effective_text(ws, "soul") == "managed soul"
    assert (ws / "SOUL.md").read_text() == "local soul"
    # The agent keeps reporting its own file, not the managed one
    sync_instructions(ouro, ws)
    assert ouro.reported["soul"] == "local soul"


def test_unbinding_puts_the_agent_back_on_its_own_file(tmp_path):
    ws = workspace(tmp_path)
    sync_instructions(FakeOuro([{"kind": "soul", "text": "managed soul"}]), ws)

    sync_instructions(FakeOuro(), ws)

    assert managed_text(ws, "soul") is None
    assert effective_text(ws, "soul") == "local soul"


def test_a_failed_sync_keeps_what_was_pulled_before(tmp_path):
    ws = workspace(tmp_path)
    sync_instructions(FakeOuro([{"kind": "soul", "text": "managed soul"}]), ws)

    assert sync_instructions(FakeOuro(raises=True), ws) is False
    assert sync_instructions(FakeOuro(status=403), ws) is False
    assert sync_instructions(FakeOuro(status=404), ws) is False
    assert sync_instructions(None, ws) is False

    assert effective_text(ws, "soul") == "managed soul"


# --- skills kept on Ouro ----------------------------------------------------


def _skill_config(tmp_path: Path):
    return SimpleNamespace(agent=SimpleNamespace(workspace=tmp_path))


def test_reports_its_own_skills_and_loads_the_managed_ones(tmp_path):
    from ouro_agents.skills import (
        get_skill_directory,
        invalidate_skill_cache,
        resolve_skill,
    )

    ws = workspace(tmp_path)
    (ws / "skills").mkdir()
    (ws / "skills" / "screening.md").write_text(
        "---\ndescription: Old way\nload: always\n---\n# Screening\nOld body."
    )
    invalidate_skill_cache(ws)
    ouro = FakeOuro(
        managed=[
            {
                "kind": "skill",
                "name": "screening",
                "description": "New way",
                "text": "# Screening\n\nNew body.",
            },
            {
                "kind": "skill",
                "name": "outreach",
                "description": "How to write to people",
                "text": "Be brief.",
            },
            # Never a path, and never without a body
            {"kind": "skill", "name": "../../SOUL", "description": "x", "text": "x"},
            {"kind": "skill", "name": "Bad Name", "description": "x", "text": "x"},
            {"kind": "skill", "name": "empty", "description": "x", "text": " "},
        ]
    )
    assert sync_instructions(ouro, ws) is True

    # Its own files are reported, built-in ones included
    assert ouro.reported["skills"]["screening"].endswith("Old body.")
    assert "ouro" in ouro.reported["skills"]

    managed_dir = ws / "protected" / "instructions" / "skills"
    assert sorted(p.name for p in managed_dir.iterdir()) == [
        "outreach.md",
        "screening.md",
    ]
    assert (ws / "SOUL.md").read_text() == "local soul"
    assert "New body." in resolve_skill("screening", workspace=ws)
    assert "Old body." not in resolve_skill("screening", workspace=ws)
    # How a skill loads stays with the agent's own file
    assert "load: always" in (managed_dir / "screening.md").read_text()
    directory = get_skill_directory(_skill_config(ws), include_always=True)
    assert "- screening: New way" in directory
    assert "- outreach: How to write to people" in directory

    # What it reports next is still its own file, not the managed copy
    # Unchanged skill files aren't sent again; a changed one sends them all
    again = FakeOuro(managed=[])
    assert sync_instructions(again, ws) is True
    assert "skills" not in again.reported
    (ws / "skills" / "screening.md").write_text(
        "---\ndescription: Old way\n---\n# Screening\nOld body."
    )
    invalidate_skill_cache(ws)
    again = FakeOuro(managed=[])
    assert sync_instructions(again, ws) is True
    # What it reports is still its own file, not the managed copy
    assert again.reported["skills"]["screening"].endswith("Old body.")
    assert "outreach" not in again.reported["skills"]
    # Nothing managed any more: back to its own file, and the new one is gone
    assert not list(managed_dir.glob("*.md"))
    assert "Old body." in resolve_skill("screening", workspace=ws)
    assert resolve_skill("outreach", workspace=ws) is None


def test_managed_skills_survive_ouro_being_unreachable(tmp_path):
    from ouro_agents.skills import invalidate_skill_cache, resolve_skill

    ws = workspace(tmp_path)
    doc = {"kind": "skill", "name": "outreach", "description": "d", "text": "Be brief."}
    assert sync_instructions(FakeOuro(managed=[doc]), ws) is True
    assert sync_instructions(FakeOuro(raises=True), ws) is False
    assert sync_instructions(FakeOuro(status=403), ws) is False
    invalidate_skill_cache(ws)
    assert "Be brief." in resolve_skill("outreach", workspace=ws)
