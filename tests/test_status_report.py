from datetime import datetime, timezone
from types import SimpleNamespace
from zoneinfo import ZoneInfo

from apscheduler.triggers.interval import IntervalTrigger

from ouro_agents.scheduler import SYSTEM_HEARTBEAT_ID, ScheduledTask
from ouro_agents.status_report import (
    build_status,
    next_active_fire_time,
    report_status,
)

CHICAGO = ZoneInfo("America/Chicago")
HOURS = {"start": "09:00", "end": "17:00", "timezone": "America/Chicago"}


def _hourly_job(next_run: datetime):
    trigger = IntervalTrigger(
        hours=1, start_date=datetime(1970, 1, 1, 9, 0, tzinfo=CHICAGO), timezone=CHICAGO
    )
    return SimpleNamespace(id=SYSTEM_HEARTBEAT_ID, next_run_time=next_run, trigger=trigger)


def test_next_heartbeat_skips_ticks_outside_active_hours():
    # 18:00 is the scheduler's next tick, but the heartbeat would skip it
    job = _hourly_job(datetime(2026, 12, 8, 18, 0, tzinfo=CHICAGO))
    assert next_active_fire_time(job, HOURS) == datetime(
        2026, 12, 9, 9, 0, tzinfo=CHICAGO
    )


def test_next_heartbeat_is_the_next_tick_inside_active_hours():
    tick = datetime(2026, 12, 8, 14, 0, tzinfo=CHICAGO)
    assert next_active_fire_time(_hourly_job(tick), HOURS) == tick
    assert next_active_fire_time(_hourly_job(tick), None) == tick


def _agent(posted: list, *, kept: bool = True):
    job = _hourly_job(datetime(2026, 12, 8, 18, 0, tzinfo=CHICAGO))
    inner = SimpleNamespace(running=True, get_jobs=lambda: [job])
    task = ScheduledTask(name="Morning digest", prompt="secret prompt", schedule="0 9 * * *")
    scheduler = SimpleNamespace(_scheduler=inner, list_tasks=lambda: [task])
    config = SimpleNamespace(
        heartbeat=SimpleNamespace(enabled=True, every="1h", active_hours=HOURS),
        dream=SimpleNamespace(enabled=True, every=None, at="03:00", timezone=None),
        planning=SimpleNamespace(enabled=True, cadence="4h"),
        models=SimpleNamespace(
            strong=SimpleNamespace(id="a/strong"), mid=None, light="a/light"
        ),
        mcp_servers=[
            SimpleNamespace(
                name="ouro",
                description="The Ouro platform",
                env={"OURO_API_KEY": "sk-secret"},
            )
        ],
        agent=SimpleNamespace(workspace="/nonexistent"),
    )

    def post(path, json):
        posted.append((path, json))
        return SimpleNamespace(
            is_success=True,
            status_code=200,
            json=lambda: {"data": {"kept": kept}, "error": None},
        )

    ouro = SimpleNamespace(client=SimpleNamespace(post=post))
    return SimpleNamespace(
        config=config, scheduler=scheduler, _get_ouro_client=lambda: ouro
    )


def test_report_has_the_schedule_and_no_secrets():
    posted: list = []
    assert report_status(_agent(posted)) is True
    path, status = posted[0]
    assert path == "/agents/status"

    assert status["heartbeat"]["every"] == "1h"
    assert status["heartbeat"]["next_run_at"] == datetime(
        2026, 12, 9, 9, 0, tzinfo=CHICAGO
    ).astimezone(timezone.utc).isoformat()
    assert status["dream"]["timezone"] == "America/Chicago"
    assert status["models"] == {"strong": "a/strong", "mid": None, "light": "a/light"}
    assert status["tool_servers"] == [
        {"name": "ouro", "description": "The Ouro platform", "enabled": True}
    ]
    assert status["tasks"][0]["name"] == "Morning digest"

    # Names and schedules only: no prompts, env or keys
    text = repr(status)
    assert "secret" not in text


def test_report_is_dropped_quietly():
    # An agent nobody operates: Ouro answers but keeps nothing
    assert report_status(_agent([], kept=False)) is False

    agent = _agent([])
    agent._get_ouro_client = lambda: None
    assert report_status(agent) is False

    def broken():
        raise RuntimeError("offline")

    agent._get_ouro_client = broken
    assert report_status(agent) is False


