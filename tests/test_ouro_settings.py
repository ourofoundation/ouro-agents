"""Settings and roles from Ouro, and the schedule they change."""

from __future__ import annotations

from datetime import datetime
from types import SimpleNamespace
from zoneinfo import ZoneInfo

from apscheduler.triggers.interval import IntervalTrigger
from conftest import agent_config

from ouro_agents.ouro_settings import (
    apply_settings,
    clean_roles,
    clean_settings,
    local_snapshot,
)
from ouro_agents.ouro_status import next_active_fire_time
from ouro_agents.scheduler import SYSTEM_DREAM_ID, SYSTEM_HEARTBEAT_ID

CHICAGO = ZoneInfo("America/Chicago")
OWNER = "71dbf145-4b05-42f7-be22-b65a257d5b28"
FRIEND = "43d7da24-a74d-4f2e-9004-b47a27b8fe60"


def test_settings_keep_only_what_a_controller_may_set():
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


def test_schedule_settings_are_checked():
    hours = {"start": "07:00", "end": "19:30", "timezone": "America/Chicago"}
    assert clean_settings(
        {
            "heartbeat": {
                "enabled": False,
                "every": "2h",
                "active_hours": {**hours, "x": 1},
                "model": "x",
            },
            "dream": {"enabled": True, "at": "04:15", "timezone": "Mars/Base"},
        }
    ) == {
        "heartbeat": {"enabled": False, "every": "2h", "active_hours": hours},
        "dream": {"enabled": True, "at": "04:15"},
    }
    # Too often, too rare, cron, a bad clock: all dropped
    for every in ("2m", "25h", "0 * * * *", "1d"):
        assert clean_settings({"heartbeat": {"every": every}}) == {}
    assert clean_settings({"dream": {"at": "25:00", "enabled": "yes"}}) == {}
    assert clean_settings({"heartbeat": {"active_hours": None}}) == {
        "heartbeat": {"active_hours": None}
    }


def test_curiosity_settings_are_checked():
    assert clean_settings(
        {"heartbeat": {"curiosity": {"enabled": True, "last_beats": 2, "x": 1}}}
    ) == {"heartbeat": {"curiosity": {"enabled": True, "last_beats": 2}}}
    for beats in (0, 13, True, "3", 2.5):
        assert clean_settings({"heartbeat": {"curiosity": {"last_beats": beats}}}) == {}
    assert clean_settings({"heartbeat": {"curiosity": {"enabled": "yes"}}}) == {}
    assert clean_settings({"heartbeat": {"curiosity": True}}) == {}


def test_curiosity_from_ouro_fills_in_the_local_config_and_goes_back(tmp_path):
    config = agent_config(
        tmp_path,
        heartbeat={
            "enabled": True,
            "every": "1h",
            "active_hours": {"start": "08:00", "end": "22:00", "timezone": "UTC"},
            "curiosity": {"enabled": False, "last_beats": 4},
        },
    )
    local = local_snapshot(config)
    assert local["heartbeat"]["curiosity"] == {"enabled": False, "last_beats": 4}

    # Only on: the number of beats stays the local one
    apply_settings(config, local, {"heartbeat": {"curiosity": {"enabled": True}}})
    assert (config.heartbeat.curiosity.enabled, config.heartbeat.curiosity.last_beats) == (
        True,
        4,
    )
    apply_settings(config, local, {"heartbeat": {"curiosity": {"last_beats": 2}}})
    assert (config.heartbeat.curiosity.enabled, config.heartbeat.curiosity.last_beats) == (
        False,
        2,
    )
    apply_settings(config, local, {})
    assert (config.heartbeat.curiosity.enabled, config.heartbeat.curiosity.last_beats) == (
        False,
        4,
    )


def test_roles_keep_only_user_ids():
    assert clean_roles(
        {
            "controllers": [OWNER.upper(), "mmoderwell", 7],
            "trusted": [OWNER, FRIEND],
            "x": 1,
        }
    ) == {"controllers": [OWNER], "trusted": [FRIEND]}
    assert clean_roles("nope") == {"controllers": [], "trusted": []}


