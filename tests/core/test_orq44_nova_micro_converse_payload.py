"""ORQ-44 Stage B (T6): the Converse payload of the Task Model candidate, without calls.

Amazon Nova Micro is reached through the existing generic Bedrock Converse adapter.
These tests confirm, with a fake runtime client and no network, that a title-sized
request carries exactly the documented fields and the output cap, that nothing
reasoning-related is sent, and that the model is not in the effective catalog. They
add no model to any catalog and make no provider call.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from types import SimpleNamespace
from uuid import uuid4

import pytest

from app.core.domain.manual_model_catalog import parse_manual_model_catalog
from app.core.domain.provider import ProviderInput
from app.core.providers.bedrock_provider import BedrockProvider, BedrockProviderConfig
from app.core.settings import Settings

NOVA_MICRO = "amazon.nova-micro-v1:0"
TITLE_SYSTEM = "Write a title of at most five words for the conversation. Reply with the title only."


@dataclass
class _RecordingClient:
    response: dict

    def __post_init__(self) -> None:
        self.converse_calls: list[dict] = []

    def converse(self, **kwargs):
        self.converse_calls.append(kwargs)
        return self.response

    def close(self) -> None:  # pragma: no cover - interface completeness
        pass


def _response(text: str = "Rotating AWS keys", *, output_tokens: int = 4, stop: str = "end_turn") -> dict:
    return {
        "output": {"message": {"role": "assistant", "content": [{"text": text}]}},
        "stopReason": stop,
        "usage": {"inputTokens": 40, "outputTokens": output_tokens, "totalTokens": 40 + output_tokens},
        "metrics": {"latencyMs": 120},
    }


def _provider(client: _RecordingClient) -> BedrockProvider:
    config = BedrockProviderConfig(
        region="us-east-1",
        model=NOVA_MICRO,
        prompt_version="title-prompt-test",
        timeout_s=1.0,
        max_attempts=1,
        backoff_base_ms=0,
        backoff_max_ms=0,
    )
    return BedrockProvider(config, runtime_client=client)


def _title_input(*, max_tokens: int | None = 32) -> ProviderInput:
    return ProviderInput(
        request_id=uuid4(),
        messages=[
            SimpleNamespace(role="system", content=TITLE_SYSTEM),
            SimpleNamespace(role="user", content="How do I rotate AWS keys safely?"),
        ],
        temperature=0.0,
        max_tokens=max_tokens,
    )


@pytest.mark.asyncio
async def test_nova_micro_receives_the_generic_converse_payload_with_the_output_cap() -> None:
    client = _RecordingClient(_response())

    await _provider(client).generate(_title_input())

    assert client.converse_calls == [
        {
            "modelId": NOVA_MICRO,
            "messages": [{"role": "user", "content": [{"text": "How do I rotate AWS keys safely?"}]}],
            "system": [{"text": TITLE_SYSTEM}],
            "inferenceConfig": {"temperature": 0.0, "maxTokens": 32},
        }
    ]


@pytest.mark.asyncio
async def test_the_payload_requests_no_reasoning_or_model_specific_fields() -> None:
    client = _RecordingClient(_response())

    await _provider(client).generate(_title_input())

    (call,) = client.converse_calls
    assert set(call) <= {"modelId", "messages", "system", "inferenceConfig"}
    assert set(call["inferenceConfig"]) <= {"temperature", "maxTokens"}
    # Amazon documents a reasoning request field only for other Nova models; none is sent here.
    assert "additionalModelRequestFields" not in call
    assert "reasoningConfig" not in json.dumps(call)


@pytest.mark.asyncio
@pytest.mark.parametrize("cap", [1, 32, 10_000])
async def test_the_adapter_forwards_the_cap_unchanged(cap: int) -> None:
    client = _RecordingClient(_response())

    await _provider(client).generate(_title_input(max_tokens=cap))

    assert client.converse_calls[0]["inferenceConfig"]["maxTokens"] == cap


@pytest.mark.asyncio
async def test_without_a_cap_the_adapter_sends_none() -> None:
    # The adapter never invents a bound: whoever builds a title request must always set one.
    client = _RecordingClient(_response())

    await _provider(client).generate(_title_input(max_tokens=None))

    assert "maxTokens" not in client.converse_calls[0].get("inferenceConfig", {})


@pytest.mark.asyncio
async def test_output_tokens_are_the_provider_measured_usage_not_an_estimate() -> None:
    client = _RecordingClient(_response("Rotating AWS keys safely", output_tokens=32, stop="max_tokens"))

    result = await _provider(client).generate(_title_input())

    assert result.model_version == NOVA_MICRO
    assert result.output_tokens == 32  # a cost-bound check compares this with the cap that was sent
    assert result.input_tokens == 40


def test_the_model_is_not_in_the_effective_catalog_and_needs_explicit_approval() -> None:
    entry = {
        "id": "nova-micro", "enabled": True, "display_name": "Amazon Nova Micro",
        "description": "Task candidate", "provider": "bedrock", "model": NOVA_MICRO,
        "location": "us-east-1", "max_output_tokens": 64,
    }

    # Nothing is configured by default.
    assert Settings(_env_file=None).manual_model_catalog_json == "[]"
    assert parse_manual_model_catalog().entries == ()
    # An entry is rejected until the exact provider, model and location are approved ...
    with pytest.raises(ValueError):
        parse_manual_model_catalog(json.dumps([entry]))
    # ... and then the model id itself passes the catalog pattern: adding it is configuration only.
    approved = frozenset({("bedrock", NOVA_MICRO, "us-east-1")})
    parsed = parse_manual_model_catalog(json.dumps([entry]), allowed_models=approved)
    assert [item.model for item in parsed.entries] == [NOVA_MICRO]
