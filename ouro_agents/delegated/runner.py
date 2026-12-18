"""Execute one private turn with the normal Ouro tool loop and no workspace."""

from __future__ import annotations

import json
from typing import Any

from mcp.types import CallToolResult, TextContent
from mcp.types import Tool as MCPToolSpec
from smolagents.agents import ToolOutput
from smolagents.models import (
    ChatMessage,
    ChatMessageToolCall,
    ChatMessageToolCallFunction,
    MessageRole,
    Model,
)
from smolagents.monitoring import LogLevel
from smolagents.utils import AgentError

from ..cancellation import RunCancellationToken
from ..mcp_client import MCPTool
from ..modes.profiles import ModeProfile
from ..security.tool_capabilities import capability_for_tool
from ..tools.agent_base import SanitizedToolCallingAgent
from ..tools.observation_policy import ObservationPolicy
from .profiles import POLICIES, Role, RolePolicy, role_profile
from .profiles.search import (
    SearchContext,
    search_prompt,
)
from .types import HistoryMessage, ModelRequest, TurnContext, TurnHost, WorkspaceContext

RESULT_CHARS = 50_000


class TurnFailed(RuntimeError):
    """A terminal failure. Only this content-free error may reach the host."""


class _HostModel(Model):
    """Stream via the host callback instead of smolagents' terminal renderer."""

    def __init__(
        self,
        host: TurnHost,
        token: RunCancellationToken,
        system: str,
        history: list[HistoryMessage],
        max_steps: int,
        final_nudge: str,
    ):
        super().__init__()
        self.host = host
        self.token = token
        # Keep the provider transcript structured. The harness's display text
        # can contain untrusted data resembling tool headers and call IDs.
        self.transcript = [
            {"role": "system", "content": system},
            *(m.model_dump() for m in history),
        ]
        self.remaining = max_steps
        self.final_nudge = final_nudge

    def generate(self, messages, *, tools_to_call_from, **kwargs):
        self.token.raise_if_cancelled()
        if self.remaining <= 0:
            raise TurnFailed("Model budget exhausted")
        self.remaining -= 1
        names = [t.name for t in tools_to_call_from]
        if self.remaining == 0:
            names = []
            self.transcript.append({"role": "system", "content": self.final_nudge})

        chunks = []

        def emit(text: str) -> None:
            self.token.raise_if_cancelled()
            chunks.append(text)
            self.host.delta(text)

        try:
            reply = self.host.complete(
                ModelRequest(messages=self.transcript, tools=names), emit, self.token
            )
        except Exception:  # noqa: BLE001 - never let provider errors trigger a harness retry
            self.token.raise_if_cancelled()
            raise TurnFailed("Model request failed") from None
        self.token.raise_if_cancelled()
        content = reply.content or "".join(chunks)
        calls = reply.tool_calls
        if len({call.id for call in calls}) != len(calls) or any(
            call.name not in names for call in calls
        ):
            raise TurnFailed("Invalid tool request")
        if calls:
            # Close the commentary row before even the first parallel call starts.
            self.host.commentary(content.strip())
            self.transcript.append(
                {
                    "role": "assistant",
                    "content": content or None,
                    "tool_calls": [
                        {
                            "id": call.id,
                            "type": "function",
                            "function": {
                                "name": call.name,
                                "arguments": json.dumps(call.arguments),
                            },
                        }
                        for call in calls
                    ],
                    **(
                        {"reasoning_details": reply.reasoning_details}
                        if reply.reasoning_details
                        else {}
                    ),
                }
            )
        message = ChatMessage(
            role=MessageRole.ASSISTANT,
            content=content,
            tool_calls=[
                ChatMessageToolCall(
                    id=call.id,
                    type="function",
                    function=ChatMessageToolCallFunction(
                        name=call.name, arguments=call.arguments
                    ),
                )
                for call in calls
            ],
        )
        return message

    def parse_tool_calls(self, message):
        # The host supplies native calls. Plain text (even a pasted tool example)
        # can only be an answer. final_answer is local to smolagents.
        message.tool_calls = [
            ChatMessageToolCall(
                id="terminal",
                type="function",
                function=ChatMessageToolCallFunction(
                    name="final_answer", arguments={"answer": message.content}
                ),
            )
        ]
        return message


