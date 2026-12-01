"""ORQ-44 Stage C against real PostgreSQL (AC10 to AC13): the single UPDATE, timeouts, cancellation, pool pressure.

These tests opt in with the ``postgres`` marker and are skipped unless ``RAG_TEST_DATABASE_URL`` points at a
database that may be migrated and written to; a skip is not evidence. Rows carry tenant ids unique to the test
and are deleted afterwards. The engine keeps SQLAlchemy's defaults (pool 5 plus overflow 10), the same as the
primary engine of the application, so the pool test measures the real shared-pool capacity.
"""

from __future__ import annotations

import asyncio
import contextlib
import time
import uuid

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import create_async_engine

from app.core.domain.conversation_title_upgrade import TitleTarget, TitleUpgrader
from app.infra.db import session as _session  # noqa: F401  (the primary engine's defaults are SQLAlchemy's)
from app.infra.db import conversation_titles
from app.infra.db.conversation_titles import SqlTitleWriter
from app.main import app
from tests.api.test_conversation_title_postgres import PostgresCase, case, migrated_database_url  # noqa: F401
from tests.api.conversation_title_support import TitleHarness
from tests.core.test_orq44_title_upgrader import FakeProvider

pytestmark = [pytest.mark.postgres, pytest.mark.asyncio]
STREAM_MODES = pytest.mark.parametrize("stream", [False, True], ids=["json", "sse"])
MESSAGE = "How do I rotate AWS keys safely?"
POOL_CAPACITY = 15  # pool_size 5 + max_overflow 10


@pytest.fixture
async def wired(case: PostgresCase, monkeypatch: pytest.MonkeyPatch):
    harness = case.harness
    harness.use(enabled=True)
    started = time.time()
    created: list[TitleUpgrader] = []

    def install(provider, *, max_inflight: int = 4, deadline_s: float = 3.0) -> TitleUpgrader:
        target = TitleTarget(entry_id="title-1", provider="stub", make_provider=lambda: provider, extract_chars=500,
                             output_tokens=32, deadline_s=deadline_s)
        monkeypatch.setattr(app.state, "title_sessionmaker", harness.maker, raising=False)
        upgrader = TitleUpgrader(target, SqlTitleWriter(app), max_inflight=max_inflight)
        monkeypatch.setattr(app.state, "title_upgrader", upgrader, raising=False)
        created.append(upgrader)
        return upgrader

    yield case, install
    for item in created:
        item.shutdown()
    await harness.execute("DELETE FROM usage_events WHERE prompt_version = 'conversation-title-v1' AND timestamp >= to_timestamp(:s)", s=started - 5)


@contextlib.asynccontextmanager
async def row_locks(url: str, ids: list[str]):
    """Another connection, outside the pool under test, holds row locks until the block ends."""
    engine = create_async_engine(url, pool_size=1)
    connection = await engine.connect()
    transaction = await connection.begin()
    await connection.execute(text("SELECT 1 FROM conversations WHERE id = ANY(CAST(:ids AS uuid[])) FOR UPDATE"), {"ids": ids})
    try:
        yield
    finally:
        await transaction.rollback()
        await connection.close()
        await engine.dispose()


@STREAM_MODES
async def test_the_route_upgrades_the_title_and_leaves_updated_at_and_messages_alone(wired, stream: bool) -> None:
    case, install = wired
    harness, tenant = case.harness, case.tenant()
    provider = FakeProvider("Rotating AWS keys")
    install(provider)

    response = await harness.chat(MESSAGE, tenant=tenant, stream=stream)

    assert response.status_code == 200 and len(provider.calls) == 1
    assert await harness.rows("SELECT title, updated_at = created_at FROM conversations WHERE tenant_id = :t", t=tenant) == [
        ("Rotating AWS keys", True)]  # an upgrade is not conversation activity: `onupdate` did not advance updated_at
    assert await harness.rows("SELECT count(*) FROM messages WHERE tenant_id = :t", t=tenant) == [(2,)]


async def test_the_statement_is_bound_to_tenant_id_and_fallback_on_postgres(wired) -> None:
    case, _ = wired
    harness, tenant, other = case.harness, case.tenant(), case.tenant()
    mine = await harness.add_conversation(tenant, "fallback title")
    await harness.execute("UPDATE conversations SET updated_at = '2000-01-01 00:00:00+00' WHERE id = :i", i=mine)
    writer, conversation = SqlTitleWriter(app), uuid.UUID(mine)
    app.state.title_sessionmaker = harness.maker
    try:
        assert await writer.update_title(tenant_id=other, conversation_id=conversation, fallback="fallback title", title="X", timeout_s=3) == 0
        assert await writer.update_title(tenant_id=tenant, conversation_id=conversation, fallback="a different title", title="X", timeout_s=3) == 0
        assert await writer.update_title(tenant_id=tenant, conversation_id=conversation, fallback="fallback title", title="Better", timeout_s=3) == 1
        assert await writer.update_title(tenant_id=tenant, conversation_id=conversation, fallback="fallback title", title="Again", timeout_s=3) == 0
    finally:
        del app.state.title_sessionmaker
    assert await harness.rows("SELECT title, to_char(updated_at AT TIME ZONE 'UTC', 'YYYY') FROM conversations WHERE id = :i", i=mine) == [("Better", "2000")]


