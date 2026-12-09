"""Sending heartbeat, dream and plan runs to Ouro (ouro_agents.run_report)."""

from __future__ import annotations

import json
import uuid
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from ouro_agents.config import RunLogConfig
from ouro_agents.run_log import RunLogStore, RunRecord, RunStepRecord
from ouro_agents.run_report import build_run, mask_secrets, report_runs


def _iso(minutes_ago: int = 0) -> str:
    return (datetime.now(timezone.utc) - timedelta(minutes=minutes_ago)).isoformat()


def _record(mode: str, *, parent: str | None = None, minutes_ago: int = 5, **kw) -> RunRecord:
    record = RunRecord(
        run_id=str(uuid.uuid4()),
        mode=mode,
        parent_run_id=parent,
        started_at=_iso(minutes_ago),
        task=kw.pop("task", f"{mode} task"),
        **kw,
    )
    record.mark_success(f"{mode} done")
    record.finalize_timing(12.5)
    return record


def test_masks_credentials_but_keeps_ordinary_numbers(monkeypatch):
    monkeypatch.setenv("OURO_API_KEY", "plain-env-value-1234567")
    text = (
        "key=ouro_sk_abcdefghijklmnopqrstuvwx and sk-or-v1-0123456789abcdefghijklmn "
        'env plain-env-value-1234567 {"password": "hunter2hunter2x9", "max_tokens": 4096} '
        "Authorization: Bearer abcdefghijklmnop0123456789"
    )
    masked = mask_secrets(text)
    assert "ouro_sk_" not in masked
    assert "sk-or-v1" not in masked
    assert "plain-env-value" not in masked
    assert "hunter2" not in masked
    assert "abcdefghijklmnop0123456789" not in masked
    assert '"max_tokens": 4096' in masked
    assert '"password": "[redacted]' in masked


def test_build_run_refuses_chat_and_orphan_subagents():
    secrets: list[str] = []
    chat = {"run_id": str(uuid.uuid4()), "mode": "chat", "started_at": _iso()}
    orphan = {"run_id": str(uuid.uuid4()), "mode": "subagent:reflector", "started_at": _iso()}
    assert build_run(chat, [], with_steps=True, secrets=secrets) is None
    assert build_run(orphan, [], with_steps=True, secrets=secrets) is None
    child = dict(orphan, parent_run_id=str(uuid.uuid4()))
    assert build_run(child, [], with_steps=False, secrets=secrets)["mode"] == "subagent:reflector"


def test_build_run_squeezes_large_steps_under_budget():
    huge = "x" * 50_000
    rows = [
        {
            "step_number": i,
            "step_type": "action",
            "model_output": huge,
            "observations": huge,
            "tool_calls_json": json.dumps([{"name": "search", "args": {"q": huge}}]),
            "is_final_answer": 0,
        }
        for i in range(200)
    ]
    run = build_run(
        {"run_id": str(uuid.uuid4()), "mode": "heartbeat", "started_at": _iso()},
        rows,
        with_steps=True,
        secrets=[],
    )
    assert run["steps"] is not None
    assert len(run["steps"]) == 150
    assert run["steps"][-1]["n"] == 199  # the end of the run is kept
    assert len(json.dumps(run["steps"])) <= 700_000


class _Response:
    def __init__(self, body, status=200):
        self._body = body
        self.status_code = status
        self.is_success = status < 400

    def json(self):
        return self._body


def _agent(tmp_path, posted, *, operated=True, keep=None):
    store = RunLogStore(tmp_path / "runs.db")

    def post(path, json=None):
        posted.append((path, json))
        ids = [r["run_id"] for r in json["runs"]]
        return _Response({"data": {"kept": ids if keep is None else keep(ids)}, "error": None})

    ouro = SimpleNamespace(client=SimpleNamespace(post=post))
    return SimpleNamespace(
        config=SimpleNamespace(run_log=RunLogConfig()),
        _run_log=store,
        _ouro_operated=operated,
        _get_ouro_client=lambda: ouro,
    ), store


def test_sends_autonomous_runs_and_their_subagents_once(tmp_path):
    posted: list = []
    agent, store = _agent(tmp_path, posted)
    beat = _record("heartbeat")
    beat.set_steps([RunStepRecord(step_number=1, step_type="action", model_output="think",
                                  tool_calls=[{"name": "get_asset", "args": {"id": "a"}}],
                                  observations="token=abcd1234efgh5678")])
    child = _record("subagent:search", parent=beat.run_id)
    chat = _record("chat")
    reflector = _record("subagent:reflector")
    old = _record("dream", minutes_ago=60 * 24 * 30)
    for record in (beat, child, chat, reflector, old):
        store.write(record)

    assert report_runs(agent) == 2
    assert len(posted) == 1
    sent = {r["run_id"]: r for r in posted[0][1]["runs"]}
    assert set(sent) == {beat.run_id, child.run_id}
    step = sent[beat.run_id]["steps"][0]
    assert step["tool_calls"] == [{"name": "get_asset", "args": '{"id": "a"}'}]
    assert step["observations"] == "token=[redacted]"

    # Nothing new: nothing sent
    assert report_runs(agent) == 0
    assert len(posted) == 1


def test_not_operated_or_turned_off_sends_nothing(tmp_path):
    posted: list = []
    agent, store = _agent(tmp_path, posted, operated=False)
    store.write(_record("heartbeat"))
    assert report_runs(agent) == 0
    agent._ouro_operated = True
    agent.config.run_log.report_to_ouro = False
    assert report_runs(agent) == 0
    assert posted == []


