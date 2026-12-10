"""Send the agent's own runs to its owner and controllers on Ouro.

Heartbeat, dream and plan runs, and the subagents those start, go to
``POST /agents/runs`` from the run log (``runs.db``) so the people who manage
the agent can see what it did on its own, step by step. Chat runs are never
sent: those conversations are already on Ouro. Every text field is clipped and
masked (see ``redact``) before it leaves the machine.

``run_log.report_to_ouro`` picks how much: ``live`` (the default) also sends a
top-level run while it runs, ``steps`` sends finished runs with their steps,
``summary`` sends each finished run's summary only, ``off`` sends nothing.

Sending is best-effort and resumable: runs Ouro kept are recorded in the run
log and never sent again; anything else is retried at the next check-in. A
reported run is also sent the moment it finishes (:class:`RunSender`).
"""

from __future__ import annotations

import json
import logging
import re
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

from .ouro_control import call
from .redact import env_secrets, mask_text

logger = logging.getLogger(__name__)

REPORTED_MODES: tuple[str, ...] = ("heartbeat", "dream", "plan")

_BATCH_RUNS = 25
# Keep each request well under the backend's body limit
_BATCH_BYTES = 3_000_000
_RUN_BYTES = 700_000
# A check-in sends at most this many batches; the rest wait for the next one
_MAX_BATCHES = 8
# How far back to send runs the first time (the rest stay local)
_BACKFILL_DAYS = 14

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

# Live runs: steps go out at most this often, a keepalive when nothing else has
_LIVE_MIN_INTERVAL_S = 2.5
_LIVE_KEEPALIVE_S = 60.0
_LIVE_BATCH_BYTES = 1_500_000

_SUBAGENT_MODE = re.compile(r"^subagent:[a-z0-9_-]{1,40}$")
_send_lock = threading.Lock()


def _clip(text: Any, limit: int) -> Optional[str]:
    if text is None:
        return None
    text = str(text)
    if len(text) <= limit:
        return text
    return (
        text[: max(0, limit - 40)] + f"\n… [{len(text) - limit + 40} more characters]"
    )


def _uuid(value: Any) -> Optional[str]:
    try:
        return str(uuid.UUID(str(value))) if value else None
    except (ValueError, TypeError):
        return None


def _number(value: Any) -> Optional[float]:
    try:
        return None if value is None else float(value)
    except (TypeError, ValueError):
        return None


def _size(value: Any) -> int:
    return len(json.dumps(value, ensure_ascii=False, default=str))


def _is_reported(mode: Any, parent: Any) -> bool:
    mode = str(mode or "").lower()
    return bool(_SUBAGENT_MODE.match(mode)) if parent else mode in REPORTED_MODES


# -- Building runs -------------------------------------------------------------


def _step(step: dict, caps: dict[str, int], secrets: list[str]) -> dict:
    """A step (a RunStepRecord's fields) as Ouro takes it."""

    def text(value: Any, cap: int) -> Optional[str]:
        return mask_text(_clip(value, cap), secrets)

    calls = [
        {
            "name": _clip(call.get("name") or "", 120),
            "args": text(
                a
                if isinstance(a := call.get("args"), str)
                else json.dumps(a, default=str, ensure_ascii=False),
                caps["args"],
            ),
        }
        for call in step.get("tool_calls") or []
        if isinstance(call, dict)
    ]
    return {
        "n": step.get("step_number"),
        "type": step.get("step_type") or "other",
        "thought": text(step.get("model_output"), caps["thought"]),
        "reasoning": text(step.get("reasoning"), caps["reasoning"]),
        "tool_calls": calls,
        "observations": text(step.get("observations"), caps["observations"]),
        "error": text(step.get("error"), caps["error"]),
        "final": bool(step.get("is_final_answer")),
        "duration_s": _number(step.get("duration_s")),
    }


def _row_step(row: dict) -> dict:
    """A run_steps row with its tool calls parsed, like a RunStepRecord."""
    try:
        calls = json.loads(row.get("tool_calls_json") or "[]")
    except (TypeError, ValueError):
        calls = []
    return {**row, "tool_calls": calls if isinstance(calls, list) else []}


