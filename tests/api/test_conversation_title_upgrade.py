"""ORQ-44 Stage C: the title upgrade through the real /chat routes (AC10 to AC14), SQLite flavour.

The real routes, a real SQLAlchemy session and the real ``SqlTitleWriter`` run; only the Task Model
provider is a fake. The PostgreSQL flavour is ``test_conversation_title_upgrade_postgres.py``.
"""

from __future__ import annotations

import asyncio
import json
import threading
import uuid

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

from app.core.domain.conversation_title_upgrade import TitleTarget, TitleUpgrader
from app.infra.db.conversation_titles import SqlTitleWriter
from app.main import app
from tests.api.conversation_title_support import TitleHarness, create_sqlite_schema, parse_sse
from tests.core.test_orq44_title_upgrader import FakeProvider

pytestmark = pytest.mark.asyncio
STREAM_MODES = pytest.mark.parametrize("stream", [False, True], ids=["json", "sse"])
MESSAGE = "How do I rotate AWS keys safely?"


@pytest.fixture
async def harness(monkeypatch: pytest.MonkeyPatch):
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    await create_sqlite_schema(engine)
    built = TitleHarness(engine, monkeypatch)
    built.use(enabled=True)
    yield built
    await engine.dispose()


@pytest.fixture
def install(monkeypatch: pytest.MonkeyPatch, harness: TitleHarness):
    """Install a title upgrader whose provider is a fake and whose writer is the real SQL writer."""
    created: list[TitleUpgrader] = []

    def _install(provider, *, provider_name: str = "stub", deadline_s: float = 1.2, max_inflight: int = 4) -> TitleUpgrader:
        target = TitleTarget(entry_id="title-1", provider=provider_name, make_provider=lambda: provider,
                             extract_chars=500, output_tokens=32, deadline_s=deadline_s)
        monkeypatch.setattr(app.state, "title_sessionmaker", harness.maker, raising=False)
        upgrader = TitleUpgrader(target, SqlTitleWriter(app), max_inflight=max_inflight)
        monkeypatch.setattr(app.state, "title_upgrader", upgrader, raising=False)
        created.append(upgrader)
        return upgrader

    yield _install
    for item in created:
        item.shutdown()


async def titles(harness: TitleHarness) -> list[tuple]:
    return await harness.rows("SELECT tenant_id, title FROM conversations")


async def title_usage(harness: TitleHarness) -> list[tuple]:
    return await harness.rows(
        "SELECT prompt_version, status, error_message, message_id, conversation_id FROM usage_events WHERE prompt_version = 'conversation-title-v1'")


# --- the upgrade ------------------------------------------------------------------------


@STREAM_MODES
async def test_a_new_conversation_title_is_upgraded_after_the_commit(harness, install, stream: bool) -> None:
    provider = FakeProvider("Rotating AWS keys")
    upgrader = install(provider)

    response = await harness.chat(MESSAGE, stream=stream)

    assert response.status_code == 200
    assert await titles(harness) == [("tenant-a", "Rotating AWS keys")]
    assert len(provider.calls) == 1  # one effective inference call
    assert await harness.rows("SELECT count(*) FROM messages") == [(2,)]  # nothing else was touched
    assert await title_usage(harness) == [("conversation-title-v1", "success", None, None, None)]
    assert upgrader.counters["upgraded"] == 1


@STREAM_MODES
@pytest.mark.parametrize("failure", ["provider_error", "invalid_output", "timeout"])
async def test_a_failing_step_changes_nothing_the_client_or_the_business_rows_can_see(harness, install, stream: bool, failure: str) -> None:
    baseline = await _baseline(harness, stream)
    from app.core.domain.provider_errors import ProviderError, ProviderErrorKind
    provider = {
        "provider_error": FakeProvider(error=ProviderError(kind=ProviderErrorKind.upstream, message="x", provider="bedrock")),
        "invalid_output": FakeProvider("two\nlines"),
        "timeout": FakeProvider(block=True),
    }[failure]
    install(provider, deadline_s=1.2)
    try:
        response = await harness.chat(MESSAGE, tenant="tenant-b", stream=stream)
    finally:
        provider.release.set()

    assert response.status_code == 200
    assert _shape(response, stream) == baseline["shape"]  # same status, body keys and SSE sequence
    assert await harness.rows("SELECT title FROM conversations WHERE tenant_id = 'tenant-b'") == [(MESSAGE,)]  # the fallback stays
    assert await harness.rows("SELECT count(*) FROM messages WHERE tenant_id = 'tenant-b'") == [(2,)]
    ((_, status, kind, *_),) = await title_usage(harness)
    assert (status, kind) == {"provider_error": ("error", "upstream"), "invalid_output": ("error", "invalid_output"),
                              "timeout": ("timeout", "timeout")}[failure]


