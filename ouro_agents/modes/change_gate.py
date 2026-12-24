"""Skip an open-ended heartbeat when nothing changed since the last one passed.

A heartbeat with no quest work that looks around and decides to do nothing will
decide the same an hour later if it sees the same things. This compares what it
would see, without calling a model. Quest work and curiosity beats never come
here, and one open-ended beat always runs per day so the agent can still start
something on its own. When a signal can't be read, the heartbeat runs.
"""

from __future__ import annotations

import hashlib
import json
import logging
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any, Optional

from ..tools.workspace_paths import protected_data
from .planning import _parse_iso_datetime

if TYPE_CHECKING:
    from ..agent import OuroAgent

logger = logging.getLogger(__name__)

MAX_QUIET = timedelta(hours=24)
_ACTIVITY_LIMIT = 10


def _state_path(agent: "OuroAgent") -> Path:
    return protected_data(agent.config.agent.workspace) / "heartbeat_pass.json"


def fingerprint(*parts: Any) -> str:
    """Digest of the standing inputs of a heartbeat (policy, tasks, tools)."""
    return hashlib.sha256(
        json.dumps(parts, sort_keys=True, default=str).encode()
    ).hexdigest()


def clear_pass(agent: "OuroAgent") -> None:
    _state_path(agent).unlink(missing_ok=True)


def record_pass(
    agent: "OuroAgent",
    *,
    started_at: datetime,
    inputs: str,
    notification_ids: list[str],
) -> None:
    """Remember what an open-ended heartbeat saw when it chose to do nothing."""
    path = _state_path(agent)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(
            {
                "started_at": started_at.isoformat(),
                "inputs": inputs,
                "notification_ids": sorted(notification_ids),
            }
        )
    )


def _team_changed(agent: "OuroAgent", team_ids: list[str], since: datetime) -> bool:
    """Whether someone else added or edited an asset in a team since *since*."""
    ouro = agent._get_ouro_client()
    own_id = str(agent.own_user_id or "")
    for team_id in team_ids:
        for asset in ouro.teams.activity(team_id, limit=_ACTIVITY_LIMIT):
            if str(asset.user_id) == own_id:
                continue
            for moment in (asset.created_at, asset.last_updated):
                if moment is None:
                    continue
                if moment.tzinfo is None:
                    moment = moment.replace(tzinfo=timezone.utc)
                if moment > since:
                    return True
    return False


def reason_to_run(
    agent: "OuroAgent",
    *,
    inputs: str,
    notification_ids: list[str],
    team_ids: list[str],
    now: Optional[datetime] = None,
) -> Optional[str]:
    """Why this open-ended heartbeat should run, or None to skip it."""
    now = now or datetime.now(timezone.utc)
    try:
        path = _state_path(agent)
        if not path.exists():
            return "the last heartbeat did not pass"
        state = json.loads(path.read_text())
        since = _parse_iso_datetime(state["started_at"])
        if since is None or now - since >= MAX_QUIET:
            return "daily look around"
        if state["inputs"] != inputs:
            return "policy, tasks, decisions or tools changed"
        if set(notification_ids) - set(state["notification_ids"]):
            return "new notifications"
        # Anything the scheduler didn't start: a chat, a comment, a decision.
        for run in agent._run_log.query_runs(since=since.isoformat(), limit=200):
            if (
                run.get("mode") != "dream"
                and not run.get("tick_id")
                and not run.get("parent_run_id")
                and not str(run.get("mode") or "").startswith("subagent:")
            ):
                return "other runs since"
        if _team_changed(agent, team_ids, since):
            return "new team activity"
    except Exception:
        logger.warning("Heartbeat change check failed; running it", exc_info=True)
        return "change check failed"
    return None
