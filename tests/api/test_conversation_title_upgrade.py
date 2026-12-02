"""ORQ-44 Stage C: the title upgrade through the real /chat routes (AC10 to AC14), SQLite flavour.

The real routes, a real SQLAlchemy session and the real ``SqlTitleWriter`` run; only the Task Model
provider is a fake. The PostgreSQL flavour is ``test_conversation_title_upgrade_postgres.py``.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import re
import threading
import time
import uuid

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.ext.asyncio.session import AsyncSessionTransaction

from app.core.domain.conversation_title_upgrade import TitleTarget, TitleUpgrader
from app.models.conversation import Conversation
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


IDS = {"request_id", "conversation_id", "user_message_id", "assistant_message_id"}
UPGRADED = "Rotating AWS keys"
# failure -> (title usage status, fixed error kind, titles the conversation may hold afterwards)
FAILURES = {
    "provider_error": ("error", "upstream", {MESSAGE}),
    "invalid_output": ("error", "invalid_output", {MESSAGE}),
    "empty_output": ("error", "invalid_output", {MESSAGE}),
    "sentinel_output": ("error", "invalid_output", {MESSAGE}),
    "timeout": ("timeout", "timeout", {MESSAGE}),
    "database_error": ("success", None, {MESSAGE}),
    "ambiguous_commit": ("success", None, {MESSAGE, UPGRADED}),  # the statement ran, then the outcome is unknown
}


def _plain(text):
    """The stub provider prefixes its answers with a per-tenant digest; everything else is compared as is."""
    return re.sub(r"\[stub:[0-9a-f]+\]", "[stub]", text) if isinstance(text, str) else text


def _normalized(response, stream: bool):
    """The client-visible response without ids: status, body values and the whole SSE sequence."""
    if not stream:
        return response.status_code, {k: _plain(v) for k, v in response.json().items() if k not in IDS}
    frames = []
    for event, data in parse_sse(response.text):
        frames.append((event, {k: v for k, v in json.loads(data).items() if k not in IDS} if event == "done" else _plain(data)))
    return response.status_code, frames


async def _business_rows(harness: TitleHarness, tenant: str) -> dict:
    """The committed business rows: messages, the chat usage event and the conversation row (title excluded)."""
    return {
        "messages": [(role, _plain(content)) for role, content in
                     await harness.rows("SELECT role, content FROM messages WHERE tenant_id = :t ORDER BY role", t=tenant)],
        "chat_usage": await harness.rows(
            "SELECT provider, model_version, prompt_version, status, input_tokens, output_tokens, total_tokens, error_message "
            "FROM usage_events WHERE message_id IN (SELECT id FROM messages WHERE tenant_id = :t)", t=tenant),
        "conversations": await harness.rows("SELECT count(*) FROM conversations WHERE tenant_id = :t", t=tenant),
    }


@STREAM_MODES
@pytest.mark.parametrize("failure", sorted(FAILURES))
async def test_a_failing_step_changes_nothing_the_client_or_the_business_rows_can_see(harness, install, monkeypatch, stream: bool, failure: str) -> None:
    previous = getattr(app.state, "title_upgrader", None)
    app.state.title_upgrader = None  # the flag-off baseline: the same request without Stage C
    baseline = await harness.chat(MESSAGE, tenant="tenant-baseline", stream=stream)
    app.state.title_upgrader = previous

    from app.core.domain.provider_errors import ProviderError, ProviderErrorKind
    provider = {
        "provider_error": FakeProvider(error=ProviderError(kind=ProviderErrorKind.upstream, message="x", provider="bedrock")),
        "invalid_output": FakeProvider("two\nlines"), "empty_output": FakeProvider(""),
        "sentinel_output": FakeProvider("(empty response)"), "timeout": FakeProvider(block=True),
    }.get(failure, FakeProvider(UPGRADED))
    original = SqlTitleWriter.update_title

    async def database_error(self, **kwargs):
        raise RuntimeError("database error")

    async def ambiguous_commit(self, **kwargs):
        await original(self, **kwargs)
        raise RuntimeError("the commit outcome is unknown")
    if failure == "database_error":
        monkeypatch.setattr(SqlTitleWriter, "update_title", database_error)
    if failure == "ambiguous_commit":
        monkeypatch.setattr(SqlTitleWriter, "update_title", ambiguous_commit)
    install(provider, deadline_s=1.2)
    try:
        response = await harness.chat(MESSAGE, tenant=f"tenant-{failure}", stream=stream)
    finally:
        provider.release.set()

    assert _normalized(response, stream) == _normalized(baseline, stream)  # same status, body values and SSE sequence
    assert await _business_rows(harness, f"tenant-{failure}") == await _business_rows(harness, "tenant-baseline")
    status, kind, allowed = FAILURES[failure]
    ((title,),) = await harness.rows("SELECT title FROM conversations WHERE tenant_id = :t", t=f"tenant-{failure}")
    assert title in allowed  # the fallback or the fully upgraded value, never partial
    ((_, usage_status, usage_kind, *_),) = await title_usage(harness)
    assert (usage_status, usage_kind) == (status, kind)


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


# --- AC10 to AC14, AC13: delay bound, saturation, telemetry and cancellation over the real routes ---------------


async def test_only_the_created_conversation_changes_when_another_one_shares_its_fallback(harness, install) -> None:
    install(FakeProvider("Rotating AWS keys"))
    await harness.add_conversation("tenant-a", MESSAGE)  # an existing conversation with the very same title
    await harness.chat(MESSAGE, tenant="tenant-a")
    assert sorted(title for _, title in await titles(harness)) == sorted([MESSAGE, "Rotating AWS keys"])
    assert await harness.rows("SELECT count(*) FROM conversations WHERE title = :t", t=MESSAGE) == [(1,)]  # the other one is untouched


async def test_the_non_streaming_response_waits_at_most_the_deadline_plus_the_grace(harness, install) -> None:
    provider = FakeProvider(block=True)
    install(provider, deadline_s=1.2)  # provider timeout 0.2 s
    started = time.monotonic()
    try:
        response = await harness.chat(MESSAGE)
    finally:
        provider.release.set()
    elapsed = time.monotonic() - started
    assert response.status_code == 200 and 0.2 <= elapsed < 1.2 + 1.0 + 0.5
    assert await titles(harness) == [("tenant-a", MESSAGE)]


async def test_a_saturated_title_executor_leaves_the_chat_and_the_default_executor_alone(harness, install) -> None:
    blocker = FakeProvider(block=True)
    upgrader = install(blocker, deadline_s=1.2, max_inflight=1)
    try:
        assert (await harness.chat(MESSAGE, tenant="tenant-a")).status_code == 200  # its step timed out; the thread keeps the slot
        assert upgrader.inflight == 1
        started = time.monotonic()
        assert await asyncio.to_thread(lambda: "ok") == "ok"  # chat's executor (the loop default) is unaffected
        second = await harness.chat("another message", tenant="tenant-b")
        assert second.status_code == 200 and time.monotonic() - started < 1.0
        assert upgrader.counters["skipped:no_slot"] == 1  # further requests skip
        assert await harness.rows("SELECT count(*) FROM conversations WHERE tenant_id = 'tenant-b'") == [(1,)]
    finally:
        blocker.release.set()


async def test_with_the_only_slot_held_by_a_statement_the_chat_still_commits(harness, install, monkeypatch) -> None:
    gate, started = asyncio.Event(), asyncio.Event()

    async def stuck(self, **kwargs) -> int:
        started.set()
        await gate.wait()
        return 1
    monkeypatch.setattr(SqlTitleWriter, "update_title", stuck)
    upgrader = install(FakeProvider("Rotating AWS keys"), deadline_s=1.2, max_inflight=1)
    first = asyncio.create_task(harness.chat(MESSAGE, tenant="tenant-a"))
    await asyncio.wait_for(started.wait(), 3)
    second = await asyncio.wait_for(harness.chat("another message", tenant="tenant-b"), 3)  # commits while the slot is held
    assert second.status_code == 200 and upgrader.counters["skipped:no_slot"] == 1
    gate.set()
    assert (await first).status_code == 200


async def test_feedback_still_targets_the_chat_event_and_the_chat_request_trace_is_unchanged(harness, install) -> None:
    install(FakeProvider("Rotating AWS keys"))
    body = (await harness.chat(MESSAGE)).json()
    assert (await harness.request("PUT", f"/chat/messages/{body['assistant_message_id']}/feedback", json={"rating": "up"})).status_code == 200
    rows = await harness.rows("SELECT prompt_version, feedback, message_id IS NULL FROM usage_events")
    title_rows = [r for r in rows if r[0] == "conversation-title-v1"]
    chat_rows = [r for r in rows if r[0] != "conversation-title-v1"]
    assert title_rows == [("conversation-title-v1", None, True)]  # no message id, never a feedback target
    assert chat_rows == [(chat_rows[0][0], "up", False)]  # the feedback landed on the chat event
    # The chat request id keeps its single event: the title call has its own request id.
    assert await harness.rows("SELECT count(*) FROM usage_events WHERE request_id = (SELECT request_id FROM usage_events WHERE message_id IS NOT NULL)") == [(1,)]


async def test_the_logs_of_the_step_hold_neither_the_message_nor_the_title(harness, install, caplog) -> None:
    install(FakeProvider("Rotating AWS keys"))
    caplog.set_level(logging.DEBUG)
    await harness.chat(MESSAGE)
    records = [r for r in caplog.records if r.name == "app.core.domain.conversation_title_upgrade"]
    assert records
    for record in records:
        blob = record.getMessage() + repr(record.__dict__)
        assert MESSAGE not in blob and "Rotating AWS keys" not in blob


async def test_cancelling_the_non_streaming_handler_abandons_the_step_and_keeps_the_committed_rows(harness, install) -> None:
    wire, provider = Wire(stream=False), FakeProvider(block=True)
    upgrader = install(provider, deadline_s=3.0)
    task = wire.start()
    while not provider.started.is_set():
        await asyncio.sleep(0.01)
    task.cancel()  # for example a server shutdown
    with contextlib.suppress(asyncio.CancelledError):
        await task
    assert await titles(harness) == [("tenant-a", MESSAGE)] and await harness.rows("SELECT count(*) FROM messages") == [(2,)]
    assert upgrader.inflight == 1  # the thread is still running
    provider.release.set()
    for _ in range(300):
        if upgrader.inflight == 0:
            break
        await asyncio.sleep(0.01)
    assert upgrader.inflight == 0 and await titles(harness) == [("tenant-a", MESSAGE)]  # no write was admitted afterwards


async def test_a_statement_admitted_before_the_disconnect_still_commits_and_nothing_else_changes(harness, install, monkeypatch) -> None:
    started = asyncio.Event()
    original_execute = AsyncSession.execute

    async def slow_update(self, statement, *args, **kwargs):
        if str(statement).lstrip().upper().startswith("UPDATE"):  # the statement was issued: it is delayed in flight
            started.set()
            await asyncio.sleep(0.4)
        return await original_execute(self, statement, *args, **kwargs)
    monkeypatch.setattr(AsyncSession, "execute", slow_update)
    wire, upgrader = Wire(), install(FakeProvider("Rotating AWS keys"), deadline_s=3.0)
    task = wire.start()
    await asyncio.wait_for(started.wait(), 3)
    wire.disconnect.set()
    await asyncio.wait_for(task, 3)
    for _ in range(300):
        if upgrader.inflight == 0:
            break
        await asyncio.sleep(0.01)
    assert upgrader.inflight == 0
    assert await titles(harness) == [("tenant-a", "Rotating AWS keys")]  # an admitted statement may still commit: never partial
    assert await harness.rows("SELECT count(*) FROM messages") == [(2,)]


async def test_a_statement_that_is_no_longer_admitted_after_the_connection_wait_is_never_issued(harness, install) -> None:
    install(FakeProvider())
    mine = uuid.UUID(await harness.add_conversation("tenant-a", "fallback title"))
    writer = SqlTitleWriter(app)
    assert await writer.update_title(tenant_id="tenant-a", conversation_id=mine, fallback="fallback title", title="X",
                                     timeout_s=2, admitted=lambda: False) == 0  # cancelled or expired while waiting for a connection
    assert await titles(harness) == [("tenant-a", "fallback title")]
    assert await writer.update_title(tenant_id="tenant-a", conversation_id=mine, fallback="fallback title", title="X",
                                     timeout_s=2, admitted=lambda: True) == 1


async def test_a_cancellation_while_the_business_commit_is_pending_never_starts_the_step(harness, install, monkeypatch) -> None:
    state, reached, gate = {"armed": True}, asyncio.Event(), asyncio.Event()
    original = AsyncSessionTransaction.__aexit__

    async def held(self, type_, value, traceback):
        if state["armed"] and type_ is None:  # the first normal exit is the chat's own commit
            state["armed"] = False
            reached.set()
            await gate.wait()  # the test controls when the commit completes
        return await original(self, type_, value, traceback)
    monkeypatch.setattr(AsyncSessionTransaction, "__aexit__", held)
    wire, provider = Wire(), FakeProvider("Rotating AWS keys")
    install(provider)
    task = wire.start()
    await asyncio.wait_for(reached.wait(), 3)
    wire.disconnect.set()  # the client leaves while the commit has not completed
    await asyncio.wait_for(task, 3)
    gate.set()
    await asyncio.sleep(0.2)
    assert provider.calls == [] and await title_usage(harness) == []  # no upgrade without a confirmed commit
    assert await harness.rows("SELECT title FROM conversations") in ([], [(MESSAGE,)])  # rolled back, or committed with the fallback


async def test_a_non_streaming_commit_that_fails_after_the_provider_result_never_starts_the_step(harness, install, monkeypatch) -> None:
    """The business commit fails after the chat's provider result exists: nothing is persisted, no title call, no title UPDATE."""
    original = AsyncSessionTransaction.__aexit__
    injected: list[str] = []

    async def failing_business_commit(self, type_, value, traceback):
        flushed = list(self.session.sync_session.identity_map.values()) if type_ is None else []
        if type_ is None and any(isinstance(item, Conversation) for item in flushed):  # the business commit, not the reads
            injected.append("business commit")
            await original(self, RuntimeError, RuntimeError("commit failed"), None)  # roll back
            raise RuntimeError("commit failed")
        return await original(self, type_, value, traceback)

    updates: list[dict] = []
    real_update = SqlTitleWriter.update_title

    async def spy_update(self, **kwargs):
        updates.append(kwargs)
        return await real_update(self, **kwargs)

    provider = FakeProvider("Rotating AWS keys")
    upgrader = install(provider)
    monkeypatch.setattr(AsyncSessionTransaction, "__aexit__", failing_business_commit)
    monkeypatch.setattr(SqlTitleWriter, "update_title", spy_update)
    response = await harness.chat(MESSAGE, tenant="tenant-z")
    monkeypatch.setattr(AsyncSessionTransaction, "__aexit__", original)

    assert injected == ["business commit"]  # the injected fault is the business transaction
    assert response.status_code == 200 and response.json()["status"] == "error"
    assert await harness.rows("SELECT count(*) FROM conversations WHERE tenant_id = 'tenant-z'") == [(0,)]
    assert await harness.rows("SELECT count(*) FROM messages WHERE tenant_id = 'tenant-z'") == [(0,)]
    assert provider.calls == []  # no Task Model call
    assert updates == [] and not upgrader.counters  # no title UPDATE and no step at all
    assert await title_usage(harness) == []