class _DelegatedAgent(SanitizedToolCallingAgent):
    def initialize_system_prompt(self) -> str:
        # Never render interpolated organization/team names as Jinja templates.
        return self.instructions

    def process_tool_calls(self, chat_message, memory_step):
        results = {}
        try:
            for event in super().process_tool_calls(chat_message, memory_step):
                if isinstance(event, ToolOutput) and not event.is_final_answer:
                    results[event.id] = event.output
                yield event
        except AgentError:
            # The normal recovery path puts exception details in the next prompt.
            raise TurnFailed("Tool execution failed") from None
        if results:
            for call in chat_message.tool_calls:
                self.model.transcript.append(
                    {
                        "role": "tool",
                        "tool_call_id": call.id,
                        "content": results[call.id],
                    }
                )

    def _handle_max_steps_reached(self, task):
        # The parent makes an extra summarizing model call here.
        raise TurnFailed("Step budget exhausted")


def _local_refs_only(value: Any) -> None:
    # MCPTool resolves JSON references. An input schema may only refer to itself.
    if isinstance(value, dict):
        for key, item in value.items():
            if key == "$ref" and (
                not isinstance(item, str) or not item.startswith("#/")
            ):
                raise ValueError("Only local schema references are supported")
            _local_refs_only(item)
    elif isinstance(value, list):
        for item in value:
            _local_refs_only(item)


def _tools(
    context: TurnContext,
    profile: ModeProfile,
    policy: RolePolicy,
    host: TurnHost,
    token: RunCancellationToken,
):
    def call(name: str, arguments: dict[str, Any]) -> CallToolResult:
        token.raise_if_cancelled()
        text = host.call_tool(name, arguments, token)
        token.raise_if_cancelled()
        if len(text) > RESULT_CHARS:
            text = text[:RESULT_CHARS] + "\n… (truncated)"
        return CallToolResult(content=[TextContent(type="text", text=text)])

    for spec in context.tools:
        capability = capability_for_tool("ouro:" + spec.name)
        if spec.name not in policy.session and (
            spec.name not in policy.direct
            or capability is None
            or not profile.allows_capability(capability)
        ):
            continue
        _local_refs_only(spec.parameters)
        yield MCPTool(
            MCPToolSpec(
                name=spec.name,
                description=spec.description,
                inputSchema=spec.parameters,
            ),
            call,
        )


def run_search(
    context: SearchContext, host: TurnHost, token: RunCancellationToken | None = None
) -> str:
    return run_role("search", context, host, token)


def run_role(
    role: Role,
    context: TurnContext,
    host: TurnHost,
    token: RunCancellationToken | None = None,
    *,
    soul: str | None = None,
) -> str:
    """Run synchronously on a worker thread. Each request owns its full agent graph."""
    token = token or RunCancellationToken()
    token.raise_if_cancelled()
    policy = POLICIES[role]
    profile = role_profile(role)
    try:
        history = context.history
        if len(history) > policy.history:
            raise TurnFailed("Too much history")
        if role == "search" and isinstance(context, SearchContext):
            system = search_prompt(context, soul)
        elif role != "search" and isinstance(context, WorkspaceContext) and soul:
            system = soul + "\n\n" + context.system
            if context.user_context:
                history = [
                    HistoryMessage(role="user", content=context.user_context),
                    *history,
                ]
        else:
            raise TurnFailed("Mismatched role context")
        agent = _DelegatedAgent(
            instructions=system,
            model=_HostModel(
                host, token, system, history, profile.max_steps, policy.final_nudge
            ),
            tools=list(_tools(context, profile, policy, host, token)),
            max_steps=profile.max_steps,
            max_tool_threads=4,
            plain_task_messages=profile.conversational,
            cancellation_token=token,
            verbosity_level=LogLevel.OFF,
            observation_policy=ObservationPolicy(
                exempt_tools=(*policy.direct, *policy.session, "final_answer")
            ),
        )
        result = agent.run(context.history[-1].content)
        token.raise_if_cancelled()
        return str(result).strip()
    except Exception:  # noqa: BLE001 - sanitize all errors crossing the turn boundary
        token.raise_if_cancelled()
        # Provider and harness exceptions can include private inputs and results.
        raise TurnFailed("Delegated turn failed") from None
