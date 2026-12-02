"""ORQ-44 Stage A: the deterministic conversation title against real PostgreSQL.

The schema is the one the migrations produce, the session is a real asyncpg
session, and the routes are the real ``/chat`` and ``/conversations`` routes.
These tests opt in with the ``postgres`` marker and are skipped unless
``RAG_TEST_DATABASE_URL`` points at a PostgreSQL test database that may be
migrated to head and written to; a skip is not evidence. Every row they create
carries a tenant id unique to the test and is deleted afterwards.
"""

from __future__ import annotations

import json
import logging
import os
import uuid
from datetime import datetime, timezone

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import create_async_engine

from app.core import settings as settings_module
from tests.api.conversation_title_support import TitleHarness, parse_sse

pytestmark = [pytest.mark.postgres, pytest.mark.asyncio]

STREAM_MODES = pytest.mark.parametrize("stream", [False, True], ids=["json", "sse"])
EMOJI = "\U0001f600"  # one code point, four UTF-8 bytes


@pytest.fixture(scope="module")
def migrated_database_url() -> str:
    url = os.environ.get("RAG_TEST_DATABASE_URL")
    assert url, "RAG_TEST_DATABASE_URL must be set"
    root_logger = logging.getLogger()
    saved_handlers, saved_level = list(root_logger.handlers), root_logger.level
    try:
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(settings_module.settings, "database_url_override", url)
            command.upgrade(Config("app/alembic.ini"), "head")
    finally:
        root_logger.handlers[:] = saved_handlers
        root_logger.setLevel(saved_level)
    return url


class PostgresCase:
    def __init__(self, harness: TitleHarness) -> None:
        self.harness = harness
        self.tenants: list[str] = []

    def tenant(self) -> str:
        name = f"t3-{uuid.uuid4().hex[:12]}"
        self.tenants.append(name)
        return name


@pytest.fixture
async def case(monkeypatch: pytest.MonkeyPatch, migrated_database_url: str):
    engine = create_async_engine(migrated_database_url)
    harness = TitleHarness(engine, monkeypatch)
    started = datetime.now(timezone.utc)
    current = PostgresCase(harness)
    try:
        yield current
    finally:
        for tenant in current.tenants:
            await harness.execute(
                "DELETE FROM usage_events WHERE conversation_id IN (SELECT id FROM conversations WHERE tenant_id = :t)", t=tenant
            )
            await harness.execute("DELETE FROM messages WHERE tenant_id = :t", t=tenant)
            await harness.execute("DELETE FROM conversations WHERE tenant_id = :t", t=tenant)
        # Error-path telemetry rows carry no conversation id; remove this test's stub rows only.
        await harness.execute("DELETE FROM usage_events WHERE conversation_id IS NULL AND provider = 'stub' AND timestamp >= :s", s=started)
        await engine.dispose()


def _succeeded(response, *, stream: bool) -> None:
    assert response.status_code == 200
    if stream:
        events = [event for event, _ in parse_sse(response.text)]
        assert events[-1] == "done" and "error" not in events
    else:
        assert response.json()["status"] == "success"


@STREAM_MODES
async def test_the_title_is_persisted_with_the_conversation(case: PostgresCase, stream: bool) -> None:
    harness, tenant = case.harness, case.tenant()
    harness.use(enabled=True)

    response = await harness.chat("  How do I\n\nrotate AWS keys safely?  ", tenant=tenant, stream=stream)

    _succeeded(response, stream=stream)
    assert await harness.rows("SELECT title, char_length(title) FROM conversations WHERE tenant_id = :t", t=tenant) == [
        ("How do I rotate AWS keys safely?", 32)
    ]
    assert await harness.rows("SELECT count(*) FROM messages WHERE tenant_id = :t", t=tenant) == [(2,)]


@STREAM_MODES
async def test_a_maximum_length_title_of_supplementary_characters_round_trips(case: PostgresCase, stream: bool) -> None:
    harness, tenant = case.harness, case.tenant()
    harness.use(enabled=True, max_chars=255)

    exact = await harness.chat(EMOJI * 255, tenant=tenant, stream=stream)
    over = await harness.chat(EMOJI * 300, tenant=tenant, stream=stream)

    _succeeded(exact, stream=stream)
    _succeeded(over, stream=stream)
    titles = {
        row[0]: row[1]
        for row in await harness.rows(
            "SELECT title, char_length(title) FROM conversations WHERE tenant_id = :t", t=tenant
        )
    }
    assert titles == {EMOJI * 255: 255, EMOJI * 254 + "…": 255}  # counted in characters, not bytes
    exact_id = await harness.conversation_id_of(exact, stream=stream)
    detail = await harness.request("GET", f"/conversations/{exact_id}", tenant=tenant)
    assert detail.json()["title"] == EMOJI * 255  # reads back unchanged


