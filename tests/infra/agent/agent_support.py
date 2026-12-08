"""Hermetic doubles for the agent runtime: scripted model and in-memory quotas."""

from __future__ import annotations

import threading
import time
import uuid
from datetime import date
from decimal import Decimal
from typing import Any

from langchain_core.messages import AIMessage

from app.core.domain.agent_runtime import AgentLimits, AgentRunInput
from app.core.domain.manual_model_catalog import ManualModelEntry
from app.core.domain.types import ChatMessage
from app.infra.agent.langchain_runtime import LangChainAgentRuntime
from app.infra.agent.quotas import ModelPrice, SearchQuota, SpendGuard

ENTRY = ManualModelEntry(
    "agent-model", True, "Agent", "", "bedrock", "model-a", "us-east-1", 100, ("chat", "agent")
)
PRICES = {("bedrock", "model-a"): ModelPrice(Decimal("1"), Decimal("1"), date(2026, 12, 4))}
USAGE = {"input_tokens": 10, "output_tokens": 5, "total_tokens": 15}


def answer(text: str = "final answer", usage: dict | None = USAGE) -> AIMessage:
    return AIMessage(content=text, usage_metadata=dict(usage) if usage else None,
                     response_metadata={"stopReason": "end_turn"})


def tool_request(*calls: tuple[str, dict], usage: dict | None = USAGE) -> AIMessage:
    return AIMessage(
        content="",
        tool_calls=[{"name": name, "args": args, "id": uuid.uuid4().hex} for name, args in calls],
        usage_metadata=dict(usage) if usage else None,
        response_metadata={"stopReason": "tool_use"},
    )


def search_request(query: str = "weather today") -> AIMessage:
    return tool_request(("web_search", {"query": query}))


class ScriptedModel:
    """Plays a script; the last step repeats. Steps: message, exception or callable."""

    def __init__(self, *script: Any) -> None:
        self.script = list(script)
        self.calls: list[float] = []
        self.bound: list[list[str]] = []
        self.seen_messages: list[list] = []
        self.build_timeouts: list[float] = []
        self._lock = threading.Lock()

    def build(self, entry: ManualModelEntry, *, timeout_s: float) -> "ScriptedModel":
        self.build_timeouts.append(timeout_s)
        return self

    def bind_tools(self, tools: list, **kwargs: Any) -> "ScriptedModel":
        self.bound.append([tool.name for tool in tools])
        return self

    def invoke(self, messages: list) -> AIMessage:
        with self._lock:
            index = len(self.calls)
            self.calls.append(time.monotonic())
            self.seen_messages.append(list(messages))
        step = self.script[min(index, len(self.script) - 1)]
        if callable(step):
            step = step()
        if isinstance(step, BaseException):
            raise step
        # A fresh id per call, or the graph would merge repeated steps.
        return step.model_copy(update={"id": uuid.uuid4().hex})


class MemoryStore:
    """Same semantics as the two Lua scripts (see test_quotas for the real ones)."""

    def __init__(self) -> None:
        self.counters: dict[str, int] = {}
        self.disabled: set[str] = set()
        self.fail = False

    async def reserve(self, key: str, disabled_key: str, amount: int, cap: int) -> bool:
        if self.fail:
            raise ConnectionError("store down")
        if disabled_key in self.disabled or self.counters.get(key, 0) + amount > cap:
            return False
        self.counters[key] = self.counters.get(key, 0) + amount
        return True

    async def settle(self, key: str, disabled_key: str, delta: int, disable: bool) -> None:
        if self.fail:
            raise ConnectionError("store down")
        self.counters[key] = self.counters.get(key, 0) + delta
        if disable:
            self.disabled.add(disabled_key)


class SearchLog:
    def __init__(self, result: Any = "<untrusted_tool_result>\n[]\n</untrusted_tool_result>") -> None:
        self.queries: list[str] = []
        self.timeouts: list[float] = []
        self.result = result

    async def __call__(self, query: str, *, timeout_s: float, max_chars: int) -> str:
        self.queries.append(query)
        self.timeouts.append(timeout_s)
        if isinstance(self.result, BaseException):
            raise self.result
        return self.result


def runtime(
    model: ScriptedModel,
    *,
    store: MemoryStore | None = None,
    search: SearchLog | None = None,
    cap_usd: float = 1.0,
    search_cap: int = 30,
    prices: dict | None = None,
) -> LangChainAgentRuntime:
    store = store or MemoryStore()
    return LangChainAgentRuntime(
        model_builder=model.build,
        spend=SpendGuard(store, PRICES if prices is None else prices, cap_usd),
        search_quota=SearchQuota(store, search_cap) if search else None,
        search=search,
    )


def run_input(*, tools: tuple[str, ...] = (), **limits: Any) -> AgentRunInput:
    return AgentRunInput(
        request_id=uuid.uuid4(),
        tenant_id="tenant-a",
        messages=(ChatMessage(role="user", content="hello"),),
        model=ENTRY,
        tool_ids=tools,
        limits=AgentLimits(**limits),
    )