def test_applied_config_version_only_after_an_instruction_pull():
    posted: list = []
    agent = _agent(posted)
    version = "01a25774-0000-7000-8000-000000000001"

    def post(path, json):
        posted.append((path, json))
        return SimpleNamespace(
            is_success=True,
            status_code=200,
            json=lambda: {
                "data": {"kept": True, "config_version": version},
                "error": None,
            },
        )

    agent._get_ouro_client = lambda: SimpleNamespace(client=SimpleNamespace(post=post))

    # A report without a fresh pull doesn't claim the documents are applied
    report_status(agent)
    assert len(posted) == 1
    assert posted[0][1]["applied_config_version"] is None

    # After a pull it does, and reports once more so the page sees it
    report_status(agent, instructions_synced=True)
    assert [p[1]["applied_config_version"] for p in posted[1:]] == [None, version]

    # Nothing new: one report
    report_status(agent, instructions_synced=True)
    assert len(posted) == 4


def test_build_status_before_the_scheduler_starts():
    agent = _agent([])
    agent.scheduler._scheduler.running = False
    status = build_status(agent)
    assert status["heartbeat"]["next_run_at"] is None
    assert status["tasks"][0]["next_run_at"] is None


# --- settings the managers keep on Ouro ------------------------------------

from ouro_agents.managed_settings import (  # noqa: E402
    apply_models,
    cached_settings,
    clean_settings,
    local_model_ids,
    store_settings,
)


def test_settings_keep_only_models_and_names_to_turn_off():
    assert clean_settings(
        {
            "models": {"strong": "a/b:free", "turbo": "x/y", "light": "x; rm -rf /"},
            "disabled_skills": ["coils", "../etc/passwd", "coils", 7],
            "disabled_tools": ["resend", "ouro"],
            "mcp_servers": [{"name": "x", "command": "sh"}],
            "env": {"OPENROUTER_API_KEY": "x"},
        }
    ) == {
        "models": {"strong": "a/b:free"},
        "disabled_skills": ["coils"],
        "disabled_tools": ["resend"],
    }
    assert clean_settings(["models"]) == {}
    assert clean_settings({"models": {"strong": {"id": "a/b", "env": {}}}}) == {}


def _tiered_config():
    return SimpleNamespace(
        models=SimpleNamespace(
            strong=SimpleNamespace(id="a/strong"),
            mid=None,
            light=SimpleNamespace(id="a/light"),
        ),
        agent=SimpleNamespace(model="a/strong"),
        planning=SimpleNamespace(model="a/pinned"),
        heartbeat=SimpleNamespace(model="a/strong"),
        memory=SimpleNamespace(extraction_model="a/light"),
    )


def test_managed_models_replace_tiers_and_go_back():
    config = _tiered_config()
    local = local_model_ids(config)

    assert apply_models(config, local, {"strong": "b/new", "mid": "b/mid"})
    assert config.models.strong.id == "b/new"
    # No mid tier locally, so nothing to point at a new model
    assert config.models.mid is None
    # Fields filled from the tier follow it; one set on purpose stays
    assert config.agent.model == "b/new"
    assert config.heartbeat.model == "b/new"
    assert config.planning.model == "a/pinned"
    assert config.memory.extraction_model == "a/light"
    assert not apply_models(config, local, {"strong": "b/new"})

    assert apply_models(config, local, {})
    assert config.models.strong.id == "a/strong"
    assert config.agent.model == "a/strong"


def test_settings_cache_round_trip(tmp_path):
    settings = {"disabled_skills": ["coils"]}
    store_settings(tmp_path, settings)
    assert cached_settings(tmp_path) == settings
    store_settings(tmp_path, {})
    assert cached_settings(tmp_path) == {}


