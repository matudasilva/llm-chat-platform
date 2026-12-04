"""Framework-neutral agent runtime port (ADR-022).

Adapters live in infrastructure. Nothing here may depend on an agent framework,
a provider SDK, FastAPI or the database.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import AsyncIterator, Awaitable, Callable, Protocol, Sequence
from uuid import UUID

from .manual_model_catalog import ManualModelEntry
from .types import ChatMessage

WEB_SEARCH_TOOL_ID = "web_search"
AGENT_PROMPT_VERSION = "agent-v1"


@dataclass(frozen=True, slots=True)
class AgentLimits:
    """Per-request maximums. They are ceilings, not consumption targets."""

    max_model_calls: int = 6
    max_tool_calls: int = 6
    max_searches: int = 3
    max_tool_result_chars: int = 8_000
    deadline_s: float = 90.0
    max_total_tokens: int = 120_000
    call_timeout_s: float = 30.0


class AgentStopReason(str, Enum):
    completed = "completed"
    model_call_limit = "model_call_limit"
    tool_call_limit = "tool_call_limit"
    search_limit = "search_limit"
    token_limit = "token_limit"
    deadline = "deadline"
    spend_limit = "spend_limit"
    quota_unavailable = "quota_unavailable"
    busy = "busy"
    usage_missing = "usage_missing"
    usage_exceeded = "usage_exceeded"
    model_error = "model_error"
    tool_error = "tool_error"


class AgentRunError(Exception):
    """The run ended without a final answer; nothing may be persisted."""

    def __init__(self, reason: AgentStopReason) -> None:
        super().__init__(reason.value)
        self.reason = reason


@dataclass(frozen=True, slots=True)
class AgentRunInput:
    request_id: UUID
    tenant_id: str
    messages: Sequence[ChatMessage]
    model: ManualModelEntry
    tool_ids: tuple[str, ...] = ()
    limits: AgentLimits = AgentLimits()


@dataclass(frozen=True, slots=True)
class AgentModelCall:
    input_tokens: int
    output_tokens: int
    total_tokens: int
    latency_ms: int


@dataclass(frozen=True, slots=True)
class AgentToolCall:
    name: str
    status: str
    latency_ms: int


@dataclass(frozen=True, slots=True)
class AgentRunResult:
    text: str
    model_calls: tuple[AgentModelCall, ...]
    tool_calls: tuple[AgentToolCall, ...]
    stop_reason: AgentStopReason = AgentStopReason.completed


@dataclass(frozen=True, slots=True)
class AgentStreamSession:
    """Buffered: `chunks` yields nothing until the final answer exists."""

    chunks: AsyncIterator[str]
    get_final_result: Callable[[], Awaitable[AgentRunResult]]


class AgentRuntimePort(Protocol):
    async def run(self, input: AgentRunInput) -> AgentRunResult:
        ...

    async def stream(self, input: AgentRunInput) -> AgentStreamSession:
        ...
