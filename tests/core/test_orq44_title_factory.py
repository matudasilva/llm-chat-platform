"""ORQ-44 Stage C: startup resolution of the Task Model, the adapter seam and the single-attempt rule (AC13)."""

from __future__ import annotations

import json
import uuid
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from app.core.domain import title_model_factory
from app.core.domain.conversation_title_contract import SYSTEM_PROMPT, title_contract_hash
from app.core.domain.manual_model_catalog import build_chat_generation
from app.core.domain.provider_factory import (
    BEDROCK_TITLE_PROFILE, build_manual_provider_resolver, build_title_provider, title_adapter_profile,
)
from app.core.settings import Settings, settings
from app.core.domain.routing.routing_types import RoutingContext

NOVA = ("bedrock", "amazon.nova-micro-v1:0", "us-east-1")
OTHER = ("bedrock", "amazon.nova-lite-v1:0", "us-east-1")
STAMP = title_contract_hash(provider="bedrock", model=NOVA[1], location=NOVA[2], adapter_profile=BEDROCK_TITLE_PROFILE,
                            extract_chars=500, output_tokens=32)
OTHER_STAMP = title_contract_hash(provider="bedrock", model=OTHER[1], location=OTHER[2], adapter_profile=BEDROCK_TITLE_PROFILE,
                                extract_chars=500, output_tokens=32)
WEST_STAMP = title_contract_hash(provider="bedrock", model=NOVA[1], location="us-west-2", adapter_profile=BEDROCK_TITLE_PROFILE,
                                 extract_chars=500, output_tokens=32)


class FakeClient:
    def __init__(self, response=None, error=None) -> None:
        self.calls: list[dict] = []
        self.closed = False
        self._response, self._error = response, error

    def converse(self, **kwargs):
        self.calls.append(kwargs)
        if self._error is not None:
            raise self._error
        return self._response or {
            "output": {"message": {"role": "assistant", "content": [{"text": "Rotating AWS keys"}]}},
            "stopReason": "end_turn", "usage": {"inputTokens": 140, "outputTokens": 5, "totalTokens": 145}}

    def close(self) -> None:
        self.closed = True


def entry(model_id: str, triple: tuple, **extra) -> dict:
    provider, model, location = triple
    return {"id": model_id, "enabled": True, "display_name": model_id, "description": "", "provider": provider,
            "model": model, "location": location, "max_output_tokens": 32, **extra}


def generation(*entries: dict, allowed=(NOVA, OTHER), **overrides):
    configuration = settings.model_copy(deep=True)
    configuration.manual_model_allowlist_json = json.dumps([list(item) for item in allowed])
    configuration.manual_model_catalog_json = json.dumps(list(entries))
    configuration.conversation_title_enabled = True
    configuration.task_model_id = "title-1"
    for name, value in overrides.items():
        setattr(configuration, name, value)  # assignment is not validated: these model a misconfiguration
    return build_chat_generation(configuration)


@pytest.fixture
def client(monkeypatch: pytest.MonkeyPatch) -> FakeClient:
    shared = FakeClient()
    built: list[dict] = []
    monkeypatch.setattr(title_model_factory, "build_title_runtime_client",
                        lambda cfg, **kw: built.append({"cfg": cfg, **kw}) or shared)
    shared.built = built  # type: ignore[attr-defined]
    return shared


def eligible_entry(**extra) -> dict:
    return entry("title-1", NOVA, supported_roles=["task"], title_contract=STAMP, **extra)


class NoWriter:
    pass


def test_an_eligible_entry_yields_an_upgrader_and_builds_one_shared_client(client: FakeClient) -> None:
    upgrader = title_model_factory.build_title_upgrader(generation(eligible_entry()), NoWriter())
    assert upgrader is not None
    assert len(client.built) == 1 and client.built[0]["provider"] == "bedrock" and client.built[0]["model"] == NOVA[1]
    assert client.built[0]["cfg"].bedrock_max_attempts == 1 and client.built[0]["cfg"].provider_timeout_s == 2.0
    upgrader.shutdown()
    assert client.closed  # the shared client is closed at shutdown