async def test_concurrent_new_conversations_with_the_same_fallback_are_each_upgraded(wired) -> None:
    case, install = wired
    harness, tenant = case.harness, case.tenant()
    provider = FakeProvider("Rotating AWS keys")
    install(provider, max_inflight=7)

    responses = await asyncio.gather(*(harness.chat(MESSAGE, tenant=tenant) for _ in range(6)))

    assert all(r.status_code == 200 for r in responses) and len(provider.calls) == 6
    assert await harness.rows("SELECT title FROM conversations WHERE tenant_id = :t", t=tenant) == [("Rotating AWS keys",)] * 6


async def test_the_statement_timeout_is_set_from_the_remaining_deadline_and_the_connection_is_returned(wired, migrated_database_url, monkeypatch) -> None:
    case, _ = wired
    harness, tenant = case.harness, case.tenant()
    mine = await harness.add_conversation(tenant, "fallback title")
    app.state.title_sessionmaker = harness.maker
    # Take the asyncio-side bound away so that only the PostgreSQL statement_timeout can end the statement.
    monkeypatch.setattr(conversation_titles.asyncio, "timeout", lambda _t: contextlib.nullcontext())
    started = time.monotonic()
    try:
        async with row_locks(migrated_database_url, [mine]):
            with pytest.raises(DBAPIError):  # a missing statement_timeout would end as TimeoutError after 5 s, failing here
                await asyncio.wait_for(SqlTitleWriter(app).update_title(
                    tenant_id=tenant, conversation_id=uuid.UUID(mine), fallback="fallback title", title="X", timeout_s=0.6), 5)
    finally:
        del app.state.title_sessionmaker
    assert time.monotonic() - started < 3  # cancelled by the server near 0.6 s, not held for the 30 s of a default checkout
    assert harness.engine.pool.checkedout() == 0  # the connection went back to the pool
    assert await harness.rows("SELECT title FROM conversations WHERE id = :i", i=mine) == [("fallback title",)]


async def test_cancelling_the_request_during_the_update_neither_cuts_it_nor_frees_the_slot_early(wired, migrated_database_url) -> None:
    case, install = wired
    harness, tenant = case.harness, case.tenant()
    mine = await harness.add_conversation(tenant, MESSAGE)
    upgrader = install(FakeProvider("Rotating AWS keys"), deadline_s=6.0)
    async with row_locks(migrated_database_url, [mine]):
        task = asyncio.create_task(upgrader.upgrade(tenant_id=tenant, conversation_id=uuid.UUID(mine), fallback=MESSAGE,
                                                    first_message=MESSAGE, chat_provider="stub", max_chars=60))
        for _ in range(300):  # wait until the UPDATE holds a connection and blocks on the row lock
            if harness.engine.pool.checkedout() == 1 and upgrader.inflight == 1:
                await asyncio.sleep(0.2)
                if harness.engine.pool.checkedout() == 1:
                    break
            await asyncio.sleep(0.02)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert upgrader.inflight == 1 and harness.engine.pool.checkedout() == 1  # the statement is still running
    for _ in range(300):  # the lock is gone: the shielded task finishes and releases connection and slot
        if upgrader.inflight == 0 and harness.engine.pool.checkedout() == 0:
            break
        await asyncio.sleep(0.02)
    assert upgrader.inflight == 0 and harness.engine.pool.checkedout() == 0
    assert await harness.rows("SELECT title FROM conversations WHERE id = :i", i=mine) == [("Rotating AWS keys",)]  # never partial


async def test_every_title_slot_can_hold_a_connection_while_the_chat_still_commits(wired, migrated_database_url) -> None:
    """AC12: at the in-flight limit, title writes hold up to the limit of the shared pool; the chat keeps its share.

    The engine has the production defaults (capacity 15). Four title UPDATEs block on row locks while capacity
    minus four concurrent chat-like transactions hold their connections at the same time, then a real /chat
    request commits. If this failed, a dedicated engine would be required (a design stop condition).
    """
    case, install = wired
    harness, tenant = case.harness, case.tenant()
    limit = 4
    ids = [await harness.add_conversation(tenant, f"fallback {n}") for n in range(limit)]
    install(FakeProvider(), max_inflight=limit)
    writer = SqlTitleWriter(app)  # `install` pointed the seam at this engine
    barrier = asyncio.Barrier(POOL_CAPACITY - limit)  # all of them hold a connection at once

    async def chat_like_commit(n: int) -> int:
        async with harness.maker() as session:
            async with session.begin():
                await session.execute(text("INSERT INTO conversations (id, tenant_id, title) VALUES (:i, :t, 'chat')"),
                                      {"i": str(uuid.uuid4()), "t": tenant})
                await asyncio.wait_for(barrier.wait(), 10)  # fails here if the pool cannot hand out 11 more connections
        return n

    async with row_locks(migrated_database_url, ids):
        blocked = [asyncio.create_task(writer.update_title(tenant_id=tenant, conversation_id=uuid.UUID(i), fallback=f"fallback {n}",
                                                           title="Upgraded", timeout_s=15)) for n, i in enumerate(ids)]
        for _ in range(300):
            if harness.engine.pool.checkedout() == limit:
                break
            await asyncio.sleep(0.02)
        assert harness.engine.pool.checkedout() == limit  # every title slot holds a connection
        done = await asyncio.wait_for(asyncio.gather(*(chat_like_commit(n) for n in range(POOL_CAPACITY - limit))), 20)
        assert sorted(done) == list(range(POOL_CAPACITY - limit))
        response = await harness.chat(MESSAGE, tenant=tenant)  # a real /chat commit, title slots still blocked
        assert response.status_code == 200 and response.json()["status"] == "success"
    assert await asyncio.gather(*blocked) == [1] * limit  # released locks: all four statements complete
    assert harness.engine.pool.checkedout() == 0
