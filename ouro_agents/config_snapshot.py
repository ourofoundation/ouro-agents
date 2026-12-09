"""The agent's config as it is safe to show on Ouro.

The status report carries it so the agent's owner and controllers can see what
changed in its config over time. Every secret is blanked here, before it leaves
the machine: whole ``env`` and ``headers`` blocks, any field named like a key
or token, credentials inside URLs and command-line arguments, and any value
that looks like a credential whatever it is called. Ouro also refuses a config
that still looks like it holds one.
"""

from __future__ import annotations

import json
import logging
import re
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

logger = logging.getLogger(__name__)

REDACTED = "[redacted]"

# Blocks whose every value is a secret or may be one
_SECRET_BLOCKS = {"env", "headers", "environment", "secrets"}

# Field names that hold a secret. "token" and "auth" only as whole words, so
# max_tokens and author are left alone.
_SECRET_NAME = re.compile(
    r"(api[_-]?key|apikey|secret|passw(or)?d|credential|cookie|signature|"
    r"private[_-]?key|access[_-]?key|"
    r"(^|[_-])(auth|authorization|token|bearer)($|[_-]))",
    re.IGNORECASE,
)

# Known credential shapes, whatever field they sit in
_SECRET_VALUE = re.compile(
    r"^(sk|pk|rk)-[A-Za-z0-9_-]{12,}"
    r"|^sk_(live|test)_"
    r"|^gh[opsu]_[A-Za-z0-9]{20,}"
    r"|^github_pat_"
    r"|^xox[abpr]-"
    r"|^AKIA[0-9A-Z]{16}$"
    r"|^tvly-"
    r"|^re_[A-Za-z0-9]{16,}"
    r"|^eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}"
    r"|^Bearer\s"
    r"|-----BEGIN [A-Z ]*PRIVATE KEY-----"
)

# A long run of letters and digits with nothing that makes it a path or words
_OPAQUE = re.compile(r"^[A-Za-z0-9_\-+=.]{32,}$")

# Too big to be worth showing; the report has a size limit
MAX_CONFIG_CHARS = 30_000


def _looks_secret(value: str) -> bool:
    if _SECRET_VALUE.search(value):
        return True
    return bool(
        _OPAQUE.match(value)
        and re.search(r"[A-Za-z]", value)
        and re.search(r"\d", value)
    )


def _clean_url(value: str) -> str:
    try:
        parts = urlsplit(value)
    except ValueError:
        return value
    if not parts.scheme or not parts.netloc:
        return value
    netloc = parts.netloc
    if "@" in netloc:
        netloc = f"{REDACTED}@{netloc.rsplit('@', 1)[1]}"
    query = parts.query
    if query:
        pairs = parse_qsl(query, keep_blank_values=True)
        query = urlencode(
            [(k, REDACTED if _SECRET_NAME.search(k) else v) for k, v in pairs],
            safe="[]",
        )
    return urlunsplit((parts.scheme, netloc, parts.path, query, parts.fragment))


def _clean_string(value: str) -> str:
    if not value:
        return value
    if _looks_secret(value):
        return REDACTED
    return _clean_url(value)


def _clean_args(args: list[Any]) -> list[Any]:
    """Command-line arguments: a secret flag's value, or ``--flag=value``."""
    out: list[Any] = []
    hide_next = False
    for arg in args:
        if not isinstance(arg, str):
            out.append(redact(arg))
            hide_next = False
            continue
        if hide_next:
            out.append(REDACTED)
            hide_next = False
            continue
        flag, eq, rest = arg.partition("=")
        if arg.startswith("-") and _SECRET_NAME.search(flag):
            if eq:
                out.append(f"{flag}={REDACTED}")
            else:
                out.append(arg)
                hide_next = True
            continue
        out.append(_clean_string(arg))
    return out


def redact(value: Any, key: str | None = None) -> Any:
    """A copy of ``value`` with every secret blanked."""
    if isinstance(value, dict):
        out: dict[str, Any] = {}
        for k, v in value.items():
            name = str(k)
            if name.lower() in _SECRET_BLOCKS and isinstance(v, dict):
                out[name] = {
                    str(inner): (REDACTED if item not in (None, "") else item)
                    for inner, item in v.items()
                }
            elif _SECRET_NAME.search(name) and v not in (None, "", [], {}):
                # A setting about secrets (a boolean, a number) is not one
                out[name] = v if isinstance(v, (bool, int, float)) else REDACTED
            else:
                out[name] = redact(v, name)
        return out
    if isinstance(value, list):
        if key == "args":
            return _clean_args(value)
        return [redact(item, key) for item in value]
    if isinstance(value, str):
        return _clean_string(value)
    return value


def config_snapshot(config: Any) -> dict[str, Any] | None:
    """The config, secrets blanked, or None if it can't be shown."""
    try:
        if hasattr(config, "model_dump"):
            raw = config.model_dump(mode="json", exclude_none=True)
        elif isinstance(config, dict):
            raw = json.loads(json.dumps(config, default=str))
        else:
            return None
    except Exception:
        return None
    cleaned = redact(raw)
    if not isinstance(cleaned, dict):
        return None
    if len(json.dumps(cleaned, default=str)) > MAX_CONFIG_CHARS:
        return None
    return cleaned


def agent_config_snapshot(agent: Any) -> dict[str, Any] | None:
    """The agent's config file as it stands, secrets blanked.

    Read from the file rather than taken from the running config, which has
    what its controllers chose on Ouro applied over it: those are kept on Ouro
    as settings, and would otherwise show up here as config changes too.
    """
    import os

    path = os.environ.get("CONFIG_FILE")
    if path:
        try:
            from .config import OuroAgentsConfig

            return config_snapshot(OuroAgentsConfig.load_from_file(path))
        except Exception:
            logger.debug("Couldn't read %s for the status report", path, exc_info=True)
    return config_snapshot(getattr(agent, "config", None))