@pytest.mark.parametrize(("label", "build"), [
    ("flag off", lambda: generation(eligible_entry(), conversation_title_enabled=False)),
    ("no task model id", lambda: generation(eligible_entry(), task_model_id="")),
    ("id not in the catalog", lambda: generation(eligible_entry(), task_model_id="missing")),
    ("entry without the task role", lambda: generation(entry("title-1", NOVA, title_contract=None))),
    ("disabled entry", lambda: generation({**eligible_entry(), "enabled": False})),
    ("no stamp recorded", lambda: generation(entry("title-1", NOVA, supported_roles=["task"]))),
    ("stamp of another model", lambda: generation(entry("title-1", OTHER, supported_roles=["task"], title_contract=STAMP))),
    ("self-consistent stamp for another model", lambda: generation(
        entry("title-1", OTHER, supported_roles=["task"], title_contract=OTHER_STAMP), allowed=(OTHER,))),
    ("self-consistent stamp for another location", lambda: generation(
        entry("title-1", ("bedrock", NOVA[1], "us-west-2"), supported_roles=["task"], title_contract=WEST_STAMP),
        allowed=(("bedrock", NOVA[1], "us-west-2"),))),
    ("another location", lambda: generation(entry("title-1", ("bedrock", NOVA[1], "us-west-2"), supported_roles=["task"], title_contract=STAMP),
                                            allowed=(NOVA, ("bedrock", NOVA[1], "us-west-2")))),
    ("lower extract length", lambda: generation(eligible_entry(), conversation_title_extract_chars=499)),
    ("higher extract length", lambda: generation(eligible_entry(), conversation_title_extract_chars=501)),
    ("lower output cap", lambda: generation(eligible_entry(), conversation_title_output_tokens=31)),
    ("higher output cap", lambda: generation(eligible_entry(), conversation_title_output_tokens=33)),
])
def test_an_ineligible_model_never_gets_a_client_or_a_call(client: FakeClient, label: str, build) -> None:
    assert title_model_factory.build_title_upgrader(build(), NoWriter()) is None, label
    assert client.built == [] and client.calls == []


def test_an_adapter_without_a_profile_is_ineligible(client: FakeClient) -> None:
    vertex = ("vertex", "gemini-3.5-flash-lite", "global")
    stamp = title_contract_hash(provider="vertex", model=vertex[1], location="global", adapter_profile="anything",
                                extract_chars=500, output_tokens=32)
    built = generation(entry("title-1", vertex, supported_roles=["task"], title_contract=stamp), allowed=(vertex,),
                       manual_vertex_enabled=True, vertex_project_id="project-1")
    assert title_adapter_profile("vertex") is None and title_adapter_profile("stub") is None
    assert title_model_factory.build_title_upgrader(built, NoWriter()) is None and client.built == []


