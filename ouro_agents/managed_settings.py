"""Settings the agent's owner and controllers choose for it on Ouro.

An agent with an owner on Ouro (see ``ouro-agents claim``) gets these back
each time it reports its status. They sit on top of the local config and can
do exactly these things:

- run a model tier (``strong`` / ``mid`` / ``light``) on a different model id
- turn off skills the agent already has
- turn off tool servers the agent already has (never ``ouro``)
- turn the heartbeat on or off, and set how often it runs and its active hours
- turn the dream on or off, and set the time of day it runs

Nothing here can add a tool server, a command, an env var or a skill: those
live only in the agent's own config and workspace. Whatever Ouro sends is
checked again here, and anything else is dropped.

Alongside the settings Ouro sends who holds a role on the agent: its
controllers (the owner and the people the owner listed) and the people it
should trust. The agent adds them to ``security.controllers`` and
``security.trusted`` from its own config; ``security.ouro_roles: false`` keeps
it to the config alone.

The last answer is cached under the protected directory, which the agent's
own tools can't write to, so the settings survive a restart while Ouro is
unreachable. Removing a setting on Ouro puts the local config back.
"""

from __future__ import annotations

import copy
import json
import logging
import re
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .tools.workspace_paths import protected_root

logger = logging.getLogger(__name__)

MODEL_TIERS = ("strong", "mid", "light")
# The agent can't work without its Ouro tools, so they can't be turned off
REQUIRED_SERVERS = frozenset({"ouro"})

_MODEL_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:/-]{0,119}$")
_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,79}$")
_MAX_NAMES = 200

# Config fields filled from a tier when the local config leaves them out
# (see config._hydrate_from_model_tiers), and the tier each one follows.
_FOLLOWERS = (
    ("agent", "model", ("strong",)),
    ("planning", "model", ("strong",)),
    ("heartbeat", "model", ("mid", "strong")),
    ("memory", "extraction_model", ("light",)),
)


def _names(value: Any) -> list[str]:
    if not isinstance(value, list):
        return []
    seen: list[str] = []
    for item in value[:_MAX_NAMES]:
        if isinstance(item, str) and _NAME_RE.match(item) and item not in seen:
            seen.append(item)
    return seen


_CLOCK_RE = re.compile(r"^([01][0-9]|2[0-3]):[0-5][0-9]$")
_HEARTBEAT_EVERY_RE = re.compile(r"^([1-9][0-9]{0,3})([mh])$")
# A heartbeat from Ouro runs every 5 minutes at the most, once a day at the least
_HEARTBEAT_MINUTES = (5, 24 * 60)


def _clock(value: Any) -> str | None:
    return value if isinstance(value, str) and _CLOCK_RE.match(value) else None


def _time_zone(value: Any) -> str | None:
    if not isinstance(value, str) or not value or len(value) > 64:
        return None
    try:
        ZoneInfo(value)
    except (ZoneInfoNotFoundError, ValueError):
        return None
    return value


def _heartbeat_every(value: Any) -> str | None:
    match = _HEARTBEAT_EVERY_RE.match(value) if isinstance(value, str) else None
    if not match:
        return None
    minutes = int(match.group(1)) * (60 if match.group(2) == "h" else 1)
    low, high = _HEARTBEAT_MINUTES
    return value if low <= minutes <= high else None


def _clean_heartbeat(raw: Any) -> dict[str, Any]:
    if not isinstance(raw, dict):
        return {}
    clean: dict[str, Any] = {}
    if isinstance(raw.get("enabled"), bool):
        clean["enabled"] = raw["enabled"]
    every = _heartbeat_every(raw.get("every"))
    if every:
        clean["every"] = every
    if "active_hours" in raw:
        hours = raw["active_hours"]
        if hours is None:
            # All day, whatever the local config says
            clean["active_hours"] = None
        elif isinstance(hours, dict):
            start, end = _clock(hours.get("start")), _clock(hours.get("end"))
            if start and end:
                window = {"start": start, "end": end}
                zone = _time_zone(hours.get("timezone"))
                if zone:
                    window["timezone"] = zone
                clean["active_hours"] = window
    return clean