def _steps(steps: list[dict], secrets: list[str]) -> Optional[list[dict]]:
    """The run's steps, squeezed until they fit the per-run budget."""
    if len(steps) > _MAX_STEPS:
        # Keep how it started and how it ended
        steps = steps[: _MAX_STEPS - 10] + steps[-10:]
    caps = dict(_STEP_CAPS)
    for _ in range(4):
        out = [_step(step, caps, secrets) for step in steps]
        if _size(out) <= _RUN_BYTES:
            return out
        caps = {key: max(200, value // 2) for key, value in caps.items()}
    return None


def _summary(row: dict, secrets: list[str]) -> dict:
    """A run's summary (a runs row or a RunRecord's fields) as Ouro takes it."""
    status = row.get("status")
    error = ": ".join(
        str(p) for p in (row.get("error_type"), row.get("error_message")) if p
    )
    return {
        "run_id": _uuid(row.get("run_id")),
        "parent_run_id": _uuid(row.get("parent_run_id")),
        "tick_id": _uuid(row.get("tick_id")),
        "mode": str(row.get("mode") or "").lower(),
        "status": status
        if status in ("running", "success", "error", "cancelled")
        else "error",
        "started_at": row.get("started_at"),
        "ended_at": row.get("ended_at") or None,
        "duration_s": _number(row.get("duration_s")),
        "model": _clip(row.get("model") or "", 200) or None,
        "team_id": _uuid(row.get("team_id")),
        "task": mask_text(_clip(row.get("task") or "", _TASK_CHARS), secrets) or "",
        "result": mask_text(_clip(row.get("result") or "", _RESULT_CHARS), secrets)
        or "",
        "error": mask_text(_clip(error or None, _ERROR_CHARS), secrets),
        **{
            key: int(row.get(key) or 0)
            for key in (
                "num_steps",
                "num_tool_calls",
                "input_tokens",
                "output_tokens",
                "cached_input_tokens",
                "total_tokens",
            )
        },
        "cost_usd": _number(row.get("cost_usd")),
    }


def build_run(
    row: dict, step_rows: list[dict], *, with_steps: bool, secrets: list[str]
) -> Optional[dict]:
    """A finished run as Ouro takes it, or None when it can't be sent."""
    if _uuid(row.get("run_id")) is None or not row.get("started_at"):
        return None
    if not _is_reported(row.get("mode"), _uuid(row.get("parent_run_id"))):
        return None
    run = _summary(row, secrets)
    if with_steps:
        run["steps"] = _steps([_row_step(r) for r in step_rows], secrets)
    return run


def _post(agent: Any, runs: list[dict]) -> dict[str, dict]:
    """Send runs; Ouro's answer for each run it kept, by run id."""
    data = call(agent._get_ouro_client(), "/agents/runs", {"runs": runs})
    entries = data.get("runs") if isinstance(data, dict) else None
    return {str(e.get("run_id")): e for e in entries or [] if isinstance(e, dict)}


# -- Finished runs -------------------------------------------------------------


def report_runs(agent: Any, *, wait: bool = False) -> int:
    """Send finished runs Ouro doesn't have yet. Returns how many it kept.

    Only for an agent someone operates on Ouro. Never raises; a run that
    couldn't be sent is tried again next time. ``wait`` waits for a send
    already under way instead of leaving it at that.
    """
    level = agent.config.run_log.report_to_ouro
    if level == "off" or not agent.control.operated:
        return 0
    if not (
        _send_lock.acquire(timeout=60) if wait else _send_lock.acquire(blocking=False)
    ):
        return 0  # another check-in is already sending
    try:
        return _report_runs(agent, with_steps=level != "summary")
    except Exception as exc:
        logger.debug("Sending runs to Ouro failed: %s", exc, exc_info=True)
        return 0
    finally:
        _send_lock.release()


def _report_runs(agent: Any, *, with_steps: bool) -> int:
    store = agent._run_log
    since = (datetime.now(timezone.utc) - timedelta(days=_BACKFILL_DAYS)).isoformat()
    secrets = env_secrets()
    kept_total = 0
    for _ in range(_MAX_BATCHES):
        rows = store.runs_for_ouro(modes=REPORTED_MODES, since=since, limit=_BATCH_RUNS)
        if not rows:
            break
        batch: list[dict] = []
        local_ids: dict[str, str] = {}  # as sent -> as the run log has it
        unsendable: list[str] = []
        size = 0
        for row in rows:
            steps = store.get_run_steps(row["run_id"]) if with_steps else []
            run = build_run(row, steps, with_steps=with_steps, secrets=secrets)
            if run is None:
                unsendable.append(row["run_id"])
                continue
            size += _size(run)
            if batch and size > _BATCH_BYTES:
                break
            batch.append(run)
            local_ids[run["run_id"]] = row["run_id"]
        store.mark_sent_to_ouro(unsendable, outcome="skipped")
        if not batch:
            if unsendable:
                continue
            break
        kept = [
            local_ids[run_id] for run_id in _post(agent, batch) if run_id in local_ids
        ]
        store.mark_sent_to_ouro(kept)
        kept_total += len(kept)
        if len(kept) < len(batch):
            break  # Ouro stopped taking them (no longer operated): stop for now
    if kept_total:
        logger.info("Sent %d run(s) to Ouro", kept_total)
    return kept_total


# -- Controller decisions ------------------------------------------------------

_DECISION_BATCH = 50
_DECISION_STATUSES = frozenset(
    {"waiting", "answered", "resuming", "completed", "failed", "cancelled", "resume_failed"}
)
_DECISION_CAPS = {
    "question": 4_000,
    "context": 4_000,
    "recommendation": 2_000,
    "proposed_action": 2_000,
    "answer": 8_000,
    "result": 8_000,
    "error": 2_000,
}


def build_decision(row: dict, secrets: list[str]) -> Optional[dict]:
    """A controller question (a ``controller_questions`` row) as Ouro takes
    it, or None when it can't be sent."""
    question_id = _uuid(row.get("question_id"))
    status = row.get("status")
    if question_id is None or status not in _DECISION_STATUSES:
        return None
    text = {
        key: mask_text(_clip(row.get(key) or None, cap), secrets)
        for key, cap in _DECISION_CAPS.items()
    }
    if not text["question"]:
        return None
    return {
        "question_id": question_id,
        "origin_run_id": _uuid(row.get("origin_run_id")),
        "origin_mode": str(row.get("origin_mode") or "").lower() or None,
        "resume_run_id": _uuid(row.get("resume_run_id")),
        "team_id": _uuid(row.get("team_id")),
        "controller_user_id": _uuid(row.get("controller_user_id")),
        "conversation_id": _uuid(row.get("conversation_id")),
        **text,
        "options": [
            mask_text(_clip(str(option), 500), secrets)
            for option in (row.get("options") or [])[:20]
            if str(option).strip()
        ],
        "status": status,
        "created_at": row.get("created_at"),
        "answered_at": row.get("answered_at") or None,
        "updated_at": row.get("updated_at"),
    }


_decision_lock = threading.Lock()


def report_decisions_soon(agent: Any) -> None:
    """Send changed controller questions now, in the background, so the
    agent's page shows a question the moment it's asked or answered rather
    than at the next check-in."""
    threading.Thread(
        target=report_decisions, args=(agent,), name="send-decisions", daemon=True
    ).start()


def report_decisions(agent: Any) -> int:
    """Send the questions the agent put to its controllers (``ask_controller``)
    that Ouro lacks or has an older change of. Returns how many it kept.

    Every question goes, whichever run asked it: the controllers already have
    it in their conversation with the agent, and only they read it on Ouro.
    Never raises; what couldn't be sent is tried again next time.
    """
    if agent.config.run_log.report_to_ouro == "off" or not agent.control.operated:
        return 0
    # One send at a time; a change made meanwhile goes with the next one
    if not _decision_lock.acquire(timeout=30):
        return 0
    try:
        return _report_decisions(agent)
    except Exception as exc:
        logger.debug("Sending decisions to Ouro failed: %s", exc, exc_info=True)
        return 0
    finally:
        _decision_lock.release()


def _report_decisions(agent: Any) -> int:
    store = agent._run_log
    secrets = env_secrets()
    kept_total = 0
    for _ in range(_MAX_BATCHES):
        rows = store.controller_questions_for_ouro(limit=_DECISION_BATCH)
        if not rows:
            break
        batch: list[dict] = []
        version: dict[str, str] = {}  # as sent -> updated_at
        local_ids: dict[str, str] = {}  # as sent -> as the run log has it
        unsendable: dict[str, str] = {}
        for row in rows:
            decision = build_decision(row, secrets)
            if decision is None:
                unsendable[row["question_id"]] = row["updated_at"]
                continue
            batch.append(decision)
            version[decision["question_id"]] = row["updated_at"]
            local_ids[decision["question_id"]] = row["question_id"]
        store.mark_decisions_sent(unsendable)
        if not batch:
            if unsendable:
                continue
            break
        data = call(agent._get_ouro_client(), "/agents/decisions", {"decisions": batch})
        ids = data.get("decisions") if isinstance(data, dict) else None
        kept = {
            local_ids[str(qid)]: version[str(qid)]
            for qid in ids or []
            if str(qid) in local_ids
        }
        store.mark_decisions_sent(kept)
        kept_total += len(kept)
        if len(kept) < len(batch):
            break  # Ouro stopped taking them (no longer operated): stop for now
    if kept_total:
        logger.info("Sent %d controller decision(s) to Ouro", kept_total)
    return kept_total


# -- Runs as they run ----------------------------------------------------------


class RunSender:
    """Sends one heartbeat, dream or plan to Ouro: live while it runs (at the
    ``live`` level), and the finished run the moment it ends.

    :meth:`step_callback` goes in the run's smolagents ``step_callbacks``; it
    only snapshots the steps, and a background thread does the sending, so the
    run never waits on Ouro. :meth:`finish` hands the finished run over.
    """

    @classmethod
    def start(cls, agent: Any, record: Any) -> Optional["RunSender"]:
        """A sender for ``record``, or None when this run isn't sent."""
        level = agent.config.run_log.report_to_ouro
        if level == "off" or not agent.control.operated or record.parent_run_id:
            return None
        if not _is_reported(record.mode, None) or _uuid(record.run_id) is None:
            return None
        sender = cls(agent, record, live=level == "live")
        sender._thread.start()
        return sender

    def __init__(self, agent: Any, record: Any, *, live: bool) -> None:
        self._agent = agent
        self._record = record
        self._live = live
        self._secrets = env_secrets()
        self._lock = threading.Lock()
        self._wake = threading.Event()
        self._done = threading.Event()
        self._steps: list[dict] = []
        self._sent = 0  # steps Ouro has
        self._full = False
        self._wake.set()  # show the run as running right away
        self._thread = threading.Thread(
            target=self._loop, name=f"send-run-{record.run_id}", daemon=True
        )

    def step_callback(self, memory_step: Any, agent: Any = None) -> None:
        """smolagents calls this as each step finishes, before adding it to
        memory; snapshot the steps so far including this one."""
        if not self._live or agent is None or self._done.is_set():
            return
        try:
            from types import SimpleNamespace

            from smolagents.memory import FinalAnswerStep

            from .run_log import capture_run_steps

            steps = list(getattr(agent.memory, "steps", []) or [])
            if not isinstance(memory_step, FinalAnswerStep) and not any(
                s is memory_step for s in steps
            ):
                steps.append(memory_step)
            records = capture_run_steps(
                SimpleNamespace(memory=SimpleNamespace(steps=steps)),
                self._agent.config.run_log,
            )
            with self._lock:
                self._steps = [vars(record) for record in records]
            self._wake.set()
        except Exception:
            logger.debug("Live run snapshot failed", exc_info=True)

    def finish(self) -> None:
        """The run ended and is in the run log: send it now, in the background."""
        self._done.set()
        self._wake.set()

    def _loop(self) -> None:
        last = 0.0
        while self._live and not self._done.is_set():
            self._wake.wait(timeout=_LIVE_KEEPALIVE_S)
            pause = _LIVE_MIN_INTERVAL_S - (time.monotonic() - last)
            if self._done.is_set() or (pause > 0 and self._done.wait(pause)):
                break
            self._wake.clear()
            last = time.monotonic()
            try:
                if not self._send():
                    break
            except Exception as exc:
                logger.debug("Sending a live run to Ouro failed: %s", exc)
        self._done.wait()
        # Replaces what was sent live
        report_runs(self._agent, wait=True)

    def _send(self) -> bool:
        """One update while the run runs. False once Ouro no longer follows it."""
        with self._lock:
            steps = list(self._steps)
        batch: list[dict] = []
        size = 0
        for step in [] if self._full else steps[self._sent :]:
            out = _step(step, _STEP_CAPS, self._secrets)
            size += _size(out)
            if batch and size > _LIVE_BATCH_BYTES:
                break
            batch.append(out)
        actions = [s for s in steps if s.get("step_type") in ("action", "final")]
        row = {
            **vars(self._record),
            "status": "running",
            "num_steps": len(actions),
            "num_tool_calls": sum(len(s.get("tool_calls") or []) for s in actions),
        }
        run = {
            **_summary(row, self._secrets),
            "step_offset": self._sent,
            "steps": batch,
        }
        entry = _post(self._agent, [run]).get(run["run_id"])
        if not entry or not entry.get("live"):
            return False
        self._sent = int(entry.get("steps") or 0)
        self._full = bool(entry.get("full"))
        if not self._full and self._sent < len(steps):
            self._wake.set()  # more to send
        return True
