"""Send the agent's own runs to its owner and controllers on Ouro.

Heartbeat, dream and plan runs, and the subagents those start, go to
``POST /agents/runs`` from the run log (``runs.db``) so the people who manage
the agent can see what it did on its own, step by step, on its page. Chat runs
are never sent: those conversations are already on Ouro.

Before anything leaves the machine, every text field is clipped and anything
that looks like a secret is masked: values of secret-named environment
variables, API keys and tokens by their shape, private keys, and
``password=``-style assignments. ``run_log.report_steps: false`` sends only
each run's summary; ``run_log.report_to_ouro: false`` sends nothing.

Sending is best-effort and resumable. Runs Ouro kept are recorded in the run
log and never sent again; anything else is retried at the next check-in.
"""

from __future__ import annotations

import json
import logging
import os
import re
import threading
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

logger = logging.getLogger(__name__)

REPORTED_MODES: tuple[str, ...] = ("heartbeat", "dream", "plan")

_BATCH_RUNS = 25
# Keep each request well under the backend's body limit
_BATCH_BYTES = 3_000_000
_RUN_BYTES = 700_000
# A check-in sends at most this many batches; the rest wait for the next one
_MAX_BATCHES = 8

# What Ouro keeps (see the agent_runs migration)
_TASK_CHARS = 20_000
_RESULT_CHARS = 20_000
_ERROR_CHARS = 8_000
_MAX_STEPS = 150

# Per step field, before the per-run budget squeezes them further
_STEP_CAPS = {
    "thought": 6_000,
    "reasoning": 4_000,
    "observations": 6_000,
    "error": 2_000,
    "args": 3_000,
}

_SUBAGENT_MODE = re.compile(r"^subagent:[a-z0-9_-]{1,40}$")
_MASK = "[redacted]"

# Shapes of credentials worth masking wherever they appear
_SECRET_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?-----END [A-Z ]*PRIVATE KEY-----", re.S),
    re.compile(r"\bouro_sk_[A-Za-z0-9_\-]{16,}"),
    re.compile(r"\bsk-[A-Za-z0-9_\-]{20,}"),  # OpenAI, Anthropic, OpenRouter
    re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{30,}"),
    re.compile(r"\bgithub_pat_[A-Za-z0-9_]{30,}"),
    re.compile(r"\bxox[abposr]-[A-Za-z0-9\-]{10,}"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    re.compile(r"\bAIza[0-9A-Za-z_\-]{35}\b"),
    re.compile(r"\beyJ[A-Za-z0-9_\-]{8,}\.eyJ[A-Za-z0-9_\-]{8,}\.[A-Za-z0-9_\-]{8,}"),  # JWTs
    re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._~+/\-]{16,}=*"),
)
# key=value / "key": "value" where the key names a secret and the value mixes
# letters and digits (so "max_tokens": 4096 stays); keeps the key
_SECRET_ASSIGNMENT = re.compile(
    r"""(?ix)
    (\b[\w.\-]*(?:password|passwd|secret|token|api[_-]?key|access[_-]?key|private[_-]?key|credential)s?\b
     ["']?\s*[:=]\s*["']?)
    ((?=[^\s"',;}{]*[A-Za-z])(?=[^\s"',;}{]*\d)[^\s"',;}{]{8,})
    """
)
_SECRET_ENV_NAME = re.compile(r"(?i)(key|token|secret|password|passwd|credential|auth|dsn)")

_send_lock = threading.Lock()


def _env_secrets() -> list[str]:
    """Values of secret-named environment variables, longest first."""
    values = {
        value
        for name, value in os.environ.items()
        if _SECRET_ENV_NAME.search(name) and value and len(value) >= 12
    }
    return sorted(values, key=len, reverse=True)


def mask_secrets(text: Optional[str], env_secrets: Optional[list[str]] = None) -> Optional[str]:
    """``text`` with anything that looks like a credential replaced."""
    if not text:
        return text
    for value in env_secrets if env_secrets is not None else _env_secrets():
        if value in text:
            text = text.replace(value, _MASK)
    for pattern in _SECRET_PATTERNS:
        text = pattern.sub(_MASK, text)
    return _SECRET_ASSIGNMENT.sub(lambda m: m.group(1) + _MASK, text)