def _clean_dream(raw: Any) -> dict[str, Any]:
    if not isinstance(raw, dict):
        return {}
    clean: dict[str, Any] = {}
    if isinstance(raw.get("enabled"), bool):
        clean["enabled"] = raw["enabled"]
    at = _clock(raw.get("at"))
    if at:
        clean["at"] = at
    zone = _time_zone(raw.get("timezone"))
    if zone:
        clean["timezone"] = zone
    return clean


def clean_settings(raw: Any) -> dict[str, Any]:
    """Keep only what a controller is allowed to set; drop everything else."""
    if not isinstance(raw, dict):
        return {}
    clean: dict[str, Any] = {}
    models = raw.get("models")
    if isinstance(models, dict):
        picked = {
            tier: model_id
            for tier, model_id in models.items()
            if tier in MODEL_TIERS
            and isinstance(model_id, str)
            and _MODEL_ID_RE.match(model_id)
        }
        if picked:
            clean["models"] = picked
    skills = _names(raw.get("disabled_skills"))
    if skills:
        clean["disabled_skills"] = skills
    tools = [
        name
        for name in _names(raw.get("disabled_tools"))
        if name not in REQUIRED_SERVERS
    ]
    if tools:
        clean["disabled_tools"] = tools
    heartbeat = _clean_heartbeat(raw.get("heartbeat"))
    if heartbeat:
        clean["heartbeat"] = heartbeat
    dream = _clean_dream(raw.get("dream"))
    if dream:
        clean["dream"] = dream
    return clean


def _cache_path(workspace: Path | str) -> Path:
    return protected_root(workspace) / "settings.json"


def cached_settings(workspace: Path | str) -> dict[str, Any]:
    """The settings last pulled from Ouro, or {} when there are none."""
    path = _cache_path(workspace)
    try:
        return clean_settings(json.loads(path.read_text())) if path.exists() else {}
    except (OSError, ValueError):
        return {}


def store_settings(workspace: Path | str, settings: dict[str, Any]) -> None:
    path = _cache_path(workspace)
    try:
        if settings:
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_suffix(".tmp")
            tmp.write_text(json.dumps(settings, indent=2, sort_keys=True))
            tmp.replace(path)
        elif path.exists():
            path.unlink()
    except OSError as exc:
        logger.warning("Could not store managed settings: %s", exc)


_UUID_RE = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$"
)
_MAX_PEOPLE = 200


def clean_roles(raw: Any) -> dict[str, list[str]]:
    """Who Ouro says may control the agent, and who it should trust.

    Only user ids are kept. Someone in both lists is a controller.
    """
    raw = raw if isinstance(raw, dict) else {}

    def ids(value: Any) -> list[str]:
        found: list[str] = []
        for item in value[:_MAX_PEOPLE] if isinstance(value, list) else []:
            text = item.lower() if isinstance(item, str) else ""
            if _UUID_RE.match(text) and text not in found:
                found.append(text)
        return found

    controllers = ids(raw.get("controllers"))
    trusted = [uid for uid in ids(raw.get("trusted")) if uid not in controllers]
    return {"controllers": controllers, "trusted": trusted}


def _roles_path(workspace: Path | str) -> Path:
    return protected_root(Path(workspace)) / "roles.json"


def cached_roles(workspace: Path | str) -> dict[str, list[str]]:
    """The roles last pulled from Ouro; empty lists when there are none."""
    path = _roles_path(workspace)
    try:
        return clean_roles(json.loads(path.read_text()) if path.exists() else {})
    except (OSError, ValueError):
        return clean_roles({})


def store_roles(workspace: Path | str, roles: dict[str, list[str]]) -> None:
    path = _roles_path(workspace)
    try:
        if roles.get("controllers") or roles.get("trusted"):
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_suffix(".tmp")
            tmp.write_text(json.dumps(roles, indent=2, sort_keys=True))
            tmp.replace(path)
        elif path.exists():
            path.unlink()
    except OSError as exc:
        logger.warning("Could not store roles from Ouro: %s", exc)


