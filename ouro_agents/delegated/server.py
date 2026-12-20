"""Authenticated stateless runs with turn-specific MCP and model credentials."""

from __future__ import annotations

import asyncio
import json
import os
import secrets
from concurrent.futures import TimeoutError as FutureTimeout
from contextlib import AsyncExitStack
from threading import Lock

import httpx
from fastapi import APIRouter, FastAPI, HTTPException, Request
from mcp import ClientSession
from mcp.types import TextContent
from pydantic import Field, ValidationError

from ..cancellation import RunCancellationToken, RunCancelled
from ..config import ChatIntro
from ..mcp_client import streamable_http_transport
from ..workspaces import Workspace
from . import Completion, SearchContext, ToolCall, TurnFailed
from .profiles import POLICIES, Role
from .runner import run_role
from .types import Payload, WorkspaceContext

router = APIRouter()


class DelegatedRun(Payload):
    profile: Role
    context: SearchContext | WorkspaceContext
    model: str = Field(min_length=1)
    model_token: str = Field(pattern=r"^ouro_model_turn_[\w-]+$", repr=False)
    mcp_token: str | None = Field(
        default=None, pattern=r"^ouro_mcp_turn_[\w-]+$", repr=False
    )


def _endpoint(name: str) -> str:
    url = httpx.URL(os.environ[name])
    if not (
        url.scheme == "https"
        or (url.scheme == "http" and url.host in {"localhost", "127.0.0.1", "::1"})
    ):
        raise ValueError("Invalid service endpoint")
    return str(url)


class _DirectHost:
    def __init__(
        self,
        run: DelegatedRun,
        http: httpx.AsyncClient,
        session: ClientSession | None,
        workspace: Workspace | None = None,
    ):
        self.loop = asyncio.get_running_loop()
        self.run = run
        self.workspace = workspace
        self.http = http
        self.session = session
        self.pending: list[ToolCall] = []
        self.lock = Lock()

    def _wait(self, coro, token):
        # The agent and its parallel tool threads share one async MCP session.
        future = asyncio.run_coroutine_threadsafe(coro, self.loop)
        try:
            while not future.done():
                token.raise_if_cancelled()
                try:
                    return future.result(timeout=0.1)
                except FutureTimeout:
                    continue
            return future.result()
        finally:
            future.cancel()

    def complete(self, request, emit, token):
        body = {"model": self.run.model, "messages": request.messages}
        if request.tools:
            body["tools"] = [
                {
                    "type": "function",
                    "function": tool.model_dump(),
                    **(self.workspace.for_tool(tool.name) if self.workspace else {}),
                }
                for tool in self.run.context.tools
                if tool.name in request.tools
            ]
        response = self._wait(
            self.http.post("/delegated/v1/chat/completions", json=body), token
        )
        response.raise_for_status()
        reply = response.json()["choices"][0]["message"]
        calls = [
            ToolCall(
                id=call["id"],
                name=call["function"]["name"],
                arguments=json.loads(call["function"]["arguments"] or "{}"),
            )
            for call in reply.get("tool_calls") or []
        ]
        self.pending = [
            c for c in calls if c.name in POLICIES[self.run.profile].session
        ]
        return Completion(
            content=reply.get("content") or "",
            tool_calls=calls,
            reasoning_details=reply.get("reasoning_details") or [],
        )

    def call_tool(self, name, args, token):
        policy = POLICIES[self.run.profile]
        if name in policy.session:
            # Execute a single outstanding provider call by ID. No worker-
            # supplied arguments can change a save, source or draft.
            with self.lock:
                call = next(
                    (
                        c
                        for c in self.pending
                        if c.name == name
                        and {k: v for k, v in c.arguments.items() if v is not None}
                        == args
                    ),
                    None,
                )
                if call is None:
                    raise TurnFailed("Unknown session call")
                self.pending.remove(call)
            response = self._wait(
                self.http.post("/delegated/v1/tools/call", json={"call_id": call.id}),
                token,
            )
            response.raise_for_status()
            return response.json()["result"]
        if not self.session or name not in policy.direct:
            raise TurnFailed("No delegated read access")
        result = self._wait(
            self.session.call_tool(name, args, read_timeout_seconds=60), token
        )
        text = "\n".join(
            c.text for c in result.content if isinstance(c, TextContent) and c.text
        )
        text = text or json.dumps(result.structured_content or {}, ensure_ascii=False)
        return "Error: " + text if result.is_error else text

    # The gateway already streams provider text to the conversation and closes
    # commentary before releasing the completion to the agent.
    def delta(self, text):
        pass

    def commentary(self, text):
        pass


