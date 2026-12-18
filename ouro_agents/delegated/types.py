"""The interface between a delegated agent and the host of one turn."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any, Literal, Protocol

from pydantic import BaseModel, ConfigDict, Field, model_validator

from ..cancellation import RunCancellationToken


class Payload(BaseModel):
    model_config = ConfigDict(
        extra="forbid", strict=True, frozen=True, hide_input_in_errors=True
    )


class HistoryMessage(Payload):
    role: Literal["user", "assistant"]
    content: str = Field(min_length=1)


class ToolDefinition(Payload):
    name: str = Field(min_length=1)
    description: str = ""
    parameters: dict[str, Any]


class TurnContext(Payload):
    history: list[HistoryMessage] = Field(min_length=1, max_length=30)
    tools: list[ToolDefinition]

    @model_validator(mode="after")
    def check_turn(self) -> TurnContext:
        if self.history[-1].role != "user":
            raise ValueError("The triggering message must come from the user")
        if len({tool.name for tool in self.tools}) != len(self.tools):
            raise ValueError("Duplicate tool name")
        return self


class WorkspaceContext(TurnContext):
    system: str = Field(min_length=1)
    user_context: str | None = None


class ToolCall(Payload):
    id: str = Field(min_length=1)
    name: str = Field(min_length=1)
    arguments: dict[str, Any]


class ModelRequest(Payload):
    messages: list[dict[str, Any]]
    # The host keeps the actual provider schemas, credentials and billing context.
    tools: list[str]


class Completion(Payload):
    content: str = ""
    tool_calls: list[ToolCall] = Field(default_factory=list)
    reasoning_details: list[dict[str, Any]] = Field(default_factory=list)


class TurnHost(Protocol):
    """Bound to one authenticated turn. Calls to different tools can overlap.

    The host must interrupt pending I/O on cancellation and enforce its own
    limits and authorization on every model and tool request.
    """

    def complete(
        self,
        request: ModelRequest,
        emit: Callable[[str], None],
        token: RunCancellationToken,
    ) -> Completion: ...

    def call_tool(
        self, name: str, args: dict[str, Any], token: RunCancellationToken
    ) -> str: ...

    def delta(self, text: str) -> None: ...

    def commentary(self, text: str) -> None: ...
