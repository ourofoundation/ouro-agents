import json
from pathlib import Path
from types import SimpleNamespace

from ouro_agents.config import DreamConfig, MemoryConfig
from ouro_agents.memory import agentic_dream
from ouro_agents.memory.dream_git import DreamSnapshot
from ouro_agents.modes.profiles import RunMode


class _RunLog:
    def query_runs(self, **kwargs):
        return [
            {
                "run_id": "run-1",
                "started_at": "2026-09-01T10:00:00+00:00",
                "mode": "heartbeat",
                "status": "success",
                "num_steps": 4,
                "task": "Do useful work",
                "result": "Done",
            }
        ]


class _Memory:
    def get_all(self, **kwargs):
        return []


class _Agent:
    def __init__(self, workspace: Path):
        self.config = SimpleNamespace(
            agent=SimpleNamespace(
                workspace=workspace,
                name="hermes",
                model="strong-model",
            ),
            dream=DreamConfig(dry_run=True),
            memory=MemoryConfig(extraction_model="extract", embedder="embed"),
        )
        self.doc_store = None
        self.memory = _Memory()
        self._run_log = _RunLog()
        self.run_kwargs = None

    def _utility_model_id(self):
        return "utility-model"

    def _model_id_for_role(self, role):
        return "dream-model" if role == "dream" else None

    def _build_model(self, model_id, **kwargs):
        return SimpleNamespace(model_id=model_id)

    async def run(self, task, **kwargs):
        self.run_kwargs = kwargs
        report = next(
            item for item in kwargs["extra_tools"] if item.name == "write_dream_report"
        )
        report.forward(
            "# Graded previous dreams\n\nNo prior dream.\n",
            [],
            ["No repeated task next window."],
        )
        return "Dream complete."


def test_dream_runs_normal_mode_and_writes_audit(tmp_path: Path, monkeypatch):
    agent = _Agent(tmp_path)
    current = DreamSnapshot(kind="git", ref="abc", changed=False)
    monkeypatch.setattr(agentic_dream, "_current_git_snapshot", lambda workspace: current)
    monkeypatch.setattr(
        agentic_dream,
        "run_refinement_phase",
        lambda agent, dry_run=False: {"pending": 0, "edits": 0},
    )
    monkeypatch.setattr(
        agentic_dream,
        "compact_memory_md",
        lambda *args, **kwargs: False,
    )

    summary = agentic_dream.run_dream(agent, dry_run=True)

    assert agent.run_kwargs["mode"] == RunMode.DREAM
    assert agent.run_kwargs["skip_memory"] is True
    assert agent.run_kwargs["run_id_override"] == summary["run_id"]
    assert summary["dry_run"] is True
    assert summary["window"]["new_runs"] == 1
    assert Path(summary["report_path"]).exists()
    assert Path(summary["audit_log"]).exists()
    assert summary["expectations"] == ["No repeated task next window."]


def _patch_dream_phases(monkeypatch):
    current = DreamSnapshot(kind="git", ref="abc", changed=False)
    monkeypatch.setattr(agentic_dream, "_current_git_snapshot", lambda workspace: current)
    monkeypatch.setattr(
        agentic_dream,
        "run_refinement_phase",
        lambda agent, dry_run=False: {"pending": 0, "edits": 0},
    )
    monkeypatch.setattr(agentic_dream, "compact_memory_md", lambda *a, **k: False)


def test_dream_without_report_is_incomplete_and_keeps_window(
    tmp_path: Path, monkeypatch
):
    from ouro_agents.memory.dream import read_dream_status, write_dream_status

    class _OutOfSteps(_Agent):
        async def run(self, task, **kwargs):
            return "Ran out of steps before writing the report."

    _patch_dream_phases(monkeypatch)
    write_dream_status(tmp_path, "2026-W48", {"dream": {}})
    last_good = read_dream_status(tmp_path)["last_dream_at"]

    summary = agentic_dream.run_dream(_OutOfSteps(tmp_path), dry_run=True)

    assert "DreamIncomplete" in summary["error"]
    assert summary["failures"] == [summary["error"]]
    assert "ended without calling" in Path(summary["report_path"]).read_text()
    status = read_dream_status(tmp_path)
    assert status["scopes_with_failures"] == 1
    assert status["last_dream_at"] == last_good


def test_dream_prompt_carries_a_friction_digest_not_the_backlog(
    tmp_path: Path, monkeypatch
):
    from ouro_agents.memory.friction import FrictionEntry, FrictionQueue

    queue = FrictionQueue.for_workspace(tmp_path)
    for i in range(400):
        queue.enqueue(
            FrictionEntry(
                id=f"f-{i:03d}",
                kind="tool_failure" if i % 4 else "wasted_steps",
                skill="lessons-sandbox" if i % 2 else None,
                evidence=f"evidence {i} " + "z" * 700,
                run_id=f"run-{i}",
                ts=f"2026-09-{1 + i // 20:02d}T00:00:{i % 20:02d}+00:00",
            )
        )

    captured = {}

    class _Capture(_Agent):
        async def run(self, task, **kwargs):
            captured["task"] = task
            return await super().run(task, **kwargs)

    _patch_dream_phases(monkeypatch)
    agentic_dream.run_dream(_Capture(tmp_path), dry_run=True)

    task = captured["task"]
    assert len(task) < 20_000
    context = json.loads(task.split("DREAM CONTEXT\n", 1)[1])
    friction = context["friction"]
    assert friction["pending"] == 400
    assert friction["by_kind"] == {"tool_failure": 300, "wasted_steps": 100}
    assert friction["by_skill"] == {"lessons-sandbox": 200}
    assert [row["id"] for row in friction["recent"]] == [
        f"f-{i:03d}" for i in range(380, 400)
    ]
    assert "list_friction" in friction["guidance"]
