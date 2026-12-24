import asyncio
import json
import logging
import math
import os
import time
from contextlib import asynccontextmanager, nullcontext
from dataclasses import replace
from pathlib import Path
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any, AsyncIterator, Dict, Optional

import uvicorn
from fastapi import BackgroundTasks, FastAPI, HTTPException, Request
from ouro.resources.conversations import Messages
from ouro_mcp.markdown_input import content_from_markdown
from pydantic import BaseModel

from .agent import OuroAgent
from .cancellation import RunCancellationToken, RunCancelled
from .cli_progress import TerminalRunProgress
from .config import OuroAgentsConfig, RunMode
from .controller_questions import render_unclear_reply_note
from .display import OuroDisplay, get_display, set_display
from .event_pool import EventPool
from .event_registry import is_chat_event
from .events import EventRunContext, build_event_run_context
from .http_protocol import LoggedHttpToolsProtocol
from .logging_config import uvicorn_log_config
from .observer import AgentObserver, CompositeAgentObserver, ProgressEvent
from .provenance import resolve_event_provenance
from .publisher import OuroReplyPublisher
from .provider_errors import (
    RATE_LIMIT_FAIL_MESSAGE,
    provider_fail_reply,
)
from .result_workspace import ResultWorkspace, load_result_workspaces
from .security.policy import (
    ActorRole,
    EventSurface,
    actor_role_for,
    resolve_envelope,
)
from .security.workspace_guard import make_process_undumpable
from .startup import print_startup_summary
from .tools.agent_base import extract_terminal_no_action
from .utils.conversation import INTERRUPTED_REPLY_PREFIX
from .utils.message_persistence import (
    extract_tool_call_payloads,
    should_persist_tool_call_payload,
)
from .uuid_v7 import uuid7_str
from .webhooks import (
    ATTEMPT_HEADER,
    DELIVERY_HEADER,
    SIGNATURE_HEADER,
    DeliveryDedupe,
    verify_webhook_signature,
)

if TYPE_CHECKING:
    from ouro.client import Ouro

logger = logging.getLogger(__name__)

_EMPTY_FINAL_ANSWER_MARKERS = frozenset(
    {
        "NO_ACTION",
        "MODEL_EMPTY_RESPONSE: model returned no content and no tool calls.",
    }
)
_AGENT_NO_ACTION_MARKERS = frozenset(
    {
        "no action",
        "no action needed",
        "no action required",
        "no response needed",
        "nothing to add",
        "无需操作",
    }
)


def _normalized_no_action_marker(text: str) -> str:
    stripped = (text or "").strip().strip("`*_.,!。！")
    return " ".join(stripped.replace("_", " ").split()).casefold()


def _is_trivial_final_result(
    result_text: str, *, actor_is_agent: bool = False
) -> bool:
    text = (result_text or "").strip()
    if (
        not text
        or text in _EMPTY_FINAL_ANSWER_MARKERS
        or extract_terminal_no_action(text) is not None
    ):
        return True
    return (
        actor_is_agent
        and _normalized_no_action_marker(text) in _AGENT_NO_ACTION_MARKERS
    )


# Global state (still module-scoped for now; see P2 "server globals + session map"
# in SDK_IMPROVEMENTS.md for the planned move to request-scoped state).
agent_instance: Optional[OuroAgent] = None
reply_publisher: Optional[OuroReplyPublisher] = None
event_pool: Optional[EventPool] = None
agent_routes_server = None
last_heartbeat: Optional[datetime] = None
start_time: datetime = datetime.now(timezone.utc)
session_threads: Dict[str, str] = {}
# Active chat run tokens by conversation id, so an `interrupt` event can
# cancel just the run for that conversation.
active_chat_tokens: Dict[str, RunCancellationToken] = {}
# Latest agent-authored chat event waiting because this conversation already
# has an in-flight run. Human messages drop the queue; a finished run flushes it.
pending_agent_chat_events: Dict[str, EventRunContext] = {}
# Webhook delivery ids already accepted, so backend retries (same delivery_id)
# don't start a second run for one event.
delivery_dedupe = DeliveryDedupe()


class RunRequest(BaseModel):
    task: str
    conversation_id: Optional[str] = None
    session_id: Optional[str] = None
    mode: Optional[str] = None
    user_id: Optional[str] = None
    run_secret: Optional[str] = None


# Legacy mode aliases accepted on the HTTP API. ``chat-reply``/``reply`` were
# merged into the single ``chat`` mode.
_REQUEST_MODE_ALIASES = {"chat-reply": "chat", "reply": "chat", "run": "autonomous"}


def _resolve_request_mode(mode: Optional[str]) -> RunMode:
    if not mode:
        return RunMode.AUTONOMOUS
    normalized = _REQUEST_MODE_ALIASES.get(mode.strip().lower(), mode)
    return RunMode(normalized)


def _get_ouro_client_env(config: OuroAgentsConfig) -> Dict[str, str]:
    for server in config.mcp_servers:
        if server.name == "ouro" and server.env:
            return server.env
    return {}


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    """Initialize the agent + reply publisher on startup and tear down on shutdown.

    Replaces the deprecated ``@app.on_event("startup" | "shutdown")`` decorators.
    """
    global agent_instance, reply_publisher, event_pool, agent_routes_server
    config = OuroAgentsConfig.load_from_file(
        os.environ.get("CONFIG_FILE", "agent.json")
    )
    set_display(
        OuroDisplay(show_reasoning_in_summary=config.display.usage_table.show_reasoning)
    )
    if config.agent.sandbox.mode == "docker":
        make_process_undumpable()
    app.state.workspace_templates = load_result_workspaces(config.agent.workspace)
    agent_instance = OuroAgent(config)
    agent_instance.connect_mcp()
    event_pool = EventPool(config.event_pooling, _run_event_task)
    delivery_dedupe.ttl_seconds = config.server.webhook_dedupe_ttl_seconds
    ouro_client = agent_instance._get_ouro_client()
    if ouro_client:
        reply_publisher = OuroReplyPublisher(client=ouro_client)
    else:
        ouro_env = _get_ouro_client_env(config)
        reply_publisher = OuroReplyPublisher(
            api_key=ouro_env.get("OURO_API_KEY"),
            base_url=ouro_env.get("OURO_BASE_URL") or ouro_env.get("OURO_BACKEND_URL"),
        )
    logger.debug("Reply publisher config: %s", reply_publisher.describe_config())
    reply_publisher.ensure_ready()
    try:
        reply_publisher.connect_persistent()
    except Exception:
        logger.warning(
            "Could not pre-connect reply websocket; will retry per event",
            exc_info=True,
        )
    platform = (
        f"{reply_publisher.client.base_url} as "
        f"{getattr(reply_publisher.client.user, 'email', 'unknown')}"
    )
    logger.debug("Reply publisher ready: %s", platform)

    app.add_api_route(config.server.webhook_path, handle_event, methods=["POST"])

    if config.agent_routes.enabled:
        from .agent_routes.http import build_agent_routes_router

        router, agent_routes_server = build_agent_routes_router(
            config, config.agent.workspace
        )
        mount_prefix = getattr(router, "ouro_mount_prefix", "/routes")
        app.include_router(router, prefix=mount_prefix)
        logger.debug(
            "Agent routes mounted at %s (public_base_url=%s)",
            mount_prefix,
            config.server.public_base_url,
        )

    await agent_instance.scheduler.start(agent_instance)
    # Not awaited: startup shouldn't wait on Ouro
    asyncio.create_task(agent_instance.scheduler.check_in())
    print_startup_summary(config, agent_instance.scheduler, platform=platform)

    try:
        yield
    finally:
        if agent_instance:
            agent_instance.cancel_active_runs("server shutdown")
        if event_pool:
            await event_pool.stop()
            event_pool = None
        if agent_routes_server is not None:
            agent_routes_server.close()
            agent_routes_server = None
        if agent_instance:
            agent_instance.scheduler.stop()
            agent_instance.close()
        if reply_publisher:
            reply_publisher.disconnect_persistent()