async def _baseline(harness: TitleHarness, stream: bool) -> dict:
    """The same request with the step off: what the client sees without Stage C."""
    previous = getattr(app.state, "title_upgrader", None)
    app.state.title_upgrader = None
    try:
        response = await harness.chat(MESSAGE, tenant="tenant-baseline", stream=stream)
    finally:
        app.state.title_upgrader = previous
    return {"shape": _shape(response, stream)}


def _shape(response, stream: bool):
    if stream:
        return [event for event, _ in parse_sse(response.text)]
    body = response.json()
    return sorted(body)


async def test_the_step_does_nothing_with_the_flag_off_for_an_existing_conversation_or_another_provider(harness, install) -> None:
    provider = FakeProvider()
    install(provider)
    harness.use(enabled=False)
    await harness.chat(MESSAGE)
    assert provider.calls == [] and await title_usage(harness) == []

    harness.use(enabled=True)
    first = await harness.chat(MESSAGE, tenant="tenant-c")
    assert len(provider.calls) == 1
    await harness.chat("second turn", tenant="tenant-c", conversation_id=first.json()["conversation_id"])
    assert len(provider.calls) == 1  # only the request that creates the conversation attempts it

    other = FakeProvider()
    install(other, provider_name="bedrock")  # the chat is served by the stub: another provider
    await harness.chat(MESSAGE, tenant="tenant-d")
    assert other.calls == [] and len(await harness.rows("SELECT 1 FROM conversations WHERE tenant_id = 'tenant-d'")) == 1


async def test_a_broken_writer_never_changes_the_response_or_the_persisted_conversation(harness, install, monkeypatch) -> None:
    provider = FakeProvider()
    install(provider)

    def boom():
        raise RuntimeError("sessionmaker unavailable")
    monkeypatch.setattr(SqlTitleWriter, "_maker", lambda self: boom())
    response = await harness.chat(MESSAGE)
    assert response.status_code == 200 and response.json()["status"] == "success"
    assert await titles(harness) == [("tenant-a", MESSAGE)]


# --- the direct writer: predicate, tenant and updated_at -------------------------------------


async def test_the_statement_is_bound_to_tenant_conversation_and_fallback_and_keeps_updated_at(harness, install, monkeypatch) -> None:
    install(FakeProvider())
    writer = SqlTitleWriter(app)
    mine = await harness.add_conversation("tenant-a", "fallback title")
    await harness.execute("UPDATE conversations SET updated_at = '2000-01-01 00:00:00'")
    conversation = uuid.UUID(mine)

    assert await writer.update_title(tenant_id="tenant-b", conversation_id=conversation, fallback="fallback title", title="X", timeout_s=2) == 0  # cross-tenant
    assert await writer.update_title(tenant_id="tenant-a", conversation_id=conversation, fallback="another title", title="X", timeout_s=2) == 0  # never overwrites
    assert await titles(harness) == [("tenant-a", "fallback title")]
    assert await writer.update_title(tenant_id="tenant-a", conversation_id=conversation, fallback="fallback title", title="Better", timeout_s=2) == 1
    assert await harness.rows("SELECT title, updated_at FROM conversations") == [("Better", "2000-01-01 00:00:00.000000")] or \
        await harness.rows("SELECT title, updated_at FROM conversations") == [("Better", "2000-01-01 00:00:00")]
    assert await writer.update_title(tenant_id="tenant-a", conversation_id=conversation, fallback="fallback title", title="Again", timeout_s=2) == 0  # a second attempt cannot overwrite


async def test_two_conversations_with_the_same_fallback_are_upgraded_independently(harness, install) -> None:
    provider = FakeProvider("Rotating AWS keys")
    install(provider)
    # Sequential here: the in-memory SQLite harness shares one connection. The concurrent case runs on PostgreSQL.
    await harness.chat(MESSAGE, tenant="tenant-a")
    await harness.chat(MESSAGE, tenant="tenant-a")
    assert await titles(harness) == [("tenant-a", "Rotating AWS keys")] * 2
    assert len(provider.calls) == 2


