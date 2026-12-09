"""What the agent tells its owner and controllers about itself on Ouro.

An agent with an owner on Ouro (see ``ouro-agents claim``) reports its
schedule, next runs, skills, models and tool servers, so the people who manage
it can see how it is set up and when it will next wake. Ouro only shows the
report; nothing there acts on it, and no secrets or file contents are sent.

The agent always reports; Ouro never asks. A failed report is dropped and the
next one replaces it. Each answer carries the settings its controllers chose for
it (see ``managed_settings``), which the agent applies before its next run.
"""

from __future__ import annotations

import logging
from datetime import datetime, time, timezone
from importlib.metadata import PackageNotFoundError, version
from typing import Any
from zoneinfo import ZoneInfo

from .config_snapshot import agent_config_snapshot

logger = logging.getLogger(__name__)

PROCESS_STARTED_AT = datetime.now(timezone.utc)

_MAX_TASKS = 30
_MAX_SKILLS = 100
_MAX_TEXT = 240


def _iso(value: datetime | None) -> str | None:
    if value is None:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc).isoformat()


def _clip(value: Any) -> str | None:
    if not isinstance(value, str) or not value.strip():
        return None
    text = " ".join(value.split())
    return text if len(text) <= _MAX_TEXT else text[: _MAX_TEXT - 1] + "…"


def _harness_version() -> str | None:
    try:
        return version("ouro-agents")
    except PackageNotFoundError:
        return None


def _active_window(active_hours: dict | None) -> tuple[time, time, Any] | None:
    """The heartbeat's active hours as (start, end, tz), or None for always."""
    hours = active_hours or {}
    start, end = hours.get("start"), hours.get("end")
    if not start or not end:
        return None
    try:
        tz = ZoneInfo(hours["timezone"]) if hours.get("timezone") else None
        return (
            datetime.strptime(start, "%H:%M").time(),
            datetime.strptime(end, "%H:%M").time(),
            tz,
        )
    except (ValueError, KeyError):
        return None


def _in_window(moment: datetime, window: tuple[time, time, Any] | None) -> bool:
    if window is None:
        return True
    start, end, tz = window
    local = (moment.astimezone(tz) if tz else moment.astimezone()).time()
    if start <= end:
        return start <= local <= end
    return local >= start or local <= end


def next_active_fire_time(job: Any, active_hours: dict | None) -> datetime | None:
    """When the heartbeat will next actually run.

    The scheduler fires on every tick and the heartbeat skips the ones outside
    its active hours, so the job's own next run can be one that does nothing.
    """
    fire = getattr(job, "next_run_time", None)
    if fire is None:
        return None
    window = _active_window(active_hours)
    trigger = getattr(job, "trigger", None)
    for _ in range(2000):
        if _in_window(fire, window):
            return fire
        if trigger is None:
            return None
        following = trigger.get_next_fire_time(fire, fire)
        if following is None or following <= fire:
            return None
        fire = following
    return None


def _skills(config: Any) -> list[dict[str, Any]]:
    """Every skill the agent has, including ones its controllers turned off."""
    try:
        from .skills import list_skills_with_state

        listed = list_skills_with_state(config.agent.workspace)
    except Exception as exc:
        logger.debug("Could not list skills for the status report: %s", exc)
        return []
    return [
        {
            "name": skill["name"],
            "description": _clip(skill["description"]),
            "enabled": bool(skill["enabled"]),
        }
        for skill in listed[:_MAX_SKILLS]
    ]


def _model_id(spec: Any) -> str | None:
    if spec is None:
        return None
    return spec if isinstance(spec, str) else getattr(spec, "id", None)