def _clip(text: Any, limit: int) -> Optional[str]:
    if text is None:
        return None
    text = str(text)
    if len(text) <= limit:
        return text
    return text[: max(0, limit - 40)] + f"\n… [{len(text) - limit + 40} more characters]"


def _uuid_or_none(value: Any) -> Optional[str]:
    if not value:
        return None
    try:
        return str(uuid.UUID(str(value)))
    except (ValueError, TypeError):
        return None


def _number(value: Any) -> Optional[float]:
    try:
        return None if value is None else float(value)
    except (TypeError, ValueError):
        return None


def _step(row: dict, caps: dict[str, int], secrets: list[str]) -> dict:
    def text(value: Any, cap: int) -> Optional[str]:
        return mask_secrets(_clip(value, cap), secrets)

    calls: list[dict] = []
    try:
        raw_calls = json.loads(row.get("tool_calls_json") or "[]")
    except (TypeError, ValueError):
        raw_calls = []
    for call in raw_calls if isinstance(raw_calls, list) else []:
        if not isinstance(call, dict):
            continue
        args = call.get("args")
        args_text = args if isinstance(args, str) else json.dumps(args, default=str, ensure_ascii=False)
        calls.append(
            {
                "name": _clip(call.get("name") or "", 120),
                "args": text(args_text, caps["args"]),
            }
        )
    return {
        "n": row.get("step_number"),
        "type": row.get("step_type") or "other",
        "thought": text(row.get("model_output"), caps["thought"]),
        "reasoning": text(row.get("reasoning"), caps["reasoning"]),
        "tool_calls": calls,
        "observations": text(row.get("observations"), caps["observations"]),
        "error": text(row.get("error"), caps["error"]),
        "final": bool(row.get("is_final_answer")),
        "duration_s": _number(row.get("duration_s")),
    }


