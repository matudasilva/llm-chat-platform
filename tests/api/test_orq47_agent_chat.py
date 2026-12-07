"""AC2, AC4, AC6, AC8: the opt-in agent path through the installed /chat route."""

import dataclasses
import json
import uuid

import httpx
import pytest
from pydantic import SecretStr

import app.api.deps as deps
import app.api.routes.chat as route
import app.core.domain.provider_factory as factory
import app.infra.agent.factory as agent_factory
from app.api.deps import get_chat_memory_context
from app.core.domain.chat_memory import ChatMemoryContext
from app.core.domain.manual_model_catalog import build_chat_generation
from app.core.domain.types import ChatMessage
from app.core.settings import settings
from app.infra.db.session import get_db
from app.main import app
from app.models.conversation import Conversation
from app.models.usage_event import UsageEvent
from app.schemas.chat import ChatRequest
from tests.api.test_chat_response_cache import FakeAsyncSession, FakeCache
from tests.infra.agent.agent_support import (
    MemoryStore,
    ScriptedModel,
    SearchLog,
    answer,
    runtime,
    search_request,
)

TENANT = "tenant-a"
PLAIN_DONE_KEYS = {
    "request_id", "conversation_id", "user_message_id", "assistant_message_id", "status", "sources",
}


class AgentSession(FakeAsyncSession):
    def __init__(self) -> None:
        super().__init__()
        self.usage: list[UsageEvent] = []

    def add(self, obj) -> None:
        super().add(obj)
        if isinstance(obj, UsageEvent):
            self.usage.append(obj)

    async def scalar(self, statement):
        conversation_id = next(iter(statement.compile().params.values()))
        conversation = self._store.get((Conversation, conversation_id))
        return None if conversation is None else conversation.tenant_id

    def seed(self, tenant_id: str) -> uuid.UUID:
        conversation = Conversation(id=uuid.uuid4(), tenant_id=tenant_id)
        self._store[(Conversation, conversation.id)] = conversation
        return conversation.id


def _configuration(*, enabled=True, search_key=True):
    cfg = settings.model_copy(deep=True)
    cfg.chat_rag_augmentation_enabled = False
    cfg.conversation_history_enabled = False
    cfg.rag_request_metrics_enabled = False
    cfg.agent_mode_enabled = enabled
    cfg.agent_search_api_key = SecretStr("test-key") if search_key else None
    cfg.manual_model_allowlist_json = json.dumps([["bedrock", "model-a", "us-east-1"]])
    entry = {"enabled": True, "display_name": "M", "description": "", "provider": "bedrock",
             "model": "model-a", "location": "us-east-1", "max_output_tokens": 100}
    cfg.manual_model_catalog_json = json.dumps([
        {**entry, "id": "agentic", "supported_roles": ["chat", "agent"]},
        {**entry, "id": "plain"},
        {**entry, "id": "agent-only", "supported_roles": ["agent"]},
    ])
    return build_chat_generation(cfg)


class Harness:
    def __init__(self, monkeypatch, *script, **configuration) -> None:
        self.session = AgentSession()
        self.model = ScriptedModel(*(script or (answer(),)))
        self.search = SearchLog()
        self.store = MemoryStore()
        self.db_opened = 0
        self.cache = FakeCache()
        monkeypatch.setattr(app.state, "chat_generation", _configuration(**configuration), raising=False)
        monkeypatch.setattr(route, "get_chat_response_cache", lambda: self.cache)
        monkeypatch.setattr(
            agent_factory, "build_agent_runtime",
            lambda cfg: runtime(self.model, store=self.store, search=self.search),
        )

        async def override_db():
            self.db_opened += 1
            yield self.session

        monkeypatch.setitem(app.dependency_overrides, get_db, override_db)

    async def post(self, **body):
        payload = {"message": "hello", "stream": True, "model_id": "agentic", "agent": True, **body}
        payload = {key: value for key, value in payload.items() if value is not None}
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            return await client.post("/chat", headers={"X-Tenant-ID": TENANT}, json=payload)


def _events(response) -> list[tuple[str, str]]:
    events = []
    for frame in response.text.strip().split("\n\n"):
        lines = frame.split("\n")
        events.append((lines[0].removeprefix("event: "),
                       "\n".join(line.removeprefix("data: ") for line in lines[1:])))
    return events


@pytest.mark.parametrize(
    ("configuration", "body"),
    [
        ({"enabled": False}, {}),
        ({}, {"stream": False}),
        ({}, {"model_id": None}),
        ({}, {"model_id": "plain"}),
        ({}, {"model_id": "agent-only"}),
        ({}, {"agent": False, "agent_search": True}),
        ({"search_key": False}, {"agent_search": True}),
    ],
)
async def test_invalid_opt_in_is_422_before_any_spend(monkeypatch, configuration, body):
    harness = Harness(monkeypatch, **configuration)

    response = await harness.post(**body)

    assert response.status_code == 422
    assert harness.model.calls == [] and harness.db_opened == 0 and harness.store.counters == {}