def test_runs_ouro_did_not_keep_are_sent_again(tmp_path):
    posted: list = []
    agent, store = _agent(tmp_path, posted, keep=lambda ids: [])
    store.write(_record("plan"))
    assert report_runs(agent) == 0
    assert report_runs(agent) == 0
    assert len(posted) == 2  # retried, not marked as sent


def test_summaries_only_when_steps_are_off(tmp_path):
    posted: list = []
    agent, store = _agent(tmp_path, posted)
    agent.config.run_log.report_steps = False
    store.write(_record("heartbeat"))
    report_runs(agent)
    assert "steps" not in posted[0][1]["runs"][0]


# -- Live runs -------------------------------------------------------------------


class _FakeProgressServer:
    """Answers POST /agents/runs/progress like report_agent_run_progress()."""

    def __init__(self, *, live: bool = True, drop_first: bool = False):
        self.live = live
        self.drop_first = drop_first
        self.steps: list[dict] = []
        self.posts: list[dict] = []

    def post(self, path, json):  # noqa: A002 - mirrors httpx
        assert path == "/agents/runs/progress"
        self.posts.append(json)
        if self.drop_first and len(self.posts) == 1:
            return SimpleNamespace(is_success=False, status_code=502, json=lambda: None)
        if not self.live:
            data = {"live": False, "steps": 0, "full": False}
        else:
            offset = json["step_offset"]
            if offset <= len(self.steps):
                self.steps.extend(json["steps"][len(self.steps) - offset :])
            data = {"live": True, "steps": len(self.steps), "full": False}
        return SimpleNamespace(is_success=True, status_code=200, json=lambda: {"data": data})


def _live_agent(server, **config):
    agent = SimpleNamespace(
        config=SimpleNamespace(run_log=RunLogConfig(**config)),
        _ouro_operated=True,
        _get_ouro_client=lambda: SimpleNamespace(client=server),
    )
    return agent


def _action(n: int, text: str = ""):
    from smolagents.memory import ActionStep
    from smolagents.monitoring import Timing

    return ActionStep(
        step_number=n,
        timing=Timing(start_time=0.0, end_time=1.0),
        model_output=text or f"step {n}",
        observations=f"observed {n}",
    )


def test_live_run_only_for_operated_top_level_autonomous_runs():
    from ouro_agents.run_report import LiveRun

    server = _FakeProgressServer()
    agent = _live_agent(server)
    record = RunRecord(run_id=str(uuid.uuid4()), mode="chat")
    assert LiveRun.start(agent, record) is None
    child = RunRecord(run_id=str(uuid.uuid4()), mode="plan", parent_run_id=str(uuid.uuid4()))
    assert LiveRun.start(agent, child) is None
    off = _live_agent(server, report_live=False)
    assert LiveRun.start(off, RunRecord(run_id=str(uuid.uuid4()), mode="heartbeat")) is None
    agent._ouro_operated = False
    assert LiveRun.start(agent, RunRecord(run_id=str(uuid.uuid4()), mode="heartbeat")) is None


def test_live_run_sends_each_new_step_once_and_masks_them(monkeypatch):
    from ouro_agents.run_report import LiveRun

    monkeypatch.setenv("SERVICE_TOKEN", "live-secret-value-1234567")
    server = _FakeProgressServer(drop_first=True)
    record = RunRecord(run_id=str(uuid.uuid4()), mode="heartbeat", task="check the queue")
    live = LiveRun(_live_agent(server), record, RunLogConfig())

    inner = SimpleNamespace(memory=SimpleNamespace(steps=[]))
    first = _action(1, "using live-secret-value-1234567")
    live.step_callback(first, agent=inner)
    assert live._send()  # dropped by the server: nothing recorded as sent
    assert live._sent == 0
    inner.memory.steps.append(first)
    live._send()
    assert [s["n"] for s in server.steps] == [1]
    assert "live-secret-value" not in json.dumps(server.steps)

    second = _action(2)
    live.step_callback(second, agent=inner)  # not in memory yet: still included
    live._send()
    assert [s["n"] for s in server.steps] == [1, 2]
    assert server.posts[-1]["step_offset"] == 1
    assert [s["n"] for s in server.posts[-1]["steps"]] == [2]
    summary = server.posts[-1]["run"]
    assert summary["mode"] == "heartbeat" and summary["num_steps"] == 2
    assert summary["task"] == "check the queue"

    live._send()  # keepalive: no steps
    assert server.posts[-1]["steps"] == []


def test_live_run_stops_once_the_run_is_finished_on_ouro():
    from ouro_agents.run_report import LiveRun

    server = _FakeProgressServer(live=False)
    record = RunRecord(run_id=str(uuid.uuid4()), mode="dream")
    live = LiveRun(_live_agent(server), record, RunLogConfig())
    assert live._send() is False


def test_live_run_thread_reports_start_and_stops_on_finish():
    from ouro_agents.run_report import LiveRun

    server = _FakeProgressServer()
    record = RunRecord(run_id=str(uuid.uuid4()), mode="plan")
    live = LiveRun.start(_live_agent(server), record)
    assert live is not None
    import time as _time

    deadline = _time.monotonic() + 3
    while not server.posts and _time.monotonic() < deadline:
        _time.sleep(0.02)
    live.finish()
    assert server.posts and server.posts[0]["run"]["mode"] == "plan"
    assert not live._thread.is_alive()
