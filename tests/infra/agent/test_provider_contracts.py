"""Tool calling through the real provider SDKs with a fake transport.

Request shape and response parsing only: no network, credentials or paid call.
It does not show that a real model chooses to call the tool.
"""

import base64
import dataclasses
import functools
import json

import boto3
import google.auth
import pytest
from botocore.stub import Stubber
from google.auth.credentials import AnonymousCredentials
from google.genai import _api_client, errors

from app.core.domain.agent_runtime import AgentRunError, AgentStopReason
from app.core.domain.manual_model_catalog import ManualModelEntry
from app.infra.agent.langchain_runtime import LangChainAgentRuntime
from app.infra.agent.model_factory import build_chat_model
from app.infra.agent.quotas import ModelPrice, SearchQuota, SpendGuard
from tests.infra.agent.agent_support import PRICES, MemoryStore, SearchLog, run_input

pytestmark = pytest.mark.asyncio

NEMOTRON = ManualModelEntry(
    "n", True, "N", "", "bedrock", "nvidia.nemotron-nano-3-30b", "us-east-1", 1024, ("chat", "agent")
)
GEMINI = ManualModelEntry(
    "g", True, "G", "", "vertex", "gemini-3.5-flash-lite", "global", 1024, ("chat", "agent")
)


async def _run(entry: ManualModelEntry, search: SearchLog):
    store = MemoryStore()
    price = next(iter(PRICES.values()))
    runtime = LangChainAgentRuntime(
        model_builder=functools.partial(build_chat_model, vertex_project_id="example-project"),
        spend=SpendGuard(store, {(entry.provider, entry.model): ModelPrice(
            price.input_usd_per_1m, price.output_usd_per_1m, price.as_of)}, 1.0),
        search_quota=SearchQuota(store, 30),
        search=search,
    )
    return await runtime.run(dataclasses.replace(run_input(tools=("web_search",)), model=entry))


@pytest.mark.parametrize("reasoning", [False, True])
async def test_bedrock_converse_tool_round_trip(monkeypatch, reasoning):
    session = boto3.session.Session(aws_access_key_id="x", aws_secret_access_key="x")
    client = session.client("bedrock-runtime", region_name="us-east-1")
    control = session.client("bedrock", region_name="us-east-1")
    sent: list[dict] = []
    client.meta.events.register(
        "provide-client-params.bedrock-runtime.Converse",
        lambda params, **kwargs: sent.append(dict(params)),
    )
    thinking = [{"reasoningContent": {"reasoningText": {"text": "thinking"}}}] if reasoning else []
    stub = Stubber(client)
    for content, stop in (
        (thinking + [
            {"toolUse": {"toolUseId": name, "name": "web_search", "input": {"query": name}}}
            for name in ("a", "b")
        ], "tool_use"),
        (thinking + [{"text": "done"}], "end_turn"),
    ):
        stub.add_response("converse", {
            "output": {"message": {"role": "assistant", "content": content}},
            "stopReason": stop,
            "usage": {"inputTokens": 50, "outputTokens": 20, "totalTokens": 70},
            "metrics": {"latencyMs": 1},
        })
    stub.activate()

    class FakeSession:
        def client(self, service, **kwargs):
            return client if service == "bedrock-runtime" else control

    monkeypatch.setattr(boto3.session, "Session", FakeSession)
    search = SearchLog()

    result = await _run(NEMOTRON, search)

    assert result.text == "done"
    assert sorted(search.queries) == ["a", "b"]
    assert [(c.input_tokens, c.output_tokens) for c in result.model_calls] == [(50, 20), (50, 20)]
    assert [t["toolSpec"]["name"] for t in sent[0]["toolConfig"]["tools"]] == ["web_search"]
    assert sent[0]["inferenceConfig"] == {"maxTokens": 1024}
    last = sent[1]["messages"][-1]
    assert [next(iter(block)) for block in last["content"]] == ["toolResult", "toolResult"]
    assert [m["role"] for m in sent[1]["messages"]] == ["user", "assistant", "user"]


def _vertex_transport(monkeypatch, replies):
    sent: list[tuple[dict, float]] = []

    def request_once(self, http_request, stream=False):
        data = http_request.data
        sent.append((data if isinstance(data, dict) else json.loads(data), http_request.timeout))
        reply = replies[min(len(sent), len(replies)) - 1]
        if isinstance(reply, int):
            raise errors.APIError(reply, {"error": {"code": reply, "message": "fake"}})
        return _api_client.HttpResponse({}, [json.dumps(reply)])

    monkeypatch.setattr(_api_client.BaseApiClient, "_request_once", request_once)
    monkeypatch.setattr(google.auth, "default", lambda *a, **k: (AnonymousCredentials(), "example-project"))
    monkeypatch.setattr(_api_client.BaseApiClient, "_access_token", lambda self: "x")
    return sent


async def test_vertex_function_calling_round_trip(monkeypatch):
    signature = base64.b64encode(b"signature").decode()
    usage = {"promptTokenCount": 50, "candidatesTokenCount": 10, "thoughtsTokenCount": 15,
             "totalTokenCount": 75}

    def reply(*parts):
        return {"candidates": [{"content": {"role": "model", "parts": list(parts)}, "finishReason": "STOP"}],
                "usageMetadata": usage}

    sent = _vertex_transport(monkeypatch, [
        reply({"functionCall": {"name": "web_search", "args": {"query": "a"}},
               "thoughtSignature": signature},
              {"functionCall": {"name": "web_search", "args": {"query": "b"}}}),
        reply({"text": "done"}),
    ])
    search = SearchLog()

    result = await _run(GEMINI, search)

    assert result.text == "done"
    assert sorted(search.queries) == ["a", "b"]
    # Thinking tokens are billed as output and must be counted as such.
    assert [(c.input_tokens, c.output_tokens) for c in result.model_calls] == [(50, 25), (50, 25)]
    request, timeout = sent[0]
    assert [f["name"] for t in request["tools"] for f in t["functionDeclarations"]] == ["web_search"]
    assert request["generationConfig"]["maxOutputTokens"] == 1024
    assert 0 < timeout <= 30
    _, called, answered = sent[1][0]["contents"]
    assert "thoughtSignature" in called["parts"][0]
    assert ["functionResponse" in part for part in answered["parts"]] == [True, True]


@pytest.mark.parametrize("status", [429, 503])
async def test_vertex_retryable_error_is_attempted_once(monkeypatch, status):
    sent = _vertex_transport(monkeypatch, [status])

    with pytest.raises(AgentRunError) as caught:
        await _run(GEMINI, SearchLog())

    assert caught.value.reason is AgentStopReason.model_error
    assert len(sent) == 1


@pytest.mark.parametrize(("remaining_s", "expected_s"), [(6.2, 6.2), (0.0004, 0.001)])
async def test_vertex_transport_timeout_is_the_remaining_time(monkeypatch, remaining_s, expected_s):
    """Not rounded up; and never 0 ms, which the SDK reads as no timeout."""
    sent = _vertex_transport(monkeypatch, [{"candidates": [{"content": {"role": "model", "parts": [{"text": "x"}]},
                                                            "finishReason": "STOP"}]}])
    model = build_chat_model(GEMINI, timeout_s=remaining_s, vertex_project_id="example-project")

    model.invoke("hello")

    assert sent[0][1] == pytest.approx(expected_s)
