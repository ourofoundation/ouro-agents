"""Settings and roles the agent's owner and controllers choose for it on Ouro.

Settings sit on top of the local config and can do exactly these things:

- run a model tier (``strong`` / ``mid`` / ``light``) on a different model id
- turn off skills the agent already has
- turn off tool servers the agent already has (never ``ouro``)
- turn the heartbeat on or off, and set how often it runs and its active hours
- turn the heartbeat's curiosity window on or off, and set how many of the
  day's last beats it takes
- turn the dream on or off, and set the time of day it runs

Nothing here can add a tool server, a command, an env var or a skill: those
live only in the agent's own config and workspace. Whatever Ouro sends is
checked again here, and anything else is dropped. Removing a setting on Ouro
puts the local config back.

Roles are who Ouro says may control the agent (``controllers``) and who it
should trust; they add to ``security.controllers`` / ``security.trusted``.
"""

from __future__ import annotations

import copy
import re
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

MODEL_TIERS = ("strong", "mid", "light")
# The agent can't work without its Ouro tools, so they can't be turned off
REQUIRED_SERVERS = frozenset({"ouro"})

_MODEL_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:/-]{0,119}$")
_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,79}$")
_UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
_CLOCK_RE = re.compile(r"^([01][0-9]|2[0-3]):[0-5][0-9]$")
_EVERY_RE = re.compile(r"^([1-9][0-9]{0,3})([mh])$")
_MAX_ITEMS = 200
# A heartbeat from Ouro runs every 5 minutes at the most, once a day at the least
_HEARTBEAT_MINUTES = (5, 24 * 60)
# The curiosity window takes at most this many of the day's last heartbeats
_MAX_CURIOSITY_BEATS = 12

# Config fields filled from a tier when the local config leaves them out
# (see config._hydrate_from_model_tiers), and the tiers each one follows.
_FOLLOWERS = (
    ("agent", "model", ("strong",)),
    ("planning", "model", ("strong",)),
    ("heartbeat", "model", ("mid", "strong")),
    ("memory", "extraction_model", ("light",)),
)
_SCHEDULE_FIELDS = {
    "heartbeat": ("enabled", "every", "active_hours", "curiosity"),
    "dream": ("enabled", "every", "at", "timezone"),
}
# Which part of the agent a setting changes (see OuroAgent._on_ouro_change)
SETTING_AREAS = {
    "models": "models",
    "disabled_skills": "skills",
    "disabled_tools": "tools",
    "heartbeat": "schedule",
    "dream": "schedule",
}


# -- Checking what Ouro sends --------------------------------------------------


def _unique(value: Any, pattern: re.Pattern[str], lower: bool = False) -> list[str]:
    found: list[str] = []
    for item in value[:_MAX_ITEMS] if isinstance(value, list) else []:
        text = item.lower() if lower and isinstance(item, str) else item
        if isinstance(text, str) and pattern.match(text) and text not in found:
            found.append(text)
    return found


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
    match = _EVERY_RE.match(value) if isinstance(value, str) else None
    if not match:
        return None
    minutes = int(match.group(1)) * (60 if match.group(2) == "h" else 1)
    low, high = _HEARTBEAT_MINUTES
    return value if low <= minutes <= high else None


def _clean_curiosity(raw: Any) -> dict[str, Any] | None:
    if not isinstance(raw, dict):
        return None
    clean: dict[str, Any] = {}
    if isinstance(raw.get("enabled"), bool):
        clean["enabled"] = raw["enabled"]
    beats = raw.get("last_beats")
    if (
        isinstance(beats, int)
        and not isinstance(beats, bool)
        and 1 <= beats <= _MAX_CURIOSITY_BEATS
    ):
        clean["last_beats"] = beats
    return clean or None


def _clean_schedule(raw: Any, kind: str) -> dict[str, Any]:
    if not isinstance(raw, dict):
        return {}
    clean: dict[str, Any] = {}
    if isinstance(raw.get("enabled"), bool):
        clean["enabled"] = raw["enabled"]
    if kind == "dream":
        clean.update(at=_clock(raw.get("at")), timezone=_time_zone(raw.get("timezone")))
    else:
        clean["every"] = _heartbeat_every(raw.get("every"))
        clean["curiosity"] = _clean_curiosity(raw.get("curiosity"))
        hours = raw.get("active_hours", False)
        if hours is None:
            clean["active_hours"] = None  # all day, whatever the local config says
        elif (
            isinstance(hours, dict)
            and _clock(hours.get("start"))
            and _clock(hours.get("end"))
        ):
            window = {"start": hours["start"], "end": hours["end"]}
            zone = _time_zone(hours.get("timezone"))
            clean["active_hours"] = {**window, "timezone": zone} if zone else window
    return {k: v for k, v in clean.items() if v is not None or k == "active_hours"}