app = FastAPI(title="Ouro Agents Server", lifespan=lifespan)


def _event_envelope(event_run: EventRunContext):
    assert agent_instance is not None
    role = actor_role_for(
        actor_user_id=event_run.actor_user_id,
        actor_is_agent=event_run.actor_is_agent,
        controller_user_ids=agent_instance.config.security.resolved_controller_ids,
        trusted_user_ids=agent_instance.config.security.resolved_trusted_ids,
    )
    envelope = resolve_envelope(
        role,
        event_run.surface,
        surface_capabilities=event_run.surface_capabilities,
    )
    logger.info(
        "Capability envelope for %s: role=%s surface=%s capabilities=%s",
        event_run.event_type,
        envelope.role.value,
        envelope.surface.value,
        ",".join(sorted(cap.value for cap in envelope.allowed_capabilities)),
    )
    return envelope


def _run_request_authenticated(request: Request, payload: RunRequest) -> bool:
    assert agent_instance is not None
    configured = agent_instance.config.security.run_secret
    supplied = payload.run_secret or request.headers.get("x-ouro-run-secret")
    if configured:
        return bool(supplied and supplied == configured)
    client_host = request.client.host if request.client else ""
    return client_host in {"127.0.0.1", "::1", "localhost"}


def _run_request_envelope(request: Request, payload: RunRequest):
    assert agent_instance is not None
    authenticated = _run_request_authenticated(request, payload)
    if authenticated and not payload.user_id:
        role = ActorRole.CONTROLLER
    elif authenticated:
        role = actor_role_for(
            actor_user_id=payload.user_id,
            actor_is_agent=False,
            controller_user_ids=agent_instance.config.security.resolved_controller_ids,
            trusted_user_ids=agent_instance.config.security.resolved_trusted_ids,
        )
    else:
        role = ActorRole.PUBLIC
    envelope = resolve_envelope(role, EventSurface.API_RUN)
    logger.info(
        "Capability envelope for /run: authenticated=%s role=%s capabilities=%s",
        authenticated,
        envelope.role.value,
        ",".join(sorted(cap.value for cap in envelope.allowed_capabilities)),
    )
    return envelope