async def test_tool_run_persists_one_exchange_with_usage_and_agent_summary(monkeypatch):
    harness = Harness(monkeypatch, search_request(), answer("it is sunny"))

    events = _events(await harness.post(agent_search=True))

    assert [name for name, _ in events] == ["token", "done"]
    assert events[0][1] == "it is sunny"
    done = json.loads(events[1][1])
    assert set(done) == PLAIN_DONE_KEYS | {"agent"} and done["sources"] == []
    assert done["agent"]["stop_reason"] == "completed" and done["agent"]["model_call_count"] == 2
    assert [(c["name"], c["status"]) for c in done["agent"]["tool_calls"]] == [("web_search", "ok")]
    assert [(m.role.value, m.content) for m in harness.session.messages] == [
        ("user", "hello"), ("assistant", "it is sunny"),
    ]
    # AC8: one row per model call, one request id, exactly one linked for feedback.
    usage = harness.session.usage
    assert len(usage) == 2 and len({row.request_id for row in usage}) == 1
    assert [str(row.message_id) for row in usage if row.message_id] == [done["assistant_message_id"]]
    assert {row.prompt_version for row in usage} == {"agent-v1"}
    assert harness.cache.reads == harness.cache.writes == 0


async def test_search_is_not_available_without_its_own_opt_in(monkeypatch):
    harness = Harness(monkeypatch, search_request(), answer())

    events = _events(await harness.post())

    assert events == [("error", '{"error_kind":"agent_model_error","retryable":false}')]
    assert harness.search.queries == [] and harness.session.messages == []


@pytest.mark.parametrize(
    ("script", "kind"),
    [
        (RuntimeError("boom"), "agent_model_error"),
        (answer(usage=None), "agent_usage_missing"),
        (search_request(), "agent_search_limit"),
    ],
)
async def test_failed_run_persists_nothing(monkeypatch, script, kind):
    harness = Harness(monkeypatch, script)

    events = _events(await harness.post(agent_search=True))

    assert [name for name, _ in events] == ["error"]
    assert json.loads(events[0][1])["error_kind"] == kind
    assert harness.session.messages == [] and harness.session.usage == []


@pytest.mark.parametrize("owner", [None, "tenant-b"])
async def test_unknown_or_foreign_conversation_spends_nothing(monkeypatch, owner):
    harness = Harness(monkeypatch)
    conversation_id = uuid.uuid4() if owner is None else harness.session.seed(owner)

    events = _events(await harness.post(conversation_id=str(conversation_id)))

    assert events == [("error", '{"error_kind":"not_found"}')]
    assert harness.model.calls == [] and harness.store.counters == {}
    assert harness.session.messages == []


@pytest.mark.parametrize("change", ["removed", "reassigned"])
async def test_conversation_changed_during_the_run_is_not_written(monkeypatch, change):
    harness = Harness(monkeypatch)
    conversation_id = harness.session.seed(TENANT)

    def mutate_then_answer():
        key = (Conversation, conversation_id)
        if change == "removed":
            del harness.session._store[key]
        else:
            harness.session._store[key].tenant_id = "tenant-b"
        return answer()

    harness.model.script = [mutate_then_answer]

    events = _events(await harness.post(conversation_id=str(conversation_id)))

    assert events[-1] == ("error", '{"error_kind":"not_found"}')
    assert harness.session.messages == [] and harness.session.usage == []
    assert sum(harness.store.counters.values()) == 15  # the spend stays recorded


async def test_history_reaches_the_model_and_retrieval_is_skipped(monkeypatch):
    harness = Harness(monkeypatch)
    configuration = app.state.chat_generation.settings.replace(
        chat_rag_augmentation_enabled=True, conversation_history_enabled=True
    )
    monkeypatch.setattr(
        app.state, "chat_generation",
        dataclasses.replace(app.state.chat_generation, settings=configuration),
    )

    async def memory(payload: ChatRequest):
        return ChatMemoryContext(messages=(ChatMessage(role="user", content="earlier turn"),))

    monkeypatch.setitem(app.dependency_overrides, get_chat_memory_context, memory)
    monkeypatch.setattr(
        deps, "build_retrieval_pipeline", lambda *a, **k: pytest.fail("retrieval ran")
    )

    events = _events(await harness.post())

    assert [name for name, _ in events] == ["token", "done"]
    seen = [m.content for m in harness.model.seen_messages[0] if m.type == "human"]
    assert seen == ["earlier turn", "hello"]


async def test_plain_streaming_done_is_unchanged_with_the_flag_on(monkeypatch):
    harness = Harness(monkeypatch)

    class FakeBedrock:
        def __init__(self, cfg):
            pass

        async def stream(self, input):
            from app.core.domain.provider import ProviderResult, ProviderStreamResult, ProviderStreamSession

            result = ProviderResult(content="hi", provider="bedrock", model_version="model-a", prompt_version="v1")

            async def chunks():
                yield "hi"

            async def final():
                return ProviderStreamResult(content="hi", provider_result=result)

            return ProviderStreamSession(chunks=chunks(), get_final_result=final)

    monkeypatch.setattr(factory, "BedrockProvider", FakeBedrock)

    events = _events(await harness.post(agent=False))

    assert set(json.loads(events[-1][1])) == PLAIN_DONE_KEYS
    assert harness.model.calls == [] and len(harness.session.usage) == 1
