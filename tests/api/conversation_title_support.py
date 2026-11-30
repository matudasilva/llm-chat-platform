"""Shared harness for the ORQ-44 conversation title route tests.

Unlike the default ``client`` fixture, whose session is a recording fake, the
harness drives the real ``/chat`` and ``/conversations`` routes through a real
SQLAlchemy session, so persisted rows, transaction boundaries and tenant scoping
are observed in a database. The SQLite flavour builds the tables it needs; the
PostgreSQL flavour (``test_conversation_title_postgres.py``) reuses the same
helpers against the schema produced by the migrations.
"""

from __future__ import annotations

import json
from typing import Any

import httpx
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker

from app.core.domain.manual_model_catalog import build_chat_generation
from app.core.settings import settings
from app.infra.db.session import get_db
from app.main import app
from app.models.conversation import Conversation

# SQLite stands in for the transaction semantics only; the schema adapts the
# PostgreSQL-generated message sequence and JSONB for this harness.
SQLITE_DDL = (
    "CREATE TABLE conversations (id UUID PRIMARY KEY, tenant_id VARCHAR(64) NOT NULL, "
    "created_at DATETIME DEFAULT CURRENT_TIMESTAMP NOT NULL, updated_at DATETIME DEFAULT CURRENT_TIMESTAMP NOT NULL, "
    "title VARCHAR(255), metadata JSON)",
    "CREATE TABLE messages (id UUID PRIMARY KEY, sequence INTEGER NOT NULL DEFAULT 0, conversation_id UUID NOT NULL, "
    "role VARCHAR(20) NOT NULL, tenant_id VARCHAR(64) NOT NULL, content TEXT NOT NULL, "
    "created_at DATETIME DEFAULT CURRENT_TIMESTAMP NOT NULL)",
    "CREATE TABLE usage_events (id UUID PRIMARY KEY, conversation_id UUID, message_id UUID, provider VARCHAR(64) NOT NULL, "
    "model_version VARCHAR(128) NOT NULL, prompt_version VARCHAR(64) NOT NULL, request_id UUID, input_tokens INTEGER, "
    "output_tokens INTEGER, total_tokens INTEGER, latency_ms INTEGER, status VARCHAR(32), error_message TEXT, "
    "feedback VARCHAR(8), feedback_updated_at DATETIME, timestamp DATETIME DEFAULT CURRENT_TIMESTAMP NOT NULL)",
)


async def create_sqlite_schema(engine: AsyncEngine) -> None:
    async with engine.begin() as connection:
        for statement in SQLITE_DDL:
            await connection.execute(text(statement))


def parse_sse(body: str) -> list[tuple[str, str]]:
    """Return the ``(event, data)`` frames of an SSE body in order."""
    frames = []
    for block in body.strip().split("\n\n"):
        event, data = "message", []
        for line in block.splitlines():
            if line.startswith("event: "):
                event = line[len("event: "):]
            elif line.startswith("data: "):
                data.append(line[len("data: "):])
        frames.append((event, "\n".join(data)))
    return frames


class TitleHarness:
    """A real session, the real routes and a per-test settings snapshot."""

    def __init__(self, engine: AsyncEngine, monkeypatch: Any) -> None:
        self.engine = engine
        self.maker = async_sessionmaker(engine, expire_on_commit=False)
        self._monkeypatch = monkeypatch

        async def override_db():
            async with self.maker() as session:
                yield session

        monkeypatch.setitem(app.dependency_overrides, get_db, override_db)
        self.use(enabled=False)

    def use(self, *, enabled: bool, max_chars: int = 60, **overrides: Any) -> None:
        """Install the settings snapshot the next requests are admitted with."""
        configuration = settings.model_copy(deep=True)
        configuration.conversation_title_enabled = enabled
        configuration.conversation_title_max_chars = max_chars
        configuration.chat_rag_augmentation_enabled = False
        configuration.conversation_history_enabled = False
        configuration.rag_request_metrics_enabled = False
        for name, value in overrides.items():
            setattr(configuration, name, value)
        self._monkeypatch.setattr(app.state, "chat_generation", build_chat_generation(configuration), raising=False)

    async def request(self, method: str, path: str, *, tenant: str = "tenant-a", **kwargs: Any) -> httpx.Response:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            headers = {"X-Tenant-ID": tenant, **kwargs.pop("headers", {})}
            return await client.request(method, path, headers=headers, **kwargs)

    async def chat(
        self,
        message: str,
        *,
        tenant: str = "tenant-a",
        stream: bool = False,
        conversation_id: str | None = None,
    ) -> httpx.Response:
        body: dict[str, Any] = {"message": message, "stream": stream}
        if conversation_id is not None:
            body["conversation_id"] = conversation_id
        return await self.request("POST", "/chat", tenant=tenant, json=body)

    async def conversation_id_of(self, response: httpx.Response, *, stream: bool) -> str:
        if not stream:
            return response.json()["conversation_id"]
        done = [data for event, data in parse_sse(response.text) if event == "done"]
        assert len(done) == 1, response.text
        return json.loads(done[0])["conversation_id"]

    async def rows(self, statement: str, **params: Any) -> list[tuple]:
        async with self.engine.connect() as connection:
            return [tuple(row) for row in (await connection.execute(text(statement), params)).all()]

    async def execute(self, statement: str, **params: Any) -> None:
        async with self.engine.begin() as connection:
            await connection.execute(text(statement), params)

    async def add_conversation(self, tenant: str, title: str | None = None) -> str:
        """Insert a conversation row directly, as a legacy row (``title`` omitted) or a titled one."""
        import uuid

        conversation_id = uuid.uuid4()
        async with self.maker() as session:
            async with session.begin():
                session.add(Conversation(id=conversation_id, tenant_id=tenant, title=title))
        return str(conversation_id)
