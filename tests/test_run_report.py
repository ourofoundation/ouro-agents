"""Sending heartbeat, dream and plan runs to Ouro (ouro_agents.run_report)."""

from __future__ import annotations

import json
import time
import uuid
from datetime import datetime, timedelta, timezone

import pytest

from ouro_agents.run_log import ControllerQuestionRecord, RunRecord, RunStepRecord
from ouro_agents.run_report import (
    RunSender,
    build_decision,
    build_run,
    report_decisions,
    report_runs,
)


def _iso(minutes_ago: int = 0) -> str:
    return (datetime.now(timezone.utc) - timedelta(minutes=minutes_ago)).isoformat()


def _record(
    mode: str, *, parent: str | None = None, minutes_ago: int = 5, **kw
) -> RunRecord:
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


def _keep(keep=None):
    """POST /agents/runs: keeps every run (or ``keep(ids)``) like Ouro does."""

    def answer(body):
        ids = [run["run_id"] for run in body["runs"]]
        kept = ids if keep is None else keep(ids)
        return {
            "runs": [
                {"run_id": i, "live": False, "steps": 0, "full": False} for i in kept
            ]
        }

    return answer


@pytest.fixture
def operated(make_agent):
    def make(keep=None, **run_log):
        agent, ouro = make_agent(run_log={**run_log})
        ouro.answers["/agents/runs"] = _keep(keep)
        agent.control.operated = True
        return agent, ouro

    return make


def test_build_run_refuses_chat_and_orphan_subagents():
    chat = {"run_id": str(uuid.uuid4()), "mode": "chat", "started_at": _iso()}
    orphan = {
        "run_id": str(uuid.uuid4()),
        "mode": "subagent:reflector",
        "started_at": _iso(),
    }
    assert build_run(chat, [], with_steps=True, secrets=[]) is None
    assert build_run(orphan, [], with_steps=True, secrets=[]) is None
    child = dict(orphan, parent_run_id=str(uuid.uuid4()))
    assert (
        build_run(child, [], with_steps=False, secrets=[])["mode"]
        == "subagent:reflector"
    )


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
    assert len(run["steps"]) == 150
    assert run["steps"][-1]["n"] == 199  # the end of the run is kept
    assert len(json.dumps(run["steps"])) <= 700_000


def test_sends_autonomous_runs_and_their_subagents_once(operated):
    agent, ouro = operated()
    beat = _record("heartbeat")
    beat.set_steps(
        [
            RunStepRecord(
                step_number=1,
                step_type="action",
                model_output="think",
                tool_calls=[{"name": "get_asset", "args": {"id": "a"}}],
                observations="token=abcd1234efgh5678",
            )
        ]
    )
    child = _record("subagent:search", parent=beat.run_id)
    others = [
        _record("chat"),
        _record("subagent:reflector"),
        _record("dream", minutes_ago=60 * 24 * 30),
    ]
    for record in (beat, child, *others):
        agent._run_log.write(record)

    assert report_runs(agent) == 2
    (body,) = ouro.sent("/agents/runs")
    sent = {r["run_id"]: r for r in body["runs"]}
    assert set(sent) == {beat.run_id, child.run_id}
    step = sent[beat.run_id]["steps"][0]
    assert step["tool_calls"] == [{"name": "get_asset", "args": '{"id": "a"}'}]
    assert step["observations"] == "token=[redacted]"

    # Nothing new: nothing sent
    assert report_runs(agent) == 0
    assert len(ouro.sent("/agents/runs")) == 1


def test_not_operated_or_turned_off_sends_nothing(operated):
    agent, ouro = operated()
    agent._run_log.write(_record("heartbeat"))
    agent.control.operated = False
    assert report_runs(agent) == 0
    agent.control.operated = True
    agent.config.run_log.report_to_ouro = "off"
    assert report_runs(agent) == 0
    assert ouro.sent("/agents/runs") == []


def test_runs_ouro_did_not_keep_are_sent_again(operated):
    agent, ouro = operated(keep=lambda ids: [])
    agent._run_log.write(_record("plan"))
    assert report_runs(agent) == 0
    assert report_runs(agent) == 0
    assert len(ouro.sent("/agents/runs")) == 2  # retried, not marked as sent