def test_settings_replace_the_config_and_go_back(tmp_path):
    config = agent_config(tmp_path)
    local = local_snapshot(config)
    settings = {
        "models": {"strong": "b/new", "mid": "b/mid"},
        "heartbeat": {"every": "1h", "active_hours": None},
        "dream": {"enabled": False, "at": "05:00"},
    }
    apply_settings(config, local, settings)
    assert config.models.strong.id == "b/new"
    assert config.models.mid is None  # no mid tier locally: nothing to point
    # Fields filled from the tier follow it; one set on purpose stays
    assert config.agent.model == config.heartbeat.model == "b/new"
    assert config.planning.model == "a/pinned"
    assert config.memory.extraction_model == "a/light"
    assert config.heartbeat.every == "1h" and config.heartbeat.active_hours is None
    assert config.heartbeat.enabled is True
    # A dream time from Ouro means daily at that time
    assert (config.dream.enabled, config.dream.at, config.dream.every) == (
        False,
        "05:00",
        None,
    )

    apply_settings(config, local, {})
    assert config.models.strong.id == config.agent.model == "a/strong"
    assert config.heartbeat.every == "30m"
    assert config.heartbeat.active_hours == {
        "start": "08:00",
        "end": "22:00",
        "timezone": "UTC",
    }
    assert (config.dream.enabled, config.dream.every) == (True, "12h")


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


def _hourly_job(next_run: datetime):
    trigger = IntervalTrigger(
        hours=1, start_date=datetime(1970, 1, 1, 9, 0, tzinfo=CHICAGO), timezone=CHICAGO
    )
    return SimpleNamespace(
        id=SYSTEM_HEARTBEAT_ID, next_run_time=next_run, trigger=trigger
    )


def test_next_heartbeat_is_the_next_tick_inside_active_hours():
    heartbeat = SimpleNamespace(
        active_hours={"start": "09:00", "end": "17:00", "timezone": "America/Chicago"}
    )
    # 18:00 is the scheduler's next tick, but the heartbeat would skip it
    late = _hourly_job(datetime(2026, 12, 8, 18, 0, tzinfo=CHICAGO))
    assert next_active_fire_time(late, heartbeat) == datetime(
        2026, 12, 9, 9, 0, tzinfo=CHICAGO
    )
    tick = datetime(2026, 12, 8, 14, 0, tzinfo=CHICAGO)
    assert next_active_fire_time(_hourly_job(tick), heartbeat) == tick
    assert (
        next_active_fire_time(_hourly_job(tick), SimpleNamespace(active_hours=None))
        == tick
    )
    assert next_active_fire_time(None, heartbeat) is None


def test_scheduler_drops_and_adds_jobs_when_the_schedule_changes(tmp_path):
    import asyncio

    from ouro_agents.scheduler import AgentScheduler

    async def run():
        config = agent_config(tmp_path)
        scheduler = AgentScheduler(tmp_path / "tasks.json")
        scheduler._agent = SimpleNamespace(config=config)
        scheduler._register_heartbeat(config.heartbeat)
        scheduler._register_dream(config.dream)
        scheduler._scheduler.start()
        try:
            apply_settings(
                config,
                local_snapshot(config),
                {"heartbeat": {"enabled": False}, "dream": {"at": "05:00"}},
            )
            scheduler.reschedule_system_jobs()
            jobs = {job.id: job for job in scheduler._scheduler.get_jobs()}
            assert SYSTEM_HEARTBEAT_ID not in jobs
            assert jobs[SYSTEM_DREAM_ID].next_run_time.strftime("%H:%M") == "05:00"

            config.heartbeat.enabled = True
            scheduler.reschedule_system_jobs()
            assert scheduler._scheduler.get_job(SYSTEM_HEARTBEAT_ID)
        finally:
            scheduler.stop()

    asyncio.run(run())