async def _execute(
    run: DelegatedRun,
    token: RunCancellationToken,
    soul: str | None,
    workspace: Workspace | None,
):
    async with AsyncExitStack() as stack:
        http = await stack.enter_async_context(
            httpx.AsyncClient(
                base_url=_endpoint("OURO_BASE_URL"),
                timeout=180,
                trust_env=False,
                headers={"Authorization": "Bearer " + run.model_token},
            )
        )
        session = None
        if run.mcp_token:
            read, write, *_ = await stack.enter_async_context(
                streamable_http_transport(
                    _endpoint("OURO_MCP_URL"),
                    headers={"Authorization": "Bearer " + run.mcp_token},
                )
            )
            session = await stack.enter_async_context(ClientSession(read, write))
            await session.initialize()
        host = _DirectHost(run, http, session, workspace)

        def worker():
            try:
                return run_role(run.profile, run.context, host, token, soul=soul)
            except RunCancelled:
                # RunCancelled derives from KeyboardInterrupt. Keep it off the event loop.
                raise TurnFailed("Interrupted") from None

        return await asyncio.to_thread(worker)


@router.post("/run/delegated")
async def delegated_run(request: Request):
    state = request.app.state
    secret = os.environ.get(f"OURO_{state.role.upper()}_RUN_SECRET")
    if not secret or not secrets.compare_digest(
        secret.encode(), request.headers.get("x-ouro-run-secret", "").encode()
    ):
        raise HTTPException(403, "Unauthorized")
    try:
        run = DelegatedRun.model_validate_json(await request.body())
        if run.profile != state.role or (run.profile == "search") != isinstance(
            run.context, SearchContext
        ):
            raise HTTPException(403, "Role unavailable")
        if run.profile == "mentor" and run.mcp_token:
            raise HTTPException(400, "Unexpected MCP access")
    except ValidationError:
        # FastAPI's default request-validation response includes input values.
        raise HTTPException(400, "Invalid delegated run") from None
    try:
        await asyncio.wait_for(state.slots.acquire(), timeout=5)
    except asyncio.TimeoutError:
        raise HTTPException(503, "Busy") from None
    token = RunCancellationToken()
    task = asyncio.create_task(
        asyncio.wait_for(_execute(run, token, state.soul, state.workspace), timeout=180)
    )
    try:
        while not task.done():
            if await request.is_disconnected():
                raise HTTPException(499, "Interrupted")
            await asyncio.wait({task}, timeout=0.1)
        try:
            return {"result": task.result()}
        except Exception:  # noqa: BLE001 - upstream errors can contain private data
            raise HTTPException(502, "Delegated run failed") from None
    finally:
        token.cancel()
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        state.slots.release()


def create_app(
    role: Role,
    soul: str | None = None,
    workspace: Workspace | None = None,
    chat_intro: ChatIntro | None = None,
) -> FastAPI:
    if role not in POLICIES or (role != "search" and not soul):
        raise ValueError("Invalid role or missing SOUL.md")
    if workspace and any(
        POLICIES[role].views.get(name) != view.component
        for name, view in workspace.tools.items()
    ):
        raise ValueError("Unsupported workspace view for this role and tool")
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    app.state.role = role
    app.state.soul = soul
    app.state.workspace = workspace
    app.state.slots = asyncio.Semaphore(4)
    app.include_router(router)

    @app.get("/chat-intro")
    async def introduction():
        return {"role": role, "chat_intro": chat_intro}

    @app.get("/health")
    async def health():
        return {
            "role": role,
            "ready": bool(
                os.getenv(f"OURO_{role.upper()}_RUN_SECRET")
                and os.getenv("OURO_BASE_URL")
                and (role == "mentor" or os.getenv("OURO_MCP_URL"))
            ),
        }

    return app


app = create_app("search")