def test_summaries_only_at_the_summary_level(operated):
    agent, ouro = operated(report_to_ouro="summary")
    agent._run_log.write(_record("heartbeat"))
    report_runs(agent)
    assert "steps" not in ouro.sent("/agents/runs")[0]["runs"][0]


def test_report_level_takes_the_old_booleans(tmp_path):
    from ouro_agents.config import RunLogConfig

    assert RunLogConfig().report_to_ouro == "live"
    assert RunLogConfig(report_to_ouro=False).report_to_ouro == "off"
    assert RunLogConfig(report_to_ouro=True).report_to_ouro == "live"


# -- Runs as they run -------------------------------------------------------------


class _Ouro:
    """Answers a running run like Ouro: appends steps from their offset."""

    def __init__(self, live: bool = True):
        self.live = live
        self.steps: list[dict] = []

    def __call__(self, body):
        (run,) = body["runs"]
        if run["status"] != "running":
            return {
                "runs": [
                    {"run_id": run["run_id"], "live": False, "steps": 0, "full": False}
                ]
            }
        offset = run["step_offset"]
        if self.live and offset <= len(self.steps):
            self.steps.extend(run["steps"][len(self.steps) - offset :])
        return {
            "runs": [
                {
                    "run_id": run["run_id"],
                    "live": self.live,
                    "steps": len(self.steps),
                    "full": False,
                }
            ]
        }


def _action(n: int, text: str = ""):
    from smolagents.memory import ActionStep
    from smolagents.monitoring import Timing

    return ActionStep(
        step_number=n,
        timing=Timing(start_time=0.0, end_time=1.0),
        model_output=text or f"step {n}",
        observations=f"observed {n}",
    )


def test_only_operated_top_level_autonomous_runs_are_sent(operated):
    agent, _ = operated()
    assert (
        RunSender.start(agent, RunRecord(run_id=str(uuid.uuid4()), mode="chat")) is None
    )
    child = RunRecord(
        run_id=str(uuid.uuid4()), mode="plan", parent_run_id=str(uuid.uuid4())
    )
    assert RunSender.start(agent, child) is None
    agent.config.run_log.report_to_ouro = "off"
    assert (
        RunSender.start(agent, RunRecord(run_id=str(uuid.uuid4()), mode="heartbeat"))
        is None
    )
    agent.config.run_log.report_to_ouro = "live"
    agent.control.operated = False
    assert (
        RunSender.start(agent, RunRecord(run_id=str(uuid.uuid4()), mode="heartbeat"))
        is None
    )


def test_live_run_sends_each_new_step_once_and_masks_them(operated, monkeypatch):
    monkeypatch.setenv("SERVICE_TOKEN", "live-secret-value-1234567")
    agent, ouro = operated()
    server = ouro.answers["/agents/runs"] = _Ouro()
    record = RunRecord(
        run_id=str(uuid.uuid4()), mode="heartbeat", task="check the queue"
    )
    sender = RunSender(agent, record, live=True)

    inner = type("Inner", (), {})()
    inner.memory = type("Memory", (), {"steps": []})()
    first = _action(1, "using live-secret-value-1234567")
    sender.step_callback(first, agent=inner)
    ouro.fail = 502
    with pytest.raises(RuntimeError):
        sender._send()  # dropped: nothing recorded as sent
    assert sender._sent == 0
    ouro.fail = None
    inner.memory.steps.append(first)
    assert sender._send()
    assert [s["n"] for s in server.steps] == [1]
    assert "live-secret-value" not in json.dumps(server.steps)

    sender.step_callback(_action(2), agent=inner)  # not in memory yet: still included
    sender._send()
    run = ouro.sent("/agents/runs")[-1]["runs"][0]
    assert [s["n"] for s in server.steps] == [1, 2]
    assert run["step_offset"] == 1 and [s["n"] for s in run["steps"]] == [2]
    assert (run["status"], run["mode"], run["num_steps"], run["task"]) == (
        "running",
        "heartbeat",
        2,
        "check the queue",
    )

    sender._send()  # keepalive: no steps
    assert ouro.sent("/agents/runs")[-1]["runs"][0]["steps"] == []

    server.live = False  # finished on Ouro already: stop
    assert sender._send() is False


