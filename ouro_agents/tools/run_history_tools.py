"""Agent-facing tools for querying its own run history (episodic memory).

These read the SQLite run log (``runs.db``) so the agent can answer questions
like "have I done this before?", "what did my last heartbeat do?", or "did I
just fail at this?" from what *actually* happened — distinct from curated
vector memory (facts) and conversation history (continuity).

Privacy: queries are scoped to the current run's context. The configured
``run_log.agent_default_scope`` sets the default breadth and, unless the run
passes a wider ``max_scope``, the maximum too; the agent may narrow it per call
but never widen beyond the maximum. A run driven by one of the agent's
controllers gets ``max_scope="all"``: they already see every run on Ouro.
"""

from __future__ import annotations

import json
from typing import Optional

from smolagents import tool

from ..constants import clip_text
from ..run_log import RunLogStore

# Breadth ordering: a larger rank sees more history.
_SCOPE_RANK = {"conversation": 0, "team": 1, "all": 2}
_RANK_SCOPE = {v: k for k, v in _SCOPE_RANK.items()}


def _preview(value: Optional[str], n: int = 160) -> str:
    return clip_text(value, n)


def make_run_history_tools(
    store: RunLogStore,
    *,
    current_run_id: Optional[str],
    team_id: Optional[str],
    conversation_id: Optional[str],
    default_scope: str = "team",
    max_scope: Optional[str] = None,
    max_results: int = 10,
    max_detail_chars: int = 6000,
) -> list:
    """Build the ``recall_runs`` and ``get_run_detail`` tools for one run."""

    default = _SCOPE_RANK.get(default_scope, 1)
    # The widest the agent may ask for; never narrower than the default
    ceiling = max(default, _SCOPE_RANK.get(max_scope or "", default))

    def _effective_rank(requested: Optional[str]) -> int:
        req = _SCOPE_RANK.get(requested or "", default)
        # The agent may narrow, never widen past the ceiling.
        return min(req, ceiling)

    def _scope_kwargs(rank: int) -> dict:
        if rank >= _SCOPE_RANK["all"]:
            return {}
        if rank == _SCOPE_RANK["conversation"] and conversation_id:
            return {"conversation_id": conversation_id}
        # team scope (or conversation scope with no conversation): own team + shared
        return {"team_id": team_id, "include_shared_team": True}

    def _visible(run: dict) -> bool:
        """Whether a specific run is within the agent's allowed breadth."""
        if ceiling >= _SCOPE_RANK["all"]:
            return True
        run_team = run.get("team_id")
        return run_team is None or run_team == team_id

    @tool
    def recall_runs(
        query: Optional[str] = None,
        mode: Optional[str] = None,
        status: Optional[str] = None,
        scope: Optional[str] = None,
        limit: Optional[int] = None,
    ) -> str:
        """Search your own past runs (your episodic history) for compact summaries.

        Use this to check whether you have handled something before, review what
        a recent heartbeat or task did, or find runs that failed. Returns a JSON
        list of run summaries (newest first); call `get_run_detail` with a
        `run_id` for an outline of its steps, then chosen steps in full.

        Args:
            query: Optional text to match against past tasks and results.
            mode: Optional filter — chat, autonomous, heartbeat, plan, review, or subagent:<name>.
            status: Optional filter — success, error, or cancelled.
            scope: How far to look: "conversation" (this thread), "team" (this team + shared), or "all". Defaults to the configured scope; a wider scope than you're allowed falls back to the widest you are. The result says which scope was used.
            limit: Max results (default configured).
        """
        try:
            rank = _effective_rank(scope)
            n = min(int(limit), 50) if limit else max_results
            rows = store.query_runs(
                grep=query or None,
                mode=mode or None,
                status=status or None,
                exclude_run_id=current_run_id,
                limit=n,
                **_scope_kwargs(rank),
            )
            out = []
            for r in rows:
                tools_used = []
                for step in store.get_run_steps(r["run_id"]):
                    if step.get("tool_calls_json"):
                        try:
                            tools_used.extend(
                                tc.get("name")
                                for tc in json.loads(step["tool_calls_json"])
                            )
                        except Exception:
                            pass
                out.append(
                    {
                        "run_id": r["run_id"],
                        "when": r.get("started_at"),
                        "mode": r.get("mode"),
                        "status": r.get("status"),
                        "duration_s": r.get("duration_s"),
                        "total_tokens": r.get("total_tokens"),
                        "cost_usd": r.get("cost_usd"),
                        "task": _preview(r.get("task")),
                        "result": _preview(r.get("result")),
                        "num_steps": r.get("num_steps"),
                        "tools_used": sorted(set(t for t in tools_used if t)),
                    }
                )
            return json.dumps(
                {"scope": _RANK_SCOPE[rank], "count": len(out), "runs": out}
            )
        except Exception as e:
            return json.dumps({"error": f"recall_runs failed: {e}"})

    def _calls(step: dict) -> list[dict]:
        try:
            calls = json.loads(step.get("tool_calls_json") or "[]")
        except Exception:
            return []
        return [c for c in calls if isinstance(c, dict)]

    def _args(call: dict, n: int) -> str:
        args = call.get("args", call.get("arguments"))
        if args in (None, "", {}):
            return ""
        text = args if isinstance(args, str) else json.dumps(args, ensure_ascii=False)
        return clip_text(text, n)

    def _outline(step: dict) -> dict:
        """One step in a line or two: what it said, called and hit."""
        line: dict = {"step": step.get("step_number"), "type": step.get("step_type")}
        said = _preview(step.get("model_output"), 200)
        if said:
            line["said"] = said
        calls = _calls(step)
        if calls:
            line["called"] = [
                f"{c.get('name')}({_args(c, 100)})" for c in calls[:4]
            ] + ([f"+{len(calls) - 4} more"] if len(calls) > 4 else [])
        if step.get("observations"):
            line["result_chars"] = len(step["observations"])
        if step.get("error"):
            line["error"] = _preview(step["error"], 240)
        return line

    def _full(step: dict, budget: int) -> dict:
        """One step in full, each field clipped to share ``budget``."""
        part = max(budget // 3, 200)
        out: dict = {"step": step.get("step_number"), "type": step.get("step_type")}
        for key, value in (
            ("model_output", step.get("model_output")),
            ("reasoning", step.get("reasoning")),
            ("observations", step.get("observations")),
            ("error", step.get("error")),
        ):
            if value:
                out[key] = clip_text(value, part, flatten=False)
        calls = _calls(step)
        if calls:
            out["tool_calls"] = [
                {"name": c.get("name"), "args": _args(c, part // max(len(calls), 1))}
                for c in calls
            ]
        return out

    def _parse_steps(spec: str) -> set[int]:
        wanted: set[int] = set()
        for chunk in str(spec).replace(" ", "").split(","):
            if not chunk:
                continue
            lo, _, hi = chunk.partition("-")
            a, b = int(lo), int(hi or lo)
            wanted.update(range(min(a, b), max(a, b) + 1))
        return wanted

    @tool
    def get_run_detail(run_id: str, steps: Optional[str] = None) -> str:
        """Look at one past run by its `run_id`: an outline, or chosen steps in full.

        Without `steps` you get the run's task, result and usage, and an
        outline of every step: what you said, the tools you called (arguments
        clipped), how long each result was, and any error. To read steps in
        full, call again with `steps`, e.g. "9" or "9-12" or "3,9-11". Long
        text is clipped either way.

        Args:
            run_id: The id of the run to inspect (from `recall_runs`, or one you were given).
            steps: Optional step numbers to show in full: "9", "9-12" or "3,9-11".
        """
        try:
            run = store.get_run(run_id)
            if run is None:
                return json.dumps({"error": f"No run found for '{run_id}'."})
            if not _visible(run):
                return json.dumps(
                    {"error": "That run is outside your accessible history scope."}
                )
            all_steps = store.get_run_steps(run_id)
            out: dict = {
                "run_id": run["run_id"],
                "when": run.get("started_at"),
                "mode": run.get("mode"),
                "status": run.get("status"),
                "duration_s": run.get("duration_s"),
                "model": run.get("model"),
                "total_tokens": run.get("total_tokens"),
                "cost_usd": run.get("cost_usd"),
                "num_steps": len(all_steps),
            }
            if steps:
                try:
                    wanted = _parse_steps(steps)
                except ValueError:
                    return json.dumps(
                        {"error": f"Couldn't read steps '{steps}': use e.g. \"9\" or \"9-12\"."}
                    )
                chosen = [s for s in all_steps if s.get("step_number") in wanted]
                if not chosen:
                    return json.dumps(
                        {"error": f"No steps {steps} in this run; it has {len(all_steps)}."}
                    )
                per_step = max(max_detail_chars // len(chosen), 600)
                out["steps"] = [_full(s, per_step) for s in chosen]
                return json.dumps(out, ensure_ascii=False)
            out["task"] = clip_text(run.get("task"), 1500, flatten=False)
            out["result"] = clip_text(run.get("result"), 1500, flatten=False)
            if run.get("error_message"):
                out["error"] = clip_text(run["error_message"], 600)
            out["outline"] = [_outline(s) for s in all_steps]
            out["next"] = (
                'Call get_run_detail again with steps="N" or "N-M" to read steps in full.'
            )
            return json.dumps(out, ensure_ascii=False)
        except Exception as e:
            return json.dumps({"error": f"get_run_detail failed: {e}"})

    return [recall_runs, get_run_detail]
