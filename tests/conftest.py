"""Shared fakes for the Ouro control plane (check-in, runs)."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable

import pytest


class FakeResponse:
    def __init__(self, status: int, body: Any):
        self.status_code = status
        self.is_success = status < 400
        self._body = body

    def json(self) -> Any:
        return self._body


class FakeOuro:
    """Stands in for the SDK client: records each POST and answers by path.

    ``answers`` maps a path to its ``data``, or to a function of the request
    body that returns it. ``fail`` makes every call fail: an exception is
    raised, a status code is answered with an error.
    """

    def __init__(self, answers: dict[str, Any] | None = None, fail: Any = None):
        self.answers = dict(answers or {})
        self.fail = fail
        self.posts: list[tuple[str, dict]] = []
        self.client = self

    def post(self, path: str, json: dict) -> FakeResponse:  # noqa: A002 - mirrors httpx
        self.posts.append((path, json))
        if isinstance(self.fail, Exception):
            raise self.fail
        if self.fail:
            return FakeResponse(self.fail, {"data": None, "error": {"message": "no"}})
        answer = self.answers[path]
        data = answer(json) if callable(answer) else answer
        return FakeResponse(200, {"data": data, "error": None})

    def sent(self, path: str) -> list[dict]:
        return [body for p, body in self.posts if p == path]


def check_in_answer(**data: Any) -> dict[str, Any]:
    """An answer from POST /agents/check-in for an operated agent."""
    return {
        "kept": True,
        "config_version": None,
        "settings": {},
        "roles": {"controllers": [], "trusted": []},
        "documents": [],
        **data,
    }


class FakeAgent:
    """Just enough of OuroAgent for OuroControl, the status report and runs."""

    def __init__(self, config: Any, ouro: FakeOuro | None):
        from ouro_agents.ouro_control import OuroControl
        from ouro_agents.run_log import RunLogStore

        self.config = config
        self.ouro = ouro
        self.changes: list[set[str]] = []
        self.on_change: Callable[[set[str]], None] | None = None
        self.scheduler = SimpleNamespace(
            _scheduler=SimpleNamespace(running=False, get_jobs=lambda: []),
            list_tasks=lambda: [],
        )
        self._run_log = RunLogStore(Path(config.agent.workspace) / "runs.db")
        self.control = OuroControl(self)

    def _get_ouro_client(self) -> FakeOuro | None:
        return self.ouro

    def _on_ouro_change(self, changed: set[str]) -> None:
        if self.on_change:
            self.on_change(changed)
        self.changes.append(set(changed))

    def _retry_servers(self) -> None:
        pass

    def server_state(self) -> dict[str, dict]:
        """As the real agent reports them, with nothing connected."""
        return {
            name: {
                "connected": False,
                "tools": 0,
                "error": None,
            }
            for name, spec in self.control.tool_servers().items()
        }


def agent_config(workspace: Path, **overrides: Any):
    from ouro_agents.config import OuroAgentsConfig

    data: dict[str, Any] = {
        "agent": {"name": "test", "workspace": workspace},
        "models": {"strong": {"id": "a/strong"}, "light": {"id": "a/light"}},
        "heartbeat": {
            "enabled": True,
            "every": "30m",
            "active_hours": {"start": "08:00", "end": "22:00", "timezone": "UTC"},
        },
        "dream": {"enabled": True, "every": "12h", "at": "03:00"},
        "planning": {"model": "a/pinned"},
        "mcp_servers": [
            {
                "name": "ouro",
                "transport": "stdio",
                "description": "The Ouro platform",
                "command": "ouro-mcp",
                "env": {"OURO_API_KEY": "sk-secret-0123456789abcdef"},
            },
            {
                "name": "resend",
                "transport": "stdio",
                "description": "Email",
                "command": "resend-mcp",
            },
        ],
        "memory": {"embedder": "test-embedder"},
        **overrides,
    }
    return OuroAgentsConfig.model_validate(_hydrated(data))


def _hydrated(data: dict[str, Any]) -> dict[str, Any]:
    from ouro_agents.config import _hydrate_from_model_tiers

    _hydrate_from_model_tiers(data)
    return data


@pytest.fixture
def make_agent(tmp_path: Path):
    """``make_agent(answers=..., **config overrides)`` → (FakeAgent, FakeOuro)."""

    def make(answers: Any = None, fail: Any = None, **overrides: Any):
        ouro = FakeOuro(
            {
                "/agents/check-in": answers or check_in_answer(),
                "/agents/runs": {"runs": []},
            },
            fail,
        )
        return FakeAgent(agent_config(tmp_path, **overrides), ouro), ouro

    return make