class ServerAgentObserver(AgentObserver):
    def __init__(
        self,
        event_run: EventRunContext,
        stream_message_id: str,
        turn_id: str,
        reply_publisher: Optional[OuroReplyPublisher],
        workspace_templates: tuple[ResultWorkspace, ...] | list[ResultWorkspace] = (),
    ):
        self.workspace_templates = workspace_templates
        self.event_run = event_run
        self.stream_message_id = stream_message_id
        self.turn_id = turn_id
        self._next_seq = 0
        self._message_seq: dict[str, int] = {}
        self.reply_publisher = reply_publisher
        self.active_activity_status: Optional[str] = None
        self.persisted_message_ref = []
        self.cost_usd: Optional[float] = None
        # Last-step content already persisted as turn_final; on_result_ready
        # must not create a second final message.
        self._turn_final_id: Optional[str] = None
        self._open_content_id: Optional[str] = None
        self._open_content_text = ""
        self._ttft_t0: Optional[float] = None
        self._ttft_stages: dict[str, int] = {}
        self._ttft_logged = False

        # Per-step flag: was this step's reasoning streamed live? Reset at each
        # step boundary (see on_step_persist) so every step decides afresh.
        self._has_streamed_reasoning = False
        self._reasoning_message_id: Optional[str] = None
        self._reasoning_started_at: Optional[float] = None

        # NOTE: reasoning/tool persistence is handled inline so the persisted
        # row shares the same id as its realtime stream event (enabling robust
        # id-based dedup on the client).

        # Active subagent runs keyed by run_id (see on_progress).
        self._subagent_runs: dict[str, dict[str, object]] = {}

    def mark_ttft_origin(self) -> None:
        self._ttft_t0 = time.monotonic()

    def mark_ttft(self, stage: str) -> None:
        if self._ttft_t0 is None:
            self._ttft_t0 = time.monotonic()
        if stage not in self._ttft_stages:
            self._ttft_stages[stage] = int(
                (time.monotonic() - self._ttft_t0) * 1000
            )
        if stage == "first_token" and not self._ttft_logged:
            self._ttft_logged = True
            logger.info(
                "ttft event=%s conv=%s ws_ready_ms=%s thinking_ms=%s first_token_ms=%s",
                self.event_run.event_type,
                self.event_run.conversation_id,
                self._ttft_stages.get("ws_ready"),
                self._ttft_stages.get("thinking"),
                self._ttft_stages.get("first_token"),
            )

    def _next_turn_seq(self) -> int:
        seq = self._next_seq
        self._next_seq += 1
        return seq

    def _seq_for_message(self, message_id: str) -> int:
        if message_id not in self._message_seq:
            self._message_seq[message_id] = self._next_turn_seq()
        return self._message_seq[message_id]

    def on_activity(self, status: str, message: Optional[str], active: bool) -> None:
        if not self.reply_publisher or not is_chat_event(self.event_run.event_type):
            return
        if not self.event_run.conversation_id:
            return
        if active:
            self.active_activity_status = status
        elif self.active_activity_status == status:
            self.active_activity_status = None
        self.reply_publisher.emit_activity(
            conversation_id=self.event_run.conversation_id,
            status=status,
            active=active,
            message=message,
        )
        if active and status == "thinking":
            self.mark_ttft("thinking")

    def _clear_activity(self) -> None:
        if self.active_activity_status:
            self.on_activity(self.active_activity_status, None, False)

    def on_intermediate_chunk(self, message_id: str, chunk: str) -> None:
        """Stream a step's content chunk to the conversation websocket."""
        if not self.reply_publisher or not is_chat_event(self.event_run.event_type):
            return
        if not self.event_run.conversation_id:
            return
        self._clear_activity()
        self.mark_ttft("first_token")
        self._open_content_id = message_id
        self._open_content_text += chunk
        self.reply_publisher.emit_llm_response(
            conversation_id=self.event_run.conversation_id,
            content=chunk,
            message_id=message_id,
            turn_id=self.turn_id,
            seq=self._seq_for_message(message_id),
        )

    def on_run_cost(self, cost_usd: Optional[float]) -> None:
        self.cost_usd = cost_usd

    def _reply_metadata(self, final: bool) -> dict:
        metadata: dict[str, Any] = {"turn_final": final}
        if final and self.event_run.chat_request_id:
            metadata["in_reply_to"] = self.event_run.chat_request_id
        return metadata

    def on_intermediate_end(
        self, message_id: str, full_text: str, turn_final: bool = False
    ) -> None:
        """Persist a step's content message and signal end-of-stream."""
        if not self.event_run.conversation_id or not self.reply_publisher:
            return
        text = (full_text or "").strip()
        if not text:
            if self._open_content_id == message_id:
                self._open_content_id = None
                self._open_content_text = ""
            return
        if turn_final and _is_trivial_final_result(
            text, actor_is_agent=self.event_run.actor_is_agent is True
        ):
            # Final content normally takes this streaming path before
            # ``on_result_ready`` applies its NO_ACTION filter. Treat the
            # sentinel as a completed-but-empty turn here too; persisting it
            # creates a new-message webhook and makes peer agents ping-pong.
            if self._open_content_id == message_id:
                self._open_content_id = None
                self._open_content_text = ""
            self._turn_final_id = message_id
            if is_chat_event(self.event_run.event_type):
                self.reply_publisher.emit_llm_response_end(
                    conversation_id=self.event_run.conversation_id,
                    message_id=message_id,
                    message=None,
                )
            return
        msg = None
        try:
            ouro = self.reply_publisher.client
            content = content_from_markdown(ouro, text)
            msg = Messages(ouro).create(
                self.event_run.conversation_id,
                id=message_id,
                turn_id=self.turn_id,
                seq=self._seq_for_message(message_id),
                type="message",
                text=content.text,
                json=content.json,
                metadata=self._reply_metadata(turn_final),
            )
            if turn_final:
                self._turn_final_id = message_id
                self.persisted_message_ref.append(msg)
        except Exception:
            logger.warning(
                "Failed to persist content message",
                exc_info=True,
            )
        if self._open_content_id == message_id:
            self._open_content_id = None
            self._open_content_text = ""
        if is_chat_event(self.event_run.event_type):
            self.reply_publisher.emit_llm_response_end(
                conversation_id=self.event_run.conversation_id,
                message_id=message_id,
                message=msg,
            )

    def on_intermediate_drop(self, message_id: str) -> None:
        """Close accidental content emitted beside a terminal no_action call."""
        if self._open_content_id == message_id:
            self._open_content_id = None
            self._open_content_text = ""
        self._turn_final_id = message_id
        if (
            self.reply_publisher
            and self.event_run.conversation_id
            and is_chat_event(self.event_run.event_type)
        ):
            self.reply_publisher.emit_llm_response_end(
                conversation_id=self.event_run.conversation_id,
                message_id=message_id,
                message=None,
            )

    def discard_pending_intermediate(self) -> None:
        """End an in-flight content stream without discarding it (cancel/error)."""
        if self._open_content_id is None or not self.reply_publisher:
            return
        if not self.event_run.conversation_id:
            return
        self.reply_publisher.emit_llm_response_end(
            conversation_id=self.event_run.conversation_id,
            message_id=self._open_content_id,
            message=None,
        )
        self._open_content_id = None

    def on_result_ready(self, result_text: str) -> None:
        if self._turn_final_id is not None:
            return

        result_text = (result_text or "").strip()
        has_real_result = bool(result_text) and not _is_trivial_final_result(
            result_text, actor_is_agent=self.event_run.actor_is_agent is True
        )
        msg = None
        if self.event_run.conversation_id and self.reply_publisher and has_real_result:
            ouro = self.reply_publisher.client
            content = content_from_markdown(ouro, result_text)
            msg = Messages(ouro).create(
                self.event_run.conversation_id,
                id=self.stream_message_id,
                turn_id=self.turn_id,
                seq=self._seq_for_message(self.stream_message_id),
                type="message",
                text=content.text,
                json=content.json,
                metadata=self._reply_metadata(True),
            )
            self._turn_final_id = self.stream_message_id
            self.persisted_message_ref.append(msg)

        if self.reply_publisher and is_chat_event(self.event_run.event_type):
            self.reply_publisher.emit_llm_response_end(
                conversation_id=self.event_run.conversation_id,
                message_id=self.stream_message_id,
                message=msg,
            )

    def on_step_persist(self, step: dict) -> None:
        # Step boundary: clear the per-step reasoning-stream flag so the next
        # step's on_reasoning_persist re-evaluates whether to emit live.
        self._has_streamed_reasoning = False
        self._reasoning_message_id = None
        self._reasoning_started_at = None

        if not self.reply_publisher or not self.event_run.conversation_id:
            return

        is_chat = is_chat_event(self.event_run.event_type)
        if is_chat:
            self._clear_activity()

        ouro = self.reply_publisher.client
        for payload in extract_tool_call_payloads(step):
            if not should_persist_tool_call_payload(payload):
                continue

            # A single id shared by the realtime tool events and the persisted
            # row. This lets the client dedupe the streamed tool part against the
            # DB row by id instead of fragile positional counting.
            tool_call_id = uuid7_str()
            tool_seq = self._seq_for_message(tool_call_id)
            if is_chat:
                self.reply_publisher.emit_tool_start(
                    conversation_id=self.event_run.conversation_id,
                    message_id=self.stream_message_id,
                    tool_name=payload["name"],
                    tool_call_id=tool_call_id,
                    input_data=payload["arguments"],
                    turn_id=self.turn_id,
                    seq=tool_seq,
                )
                self.reply_publisher.emit_tool_result(
                    conversation_id=self.event_run.conversation_id,
                    message_id=self.stream_message_id,
                    tool_call_id=tool_call_id,
                    output_data=payload["result"],
                    turn_id=self.turn_id,
                    seq=tool_seq,
                )
            extra = {}
            if is_chat:
                for template in self.workspace_templates:
                    snapshot = template.bind(payload["name"], payload["result"])
                    if snapshot:
                        extra = {"metadata": {"result_workspace": snapshot}}
                        break
            try:
                Messages(ouro).create(
                    self.event_run.conversation_id,
                    id=tool_call_id,
                    **extra,
                    turn_id=self.turn_id,
                    seq=tool_seq,
                    type="tool_call",
                    text=f"Called {payload['name']}",
                    json={
                        "name": payload["name"],
                        "arguments": payload["arguments"],
                        "result": payload["result"],
                    },
                )
            except Exception:
                logger.warning("Failed to persist tool_call message", exc_info=True)

    def on_reasoning_persist(self, content: str) -> None:
        text = (content or "").strip()
        if not text or not self.reply_publisher or not self.event_run.conversation_id:
            return

        if self._reasoning_message_id is None:
            self._reasoning_message_id = uuid7_str()
        reasoning_seq = self._seq_for_message(self._reasoning_message_id)

        duration_s: Optional[float] = None
        if self._reasoning_started_at is not None:
            duration_s = round(
                max(0.0, time.monotonic() - self._reasoning_started_at), 1
            )

        if (
            is_chat_event(self.event_run.event_type)
            and not self._has_streamed_reasoning
        ):
            self.reply_publisher.emit_reasoning(
                conversation_id=self.event_run.conversation_id,
                content=text,
                message_id=self._reasoning_message_id,
                turn_id=self.turn_id,
                seq=reasoning_seq,
            )

        try:
            Messages(self.reply_publisher.client).create(
                self.event_run.conversation_id,
                id=self._reasoning_message_id,
                turn_id=self.turn_id,
                seq=reasoning_seq,
                type="reasoning",
                text=text,
                json=(
                    {"text": text, "duration_s": duration_s}
                    if duration_s is not None
                    else {"text": text}
                ),
            )
        except Exception:
            logger.warning("Failed to persist reasoning message", exc_info=True)

    def on_reasoning_stream(self, content: str) -> None:
        if (
            not self.reply_publisher
            or not is_chat_event(self.event_run.event_type)
            or not self.event_run.conversation_id
        ):
            return
        if self._reasoning_message_id is None:
            self._reasoning_message_id = uuid7_str()
        if self._reasoning_started_at is None:
            self._reasoning_started_at = time.monotonic()
        reasoning_seq = self._seq_for_message(self._reasoning_message_id)
        self._has_streamed_reasoning = True
        self._clear_activity()
        self.mark_ttft("first_token")
        self.reply_publisher.emit_reasoning(
            conversation_id=self.event_run.conversation_id,
            content=content,
            message_id=self._reasoning_message_id,
            turn_id=self.turn_id,
            seq=reasoning_seq,
        )

    def on_progress(self, event: ProgressEvent) -> None:
        if not event.phase.startswith("subagent_"):
            return
        if not self.reply_publisher or not self.event_run.conversation_id:
            return
        if not is_chat_event(self.event_run.event_type):
            return

        if event.phase == "subagent_started":
            self._handle_subagent_started(event)
        elif event.phase in {"subagent_completed", "subagent_failed"}:
            self._handle_subagent_finished(event)
        elif event.phase == "subagent_step":
            self._handle_subagent_step(event)

    def _subagent_name(self, event: ProgressEvent) -> str:
        name = event.detail.get("name") or event.detail.get("subagent")
        if name:
            return str(name)
        return (event.message or "subagent").strip()

    def _handle_subagent_started(self, event: ProgressEvent) -> None:
        run_id = str(event.detail.get("run_id") or uuid7_str())
        name = self._subagent_name(event)
        message_id = uuid7_str()
        self._subagent_runs[run_id] = {
            "message_id": message_id,
            "name": name,
            "started_at": time.monotonic(),
        }
        self._clear_activity()
        seq = self._seq_for_message(message_id)
        self.reply_publisher.emit_subagent_start(
            conversation_id=self.event_run.conversation_id,
            message_id=message_id,
            subagent_name=name,
            turn_id=self.turn_id,
            seq=seq,
        )

    def _handle_subagent_step(self, event: ProgressEvent) -> None:
        run_id = event.detail.get("run_id")
        if not run_id:
            return
        run = self._subagent_runs.get(str(run_id))
        if not run:
            return
        tool = event.detail.get("tool")
        name = str(run.get("name") or self._subagent_name(event))
        if tool:
            detail = str(tool)
        elif "retrying" in (event.message or ""):
            detail = "retrying"
        else:
            return
        message_id = str(run["message_id"])
        self.reply_publisher.emit_subagent_step(
            conversation_id=self.event_run.conversation_id,
            message_id=message_id,
            subagent_name=name,
            detail=detail,
            turn_id=self.turn_id,
            seq=self._seq_for_message(message_id),
        )

    def _handle_subagent_finished(self, event: ProgressEvent) -> None:
        run_id = event.detail.get("run_id")
        run = self._subagent_runs.pop(str(run_id), None) if run_id else None
        if not run:
            return

        name = str(run.get("name") or self._subagent_name(event))
        message_id = str(run["message_id"])
        usage = event.detail.get("usage") or {}
        wall_ms = usage.get("wall_time_ms")
        if isinstance(wall_ms, (int, float)) and wall_ms > 0:
            duration_s = round(wall_ms / 1000, 1)
        else:
            started_at = run.get("started_at")
            duration_s = (
                round(max(0.0, time.monotonic() - float(started_at)), 1)
                if isinstance(started_at, (int, float))
                else None
            )

        failed = event.phase == "subagent_failed"
        status = "failed" if failed else "completed"
        error = event.detail.get("error")
        steps = usage.get("steps")
        json_payload: dict[str, object] = {
            "name": name,
            "status": status,
        }
        if duration_s is not None:
            json_payload["duration_s"] = duration_s
        if isinstance(steps, int) and steps > 0:
            json_payload["steps"] = steps
        if failed and error:
            json_payload["error"] = str(error)

        if self._subagent_runs:
            active_names = [str(r.get("name", "subagent")) for r in self._subagent_runs.values()]
            self.on_activity(
                "thinking",
                f"Running {', '.join(active_names)} subagent(s)",
                True,
            )
        else:
            self._clear_activity()

        text = (
            f"{name} subagent failed"
            if failed
            else f"Ran {name} subagent"
        )
        msg = None
        try:
            msg = Messages(self.reply_publisher.client).create(
                self.event_run.conversation_id,
                id=message_id,
                turn_id=self.turn_id,
                seq=self._seq_for_message(message_id),
                type="subagent",
                text=text,
                json=json_payload,
            )
        except Exception:
            logger.warning("Failed to persist subagent message", exc_info=True)

        self.reply_publisher.emit_llm_response_end(
            conversation_id=self.event_run.conversation_id,
            message_id=message_id,
            message=msg,
        )


