"""Dependency gate (ADR-022): `create_agent` exposes the allowlist and nothing else."""

import itertools
from typing import Any

from langchain.agents import create_agent
from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
from langchain_core.messages import AIMessage
from langchain_core.tools import tool

FORGED = ["read_file", "write_file", "edit_file", "ls", "execute", "task", "write_todos"]


@tool
def web_search(query: str) -> str:
    """Search the web."""
    return "result"


class _RecordingModel(GenericFakeChatModel):
    bound: list = []

    def bind_tools(self, tools: Any, **kwargs: Any) -> "_RecordingModel":
        self.bound.append([item.name for item in tools])
        return self


def test_only_allowlisted_tools_are_bound_dispatchable_and_executed() -> None:
    calls = [{"name": name, "args": {}, "id": name} for name in FORGED]
    model = _RecordingModel(
        messages=itertools.chain(
            [AIMessage(content="", tool_calls=calls)],
            (AIMessage(content="done") for _ in itertools.count()),
        )
    )
    model.bound.clear()
    graph = create_agent(model, tools=[web_search])

    result = graph.invoke({"messages": [("user", "hi")]})

    assert model.bound == [["web_search"], ["web_search"]]
    assert list(graph.get_graph().nodes["tools"].data.tools_by_name) == ["web_search"]
    answers = [message for message in result["messages"] if message.type == "tool"]
    assert [message.name for message in answers] == FORGED
    assert {message.status for message in answers} == {"error"}