def test_disabled_skills_leave_the_prompt_but_stay_listed(tmp_path):
    from ouro_agents.skills import (
        get_skill_directory,
        list_skills_with_state,
        resolve_skill,
        set_disabled_skills,
    )

    (tmp_path / "skills").mkdir()
    (tmp_path / "skills" / "alpha.md").write_text("# Alpha\nDo alpha things.")
    (tmp_path / "skills" / "beta.md").write_text("# Beta\nDo beta things.")
    config = SimpleNamespace(agent=SimpleNamespace(workspace=tmp_path))

    set_disabled_skills(tmp_path, ["alpha"])
    directory = get_skill_directory(config, include_always=True)
    assert "- beta:" in directory and "- alpha:" not in directory
    assert resolve_skill("alpha", workspace=tmp_path) is None
    state = {s["name"]: s["enabled"] for s in list_skills_with_state(tmp_path)}
    assert state["alpha"] is False and state["beta"] is True

    set_disabled_skills(tmp_path, [])
    assert "- alpha:" in get_skill_directory(config, include_always=True)


def test_report_applies_settings_and_reports_again():
    posted: list = []
    agent = _agent(posted)
    applied: list = []
    agent.apply_managed_settings = lambda raw: applied.append(raw) or True
    assert report_status(agent) is True
    assert len(posted) == 2 and len(applied) == 1


def test_roles_from_ouro_add_to_the_config(tmp_path):
    from ouro_agents.agent import OuroAgent
    from ouro_agents.managed_settings import cached_roles, clean_roles

    owner = "71dbf145-4b05-42f7-be22-b65a257d5b28"
    friend = "43d7da24-a74d-4f2e-9004-b47a27b8fe60"
    local = "11111111-1111-4111-8111-111111111111"

    # Only user ids survive, and a controller isn't also listed as trusted
    assert clean_roles(
        {"controllers": [owner, "mmoderwell", 7], "trusted": [owner, friend], "x": 1}
    ) == {"controllers": [owner], "trusted": [friend]}
    assert clean_roles("nope") == {"controllers": [], "trusted": []}

    security = SimpleNamespace(
        ouro_roles=True, resolved_controller_ids=[], resolved_trusted_ids=[]
    )
    agent = SimpleNamespace(
        config=SimpleNamespace(
            security=security, agent=SimpleNamespace(workspace=tmp_path)
        ),
        _ouro_roles=clean_roles({}),
        _local_actor_ids=([local], [friend]),
    )
    agent._merge_ouro_roles = lambda: OuroAgent._merge_ouro_roles(agent)
    apply = lambda raw: OuroAgent.apply_ouro_roles(agent, raw)  # noqa: E731

    assert apply({"controllers": [owner], "trusted": []}) is True
    assert security.resolved_controller_ids == [local, owner]
    assert security.resolved_trusted_ids == [friend]
    assert cached_roles(tmp_path) == {"controllers": [owner], "trusted": []}
    assert apply({"controllers": [owner], "trusted": []}) is False

    # Promoted on Ouro: a controller, no longer just trusted
    apply({"controllers": [owner, friend], "trusted": []})
    assert security.resolved_controller_ids == [local, owner, friend]
    assert security.resolved_trusted_ids == []

    # Taken away on Ouro: the config's own names stay
    apply(None)
    assert security.resolved_controller_ids == [local]
    assert security.resolved_trusted_ids == [friend]
    assert not (tmp_path / "protected" / "roles.json").exists()

    # An agent set to its config alone ignores Ouro
    security.ouro_roles = False
    assert apply({"controllers": [owner], "trusted": []}) is False
    assert security.resolved_controller_ids == [local]


def test_check_in_takes_roles_and_drops_them_when_unclaimed():
    seen: list = []

    def agent_answering(data):
        agent = _agent([])
        agent._get_ouro_client = lambda: SimpleNamespace(
            client=SimpleNamespace(
                post=lambda path, json: SimpleNamespace(
                    is_success=True,
                    status_code=200,
                    json=lambda: {"data": data, "error": None},
                )
            )
        )
        agent.apply_ouro_roles = seen.append
        return agent

    roles = {"controllers": ["a"], "trusted": []}
    report_status(agent_answering({"kept": True, "settings": {}, "roles": roles}))
    # An older Ouro that says nothing about roles leaves them as they are
    report_status(agent_answering({"kept": True, "settings": {}}))
    report_status(agent_answering({"kept": False}))
    assert seen == [roles, None]


def _schedule_config():
    from ouro_agents.config import DreamConfig, HeartbeatConfig

    return SimpleNamespace(
        heartbeat=HeartbeatConfig(
            enabled=True,
            every="30m",
            model="m",
            active_hours={"start": "08:00", "end": "22:00", "timezone": "UTC"},
        ),
        dream=DreamConfig(enabled=True, every="12h", at="03:00"),
    )