def _supersede_prior_chat_runs(
    conversation_id: str,
    new_token: RunCancellationToken,
    *,
    reason: str = "superseded by newer message",
) -> int:
    """Cancel in-flight chat runs for ``conversation_id`` before a new one starts.

    Returns the number of tokens cancelled. A second *human* message must not
    race an earlier reply for the same conversation — only an explicit interrupt
    (or this supersede path) cancels chat runs. Agent-authored messages use
    :func:`_begin_chat_run` instead, which queues rather than cancels.
    """
    cancelled = 0
    prior = active_chat_tokens.get(conversation_id)
    if prior is not None and prior is not new_token and not prior.cancelled:
        prior.cancel(reason)
        cancelled += 1
    if agent_instance is not None:
        for reg_token in agent_instance._active_runs.tokens_for_conversation(
            conversation_id
        ):
            if reg_token is new_token or reg_token.cancelled:
                continue
            reg_token.cancel(reason)
            cancelled += 1
    active_chat_tokens[conversation_id] = new_token
    return cancelled


def _conversation_has_active_chat(
    conversation_id: str, new_token: RunCancellationToken
) -> bool:
    prior = active_chat_tokens.get(conversation_id)
    if prior is not None and prior is not new_token and not prior.cancelled:
        return True
    if agent_instance is not None:
        for reg_token in agent_instance._active_runs.tokens_for_conversation(
            conversation_id
        ):
            if reg_token is new_token or reg_token.cancelled:
                continue
            return True
    return False


