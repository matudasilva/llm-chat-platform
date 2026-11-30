"""Route-level tests for the deterministic conversation title (ORQ-44 Stage A, T3).

They drive the real ``/chat`` (streaming and non-streaming), ``/conversations``
list and detail routes through a real SQLAlchemy session. SQLite stands in for
the transaction semantics here; the same behaviors run against PostgreSQL in
``test_conversation_title_postgres.py``.
"""

from __future__ import annotations

import json
import uuid

import pytest
from sqlalchemy.ext.asyncio import create_async_engine

from app.main import app
from tests.api.conversation_title_support import TitleHarness, create_sqlite_schema, parse_sse

pytestmark = pytest.mark.asyncio

STREAM_MODES = pytest.mark.parametrize("stream", [False, True], ids=["json", "sse"])


@pytest.fixture
async def harness(monkeypatch: pytest.MonkeyPatch):
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    await create_sqlite_schema(engine)
    yield TitleHarness(engine, monkeypatch)
    await engine.dispose()


def _succeeded(response, *, stream: bool) -> None:
    assert response.status_code == 200
    if stream:
        events = [event for event, _ in parse_sse(response.text)]
        assert events[-1] == "done" and "error" not in events
    else:
        assert response.json()["status"] == "success"


# --- AC3: the title is persisted with the conversation ------------------------------


@STREAM_MODES
async def test_a_new_conversation_gets_the_deterministic_title(harness: TitleHarness, stream: bool) -> None:
    harness.use(enabled=True)

    response = await harness.chat("  How do I\n\nrotate AWS keys safely?  ", stream=stream)

    _succeeded(response, stream=stream)
    assert await harness.rows("SELECT tenant_id, title FROM conversations") == [
        ("tenant-a", "How do I rotate AWS keys safely?")
    ]
    assert await harness.rows("SELECT count(*) FROM messages") == [(2,)]


@STREAM_MODES
async def test_the_title_follows_the_configured_bound(harness: TitleHarness, stream: bool) -> None:
    harness.use(enabled=True, max_chars=20)

    _succeeded(await harness.chat("alpha beta gamma delta epsilon zeta eta theta", stream=stream), stream=stream)

    (title,) = (row[0] for row in await harness.rows("SELECT title FROM conversations"))
    assert title == "alpha beta gamma…" and len(title) <= 20


@STREAM_MODES
async def test_a_failure_inside_the_transaction_rolls_back_the_conversation_and_its_title(
    harness: TitleHarness, stream: bool
) -> None:
    harness.use(enabled=True)
    # A real database failure after the conversation insert and before the commit.
    await harness.execute(
        "CREATE TRIGGER fail_assistant BEFORE INSERT ON messages WHEN NEW.role = 'assistant' "
        "BEGIN SELECT RAISE(ABORT, 'forced failure'); END"
    )

    response = await harness.chat("This turn fails while persisting", stream=stream)

    assert response.status_code == 200
    if stream:
        assert [event for event, _ in parse_sse(response.text)][-1] == "error"
    else:
        assert response.json()["status"] == "error"
    assert await harness.rows("SELECT id, title FROM conversations") == []
    assert await harness.rows("SELECT id FROM messages") == []


@STREAM_MODES
async def test_continuing_a_conversation_never_writes_or_changes_a_title(harness: TitleHarness, stream: bool) -> None:
    harness.use(enabled=True)
    first = await harness.chat("First message about deployments", stream=stream)
    _succeeded(first, stream=stream)
    conversation = await harness.conversation_id_of(first, stream=stream)
    legacy = await harness.add_conversation("tenant-a")  # created before the feature: no title

    _succeeded(await harness.chat("A completely different second message", stream=stream, conversation_id=conversation), stream=stream)
    _succeeded(await harness.chat("Continuing the legacy conversation", stream=stream, conversation_id=legacy), stream=stream)

    titles = dict(await harness.rows("SELECT id, title FROM conversations"))
    by_id = {uuid.UUID(str(key)).hex: value for key, value in titles.items()}
    assert by_id[uuid.UUID(conversation).hex] == "First message about deployments"
    assert by_id[uuid.UUID(legacy).hex] is None  # no backfill
    counts = dict(await harness.rows("SELECT conversation_id, count(*) FROM messages GROUP BY conversation_id"))
    assert sorted(counts.values()) == [2, 4]


async def test_an_unknown_conversation_id_is_not_found_and_creates_nothing(harness: TitleHarness) -> None:
    harness.use(enabled=True)

    response = await harness.chat("hello", conversation_id=str(uuid.uuid4()))

    assert response.status_code == 404
    assert await harness.rows("SELECT id FROM conversations") == []


