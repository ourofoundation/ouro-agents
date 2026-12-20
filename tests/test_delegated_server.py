import asyncio
from unittest.mock import AsyncMock

import httpx
import pytest

from ouro_agents.delegated import server


def body():
    return {
        "profile": "search",
        "model": "test",
        "model_token": "ouro_model_turn_sample",
        "mcp_token": "ouro_mcp_turn_sample",
        "context": {
            "history": [{"role": "user", "content": "private-question"}],
            "tools": [],
        },
    }


def test_requires_run_secret_and_rejects_extra_credentials(monkeypatch):
    execute = AsyncMock(return_value="Done")
    monkeypatch.setattr(server, "_execute", execute)

    async def check():
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=server.app), base_url="http://test"
        ) as client:
            monkeypatch.delenv("OURO_SEARCH_RUN_SECRET", raising=False)
            assert (await client.post("/run/delegated", json=body())).status_code == 403
            monkeypatch.setenv("OURO_SEARCH_RUN_SECRET", "control")
            assert (await client.post("/run/delegated", json=body())).status_code == 403
            client.headers["x-ouro-run-secret"] = "control"
            for change in (
                {"access_token": "private-value"},
                {"model_token": "ouro_mcp_turn_sample"},
                {"profile": "other"},
                {"url": "https://example.test"},
            ):
                response = await client.post(
                    "/run/delegated", json={**body(), **change}
                )
                assert response.status_code == 400
                assert "private" not in response.text
            execute.assert_not_called()
            response = await client.post("/run/delegated", json=body())
            assert response.json() == {"result": "Done"}
            assert execute.call_args.args[1].cancelled
            execute.side_effect = RuntimeError("private-value")
            response = await client.post("/run/delegated", json=body())
            assert response.status_code == 502
            assert "private" not in response.text

    asyncio.run(check())


def test_disconnect_cancels_worker_and_releases_slot(monkeypatch):
    async def check():
        started = asyncio.Event()
        stopped = asyncio.Event()

        async def execute(run, token, soul, workspace):
            started.set()
            try:
                await asyncio.Event().wait()
            finally:
                assert token.cancelled
                stopped.set()

        monkeypatch.setenv("OURO_SEARCH_RUN_SECRET", "control")
        monkeypatch.setattr(server, "_execute", execute)
        app = server.create_app("search")
        app.state.slots = asyncio.Semaphore(1)
        request = AsyncMock()
        request.app = app
        request.headers = {"x-ouro-run-secret": "control"}
        request.body.return_value = (
            server.DelegatedRun.model_validate(body()).model_dump_json().encode()
        )

        async def disconnected():
            await asyncio.wait_for(started.wait(), timeout=1)
            return True

        request.is_disconnected = disconnected
        with pytest.raises(server.HTTPException) as exc:
            await server.delegated_run(request)
        assert exc.value.status_code == 499
        assert stopped.is_set()
        assert not app.state.slots.locked()

    asyncio.run(check())


def test_public_intro_is_optional_and_separate_from_instructions():
    from pydantic import ValidationError

    from ouro_agents.config import ServerConfig

    intro = {"title": "Explore", "description": "Find data", "starters": ["Find iron"]}
    config = ServerConfig(delegated_role="search", chat_intro=intro)

    async def check():
        for value in (None, config.chat_intro):
            app = server.create_app("search", "private instructions", chat_intro=value)
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://test"
            ) as client:
                response = await client.get("/chat-intro")
                assert response.json() == {
                    "role": "search",
                    "chat_intro": intro if value else None,
                }

    asyncio.run(check())
    for change in ({"title": " "}, {"starters": ["a"] * 5}, {"secret": "private"}):
        with pytest.raises(ValidationError):
            ServerConfig(chat_intro={**intro, **change})
