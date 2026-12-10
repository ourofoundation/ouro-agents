"""Blanking secrets before anything leaves the machine for Ouro.

Two uses: :func:`redact_config` for the config file the status report carries
(whole ``env`` and ``headers`` blocks, fields named like a key or token,
credentials in URLs and command-line arguments, credential-shaped values), and
:func:`mask_text` for free text in run traces (values of secret-named env vars,
credential shapes, ``password=``-style assignments).
"""

from __future__ import annotations

import os
import re
from typing import Any, Optional
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

REDACTED = "[redacted]"

# Shapes of credentials, wherever they appear
_CREDENTIALS = re.compile(
    r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?-----END [A-Z ]*PRIVATE KEY-----"
    r"|-----BEGIN [A-Z ]*PRIVATE KEY-----"
    r"|\bouro_sk_[A-Za-z0-9_\-]{16,}"
    r"|\b(?:sk|pk|rk)-[A-Za-z0-9_\-]{12,}"  # OpenAI, Anthropic, OpenRouter
    r"|\bsk_(?:live|test)_[A-Za-z0-9]{8,}"
    r"|\bgh[opsur]_[A-Za-z0-9]{20,}"
    r"|\bgithub_pat_[A-Za-z0-9_]{20,}"
    r"|\bxox[abposr]-[A-Za-z0-9\-]{10,}"
    r"|\bAKIA[0-9A-Z]{16}\b"
    r"|\bAIza[0-9A-Za-z_\-]{35}\b"
    r"|\btvly-[A-Za-z0-9_\-]{8,}"
    r"|\bre_[A-Za-z0-9]{16,}"
    r"|\beyJ[A-Za-z0-9_\-]{8,}\.[A-Za-z0-9_\-]{8,}(?:\.[A-Za-z0-9_\-]+)?"  # JWTs
    r"|(?i:\bbearer\s+[A-Za-z0-9._~+/\-]{8,}=*)",
    re.S,
)

# A long run of letters and digits with nothing that makes it a path or words
_OPAQUE = re.compile(r"^(?=.*[A-Za-z])(?=.*\d)[A-Za-z0-9_\-+=.]{32,}$")

# Field names that hold a secret. "token" and "auth" only as whole words, so
# max_tokens and author are left alone.
_SECRET_NAME = re.compile(
    r"(api[_-]?key|apikey|secret|passw(or)?d|credential|cookie|signature|"
    r"private[_-]?key|access[_-]?key|"
    r"(^|[_-])(auth|authorization|token|bearer)($|[_-]))",
    re.IGNORECASE,
)

# Blocks whose every value is a secret or may be one
_SECRET_BLOCKS = {"env", "headers", "environment", "secrets"}

# key=value / "key": "value" where the key names a secret and the value mixes
# letters and digits (so "max_tokens": 4096 stays); keeps the key
_SECRET_ASSIGNMENT = re.compile(
    r"""(?ix)
    (\b[\w.\-]*(?:password|passwd|secret|token|api[_-]?key|access[_-]?key|private[_-]?key|credential)s?\b
     ["']?\s*[:=]\s*["']?)
    ((?=[^\s"',;}{]*[A-Za-z])(?=[^\s"',;}{]*\d)[^\s"',;}{]{8,})
    """
)
_SECRET_ENV_NAME = re.compile(
    r"(?i)(key|token|secret|password|passwd|credential|auth|dsn)"
)


# Values the agent was handed as secrets, whatever they are named (the
# variables its controllers keep for it on Ouro)
_KNOWN_SECRETS: set[str] = set()


def set_known_secrets(values: Any) -> None:
    """Replace the values masked by name-blind match. Very short ones are
    left out: masking them would chew up ordinary text."""
    _KNOWN_SECRETS.clear()
    _KNOWN_SECRETS.update(v for v in values if isinstance(v, str) and len(v) >= 6)


def env_secrets() -> list[str]:
    """Values of secret-named environment variables and of the secrets the
    agent was handed, longest first."""
    values = {
        value
        for name, value in os.environ.items()
        if _SECRET_ENV_NAME.search(name) and value and len(value) >= 12
    } | _KNOWN_SECRETS
    return sorted(values, key=len, reverse=True)


def mask_text(
    text: Optional[str], secrets: Optional[list[str]] = None
) -> Optional[str]:
    """``text`` with anything that looks like a credential replaced."""
    if not text:
        return text
    for value in env_secrets() if secrets is None else secrets:
        text = text.replace(value, REDACTED)
    text = _CREDENTIALS.sub(REDACTED, text)
    return _SECRET_ASSIGNMENT.sub(lambda m: m.group(1) + REDACTED, text)


def _clean_string(value: str) -> str:
    if _CREDENTIALS.search(value) or _OPAQUE.match(value):
        return REDACTED
    try:
        parts = urlsplit(value)
    except ValueError:
        return value
    if not parts.scheme or not parts.netloc:
        return value
    netloc = parts.netloc
    if "@" in netloc:
        netloc = f"{REDACTED}@{netloc.rsplit('@', 1)[1]}"
    query = urlencode(
        [
            (k, REDACTED if _SECRET_NAME.search(k) else v)
            for k, v in parse_qsl(parts.query, keep_blank_values=True)
        ],
        safe="[]",
    )
    return urlunsplit((parts.scheme, netloc, parts.path, query, parts.fragment))


def _clean_args(args: list[Any]) -> list[Any]:
    """Command-line arguments: a secret flag's value, or ``--flag=value``."""
    out: list[Any] = []
    hide_next = False
    for arg in args:
        if hide_next or not isinstance(arg, str):
            out.append(REDACTED if hide_next else redact_config(arg))
            hide_next = False
            continue
        flag, eq, _ = arg.partition("=")
        if arg.startswith("-") and _SECRET_NAME.search(flag):
            out.append(f"{flag}={REDACTED}" if eq else arg)
            hide_next = not eq
        else:
            out.append(_clean_string(arg))
    return out


def redact_config(value: Any, key: Optional[str] = None) -> Any:
    """A copy of a config value with every secret blanked."""
    if isinstance(value, dict):
        out: dict[str, Any] = {}
        for k, v in value.items():
            name = str(k)
            if name.lower() in _SECRET_BLOCKS and isinstance(v, dict):
                out[name] = {
                    str(inner): REDACTED if item not in (None, "") else item
                    for inner, item in v.items()
                }
            elif _SECRET_NAME.search(name) and v not in (None, "", [], {}):
                # A setting about secrets (a boolean, a number) is not one
                out[name] = v if isinstance(v, (bool, int, float)) else REDACTED
            else:
                out[name] = redact_config(v, name)
        return out
    if isinstance(value, list):
        if key == "args":
            return _clean_args(value)
        return [redact_config(item, key) for item in value]
    if isinstance(value, str) and value:
        return _clean_string(value)
    return value