# --- AC2: flag off is the pre-change behavior ----------------------------------------


@STREAM_MODES
async def test_flag_off_writes_no_title_and_changes_nothing_else(harness: TitleHarness, stream: bool) -> None:
    message = "Explain how to rotate AWS keys safely"
    observed: dict[bool, dict] = {}
    for enabled in (False, True):
        harness.use(enabled=enabled)
        tenant = f"tenant-{int(enabled)}"
        before = (await harness.rows("SELECT count(*) FROM usage_events"))[0][0]
        response = await harness.chat(message, tenant=tenant, stream=stream)
        _succeeded(response, stream=stream)
        after = (await harness.rows("SELECT count(*) FROM usage_events"))[0][0]
        if stream:
            frames = parse_sse(response.text)
            shape = {
                "events": [event for event, _ in frames],
                "done_keys": sorted(json.loads(next(data for event, data in frames if event == "done"))),
            }
        else:
            shape = {"keys": sorted(response.json())}
        observed[enabled] = {
            **shape,
            "usage_events_written": after - before,
            "messages": await harness.rows(
                "SELECT role, content FROM messages WHERE tenant_id = :t AND role = 'user'", t=tenant
            ),
            "title": (await harness.rows("SELECT title FROM conversations WHERE tenant_id = :t", t=tenant))[0][0],
        }

    assert observed[False].pop("title") is None
    assert observed[True].pop("title") == message
    assert observed[False] == observed[True]


# --- AC1: the read contract ------------------------------------------------------------


async def test_stored_titles_are_returned_whether_or_not_the_flag_is_on(harness: TitleHarness) -> None:
    harness.use(enabled=True)
    titled = await harness.conversation_id_of(await harness.chat("Plan the quarterly roadmap"), stream=False)
    legacy = await harness.add_conversation("tenant-a")

    for enabled in (True, False):
        harness.use(enabled=enabled)
        listing = (await harness.request("GET", "/conversations")).json()
        by_id = {item["conversation_id"]: item["title"] for item in listing["items"]}
        assert by_id == {titled: "Plan the quarterly roadmap", legacy: None}
        assert all(set(item) == {"conversation_id", "created_at", "updated_at", "message_count", "title"} for item in listing["items"])

        detail = (await harness.request("GET", f"/conversations/{titled}")).json()
        assert detail["title"] == "Plan the quarterly roadmap"
        assert list(detail) == ["id", "created_at", "updated_at", "messages", "title"]
        assert (await harness.request("GET", f"/conversations/{legacy}")).json()["title"] is None

    harness.use(enabled=False)  # a conversation created while the flag is off is untitled
    fresh = await harness.conversation_id_of(await harness.chat("Created with the flag off"), stream=False)
    assert (await harness.request("GET", f"/conversations/{fresh}")).json()["title"] is None


async def test_two_tenants_see_only_their_own_conversations_and_titles(harness: TitleHarness) -> None:
    harness.use(enabled=True)
    a = await harness.conversation_id_of(await harness.chat("Tenant A asks about invoices", tenant="tenant-a"), stream=False)
    b = await harness.conversation_id_of(await harness.chat("Tenant B asks about onboarding", tenant="tenant-b"), stream=False)

    listing_a = (await harness.request("GET", "/conversations", tenant="tenant-a")).json()["items"]
    listing_b = (await harness.request("GET", "/conversations", tenant="tenant-b")).json()["items"]
    assert [(i["conversation_id"], i["title"]) for i in listing_a] == [(a, "Tenant A asks about invoices")]
    assert [(i["conversation_id"], i["title"]) for i in listing_b] == [(b, "Tenant B asks about onboarding")]

    assert (await harness.request("GET", f"/conversations/{a}", tenant="tenant-a")).json()["title"] == "Tenant A asks about invoices"
    assert (await harness.request("GET", f"/conversations/{a}", tenant="tenant-b")).status_code == 404


# --- AC5: no new write path ----------------------------------------------------------------


async def test_there_is_no_rename_or_title_write_endpoint(harness: TitleHarness) -> None:
    for path, methods in app.openapi()["paths"].items():
        if path.startswith("/conversations"):
            assert set(methods) == {"get"}, path
        assert "title" not in path

    conversation = await harness.add_conversation("tenant-a")
    for method in ("PATCH", "PUT", "POST", "DELETE"):
        response = await harness.request(method, f"/conversations/{conversation}", json={"title": "renamed"})
        assert response.status_code in (404, 405), method
    assert await harness.rows("SELECT title FROM conversations") == [(None,)]