def _begin_chat_run(
    conversation_id: str,
    new_token: RunCancellationToken,
    *,
    actor_is_agent: bool = False,
    pending_event: Optional[EventRunContext] = None,
) -> bool:
    """Register a chat run. Returns False if this event should wait.

    Human (and unknown) messages supersede any in-flight reply. Agent messages
    must not: two agents in one conversation would cancel each other and persist
    interrupt stubs that look like empty incoming chat.
    """
    if actor_is_agent:
        if _conversation_has_active_chat(conversation_id, new_token):
            if pending_event is not None:
                pending_agent_chat_events[conversation_id] = pending_event
                logger.info(
                    "Queued agent chat event for %s; conversation already in-flight",
                    conversation_id,
                )
            else:
                logger.info(
                    "Skipping agent chat event for %s; conversation already in-flight",
                    conversation_id,
                )
            return False
        active_chat_tokens[conversation_id] = new_token
        return True

    pending_agent_chat_events.pop(conversation_id, None)
    _supersede_prior_chat_runs(conversation_id, new_token)
    return True


async def _report_chat_usage(observer: ServerAgentObserver, completed: bool) -> None:
    """Settle only delivered work. An empty or failed turn returns the hold."""
    hold_id = observer.event_run.chat_hold_id
    if not hold_id or not agent_instance:
        return
    from .ouro_control import call

    cost = observer.cost_usd
    body: dict[str, Any] = {"hold_id": hold_id, "cost_usd": 0}
    if (
        observer.persisted_message_ref
        and observer._turn_final_id
        and completed
        and isinstance(cost, (float, int))
        and math.isfinite(cost)
        and cost > 0
    ):
        # Match RunUsage precision so a floating-point sum like 0.1 + 0.2
        # cannot round up to an extra cent on the ledger.
        body.update(reply_id=observer._turn_final_id, cost_usd=round(cost, 8))
    # An acknowledgement may have been lost. Replay the exact same report.
    for attempt in range(2):
        try:
            await asyncio.to_thread(
                call, agent_instance._get_ouro_client(), "/agents/chat-usage", body
            )
            return
        except Exception:
            if attempt:
                logger.warning("Chat usage report failed", exc_info=True)