def _steps(rows: list[dict], secrets: list[str]) -> Optional[list[dict]]:
    """The run's steps, squeezed until they fit the per-run budget."""
    if len(rows) > _MAX_STEPS:
        # Keep how it started and how it ended
        rows = rows[: _MAX_STEPS - 10] + rows[-10:]
    caps = dict(_STEP_CAPS)
    for _ in range(4):
        steps = [_step(row, caps, secrets) for row in rows]
        if len(json.dumps(steps, ensure_ascii=False)) <= _RUN_BYTES:
            return steps
        caps = {key: max(200, value // 2) for key, value in caps.items()}
    return None


def build_run(row: dict, step_rows: list[dict], *, with_steps: bool, secrets: list[str]) -> Optional[dict]:
    """The run as Ouro takes it, or None when it can't be sent."""
    run_id = _uuid_or_none(row.get("run_id"))
    mode = str(row.get("mode") or "").lower()
    parent = _uuid_or_none(row.get("parent_run_id"))
    if run_id is None or not row.get("started_at"):
        return None
    if mode not in REPORTED_MODES and not (_SUBAGENT_MODE.match(mode) and parent):
        return None
    status = row.get("status") if row.get("status") in ("success", "error", "cancelled") else "error"
    error = None
    if row.get("error_type") or row.get("error_message"):
        error = ": ".join(
            str(part) for part in (row.get("error_type"), row.get("error_message")) if part
        )
    run = {
        "run_id": run_id,
        "parent_run_id": parent,
        "tick_id": _uuid_or_none(row.get("tick_id")),
        "mode": mode,
        "status": status,
        "started_at": row.get("started_at"),
        "ended_at": row.get("ended_at") or None,
        "duration_s": _number(row.get("duration_s")),
        "model": _clip(row.get("model") or "", 200) or None,
        "team_id": _uuid_or_none(row.get("team_id")),
        "task": mask_secrets(_clip(row.get("task") or "", _TASK_CHARS), secrets) or "",
        "result": mask_secrets(_clip(row.get("result") or "", _RESULT_CHARS), secrets) or "",
        "error": mask_secrets(_clip(error, _ERROR_CHARS), secrets),
        "num_steps": int(row.get("num_steps") or 0),
        "num_tool_calls": int(row.get("num_tool_calls") or 0),
        "input_tokens": int(row.get("input_tokens") or 0),
        "output_tokens": int(row.get("output_tokens") or 0),
        "cached_input_tokens": int(row.get("cached_input_tokens") or 0),
        "total_tokens": int(row.get("total_tokens") or 0),
        "cost_usd": _number(row.get("cost_usd")),
    }
    if with_steps:
        run["steps"] = _steps(step_rows, secrets)
    return run


def report_runs(agent: Any) -> int:
    """Send runs Ouro doesn't have yet. Returns how many it kept.

    Only for an agent someone operates on Ouro (the last status report was
    kept). Never raises; a run that couldn't be sent is tried again next time.
    """
    config = getattr(getattr(agent, "config", None), "run_log", None)
    store = getattr(agent, "_run_log", None)
    if config is None or store is None or not config.report_to_ouro:
        return 0
    if not getattr(agent, "_ouro_operated", False):
        return 0
    if not _send_lock.acquire(blocking=False):
        return 0  # another check-in is already sending
    try:
        return _report_runs(agent, store, config)
    except Exception:
        logger.debug("Sending runs to Ouro failed", exc_info=True)
        return 0
    finally:
        _send_lock.release()


def _report_runs(agent: Any, store: Any, config: Any) -> int:
    ouro = agent._get_ouro_client()
    if ouro is None:
        return 0
    since = (
        datetime.now(timezone.utc) - timedelta(days=max(0, int(config.report_backfill_days)))
    ).isoformat()
    secrets = _env_secrets()
    kept_total = 0
    for _ in range(_MAX_BATCHES):
        rows = store.runs_for_ouro(modes=REPORTED_MODES, since=since, limit=_BATCH_RUNS)
        if not rows:
            break
        batch: list[dict] = []
        local_ids: dict[str, str] = {}  # as sent -> as the run log has it
        size = 0
        unsendable: list[str] = []
        for row in rows:
            steps = store.get_run_steps(row["run_id"]) if config.report_steps else []
            run = build_run(row, steps, with_steps=config.report_steps, secrets=secrets)
            if run is None:
                unsendable.append(row["run_id"])
                continue
            run_size = len(json.dumps(run, ensure_ascii=False, default=str))
            if batch and size + run_size > _BATCH_BYTES:
                break
            batch.append(run)
            local_ids[run["run_id"]] = row["run_id"]
            size += run_size
        store.mark_sent_to_ouro(unsendable, outcome="skipped")
        if not batch:
            if unsendable:
                continue
            break
        kept = _post(ouro, batch)
        if kept is None:
            break  # Ouro unreachable or refused; try again next check-in
        store.mark_sent_to_ouro([local_ids[run_id] for run_id in kept])
        kept_total += len(kept)
        if len(kept) < len(batch):
            # Ouro stopped taking them (no longer operated): stop for now
            break
    if kept_total:
        logger.info("Sent %d run(s) to Ouro", kept_total)
    return kept_total


def _post(ouro: Any, batch: list[dict]) -> Optional[list[str]]:
    try:
        response = ouro.client.post("/agents/runs", json={"runs": batch})
        body = response.json() if response.is_success else None
    except Exception as exc:
        logger.debug("Sending runs to Ouro failed: %s", exc)
        return None
    if not isinstance(body, dict) or body.get("error"):
        logger.debug("Ouro refused the runs (%s)", getattr(response, "status_code", "?"))
        return None
    kept = (body.get("data") or {}).get("kept")
    if not isinstance(kept, list):
        return None
    # The run log keeps the ids as the agent wrote them
    sent = {run["run_id"]: run for run in batch}
    return [run_id for run_id in (str(k) for k in kept) if run_id in sent]