def local_model_ids(config: Any) -> dict[str, Any]:
    """The model ids in the agent's own config, before any managed override."""
    tiers = getattr(config, "models", None)
    snapshot: dict[str, Any] = {
        "tiers": {
            tier: getattr(getattr(tiers, tier, None), "id", None)
            for tier in MODEL_TIERS
        }
        if tiers is not None
        else {},
        "followers": {},
    }
    for section, field, _ in _FOLLOWERS:
        target = getattr(config, section, None)
        snapshot["followers"][f"{section}.{field}"] = getattr(target, field, None)
    return snapshot


def apply_models(config: Any, local: dict[str, Any], managed: dict[str, str]) -> bool:
    """Point each tier at its managed model id, or back at the local one.

    Only tiers the local config defines can be changed. Fields the config
    loader filled in from a tier follow that tier; ones the operator set to
    something else on purpose are left alone. Returns True if anything changed.
    """
    tiers = getattr(config, "models", None)
    local_tiers: dict[str, Any] = local.get("tiers") or {}
    if tiers is None or not local_tiers:
        return False
    changed = False
    effective: dict[str, Any] = {}
    for tier in MODEL_TIERS:
        spec = getattr(tiers, tier, None)
        if spec is None or not local_tiers.get(tier):
            continue
        wanted = managed.get(tier) or local_tiers[tier]
        effective[tier] = wanted
        if spec.id != wanted:
            spec.id = wanted
            changed = True

    for section, field, follows in _FOLLOWERS:
        target = getattr(config, section, None)
        local_value = local["followers"].get(f"{section}.{field}")
        tier = next((name for name in follows if local_tiers.get(name)), None)
        if target is None or tier is None or local_value != local_tiers[tier]:
            continue
        if getattr(target, field, None) != effective[tier]:
            setattr(target, field, effective[tier])
            changed = True
    return changed


_HEARTBEAT_FIELDS = ("enabled", "every", "active_hours")
_DREAM_FIELDS = ("enabled", "every", "at", "timezone")


def local_schedule(config: Any) -> dict[str, dict[str, Any]]:
    """The heartbeat and dream schedule in the agent's own config."""
    heartbeat = getattr(config, "heartbeat", None)
    dream = getattr(config, "dream", None)
    snapshot = {
        "heartbeat": {
            field: copy.deepcopy(getattr(heartbeat, field, None))
            for field in _HEARTBEAT_FIELDS
        },
        "dream": {field: getattr(dream, field, None) for field in _DREAM_FIELDS},
    }
    # An empty window and no window both mean all day
    snapshot["heartbeat"]["active_hours"] = (
        snapshot["heartbeat"]["active_hours"] or None
    )
    return snapshot


def apply_schedule(
    config: Any, local: dict[str, dict[str, Any]], managed: dict[str, Any]
) -> bool:
    """Set the heartbeat and dream schedule from Ouro over the local config.

    A field Ouro leaves out goes back to the local value. A dream time from
    Ouro makes the dream daily at that time. Returns True if anything changed;
    the caller then registers the scheduler's jobs again.
    """
    heartbeat = getattr(config, "heartbeat", None)
    dream = getattr(config, "dream", None)
    if heartbeat is None or dream is None or not local:
        return False

    wanted_heartbeat = dict(local.get("heartbeat") or {})
    wanted_heartbeat.update(managed.get("heartbeat") or {})
    wanted_dream = dict(local.get("dream") or {})
    managed_dream = managed.get("dream") or {}
    wanted_dream.update(managed_dream)
    if managed_dream.get("at"):
        wanted_dream["every"] = None

    changed = False
    for target, wanted, fields in (
        (heartbeat, wanted_heartbeat, _HEARTBEAT_FIELDS),
        (dream, wanted_dream, _DREAM_FIELDS),
    ):
        for field in fields:
            value = copy.deepcopy(wanted.get(field))
            if field == "enabled":
                value = bool(value)
            if getattr(target, field, None) != value:
                setattr(target, field, value)
                changed = True
    return changed