async def _run_event_task(event_run: EventRunContext) -> None:
    if not agent_instance:
        logger.warning("Skipping event run because the agent is not initialized")
        return

    # Self-event gate: skip events triggered by this agent to prevent reply loops.
    # The backend should already filter these, but this is a cheap safety net.
    own_id = agent_instance.own_user_id
    if own_id and event_run.actor_user_id == own_id:
        logger.info(
            "Skipping self-triggered %s event (actor=%s)",
            event_run.event_type,
            event_run.actor_user_id,
        )
        return

    if event_run.event_type == "new-message":
        resolution = await asyncio.to_thread(
            _resolve_controller_decision_event, event_run
        )
        if resolution is not None and resolution.handled:
            await _mark_event_notifications_read(event_run)
            if not resolution.continued_live_run and resolution.question:
                await _resume_controller_question(resolution.question)
            return
        if resolution is not None and resolution.unclear:
            note = render_unclear_reply_note(resolution.unclear)
            event_run = replace(event_run, task=f"{event_run.task}\n\n{note}")

    # Cleanup events: deterministic, no LLM. Handle synchronously and return
    # before any of the LLM run-path setup.
    if event_run.event_type == "asset.deleted":
        from .cleanup import handle_asset_deleted_webhook

        try:
            await handle_asset_deleted_webhook(agent_instance, event_run)
        except Exception:
            logger.exception("asset.deleted cleanup failed")
        return

    await _mark_event_notifications_read(event_run)
    if (
        event_run.event_type == "new-message"
        and event_run.actor_is_agent is True
        and _is_trivial_final_result(
            event_run.event_text or "", actor_is_agent=True
        )
    ):
        logger.info(
            "Skipping agent no-action placeholder in conversation %s",
            event_run.conversation_id,
        )
        return
    capability_envelope = _event_envelope(event_run)

    if event_run.event_type == "new-conversation":
        # Conversation creation has no user message yet; we do not run the agent.
        return

    cancellation_token = RunCancellationToken()
    conversation_id = event_run.conversation_id
    if conversation_id and is_chat_event(event_run.event_type):
        if not _begin_chat_run(
            conversation_id,
            cancellation_token,
            actor_is_agent=event_run.actor_is_agent is True,
            pending_event=event_run,
        ):
            return

    stream_message_id = uuid7_str()
    turn_id = uuid7_str()
    server_observer = ServerAgentObserver(
        event_run,
        stream_message_id,
        turn_id,
        reply_publisher,
        workspace_templates=getattr(app.state, "workspace_templates", ()),
    )
    server_observer.mark_ttft_origin()
    terminal_progress = TerminalRunProgress(
        event_run,
        get_display(),
        config=agent_instance.config.display.serve_progress,
    )
    observer = CompositeAgentObserver(server_observer, terminal_progress)

    flush_pending = True
    result = None
    try:
        terminal_progress.start()
        with (
            reply_publisher.realtime_session()
            if reply_publisher and is_chat_event(event_run.event_type)
            else nullcontext()
        ):
            server_observer.mark_ttft("ws_ready")
            observer.on_activity("thinking", "Thinking about it...", True)

            result = await agent_instance.run(
                task=event_run.task,
                conversation_id=event_run.conversation_id,
                mode=event_run.mode,
                user_id=event_run.user_id,
                team_id=event_run.team_id,
                preload_tools=(
                    list(event_run.preload_tools) if event_run.preload_tools else None
                ),
                prefetch=event_run.prefetch if not event_run.prefetch.empty else None,
                observer=observer,
                event_type=event_run.event_type,
                capability_envelope=capability_envelope,
                cancellation_token=cancellation_token,
                trigger_turn_id=event_run.trigger_turn_id,
            )

            observer.on_activity("thinking", None, False)
            terminal_progress.finish(result)
            get_display().flush_pending_run_summary()
    except asyncio.CancelledError:
        flush_pending = False
        observer.on_activity("thinking", None, False)
        server_observer.discard_pending_intermediate()
        terminal_progress.cancel("cancelled")
        if agent_instance:
            agent_instance.cancel_active_runs("event task cancelled")
        if reply_publisher and is_chat_event(event_run.event_type):
            reply_publisher.emit_llm_response_end(
                conversation_id=event_run.conversation_id,
                message_id=stream_message_id,
                message=None,
            )
        logger.info("Cancelled webhook event task: %s", event_run.event_type)
        raise
    except RunCancelled:
        flush_pending = False
        observer.on_activity("thinking", None, False)
        server_observer.discard_pending_intermediate()
        terminal_progress.cancel("cancelled")
        _persist_interrupted_message(
            event_run,
            turn_id=turn_id,
            message_id=stream_message_id,
            partial_reply=server_observer._open_content_text,
            seq=server_observer._seq_for_message(stream_message_id),
        )
        if reply_publisher and is_chat_event(event_run.event_type):
            reply_publisher.emit_llm_response_end(
                conversation_id=event_run.conversation_id,
                message_id=stream_message_id,
                message=None,
            )
        logger.info("Cancelled webhook event run: %s", event_run.event_type)
    except Exception as exc:
        observer.on_activity("thinking", None, False)
        server_observer.discard_pending_intermediate()
        terminal_progress.fail("failed")
        fail_reply = provider_fail_reply(exc)
        if reply_publisher and is_chat_event(event_run.event_type):
            fail_msg = None
            if fail_reply and event_run.conversation_id:
                try:
                    fail_msg = _persist_provider_fail_message(
                        event_run,
                        turn_id=turn_id,
                        message_id=stream_message_id,
                        seq=server_observer._seq_for_message(stream_message_id),
                        text=fail_reply[0],
                        metadata=fail_reply[1],
                    )
                except Exception:
                    logger.warning(
                        "Failed to persist provider failure message",
                        exc_info=True,
                    )
            reply_publisher.emit_llm_response_end(
                conversation_id=event_run.conversation_id,
                message_id=stream_message_id,
                message=fail_msg,
            )
        elif fail_reply and event_run.event_type in {"comment", "mention"}:
            try:
                _persist_provider_fail_comment(event_run, text=fail_reply[0])
            except Exception:
                logger.warning(
                    "Failed to persist provider failure comment",
                    exc_info=True,
                )
        logger.exception("Failed to process webhook event: %s", event_run.event_type)
    finally:
        if (
            conversation_id
            and active_chat_tokens.get(conversation_id) is cancellation_token
        ):
            del active_chat_tokens[conversation_id]
        pending = (
            pending_agent_chat_events.pop(conversation_id, None)
            if flush_pending and conversation_id
            else None
        )
        await _report_chat_usage(
            server_observer, result is not None and not cancellation_token.cancelled
        )
    if pending:
        await _run_event_task(pending)


def _persist_interrupted_message(
    event_run: EventRunContext,
    *,
    turn_id: str,
    message_id: str,
    partial_reply: str,
    seq: int,
) -> None:
    """Persist an interrupted agent turn to the platform messages table."""
    if not reply_publisher or not event_run.conversation_id:
        return
    if not is_chat_event(event_run.event_type):
        return

    text = INTERRUPTED_REPLY_PREFIX
    partial_reply = (partial_reply or "").strip()
    if partial_reply:
        text += f"\n\nYour reply up to the cut-off:\n{partial_reply}"

    try:
        ouro = reply_publisher.client
        content = content_from_markdown(ouro, text)
        Messages(ouro).create(
            event_run.conversation_id,
            id=message_id,
            turn_id=turn_id,
            seq=seq,
            type="message",
            text=content.text,
            json=content.json,
            metadata={"turn_final": True, "interrupted": True},
        )
    except Exception:
        logger.warning("Failed to persist interrupted message", exc_info=True)


def _persist_provider_fail_message(
    event_run: EventRunContext,
    *,
    turn_id: str,
    message_id: str,
    seq: int,
    text: str,
    metadata: dict[str, Any],
) -> Optional[dict]:
    """Persist a user-visible explanation when a chat turn dies on a provider error."""
    if not reply_publisher or not event_run.conversation_id:
        return None
    ouro = reply_publisher.client
    content = content_from_markdown(ouro, text)
    return Messages(ouro).create(
        event_run.conversation_id,
        id=message_id,
        turn_id=turn_id,
        seq=seq,
        type="message",
        text=content.text,
        json=content.json,
        metadata=metadata,
    )


def _persist_rate_limit_fail_message(
    event_run: EventRunContext,
    *,
    turn_id: str,
    message_id: str,
    seq: int,
) -> Optional[dict]:
    """Persist a user-visible explanation when a chat turn dies on 429."""
    return _persist_provider_fail_message(
        event_run,
        turn_id=turn_id,
        message_id=message_id,
        seq=seq,
        text=RATE_LIMIT_FAIL_MESSAGE,
        metadata={"turn_final": True, "rate_limited": True},
    )