# --- ordering, streaming and cancellation (raw ASGI, as a server would drive it) ---------------


class Wire:
    """Drives the ASGI app directly so the body chunks and a client disconnect are observable."""

    def __init__(self, tenant: str = "tenant-a", stream: bool = True) -> None:
        self.sent: list[dict] = []
        self.disconnect = asyncio.Event()
        body = json.dumps({"message": MESSAGE, "stream": stream}).encode()
        self._requests = [{"type": "http.request", "body": body, "more_body": False}]
        self.scope = {"type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": "POST", "path": "/chat",
                      "raw_path": b"/chat", "query_string": b"", "scheme": "http", "root_path": "", "server": ("t", 80),
                      "client": ("c", 1), "headers": [(b"host", b"t"), (b"content-type", b"application/json"),
                                                      (b"x-tenant-id", tenant.encode()), (b"content-length", str(len(body)).encode())]}

    async def receive(self):
        if self._requests:
            return self._requests.pop(0)
        await self.disconnect.wait()
        return {"type": "http.disconnect"}

    async def send(self, message) -> None:
        self.sent.append(message)

    def body_text(self) -> str:
        return b"".join(m.get("body", b"") for m in self.sent if m["type"] == "http.response.body").decode()

    def start(self) -> asyncio.Task:
        return asyncio.create_task(app(self.scope, self.receive, self.send))


async def test_in_streaming_done_is_delivered_before_the_provider_is_called(harness, install) -> None:
    wire = Wire()
    seen: dict = {}

    class Inspecting(FakeProvider):
        async def generate(self, provider_input):
            seen["body_at_call"] = wire.body_text()
            return await super().generate(provider_input)

    provider = Inspecting("Rotating AWS keys")
    install(provider)
    await wire.start()
    assert "event: done" in seen["body_at_call"]  # the client already had `done` when the step began
    events = [event for event, _ in parse_sse(wire.body_text())]
    assert events[-1] == "done" and "error" not in events  # nothing is emitted after `done`
    assert await titles(harness) == [("tenant-a", "Rotating AWS keys")]


async def test_a_disconnect_after_done_abandons_the_step_and_the_slot_stays_held_until_the_job_ends(harness, install) -> None:
    wire = Wire()
    provider = FakeProvider(block=True)
    upgrader = install(provider)
    task = wire.start()
    while not provider.started.is_set():
        await asyncio.sleep(0.01)
    assert "event: done" in wire.body_text()
    wire.disconnect.set()  # the client leaves while the step waits for the provider
    await asyncio.wait_for(task, 3)
    assert await titles(harness) == [("tenant-a", MESSAGE)]  # the fallback stays
    assert upgrader.inflight == 1  # the thread is still running: the slot is not released by the cancellation
    provider.release.set()
    for _ in range(300):
        if upgrader.inflight == 0:
            break
        await asyncio.sleep(0.01)
    assert upgrader.inflight == 0
    assert await titles(harness) == [("tenant-a", MESSAGE)]  # and no write was admitted afterwards
    assert await title_usage(harness) == []  # the usage record of an abandoned step may be lost


async def test_in_non_streaming_a_disconnect_does_not_cancel_the_step(harness, install) -> None:
    wire = Wire(stream=False)
    provider = FakeProvider("Rotating AWS keys", sleep_blocking_s=0.3)
    install(provider, deadline_s=3.0)  # provider timeout 2.0 s: the 0.3 s call completes after the client left
    task = wire.start()
    while not provider.started.is_set():
        await asyncio.sleep(0.01)
    wire.disconnect.set()
    await asyncio.wait_for(task, 5)
    assert await titles(harness) == [("tenant-a", "Rotating AWS keys")]  # the handler ran to completion


@STREAM_MODES
async def test_a_failed_chat_never_triggers_the_step(harness, install, stream: bool) -> None:
    """Only a confirmed commit starts the step: a chat whose provider failed leaves no conversation and no attempt."""
    provider = FakeProvider()
    install(provider)
    harness.use(enabled=True, stub_provider_mode="error")

    await harness.chat(MESSAGE, tenant="tenant-f", stream=stream)

    assert provider.calls == []
    assert await title_usage(harness) == []
    assert await harness.rows("SELECT count(*) FROM conversations WHERE tenant_id = 'tenant-f'") == [(0,)]
