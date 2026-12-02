import json
from pathlib import Path

import pytest

from ouro_agents.config import MemoryConfig
from ouro_agents.memory.friction import FrictionEntry, FrictionQueue
from ouro_agents.tools.dream_tools import make_dream_tools
from ouro_agents.tools.workspace_layout import dream_write_scope


class _Backend:
    def get_all(self, **kwargs):
        return []


def _tool(tools, name):
    return next(item for item in tools if item.name == name)


def _make_tools(tmp_path: Path, *, dry_run: bool = False):
    queue = FrictionQueue.for_workspace(tmp_path)
    queue.enqueue(
        FrictionEntry(
            id="friction-1",
            kind="wasted_steps",
            evidence="Repeated the same lookup three times.",
            run_id="run-before",
        )
    )
    tools, state = make_dream_tools(
        workspace=tmp_path,
        agent_name="hermes",
        backend=_Backend(),
        memory_config=MemoryConfig(
            extraction_model="test",
            embedder="test",
        ),
        maintenance_model=object(),
        doc_store=None,
        run_id="dream-run",
        context={"window": {"new_runs": 4}},
        friction_queue=queue,
        dry_run=dry_run,
        max_changes=2,
    )
    return tools, state, queue


def test_dream_tools_write_report_proposal_and_resolve_friction(tmp_path: Path):
    (tmp_path / "skills").mkdir()
    tools, state, queue = _make_tools(tmp_path)

    with dream_write_scope(
        tmp_path,
        writable=["skills", "NOTES.md", "HEARTBEAT.md"],
        proposal_only=["SOUL.md", "skills:always"],
    ):
        written = json.loads(
            _tool(tools, "write_workspace_doc").forward(
                "NOTES.md",
                "Use fresh evidence.\n",
                "A stale note caused a repeated lookup.",
            )
        )
        proposal = json.loads(
            _tool(tools, "propose_change").forward(
                "SOUL.md",
                "Two recent corrections conflict with the current instruction.",
                "- old\n+ new",
            )
        )
        resolved = json.loads(
            _tool(tools, "resolve_friction").forward(
                ["friction-1"],
                "fixed",
                "Updated NOTES.md.",
            )
        )
        report = json.loads(
            _tool(tools, "write_dream_report").forward(
                "# Review\n\nOne note was corrected.",
                [],
                ["The repeated lookup should not recur."],
            )
        )

    assert written["status"] == "written"
    assert (tmp_path / "NOTES.md").read_text() == "Use fresh evidence.\n"
    assert Path(proposal["path"]).exists()
    assert resolved["count"] == 1
    assert queue.pending() == []
    assert Path(report["report_path"]).exists()
    assert state.expectations == ["The repeated lookup should not recur."]


def test_dream_tools_respect_proposal_only_and_dry_run(tmp_path: Path):
    (tmp_path / "skills").mkdir()
    (tmp_path / "SOUL.md").write_text("identity\n")
    tools, _, _ = _make_tools(tmp_path, dry_run=True)

    with dream_write_scope(
        tmp_path,
        writable=["skills", "NOTES.md", "HEARTBEAT.md"],
        proposal_only=["SOUL.md", "skills:always"],
    ):
        with pytest.raises(PermissionError, match="proposal-only"):
            _tool(tools, "write_workspace_doc").forward(
                "SOUL.md", "changed\n", "reason"
            )
        with pytest.raises(PermissionError, match="proposal-only"):
            _tool(tools, "append_workspace_doc").forward(
                "skills/new-always.md",
                "---\nload: always\n---\n\n# New skill\n",
                "reason",
            )
        planned = json.loads(
            _tool(tools, "write_workspace_doc").forward(
                "NOTES.md", "planned\n", "reason"
            )
        )

    assert planned["status"] == "planned"
    assert not (tmp_path / "NOTES.md").exists()


_SCOPE = dict(
    writable=["skills", "NOTES.md", "HEARTBEAT.md"],
    proposal_only=["SOUL.md", "skills:always"],
)


def _make_bounded_tools(tmp_path: Path, max_read_chars: int = 1_000):
    tools, state = make_dream_tools(
        workspace=tmp_path,
        agent_name="hermes",
        backend=_Backend(),
        memory_config=MemoryConfig(extraction_model="test", embedder="test"),
        maintenance_model=object(),
        doc_store=None,
        run_id="dream-run",
        context={},
        friction_queue=FrictionQueue.for_workspace(tmp_path),
        dry_run=False,
        max_changes=2,
        max_read_chars=max_read_chars,
    )
    return tools, state