def test_a_client_that_cannot_be_built_leaves_only_the_deterministic_title(monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(cfg, **kw):
        raise RuntimeError("sdk missing")
    monkeypatch.setattr(title_model_factory, "build_title_runtime_client", boom)
    assert title_model_factory.build_title_upgrader(generation(eligible_entry()), NoWriter()) is None


def _title_input():
    from app.core.domain.provider import ProviderInput
    from app.core.domain.types import ChatMessage
    return ProviderInput(request_id=uuid.uuid4(), messages=[ChatMessage(role="system", content=SYSTEM_PROMPT),
                                                            ChatMessage(role="user", content="How do I rotate AWS keys safely?")],
                         temperature=0.0, max_tokens=32)


def _provider(client: FakeClient, **cfg):
    config = generation(eligible_entry()).settings.replace(provider_timeout_s=2.0, bedrock_max_attempts=1, vertex_max_attempts=1, **cfg)
    return build_title_provider(config, provider="bedrock", model=NOVA[1], location=NOVA[2], output_cap=32, runtime_client=client)


@pytest.mark.asyncio
async def test_the_payload_and_the_adapter_profile_are_pinned_together(client: FakeClient) -> None:
    await _provider(client).generate(_title_input())
    (call,) = client.calls
    # If the request shape changes, this test and the profile string change together, and so does the stamp.
    assert BEDROCK_TITLE_PROFILE == "converse;standard-tier;text-only"
    assert set(call) == {"modelId", "messages", "system", "inferenceConfig"}
    assert call["inferenceConfig"] == {"temperature": 0.0, "maxTokens": 32}
    assert call["modelId"] == NOVA[1] and call["system"] == [{"text": SYSTEM_PROMPT}]
    assert call["messages"] == [{"role": "user", "content": [{"text": "How do I rotate AWS keys safely?"}]}]
    assert not {"serviceTier", "performanceConfig", "additionalModelRequestFields", "guardrailConfig", "toolConfig"} & set(call)


@pytest.mark.asyncio
async def test_the_shared_client_is_reused_and_never_closed_by_the_adapter(client: FakeClient) -> None:
    provider = _provider(client)
    await provider.generate(_title_input())
    await provider.generate(_title_input())
    assert len(client.calls) == 2 and client.closed is False


@pytest.mark.asyncio
async def test_the_output_cap_is_enforced_even_if_the_request_asks_for_more(client: FakeClient) -> None:
    provider = _provider(client)
    request = _title_input()
    await provider.generate(type(request)(request_id=request.request_id, messages=request.messages, temperature=0.0, max_tokens=500))
    assert client.calls[0]["inferenceConfig"]["maxTokens"] == 32


@pytest.mark.asyncio
async def test_a_retryable_error_produces_exactly_one_converse_call() -> None:
    throttled = Exception("throttled")
    throttled.response = {"Error": {"Code": "ThrottlingException", "Message": "slow down"},  # type: ignore[attr-defined]
                          "ResponseMetadata": {"HTTPStatusCode": 429}}
    failing = FakeClient(error=throttled)
    from app.core.domain.provider_errors import ProviderError
    with pytest.raises(ProviderError) as raised:
        await _provider(failing).generate(_title_input())
    assert raised.value.retryable is True  # the adapter WOULD retry with more attempts...
    assert len(failing.calls) == 1  # ...but the settings copy allows one: one paid call


def test_the_adapter_of_the_title_path_has_one_attempt_the_title_timeout_and_the_shared_client(client: FakeClient) -> None:
    adapter = _provider(client).provider  # unwrap the output-capped wrapper
    assert adapter._cfg.max_attempts == 1 and adapter._cfg.timeout_s == 2.0 and adapter._runtime_client is client


def test_a_shared_client_is_only_supported_for_bedrock() -> None:
    with pytest.raises(ValueError):
        build_manual_provider_resolver(settings, provider="vertex", model="m", location="global", output_cap=32,
                                       vertex_enabled=True, runtime_client=object())


def test_the_chat_resolver_still_builds_the_adapter_without_a_shared_client(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: dict = {}

    class Recorder:
        def __init__(self, config, **kwargs) -> None:
            seen["kwargs"] = kwargs

    monkeypatch.setattr("app.core.domain.provider_factory.BedrockProvider", Recorder)
    resolve = build_manual_provider_resolver(settings, provider="bedrock", model="m", location="us-east-1", output_cap=32)
    resolve(RoutingContext(request_id=uuid.uuid4(), stream=False, message_length=1, estimated_tokens=1, primary_provider_available=True))
    assert seen["kwargs"] == {}  # the chat path passes nothing extra


@pytest.mark.parametrize(("name", "value", "valid"), [
    ("task_model_id", "", True), ("task_model_id", "title-1", True), ("task_model_id", "Bad Id", False),
    ("task_model_max_inflight", 4, True), ("task_model_max_inflight", 7, True), ("task_model_max_inflight", 8, False),
    ("task_model_max_inflight", 0, False),
    ("conversation_title_extract_chars", 500, True), ("conversation_title_extract_chars", 501, False),
    ("conversation_title_extract_chars", 99, False),
    ("conversation_title_output_tokens", 32, True), ("conversation_title_output_tokens", 33, False),
    ("conversation_title_output_tokens", 7, False),
    ("conversation_title_deadline_s", 3.0, True), ("conversation_title_deadline_s", 1.9, False),
    ("conversation_title_deadline_s", 10.1, False), ("conversation_title_deadline_s", float("nan"), False),
])
def test_the_settings_are_validated_at_startup(name: str, value, valid: bool) -> None:
    if valid:
        assert getattr(Settings(**{name: value}), name) == value
    else:
        with pytest.raises(ValidationError):
            Settings(**{name: value})


def test_the_defaults_leave_stage_c_off_and_inside_the_approved_contract() -> None:
    defaults = Settings()
    assert defaults.task_model_id == "" and defaults.task_model_max_inflight == 4
    assert (defaults.conversation_title_extract_chars, defaults.conversation_title_output_tokens,
            defaults.conversation_title_deadline_s) == (500, 32, 3.0)
