"""What the agent tells its owner and controllers about itself on Ouro.

Its schedule and next runs, skills, models and tool servers, and its config
file with secrets blanked, so the people who manage it can see how it is set
up and when it will next wake. Ouro only shows the report; nothing there acts
on it, and no prompts, env values or file contents are sent.
"""

from __future__ import annotations

import json
import logging
import os
from datetime import datetime, timezone
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path
from typing import Any

from .ouro_settings import local_models, local_schedule
from .redact import redact_config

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


def next_active_fire_time(job: Any, heartbeat: Any) -> datetime | None:
    """When the heartbeat will next actually run.

    The scheduler fires on every tick and the heartbeat skips the ones outside
    its active hours, so the job's own next run can be one that does nothing.
    """
    from .modes.heartbeat import is_within_active_hours

    fire = getattr(job, "next_run_time", None)
    for _ in range(2000):
        if fire is None or is_within_active_hours(heartbeat, at=fire):
            return fire
        following = job.trigger.get_next_fire_time(fire, fire)
        fire = following if following and following > fire else None
    return None


def config_snapshot(path: str | Path | None = None) -> dict[str, Any] | None:
    """The agent's config file as written, secrets blanked.

    Read raw: ``${VAR}`` stays a placeholder, and nothing from Ouro (kept on
    Ouro as settings) shows up here as a config change.
    """
    path = path or os.environ.get("CONFIG_FILE")
    if not path:
        return None
    try:
        raw = json.loads(Path(path).expanduser().read_text())
    except (OSError, ValueError):
        logger.debug("Couldn't read %s for the status report", path, exc_info=True)
        return None
    return redact_config(raw) if isinstance(raw, dict) else None


def _skills(workspace: Any) -> list[dict[str, Any]]:
    """Every skill the agent has, including ones its controllers turned off."""
    from .skills import list_skills_with_state

    return [
        {
            "name": skill["name"],
            "description": _clip(skill["description"]),
            "enabled": skill["enabled"],
        }
        for skill in list_skills_with_state(workspace)[:_MAX_SKILLS]
    ]


def build_status(agent: Any) -> dict[str, Any]:
    """The report: how the agent is set up and when it next runs."""
    import ouro_agents.server as server_module

    from .scheduler import SYSTEM_DREAM_ID, SYSTEM_HEARTBEAT_ID

    config, control, scheduler = agent.config, agent.control, agent.scheduler
    inner = scheduler._scheduler
    jobs = {job.id: job for job in inner.get_jobs()} if inner.running else {}
    heartbeat, dream, planning = config.heartbeat, config.dream, config.planning
    disabled = control.disabled_servers()
    security = config.security

    def names(value: Any) -> list[str]:
        return [str(v).strip().lstrip("@") for v in value or [] if str(v).strip()][:50]

    return {
        "harness": "ouro-agents",
        "version": _harness_version(),
        "started_at": _iso(PROCESS_STARTED_AT),
        # The newest change its controllers made on Ouro that it has applied
        "applied_config_version": control.applied_version,
        "heartbeat": {
            "enabled": bool(heartbeat.enabled),
            "every": heartbeat.every,
            "active_hours": heartbeat.active_hours or None,
            # The day's last beats, spent on the agent's CURIOSITY playbook;
            # only inside active hours
            "curiosity": {
                "enabled": bool(heartbeat.curiosity.enabled),
                "last_beats": heartbeat.curiosity.last_beats,
            },
            "next_run_at": _iso(
                next_active_fire_time(jobs.get(SYSTEM_HEARTBEAT_ID), heartbeat)
            )
            if heartbeat.enabled
            else None,
            "last_run_at": _iso(server_module.last_heartbeat),
        },
        "planning": {"enabled": bool(planning.enabled), "cadence": planning.cadence},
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
        "tasks": [
            {
                "name": _clip(task.name),
                "schedule": task.schedule,
                "timezone": task.timezone,
                "enabled": task.enabled,
                "next_run_at": _iso(getattr(jobs.get(task.id), "next_run_time", None)),
                "last_run_at": task.last_run_at,
                "last_run_status": task.last_run_status,
            }
            for task in scheduler.list_tasks()[:_MAX_TASKS]
        ],
        "models": {
            tier: getattr(getattr(config.models, tier, None), "id", None)
            for tier in ("strong", "mid", "light")
        },
        # What its own config says, so a controller can see what a change replaces
        "local_models": local_models(control.local),
        "local_schedule": local_schedule(control.local),
        "local_roles": {
            "controllers": names(security.controllers),
            "trusted": names(security.trusted),
            "accepts_ouro_roles": bool(security.ouro_roles),
        },
        "skills": _skills(config.agent.workspace),
        # Its config file, secrets blanked, so Ouro can keep its history
        "config": config_snapshot(),
        "tool_servers": [
            {
                "name": server.name,
                "description": _clip(server.description),
                "enabled": server.name not in disabled,
            }
            for server in config.mcp_servers or []
        ],
    }