def test_large_doc_reads_in_ranges_and_blocks_blind_replacement(tmp_path: Path):
    original = "".join(f"line {i:04d}\n" for i in range(300))  # 3,000 chars
    (tmp_path / "NOTES.md").write_text(original)
    tools, _ = _make_bounded_tools(tmp_path)
    read = _tool(tools, "read_workspace_doc")
    write = _tool(tools, "write_workspace_doc")

    first = read.forward("NOTES.md")
    assert first.startswith("[NOTES.md: chars 0-1000 of 3000; continue with offset=1000]")
    assert original[:1000] in first

    with dream_write_scope(tmp_path, **_SCOPE):
        with pytest.raises(PermissionError, match="has not read all of it"):
            write.forward("NOTES.md", "short rewrite\n", "reason")
        assert (tmp_path / "NOTES.md").read_text() == original

        read.forward("NOTES.md", 1000)
        last = read.forward("NOTES.md", 2000)
        assert "end of document" in last
        result = json.loads(write.forward("NOTES.md", "full rewrite\n", "reason"))

    assert result["status"] == "written"
    assert (tmp_path / "NOTES.md").read_text() == "full rewrite\n"


def test_small_doc_reads_verbatim_and_new_docs_can_be_written(tmp_path: Path):
    (tmp_path / "NOTES.md").write_text("short\n")
    tools, _ = _make_bounded_tools(tmp_path)

    assert _tool(tools, "read_workspace_doc").forward("NOTES.md") == "short\n"
    with dream_write_scope(tmp_path, **_SCOPE):
        _tool(tools, "write_workspace_doc").forward("NOTES.md", "new\n", "reason")
        _tool(tools, "write_workspace_doc").forward("HEARTBEAT.md", "fresh\n", "reason")

    assert (tmp_path / "NOTES.md").read_text() == "new\n"
    assert (tmp_path / "HEARTBEAT.md").read_text() == "fresh\n"


def test_edit_workspace_doc_replaces_one_exact_passage(tmp_path: Path):
    original = "alpha\nbeta\nbeta\n" + "x" * 5_000 + "\ngamma\n"
    (tmp_path / "NOTES.md").write_text(original)
    (tmp_path / "SOUL.md").write_text("identity\n")
    tools, state = _make_bounded_tools(tmp_path)
    edit = _tool(tools, "edit_workspace_doc")

    with dream_write_scope(tmp_path, **_SCOPE):
        ambiguous = json.loads(edit.forward("NOTES.md", "beta", "delta", "reason"))
        missing = json.loads(edit.forward("NOTES.md", "omega", "delta", "reason"))
        edited = json.loads(edit.forward("NOTES.md", "gamma", "delta", "reason"))
        with pytest.raises(PermissionError, match="proposal-only"):
            edit.forward("SOUL.md", "identity", "changed", "reason")

    assert ambiguous["status"] == "error" and "2 times" in ambiguous["error"]
    assert missing["status"] == "error"
    assert edited["status"] == "edited"
    assert (tmp_path / "NOTES.md").read_text() == original.replace("gamma", "delta")
    assert state.changes == [{"path": "NOTES.md", "kind": "edit", "why": "reason"}]


def test_list_friction_pages_and_filters(tmp_path: Path):
    queue = FrictionQueue.for_workspace(tmp_path)
    for i in range(50):
        queue.enqueue(
            FrictionEntry(
                id=f"f-{i:02d}",
                kind="tool_failure" if i % 2 else "wasted_steps",
                evidence=f"evidence {i} " + "y" * 600,
                run_id=f"run-{i}",
                ts=f"2026-09-01T00:00:{i:02d}+00:00",
            )
        )
    tools, _ = make_dream_tools(
        workspace=tmp_path,
        agent_name="hermes",
        backend=_Backend(),
        memory_config=MemoryConfig(extraction_model="test", embedder="test"),
        maintenance_model=object(),
        doc_store=None,
        run_id="dream-run",
        context={},
        friction_queue=queue,
        dry_run=False,
        max_changes=2,
    )
    listing = _tool(tools, "list_friction")

    raw = listing.forward()
    page = json.loads(raw)
    assert page["count"] == 50
    assert page["by_kind"] == {"wasted_steps": 25, "tool_failure": 25}
    assert len(page["entries"]) == 30 and page["next_offset"] == 30
    assert len(raw) < 20_000  # stays under the inline tool-result limit
    assert all(len(row["evidence"]) <= 240 for row in page["entries"])

    filtered = json.loads(listing.forward("pending", "tool_failure", "", 40, 20))
    assert filtered["count"] == 25
    assert len(filtered["entries"]) == 5 and filtered["next_offset"] is None