def build_status(agent: Any) -> dict[str, Any]:
    """The report: how the agent is set up and when it next runs."""
    config = agent.config
    scheduler = getattr(agent, "scheduler", None)
    jobs: dict[str, Any] = {}
    inner = getattr(scheduler, "_scheduler", None)
    if inner is not None and getattr(inner, "running", False):
        jobs = {job.id: job for job in inner.get_jobs()}

    from .scheduler import SYSTEM_DREAM_ID, SYSTEM_HEARTBEAT_ID

    try:
        import ouro_agents.server as server_module

        last_heartbeat = getattr(server_module, "last_heartbeat", None)
    except Exception:
        last_heartbeat = None

    heartbeat = config.heartbeat
    dream = config.dream
    planning = getattr(config, "planning", None)
    tiers = getattr(config, "models", None)
    disabled_servers = (
        agent.disabled_servers() if hasattr(agent, "disabled_servers") else set()
    )
    local_tiers = (getattr(agent, "_local_model_ids", None) or {}).get("tiers") or {}

    tasks = []
    for task in (scheduler.list_tasks() if scheduler else [])[:_MAX_TASKS]:
        job = jobs.get(task.id)
        tasks.append(
            {
                "name": _clip(task.name),
                "schedule": task.schedule,
                "timezone": task.timezone,
                "enabled": task.enabled,
                "next_run_at": _iso(getattr(job, "next_run_time", None)),
                "last_run_at": task.last_run_at,
                "last_run_status": task.last_run_status,
            }
        )

    return {
        "harness": "ouro-agents",
        "version": _harness_version(),
        "started_at": _iso(PROCESS_STARTED_AT),
        # The newest change its controllers made on Ouro that it has applied
        "applied_config_version": getattr(agent, "_applied_config_version", None),
        "heartbeat": {
            "enabled": bool(heartbeat.enabled),
            "every": heartbeat.every,
            "active_hours": heartbeat.active_hours or None,
            "next_run_at": _iso(
                next_active_fire_time(
                    jobs.get(SYSTEM_HEARTBEAT_ID), heartbeat.active_hours
                )
            )
            if heartbeat.enabled and SYSTEM_HEARTBEAT_ID in jobs
            else None,
            "last_run_at": _iso(last_heartbeat),
        },
        "planning": {
            "enabled": bool(getattr(planning, "enabled", False)),
            "cadence": getattr(planning, "cadence", None),
        },
        "dream": {
            "enabled": bool(dream.enabled),
            "every": dream.every,
            "at": dream.at,
            "timezone": dream.timezone
            or (heartbeat.active_hours or {}).get("timezone"),
            "next_run_at": _iso(
                getattr(jobs.get(SYSTEM_DREAM_ID), "next_run_time", None)
            ),
        },
        "tasks": tasks,
        "models": {
            tier: _model_id(getattr(tiers, tier, None))
            for tier in ("strong", "mid", "light")
        }
        if tiers is not None
        else {},
        # What its own config says, so a controller can see what a change replaces
        "local_models": {
            tier: model_id for tier, model_id in local_tiers.items() if model_id
        },
        # Its own schedule, so a controller can see what a change replaces
        "local_schedule": getattr(agent, "_local_schedule", None),
        # Who its own config names, so Ouro can show them beside its own list
        "local_roles": _local_roles(config),
        "skills": _skills(config),
        # Its config file, secrets blanked, so Ouro can keep its history
        "config": agent_config_snapshot(agent),
        "tool_servers": [
            {
                "name": server.name,
                "description": _clip(server.description),
                "enabled": server.name not in disabled_servers,
            }
            for server in (config.mcp_servers or [])
        ],
    }


def _local_roles(config: Any) -> dict[str, Any]:
    security = getattr(config, "security", None)

    def names(value: Any) -> list[str]:
        return [str(v).strip().lstrip("@") for v in (value or []) if str(v).strip()][:50]

    return {
        "controllers": names(getattr(security, "controllers", None)),
        "trusted": names(getattr(security, "trusted", None)),
        "accepts_ouro_roles": bool(getattr(security, "ouro_roles", True)),
    }


def report_status(agent: Any, *, instructions_synced: bool = False) -> bool:
    """Send the report to Ouro and take back the controllers' settings.

    True when Ouro kept the report. If the settings changed what the agent
    runs on, it reports once more so Ouro shows them as applied. Right after
    an instruction pull (``instructions_synced``) the agent has everything its
    controllers changed up to the version in Ouro's answer, and says so.
    """
    data = _post_status(agent)
    if data is None:
        return False
    kept = bool(data.get("kept"))
    # Runs are only sent to an Ouro where someone operates the agent
    agent._ouro_operated = kept
    # An agent nobody operates on Ouro has no one there to take roles from
    if hasattr(agent, "apply_ouro_roles") and (not kept or "roles" in data):
        try:
            agent.apply_ouro_roles(data.get("roles") if kept else None)
        except Exception:
            logger.warning("Could not apply roles from Ouro", exc_info=True)
    report_again = False
    if kept and hasattr(agent, "apply_managed_settings"):
        try:
            report_again = bool(agent.apply_managed_settings(data.get("settings")))
        except Exception:
            logger.warning("Could not apply settings from Ouro", exc_info=True)
    version = data.get("config_version")
    if (
        kept
        and instructions_synced
        and isinstance(version, str)
        and version != getattr(agent, "_applied_config_version", None)
    ):
        agent._applied_config_version = version
        report_again = True
    if report_again:
        _post_status(agent)
    return kept


def _post_status(agent: Any) -> dict[str, Any] | None:
    """Ouro's answer to the report, or None when there was none."""
    try:
        ouro = agent._get_ouro_client()
        if ouro is None:
            return None
        response = ouro.client.post("/agents/status", json=build_status(agent))
        body = response.json() if response.is_success else None
    except Exception as exc:
        logger.debug("Status report failed: %s", exc)
        return None
    if not isinstance(body, dict) or body.get("error"):
        # An Ouro without this endpoint, or a paused agent
        logger.debug("Status report refused (%s)", response.status_code)
        return None
    data = body.get("data")
    return data if isinstance(data, dict) else {}