def _persist_provider_fail_comment(
    event_run: EventRunContext,
    *,
    text: str,
) -> None:
    """Leave a short comment when a comment/mention run dies on a provider error."""
    if not reply_publisher:
        return
    parent_id = event_run.reply_parent_id or event_run.source_id
    if not parent_id:
        return
    ouro = reply_publisher.client
    content = content_from_markdown(ouro, text)
    ouro.comments.create(content=content, parent_id=parent_id)


async def _handle_interrupt_event(event_run: EventRunContext) -> None:
    """Cancel the in-flight chat run (or pending pooled events) for a conversation."""
    conversation_id = event_run.conversation_id
    if not conversation_id:
        logger.warning("Interrupt event without conversation_id; ignoring")
        return

    pending_agent_chat_events.pop(conversation_id, None)

    discarded_events: list[EventRunContext] = []
    if event_pool:
        discarded_events = await event_pool.discard(f"conversation:{conversation_id}")

    token = active_chat_tokens.get(conversation_id)
    if token:
        token.cancel("interrupted by user")

    # Also cancel any overlapping registry entries for this conversation
    # (covers races where active_chat_tokens was already cleared).
    if agent_instance is not None:
        for reg_token in agent_instance._active_runs.tokens_for_conversation(
            conversation_id
        ):
            reg_token.cancel("interrupted by user")

    logger.info(
        "Interrupt for conversation %s: cancelled_run=%s discarded_pooled=%d",
        conversation_id,
        bool(token),
        len(discarded_events),
    )


def _resolve_controller_decision_event(event_run: EventRunContext):
    """Return a controller-question resolution, or None for ordinary messages."""
    if (
        agent_instance is None
        or event_run.event_type != "new-message"
        or not event_run.conversation_id
        or not event_run.actor_user_id
        or not event_run.event_text
    ):
        return None
    return agent_instance.resolve_controller_reply(
        conversation_id=event_run.conversation_id,
        controller_user_id=event_run.actor_user_id,
        text=event_run.event_text,
        message_id=event_run.source_id or event_run.trigger_turn_id,
    )


async def _resume_controller_question(question: dict) -> None:
    """Resume a timed-out controller question exactly once."""
    if agent_instance is None:
        return
    manager = agent_instance._controller_questions
    claimed = manager.claim_for_resume(str(question["question_id"]))
    if claimed is None:
        return
    try:
        result = await agent_instance.run(
            task=manager.resume_task(claimed),
            conversation_id=claimed.get("conversation_id"),
            mode=RunMode.AUTONOMOUS,
            user_id=claimed.get("controller_user_id"),
            team_id=claimed.get("team_id"),
            event_type="controller-decision",
        )
        manager.mark_resume_result(claimed["question_id"], result=result)
        try:
            manager.send_resume_result(claimed, result)
        except Exception:
            logger.warning("Failed to send controller resume result", exc_info=True)
    except Exception as exc:
        manager.mark_resume_result(claimed["question_id"], error=str(exc))
        logger.exception(
            "Failed to resume controller question %s", claimed["question_id"]
        )


async def _mark_event_notifications_read(event_run: EventRunContext) -> None:
    """Mark any correlated in-app notifications as read.

    Backend always emits ``notification_ids`` for notification-backed events
    since the unified ``notify()`` rollout, so there is no legacy fallback.
    """
    if not event_run.notification_ids:
        return
    try:
        ouro = agent_instance._get_ouro_client() if agent_instance else None
        if not ouro:
            return
        for notification_id in event_run.notification_ids:
            ouro.notifications.read(notification_id)
    except Exception as e:
        logger.warning("Failed to mark notification as read: %s", e)


def _is_self_event(event_run: EventRunContext) -> bool:
    if not agent_instance:
        return False
    own_id = agent_instance.own_user_id
    return bool(own_id and event_run.actor_user_id == own_id)


@app.get("/health")
async def health_check():
    scheduled_tasks = agent_instance.scheduler.list_tasks() if agent_instance else []
    return {
        "status": "ok",
        "uptime_seconds": (datetime.now(timezone.utc) - start_time).total_seconds(),
        "last_heartbeat": last_heartbeat.isoformat() if last_heartbeat else None,
        "agent_name": agent_instance.config.agent.name if agent_instance else None,
        "scheduled_tasks": len(scheduled_tasks),
    }


@app.get("/tasks")
async def list_tasks():
    """List all scheduled tasks (debug/monitoring endpoint)."""
    if not agent_instance:
        raise HTTPException(status_code=503, detail="Agent not initialized")
    tasks = agent_instance.scheduler.list_tasks()
    return {"tasks": [t.model_dump() for t in tasks]}


@app.post("/run")
async def run_task(request: RunRequest, http_request: Request):
    if not agent_instance:
        raise HTTPException(status_code=503, detail="Agent not initialized")

    try:
        conversation_id = request.conversation_id
        if not conversation_id:
            if request.session_id and request.session_id in session_threads:
                conversation_id = session_threads[request.session_id]
            else:
                conversation_id = uuid7_str()
                if request.session_id:
                    session_threads[request.session_id] = conversation_id

        mode = _resolve_request_mode(request.mode)
        capability_envelope = _run_request_envelope(http_request, request)
        result = await agent_instance.run(
            task=request.task,
            conversation_id=conversation_id,
            mode=mode,
            user_id=request.user_id,
            capability_envelope=capability_envelope,
        )
        get_display().flush_pending_run_summary()
        return {
            "status": "success",
            "result": result,
            "conversation_id": conversation_id,
        }
    except RunCancelled as e:
        raise HTTPException(status_code=499, detail=str(e) or "Run cancelled")
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


async def handle_event(request: Request, background_tasks: BackgroundTasks):
    """Webhook receiver for Ouro platform events.

    Verifies X-Ouro-Signature against the raw body when ``server.webhook_secret``
    is set, and acknowledges repeated delivery ids without re-running.
    """
    if not agent_instance:
        raise HTTPException(status_code=503, detail="Agent not initialized")

    raw_body = await request.body()
    secret = agent_instance.config.server.webhook_secret
    if secret and not verify_webhook_signature(
        raw_body, request.headers.get(SIGNATURE_HEADER), secret
    ):
        logger.warning(
            "Rejected webhook with invalid signature (delivery=%s)",
            request.headers.get(DELIVERY_HEADER),
        )
        raise HTTPException(status_code=401, detail="Invalid webhook signature")

    try:
        body = json.loads(raw_body)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=f"Invalid JSON body: {exc}")
    if not isinstance(body, dict):
        raise HTTPException(status_code=400, detail="Webhook body must be an object")

    delivery_id = body.get("delivery_id") or request.headers.get(DELIVERY_HEADER)
    if not isinstance(delivery_id, str) or not delivery_id:
        delivery_id = None
    if delivery_id and not delivery_dedupe.claim(delivery_id):
        logger.info(
            "Skipping duplicate webhook delivery %s (%s, attempt %s)",
            delivery_id,
            body.get("event"),
            request.headers.get(ATTEMPT_HEADER, "?"),
        )
        return {
            "status": "accepted",
            "event_type": body.get("event"),
            "duplicate": True,
        }

    try:
        return await process_event(body, background_tasks)
    except BaseException:
        # Not accepted (bad payload, crash, cancellation): let a retry through.
        if delivery_id:
            delivery_dedupe.release(delivery_id)
        raise


