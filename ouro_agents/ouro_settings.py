"""Settings and roles the agent's owner and controllers choose for it on Ouro.

Settings sit on top of the local config and can do exactly these things:

- run a model tier (``strong`` / ``mid`` / ``light``) on a different model id
- turn off skills the agent already has
- turn off tool servers the agent already has (never ``ouro``)
- turn the heartbeat on or off, and set how often it runs and its active hours
- turn the heartbeat's curiosity window on or off, and set how many of the
  day's last beats it takes
- turn the dream on or off, and set the time of day it runs
- keep tool servers (``tool_servers``): one reached by URL or started with a
  command on the agent's machine. One named like a server in the config file
  takes its place; any other is added. ``removed_tools`` takes a config
  file's server away. Headers, env values and arguments name variables as
  ``${NAME}`` instead of holding credentials.

Variables are values the controllers give the agent by name (an API key, a
token). They alone fill those ``${NAME}``: the machine's own environment
never does. They are also set in the agent's environment, where they never
replace a variable the machine already sets.

A server with a command would run as the agent's user, outside the sandbox, so
one from Ouro starts only where the agent's own config says so
(``security.ouro_commands: true``). ``security.ouro_tools: false`` refuses
servers and variables from Ouro altogether. Whatever Ouro sends is checked
again here, and anything else is dropped. Removing a setting on Ouro puts the
local config back.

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
_SERVER_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,39}$")
# https anywhere, http only on the agent's own machine; no user:password@
_SERVER_URL_RE = re.compile(
    r"^(https://[^/\s@?#]+|http://(localhost|127\.0\.0\.1|\[::1\])(:\d{1,5})?)"
    r"([/?#]\S*)?$"
)
_HEADER_NAME_RE = re.compile(r"^[A-Za-z0-9-]{1,64}$")
VARIABLE_NAME_RE = re.compile(r"^[A-Z][A-Z0-9_]{0,63}$")
VARIABLE_REF_RE = re.compile(r"\$\{([A-Z][A-Z0-9_]{0,63})\}")
_MAX_SERVERS = 20
_MAX_HEADERS = 10
_ENV_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,63}$")
_MAX_ENV = 20
_MAX_ARGS = 30
_MAX_VARIABLES = 50
_MAX_VARIABLE_CHARS = 8000
# Names the machine or the harness already gives a meaning to. Some decide
# which code runs here (where npx and uvx fetch packages, what git calls) or
# where the agent's own keys are sent (a provider's base URL).
# agents.is_reserved_variable on Ouro keeps the same list.
_RESERVED_VARIABLE_RE = re.compile(
    r"^(OURO_|LD_|DYLD_|PYTHON|DOCKER_|CONTAINER|XDG_|LC_|NODE_|NPM_CONFIG_"
    r"|UV_|PIP_|PERL|RUBY|GIT_(CONFIG|SSH|EXEC_PATH|ASKPASS|PROXY|EDITOR"
    r"|PAGER|TEMPLATE|EXTERNAL|DIR|WORK_TREE))"
    r"|_(API_BASE|BASE_URL)$"
)
_RESERVED_VARIABLES = frozenset(
    "PATH HOME USER LOGNAME SHELL LANG TMPDIR IFS ENV BASH_ENV ENV_FILE "
    "CONFIG_FILE WORKSPACE_ROOT WORKSPACE_MOUNT GH_HOST HTTP_PROXY HTTPS_PROXY "
    "ALL_PROXY NO_PROXY SSL_CERT_FILE SSL_CERT_DIR REQUESTS_CA_BUNDLE "
    "CURL_CA_BUNDLE".split()
)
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
    "tool_servers": "servers",
    "removed_tools": "servers",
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


def _line(value: Any, limit: int = 500) -> bool:
    """A one-line string of at most ``limit`` characters."""
    return (
        isinstance(value, str)
        and len(value) <= limit
        and "\n" not in value
        and "\r" not in value
        and "\x00" not in value
    )


def _pairs(raw: Any, name_re: re.Pattern[str], limit: int) -> dict[str, str]:
    """A name → one-line value map with well-formed names."""
    pairs = {
        key: value
        for key, value in (raw.items() if isinstance(raw, dict) else ())
        if isinstance(key, str) and name_re.match(key) and _line(value)
    }
    return dict(list(pairs.items())[:limit])


def _clean_tool_servers(raw: Any) -> dict[str, dict[str, Any]]:
    """Tool servers by name: ``{"url", "headers"?}`` for one reached by URL or
    ``{"command", "args"?, "env"?}`` for one started here, each with an
    optional ``"description"``."""
    servers: dict[str, dict[str, Any]] = {}
    for name, spec in raw.items() if isinstance(raw, dict) else ():
        if len(servers) >= _MAX_SERVERS:
            break
        if (
            not isinstance(name, str)
            or not _SERVER_NAME_RE.match(name)
            or name in REQUIRED_SERVERS
            or not isinstance(spec, dict)
        ):
            continue
        url, command = spec.get("url"), spec.get("command")
        server: dict[str, Any]
        if isinstance(url, str) and len(url) <= 500 and _SERVER_URL_RE.match(url):
            if command is not None:
                continue
            server = {"url": url}
            headers = _pairs(spec.get("headers"), _HEADER_NAME_RE, _MAX_HEADERS)
            if headers:
                server["headers"] = headers
        elif _line(command, 300) and command.strip() and url is None:
            server = {"command": command.strip()}
            args = spec.get("args")
            if isinstance(args, list) and args:
                if len(args) > _MAX_ARGS or not all(_line(a) for a in args):
                    continue
                server["args"] = list(args)
            env = _pairs(spec.get("env"), _ENV_NAME_RE, _MAX_ENV)
            if env:
                server["env"] = env
        else:
            continue
        description = spec.get("description")
        if isinstance(description, str) and description.strip():
            server["description"] = " ".join(description.split())[:300]
        servers[name] = server
    return servers


def is_reserved_variable(name: str) -> bool:
    return name in _RESERVED_VARIABLES or bool(_RESERVED_VARIABLE_RE.search(name))


def clean_variables(raw: Any) -> dict[str, str]:
    """Variables by name, without the ones the machine keeps for itself."""
    variables: dict[str, str] = {}
    for name, value in raw.items() if isinstance(raw, dict) else ():
        if len(variables) >= _MAX_VARIABLES:
            break
        if (
            isinstance(name, str)
            and VARIABLE_NAME_RE.match(name)
            and not is_reserved_variable(name)
            and isinstance(value, str)
            and value
            and len(value) <= _MAX_VARIABLE_CHARS
        ):
            variables[name] = value
    return variables


def clean_connections(raw: Any) -> dict[str, dict[str, str]]:
    """Tool servers a controller signed in to on Ouro, by name: ``{"token",
    "resource"}``, the access token and the URL it is good for."""
    connections: dict[str, dict[str, str]] = {}
    for name, value in raw.items() if isinstance(raw, dict) else ():
        token = value.get("token") if isinstance(value, dict) else None
        resource = value.get("resource") if isinstance(value, dict) else None
        if (
            isinstance(name, str)
            and _SERVER_NAME_RE.match(name)
            and _line(token, 8000)
            and token
            and isinstance(resource, str)
            and _SERVER_URL_RE.match(resource)
        ):
            connections[name] = {"token": token, "resource": resource}
    return connections


def fill(text: str, values: Any) -> tuple[str, list[str]]:
    """``text`` with each ``${NAME}`` filled from ``values``, and the names
    that have no value there."""
    missing: list[str] = []

    def value_of(match: re.Match[str]) -> str:
        name = match.group(1)
        if name not in values and name not in missing:
            missing.append(name)
        return values.get(name, "")

    return VARIABLE_REF_RE.sub(value_of, text), missing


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
        "tool_servers": _clean_tool_servers(raw.get("tool_servers")),
        "removed_tools": [
            name
            for name in _unique(raw.get("removed_tools"), _NAME_RE)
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
