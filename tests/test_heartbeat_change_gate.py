from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from ouro_agents.agent import OuroAgent
from ouro_agents.memory.relevance import is_focus_directive
from ouro_agents.modes import change_gate
from ouro_agents.modes.heartbeat import asset_limit_blocks, run_heartbeat

NOW = datetime(2026, 12, 20, 15, 0, tzinfo=timezone.utc)
PASSED_AT = NOW - timedelta(hours=2)


def _agent(tmp_path, *, runs=(), activity=()):
    def team_activity(team_id, limit):
        if isinstance(activity, Exception):
            raise activity
        return list(activity)

    return SimpleNamespace(
        config=SimpleNamespace(agent=SimpleNamespace(workspace=tmp_path)),
        own_user_id="me",
        _run_log=SimpleNamespace(query_runs=lambda **_: list(runs)),
        _get_ouro_client=lambda: SimpleNamespace(
            teams=SimpleNamespace(activity=team_activity)
        ),
    )


def _asset(user_id, when):
    return SimpleNamespace(user_id=user_id, created_at=when, last_updated=None)


def _reason(agent, *, inputs="same", notifications=("n1",), now=NOW):
    return change_gate.reason_to_run(
        agent,
        inputs=inputs,
        notification_ids=list(notifications),
        team_ids=["team-1"],
        now=now,
    )


def _passed(agent):
    change_gate.record_pass(
        agent, started_at=PASSED_AT, inputs="same", notification_ids=["n1", "n2"]
    )


def test_skips_when_nothing_changed(tmp_path):
    agent = _agent(
        tmp_path,
        runs=[
            {"mode": "heartbeat", "tick_id": "t"},
            {"mode": "subagent:reflector"},
            {"mode": "dream"},
        ],
        activity=[
            _asset("me", NOW),
            _asset("other", PASSED_AT - timedelta(minutes=1)),
        ],
    )
    assert _reason(agent) == "the last heartbeat did not pass"
    _passed(agent)
    assert _reason(agent) is None
    change_gate.clear_pass(agent)
    assert _reason(agent) is not None


@pytest.mark.parametrize(
    "agent_kwargs, reason_kwargs, expected",
    [
        ({"runs": [{"mode": "chat"}]}, {}, "other runs since"),
        ({"activity": [_asset("other", NOW)]}, {}, "new team activity"),
        ({}, {"inputs": "edited"}, "changed"),
        ({}, {"notifications": ("n1", "n3")}, "new notifications"),
        ({}, {"now": PASSED_AT + timedelta(hours=24)}, "daily"),
        ({"activity": RuntimeError("down")}, {}, "check failed"),
    ],
)
def test_runs_when_something_changed(tmp_path, agent_kwargs, reason_kwargs, expected):
    agent = _agent(tmp_path, **agent_kwargs)
    _passed(agent)
    assert expected in _reason(agent, **reason_kwargs)


def test_only_scheduled_heartbeats_are_skipped(tmp_path):
    runs = []

    class _Agent:
        own_user_id = "me"
        memory = None
        _run_log = SimpleNamespace(query_runs=lambda **_: [])
        config = SimpleNamespace(
            heartbeat=SimpleNamespace(
                model="m",
                every="1h",
                proactive=SimpleNamespace(enabled=False, servers=[]),
                active_hours=None,
            ),
            planning=SimpleNamespace(enabled=False),
            agent=SimpleNamespace(model="m", workspace=tmp_path, name="hermes"),
        )
        doc_store = SimpleNamespace(
            read=lambda key: "Look around." if key == "HEARTBEAT:hermes" else None
        )

        def _build_model(self, model_id, **_):
            return SimpleNamespace(model_id=model_id)

        def _refresh_platform_context(self):
            return None

        def _get_ouro_client(self):
            return SimpleNamespace(
                teams=SimpleNamespace(activity=lambda *_a, **_k: [])
            )

        async def run(self, task, **_):
            runs.append(task)
            return '{"action":"none"}'

    agent = _Agent()
    asyncio.run(run_heartbeat(agent, scheduled=True))
    asyncio.run(run_heartbeat(agent, scheduled=True))
    assert len(runs) == 1
    asyncio.run(run_heartbeat(agent))
    assert len(runs) == 2


def test_asset_limit_pauses_planning_and_tells_controllers_once(tmp_path):
    sent = []
    agent = SimpleNamespace(
        config=SimpleNamespace(agent=SimpleNamespace(workspace=tmp_path)),
        _controller_questions=SimpleNamespace(notify=sent.append),
        _asset_usage=(None, None),
    )
    assert asset_limit_blocks(agent) is None

    agent._asset_usage = (100, 100)
    assert "100/100" in asset_limit_blocks(agent)
    assert asset_limit_blocks(agent)
    assert len(sent) == 1

    agent._asset_usage = (99, 100)
    assert asset_limit_blocks(agent) is None
    agent._asset_usage = (100, 100)
    assert asset_limit_blocks(agent)
    assert len(sent) == 2


def test_asset_limit_blocks_and_retries_notice_when_sending_fails(tmp_path):
    attempts = []

    def fail(text):
        attempts.append(text)
        raise RuntimeError("offline")

    agent = SimpleNamespace(
        config=SimpleNamespace(agent=SimpleNamespace(workspace=tmp_path)),
        _controller_questions=SimpleNamespace(notify=fail),
        _asset_usage=(100, 100),
    )
    assert asset_limit_blocks(agent)
    assert asset_limit_blocks(agent)
    assert len(attempts) == 2


@pytest.mark.parametrize(
    "source, basis, steers",
    [
        ("dream:outcome_lessons", "stated", False),
        ("run-reflection:run_1", "observed", False),
        ("run-reflection:run_1", "stated", True),
        ("controller-comment:c1", "stated", True),
    ],
)
def test_outcomes_and_observations_are_not_direction(source, basis, steers):
    memory = SimpleNamespace(
        category="direction",
        subject_type="agent",
        source=source,
        basis=basis,
        strength=1.0,
    )
    assert is_focus_directive(memory) is steers


def test_closed_quests_are_left_out_of_the_quest_index():
    def quest(name, status):
        return SimpleNamespace(
            id=name, name=name, team_id=None, quest={"status": status}
        )

    agent = SimpleNamespace(
        _own_quests_cached=lambda: [quest("done", "closed"), quest("live", "open")]
    )
    index = OuroAgent._own_quests_index(agent)
    assert "live" in index and "done" not in index
    assert OuroAgent._own_quests_index(agent, pointer=True).startswith("1 active")