def clean_settings(raw: Any) -> dict[str, Any]:
    """Keep only what a controller is allowed to set; drop everything else."""
    if not isinstance(raw, dict):
        return {}
    models = raw.get("models") if isinstance(raw.get("models"), dict) else {}
    clean = {
        "models": {
            tier: model_id
            for tier, model_id in models.items()
            if tier in MODEL_TIERS
            and isinstance(model_id, str)
            and _MODEL_ID_RE.match(model_id)
        },
        "disabled_skills": _unique(raw.get("disabled_skills"), _NAME_RE),
        "disabled_tools": [
            name
            for name in _unique(raw.get("disabled_tools"), _NAME_RE)
            if name not in REQUIRED_SERVERS
        ],
        "heartbeat": _clean_schedule(raw.get("heartbeat"), "heartbeat"),
        "dream": _clean_schedule(raw.get("dream"), "dream"),
    }
    return {key: value for key, value in clean.items() if value}


def clean_roles(raw: Any) -> dict[str, list[str]]:
    """Controllers and trusted people as user ids; a controller isn't also trusted."""
    raw = raw if isinstance(raw, dict) else {}
    controllers = _unique(raw.get("controllers"), _UUID_RE, lower=True)
    trusted = [
        uid
        for uid in _unique(raw.get("trusted"), _UUID_RE, lower=True)
        if uid not in controllers
    ]
    return {"controllers": controllers, "trusted": trusted}


def changed_areas(old: dict[str, Any], new: dict[str, Any]) -> set[str]:
    """The parts of the agent that two sets of settings run differently."""
    return {area for key, area in SETTING_AREAS.items() if old.get(key) != new.get(key)}


# -- Applying them over the local config ---------------------------------------


def _plain(value: Any) -> Any:
    """A config value as plain data (a nested section as a dict)."""
    dump = getattr(value, "model_dump", None)
    return dump() if callable(dump) else copy.deepcopy(value)


def local_snapshot(config: Any) -> dict[str, Any]:
    """What the agent's own config says, before anything from Ouro."""
    tiers = getattr(config, "models", None)
    snapshot: dict[str, Any] = {
        "models": {
            tier: getattr(getattr(tiers, tier, None), "id", None)
            for tier in MODEL_TIERS
        },
        "followers": {
            (section, field): getattr(getattr(config, section, None), field, None)
            for section, field, _ in _FOLLOWERS
        },
    }
    for kind, fields in _SCHEDULE_FIELDS.items():
        target = getattr(config, kind, None)
        snapshot[kind] = {f: _plain(getattr(target, f, None)) for f in fields}
    # An empty window and no window both mean all day
    snapshot["heartbeat"]["active_hours"] = (
        snapshot["heartbeat"]["active_hours"] or None
    )
    return snapshot


def local_models(local: dict[str, Any]) -> dict[str, str]:
    return {tier: model_id for tier, model_id in local["models"].items() if model_id}


def local_schedule(local: dict[str, Any]) -> dict[str, Any]:
    return {kind: local[kind] for kind in _SCHEDULE_FIELDS}


def apply_settings(
    config: Any, local: dict[str, Any], settings: dict[str, Any]
) -> None:
    """Set model ids and the schedule from ``settings`` over the local config.

    Only tiers the local config defines can be changed. Fields the config
    loader filled in from a tier follow that tier; ones the operator set to
    something else on purpose are left alone. A schedule field Ouro leaves out
    goes back to the local value, and a dream time from Ouro makes the dream
    daily at that time.
    """
    managed = settings.get("models") or {}
    effective: dict[str, str] = {}
    for tier, local_id in local_models(local).items():
        spec = getattr(getattr(config, "models", None), tier, None)
        if spec is not None:
            effective[tier] = spec.id = managed.get(tier) or local_id
    for section, field, follows in _FOLLOWERS:
        target = getattr(config, section, None)
        tier = next((t for t in follows if local["models"].get(t)), None)
        if target is not None and tier in effective:
            if local["followers"][(section, field)] == local["models"][tier]:
                setattr(target, field, effective[tier])

    for kind, fields in _SCHEDULE_FIELDS.items():
        target = getattr(config, kind, None)
        if target is None:
            continue
        managed = settings.get(kind) or {}
        wanted = {**local[kind], **managed}
        if kind == "dream" and managed.get("at"):
            wanted["every"] = None
        for field in fields:
            value = copy.deepcopy(wanted.get(field))
            if field == "enabled":
                value = bool(value)
            elif field == "curiosity":
                # Each part Ouro leaves out stays as the local config has it
                current = getattr(target, field, None)
                if current is None:
                    continue
                parts = {**(local[kind].get(field) or {}), **(managed.get(field) or {})}
                value = current.model_copy(update=parts)
            setattr(target, field, value)