async def test_the_column_boundary_matches_the_largest_valid_setting(case: PostgresCase) -> None:
    harness, tenant = case.harness, case.tenant()
    ok, too_long = str(uuid.uuid4()), str(uuid.uuid4())

    await harness.execute(
        "INSERT INTO conversations (id, tenant_id, title) VALUES (:i, :t, repeat(:c, 255))", i=ok, t=tenant, c=EMOJI
    )
    with pytest.raises(DBAPIError):
        await harness.execute(
            "INSERT INTO conversations (id, tenant_id, title) VALUES (:i, :t, repeat(:c, 256))", i=too_long, t=tenant, c=EMOJI
        )
    assert await harness.rows("SELECT char_length(title) FROM conversations WHERE tenant_id = :t", t=tenant) == [(255,)]


@STREAM_MODES
async def test_a_failure_inside_the_transaction_leaves_no_conversation_and_no_title(case: PostgresCase, stream: bool) -> None:
    harness, tenant = case.harness, case.tenant()
    harness.use(enabled=True)
    function = f"orq44_t3_fail_{uuid.uuid4().hex[:8]}"
    # Scoped to this test's tenant, so no other writer is affected.
    await harness.execute(
        f"CREATE FUNCTION {function}() RETURNS trigger AS $$ BEGIN "
        f"IF NEW.tenant_id = '{tenant}' AND NEW.role::text = 'assistant' THEN RAISE EXCEPTION 'forced failure'; END IF; "
        f"RETURN NEW; END $$ LANGUAGE plpgsql"
    )
    await harness.execute(f"CREATE TRIGGER {function} BEFORE INSERT ON messages FOR EACH ROW EXECUTE FUNCTION {function}()")
    try:
        response = await harness.chat("This turn fails while persisting", tenant=tenant, stream=stream)
    finally:
        await harness.execute(f"DROP TRIGGER {function} ON messages")
        await harness.execute(f"DROP FUNCTION {function}()")

    assert response.status_code == 200
    if stream:
        assert [event for event, _ in parse_sse(response.text)][-1] == "error"
    else:
        assert response.json()["status"] == "error"
    assert await harness.rows("SELECT id, title FROM conversations WHERE tenant_id = :t", t=tenant) == []
    assert await harness.rows("SELECT id FROM messages WHERE tenant_id = :t", t=tenant) == []


@STREAM_MODES
async def test_flag_off_continuation_and_legacy_rows_never_gain_a_title(case: PostgresCase, stream: bool) -> None:
    harness, tenant = case.harness, case.tenant()
    harness.use(enabled=False)
    off = await harness.conversation_id_of(await harness.chat("Created with the flag off", tenant=tenant, stream=stream), stream=stream)
    harness.use(enabled=True)
    on_response = await harness.chat("First message about deployments", tenant=tenant, stream=stream)
    on = await harness.conversation_id_of(on_response, stream=stream)
    legacy = await harness.add_conversation(tenant)

    for conversation in (on, off, legacy):
        _succeeded(await harness.chat("A different follow-up message", tenant=tenant, stream=stream, conversation_id=conversation), stream=stream)

    titles = {str(row[0]): row[1] for row in await harness.rows("SELECT id, title FROM conversations WHERE tenant_id = :t", t=tenant)}
    assert titles == {on: "First message about deployments", off: None, legacy: None}


async def test_two_tenants_read_only_their_own_conversations_and_titles(case: PostgresCase) -> None:
    harness = case.harness
    tenant_a, tenant_b = case.tenant(), case.tenant()
    harness.use(enabled=True)
    a = await harness.conversation_id_of(await harness.chat("Tenant A asks about invoices", tenant=tenant_a), stream=False)
    b = await harness.conversation_id_of(await harness.chat("Tenant B asks about onboarding", tenant=tenant_b), stream=False)

    listing_a = (await harness.request("GET", "/conversations", tenant=tenant_a)).json()["items"]
    listing_b = (await harness.request("GET", "/conversations", tenant=tenant_b)).json()["items"]
    assert [(i["conversation_id"], i["title"]) for i in listing_a] == [(a, "Tenant A asks about invoices")]
    assert [(i["conversation_id"], i["title"]) for i in listing_b] == [(b, "Tenant B asks about onboarding")]
    assert (await harness.request("GET", f"/conversations/{a}", tenant=tenant_b)).status_code == 404
    assert json.loads((await harness.request("GET", f"/conversations/{a}", tenant=tenant_a)).text)["title"] == "Tenant A asks about invoices"