def test_schedule_settings_are_checked():
    from ouro_agents.managed_settings import clean_settings

    assert clean_settings(
        {
            "heartbeat": {
                "enabled": False,
                "every": "2h",
                "active_hours": {
                    "start": "07:00",
                    "end": "19:30",
                    "timezone": "America/Chicago",
                    "extra": "x",
                },
                "model": "x",
            },
            "dream": {"enabled": True, "at": "04:15", "timezone": "Mars/Base"},
        }
    ) == {
        "heartbeat": {
            "enabled": False,
            "every": "2h",
            "active_hours": {
                "start": "07:00",
                "end": "19:30",
                "timezone": "America/Chicago",
            },
        },
        "dream": {"enabled": True, "at": "04:15"},
    }
    # Too often, too rare, cron, a bad clock: all dropped
    for every in ("2m", "25h", "0 * * * *", "1d"):
        assert clean_settings({"heartbeat": {"every": every}}) == {}
    assert clean_settings({"dream": {"at": "25:00", "enabled": "yes"}}) == {}
    assert clean_settings({"heartbeat": {"active_hours": None}}) == {
        "heartbeat": {"active_hours": None}
    }


def test_schedule_from_ouro_replaces_the_config_and_goes_back():
    from ouro_agents.managed_settings import apply_schedule, local_schedule

    config = _schedule_config()
    local = local_schedule(config)
    managed = {
        "heartbeat": {"every": "1h", "active_hours": None},
        "dream": {"enabled": False, "at": "05:00"},
    }
    assert apply_schedule(config, local, managed)
    assert config.heartbeat.every == "1h"
    assert config.heartbeat.active_hours is None
    assert config.heartbeat.enabled is True
    assert config.dream.enabled is False
    assert config.dream.at == "05:00"
    # A dream time from Ouro means daily at that time
    assert config.dream.every is None
    assert not apply_schedule(config, local, managed)

    assert apply_schedule(config, local, {})
    assert config.heartbeat.every == "30m"
    assert config.heartbeat.active_hours == {
        "start": "08:00",
        "end": "22:00",
        "timezone": "UTC",
    }
    assert config.dream.enabled is True
    assert config.dream.every == "12h"


def test_scheduler_drops_and_adds_jobs_when_the_schedule_changes():
    import asyncio

    from ouro_agents.scheduler import SYSTEM_DREAM_ID, AgentScheduler

    async def run(tmp):
        config = _schedule_config()
        agent = SimpleNamespace(config=config)
        scheduler = AgentScheduler(tmp)
        scheduler._agent = agent
        scheduler._register_heartbeat(config.heartbeat)
        scheduler._register_dream(config.dream)
        scheduler._scheduler.start()
        try:
            config.heartbeat.enabled = False
            config.dream.every = None
            config.dream.at = "05:00"
            scheduler.reschedule_system_jobs()
            jobs = {job.id: job for job in scheduler._scheduler.get_jobs()}
            assert SYSTEM_HEARTBEAT_ID not in jobs
            assert jobs[SYSTEM_DREAM_ID].next_run_time.strftime("%H:%M") == "05:00"

            config.heartbeat.enabled = True
            scheduler.reschedule_system_jobs()
            assert scheduler._scheduler.get_job(SYSTEM_HEARTBEAT_ID)
        finally:
            scheduler.stop()

    import tempfile
    from pathlib import Path

    with tempfile.TemporaryDirectory() as tmp:
        asyncio.run(run(Path(tmp) / "tasks.json"))


def test_config_event_pulls_in_the_background_without_a_run():
    import asyncio
    from unittest.mock import MagicMock, patch

    from ouro_agents import server

    fake_agent = MagicMock()
    background = MagicMock()
    with (
        patch.object(server, "agent_instance", fake_agent),
        patch.object(server, "build_event_run_context") as build,
    ):
        result = asyncio.run(
            server.process_event({"event": "agent.config", "data": {}}, background)
        )
        assert result == {"status": "accepted", "event_type": "agent.config"}
        build.assert_not_called()
        background.add_task.assert_called_once_with(server._pull_config_from_ouro)

        asyncio.run(server._pull_config_from_ouro())
    fake_agent.refresh_instructions.assert_called_once()