def test_sender_shows_the_run_then_sends_it_finished(operated):
    agent, ouro = operated()
    server = ouro.answers["/agents/runs"] = _Ouro()
    record = _record("plan")
    sender = RunSender.start(agent, record)
    deadline = time.monotonic() + 3
    while not ouro.sent("/agents/runs") and time.monotonic() < deadline:
        time.sleep(0.02)
    assert ouro.sent("/agents/runs")[0]["runs"][0]["status"] == "running"

    agent._run_log.write(record)
    sender.finish()
    sender._thread.join(timeout=3)
    assert not sender._thread.is_alive()
    finished = ouro.sent("/agents/runs")[-1]["runs"][0]
    assert finished["run_id"] == record.run_id and finished["status"] == "success"
    assert server.steps == []


# -- Controller decisions ------------------------------------------------------


def _question(**kw) -> ControllerQuestionRecord:
    return ControllerQuestionRecord(
        question_id=kw.pop("question_id", str(uuid.uuid4())),
        agent_name="hermes",
        origin_run_id=kw.pop("origin_run_id", str(uuid.uuid4())),
        origin_mode=kw.pop("origin_mode", "heartbeat"),
        controller_user_id=str(uuid.uuid4()),
        conversation_id=str(uuid.uuid4()),
        question=kw.pop("question", "Publish the leaderboard post now?"),
        options=kw.pop("options", ["Publish now", "Wait for DFT"]),
        recommendation="Wait for DFT",
        **kw,
    )


def _keep_decisions(keep=None):
    def answer(body):
        ids = [d["question_id"] for d in body["decisions"]]
        return {"decisions": ids if keep is None else keep(ids)}

    return answer


def test_build_decision_masks_and_refuses_bad_rows():
    row = {
        "question_id": str(uuid.uuid4()),
        "origin_run_id": "not-a-uuid",
        "origin_mode": "Heartbeat",
        "question": "Use token=abcd1234efgh5678 to post?",
        "options": ["Yes", "", "No"],
        "status": "waiting",
        "created_at": _iso(),
        "updated_at": _iso(),
    }
    decision = build_decision(row, secrets=[])
    assert decision["question"] == "Use token=[redacted] to post?"
    assert decision["options"] == ["Yes", "No"]
    assert decision["origin_run_id"] is None
    assert decision["origin_mode"] == "heartbeat"
    assert build_decision({**row, "status": "unknown"}, secrets=[]) is None
    assert build_decision({**row, "question_id": "x"}, secrets=[]) is None


def test_sends_decisions_again_only_when_they_change(operated):
    agent, ouro = operated()
    ouro.answers["/agents/decisions"] = _keep_decisions()
    store = agent._run_log
    asked = _question()
    # Chat runs' questions go too: only controllers read them
    store.create_controller_question(asked)
    store.create_controller_question(_question(origin_mode="chat"))

    assert report_decisions(agent) == 2
    (body,) = ouro.sent("/agents/decisions")
    sent = {d["question_id"]: d for d in body["decisions"]}
    assert sent[asked.question_id]["status"] == "waiting"
    assert sent[asked.question_id]["options"] == ["Publish now", "Wait for DFT"]

    # Nothing changed: nothing sent
    assert report_decisions(agent) == 0
    assert len(ouro.sent("/agents/decisions")) == 1

    # Answered: sent again with the answer
    time.sleep(0.001)
    assert store.answer_controller_question(asked.question_id, answer="Wait.")
    assert report_decisions(agent) == 1
    (decision,) = ouro.sent("/agents/decisions")[-1]["decisions"]
    assert decision["status"] == "answered"
    assert decision["answer"] == "Wait."


def test_decisions_not_operated_off_or_not_kept(operated):
    agent, ouro = operated()
    ouro.answers["/agents/decisions"] = _keep_decisions(lambda ids: [])
    agent._run_log.create_controller_question(_question())
    agent.control.operated = False
    assert report_decisions(agent) == 0
    assert ouro.sent("/agents/decisions") == []
    agent.control.operated = True
    agent.config.run_log.report_to_ouro = "off"
    assert report_decisions(agent) == 0
    assert ouro.sent("/agents/decisions") == []
    agent.config.run_log.report_to_ouro = "live"
    assert report_decisions(agent) == 0
    assert report_decisions(agent) == 0
    assert len(ouro.sent("/agents/decisions")) == 2  # retried, not marked as sent