async def process_event(body: Dict[str, Any], background_tasks: BackgroundTasks):
    """Route a parsed webhook body: ack, skip, defer, pool, or run."""
    if not agent_instance:
        raise HTTPException(status_code=503, detail="Agent not initialized")

    # "Send test event" from Ouro's webhook settings: acknowledge without running.
    if body.get("event") == "ping":
        return {"status": "accepted", "event_type": "ping"}

    # Control event: the agent's controllers changed its setup on Ouro. Pull
    # it now rather than at the next check-in; the event itself carries
    # nothing, the agent reads the changes with its own key.
    if body.get("event") == "agent.config":
        background_tasks.add_task(agent_instance.scheduler.check_in)
        return {"status": "accepted", "event_type": "agent.config"}

    try:
        event_data = body.get("data", {}) or {}
        agent_cfg = agent_instance.config.agent

        provenance = resolve_event_provenance(
            event_data=event_data,
            workspace=agent_cfg.workspace,
        )

        event_run = build_event_run_context(body, provenance=provenance)
    except Exception as exc:
        logger.warning("Invalid webhook payload: %s", body)
        raise HTTPException(status_code=400, detail=f"Invalid webhook payload: {exc}")

    if provenance and provenance.is_own_asset:
        logger.info(
            "Event provenance: own %s %s team_id=%s",
            provenance.root_asset_type,
            provenance.root_asset_id,
            provenance.team_id,
        )

    if _is_self_event(event_run):
        logger.info(
            "Skipping self-triggered %s event before pooling (actor=%s)",
            event_run.event_type,
            event_run.actor_user_id,
        )
        return {
            "status": "accepted",
            "event_type": event_run.event_type,
            "skipped": True,
        }

    # Control event: cancel work for the conversation instead of running.
    if event_run.event_type == "interrupt":
        await _handle_interrupt_event(event_run)
        return {"status": "accepted", "event_type": "interrupt"}

    # A reservation pays for one specific answer. Never merge paid requests
    # with another prompt or leave them for a later heartbeat.
    if event_run.chat_hold_id:
        background_tasks.add_task(_run_event_task, event_run)
        return {"status": "accepted", "event_type": event_run.event_type, "pooled": False}

    # Heartbeat delivery: acknowledge without running; leave notifications
    # unread so the next heartbeat Notification Inbox can triage them.
    # Controllers bypass this by default (realtime_for_controllers).
    if agent_instance.config.event_delivery.should_defer_to_heartbeat(
        event_run.event_type,
        actor_user_id=event_run.actor_user_id,
        controller_user_ids=agent_instance.config.security.resolved_controller_ids,
    ):
        logger.info(
            "Deferring %s event to heartbeat inbox (actor=%s, source=%s)",
            event_run.event_type,
            event_run.actor_username,
            event_run.source_id,
        )
        return {
            "status": "accepted",
            "event_type": event_run.event_type,
            "delivery": "heartbeat",
        }

    # Controller decision replies bypass event pooling so a live run can continue
    # within the short prompt-cache window.
    if event_run.event_type == "new-message":
        resolution = await asyncio.to_thread(
            _resolve_controller_decision_event, event_run
        )
        if resolution is not None and resolution.handled:
            if event_run.notification_ids:
                background_tasks.add_task(_mark_event_notifications_read, event_run)
            if not resolution.continued_live_run and resolution.question:
                background_tasks.add_task(
                    _resume_controller_question, resolution.question
                )
            return {
                "status": "accepted",
                "event_type": event_run.event_type,
                "controller_decision": True,
                "continued_live_run": resolution.continued_live_run,
            }

    if event_pool and event_pool.is_poolable(event_run):
        if event_run.notification_ids:
            background_tasks.add_task(_mark_event_notifications_read, event_run)
        await event_pool.submit(event_run)
        return {
            "status": "accepted",
            "event_type": event_run.event_type,
            "pooled": True,
        }

    background_tasks.add_task(_run_event_task, event_run)

    return {"status": "accepted", "event_type": event_run.event_type, "pooled": False}


def dev_reload_settings(config: OuroAgentsConfig) -> tuple[list[str], list[str]]:
    """Reload dirs/excludes for dev: watch package source only, not agent workspace."""
    package_root = Path(__file__).resolve().parent
    workspace = config.agent.workspace.resolve()
    chroma = (config.memory.path / "chroma").resolve()
    reload_dirs = [str(package_root)]
    # Uvicorn globs exclude patterns via pathlib. Path.glob() rejects absolute
    # patterns, so only pass directories that already exist.
    reload_excludes = ["__pycache__", "*.pyc"]
    for path in (workspace, chroma):
        if path.is_dir():
            reload_excludes.append(str(path))
    return reload_dirs, reload_excludes


def start_server(config_path: str = "agent.json"):
    os.environ["CONFIG_FILE"] = config_path
    config = OuroAgentsConfig.load_from_file(config_path)
    if role := config.server.delegated_role:
        from .delegated.server import create_app

        soul = (config.agent.workspace / "SOUL.md").read_text(encoding="utf-8").strip()
        uvicorn.run(
            create_app(
                role,
                soul,
                workspace=config.server.conversation_workspace,
                chat_intro=config.server.chat_intro,
            ),
            host=config.server.host,
            port=config.server.port,
            access_log=False,
        )
        return
    reload = os.getenv("PYTHON_ENV") != "production"
    reload_dirs = None
    reload_excludes = None
    if reload:
        reload_dirs, reload_excludes = dev_reload_settings(config)
    uvicorn.run(
        "ouro_agents.server:app",
        host=config.server.host,
        port=config.server.port,
        reload=reload,
        reload_dirs=reload_dirs,
        reload_excludes=reload_excludes,
        http=LoggedHttpToolsProtocol,
        log_config=uvicorn_log_config(),
    )
