"""ORQ-44 Stage C: the database side of the title upgrade.

One conditional ``UPDATE`` of ``title`` and one best-effort usage record, each in its own short
transaction on the primary sessionmaker (or the ``app.state.title_sessionmaker`` seam that tests
substitute). Both are bounded by one ``timeout_s``, checkout included; on PostgreSQL the remaining
time also becomes a transaction-local ``statement_timeout``. Conversations have no row-level
security, so the tenant predicate in the statement is the control. These sessions are plain
``AsyncSession`` and must run on the event loop of the request.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Callable

from sqlalchemy import text, update
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.infra.db.session import _get_sessionmaker_from_app
from app.models.conversation import Conversation
from app.models.usage_event import UsageEvent

TITLE_SESSIONMAKER_KEY = "title_sessionmaker"


class SqlTitleWriter:
    def __init__(self, app) -> None:
        self._app = app

    def _maker(self) -> async_sessionmaker:
        return getattr(self._app.state, TITLE_SESSIONMAKER_KEY, None) or _get_sessionmaker_from_app(self._app)

    async def update_title(
        self, *, tenant_id: str, conversation_id: uuid.UUID, fallback: str, title: str, timeout_s: float,
        admitted: Callable[[], bool] | None = None,
    ) -> int:
        async with asyncio.timeout(timeout_s):
            async with self._maker()() as session:
                async with session.begin():
                    if session.bind is not None and session.bind.dialect.name == "postgresql":
                        await session.execute(
                            text("SELECT set_config('statement_timeout', :ms, true)"),
                            {"ms": str(max(1, int(timeout_s * 1000)))})
                    if admitted is not None and not admitted():
                        return 0  # expired or cancelled while waiting for a connection: the statement is never issued
                    result = await session.execute(
                        update(Conversation)
                        .where(Conversation.id == conversation_id, Conversation.tenant_id == tenant_id,
                               Conversation.title == fallback)
                        # An upgrade is not conversation activity: an explicit value stops `onupdate` from advancing it.
                        .values(title=title, updated_at=Conversation.updated_at))
                    return int(result.rowcount or 0)

    async def record_usage(
        self, *, request_id: uuid.UUID, provider: str, model_version: str, status: str, latency_ms: int,
        input_tokens: int | None, output_tokens: int | None, total_tokens: int | None,
        error_kind: str | None, timeout_s: float,
    ) -> None:
        from app.core.domain.conversation_title_contract import PROMPT_ID

        async with asyncio.timeout(timeout_s):
            async with self._maker()() as session:
                async with session.begin():
                    session.add(UsageEvent(
                        id=uuid.uuid4(), provider=provider, model_version=model_version, prompt_version=PROMPT_ID,
                        status=status, request_id=request_id, latency_ms=latency_ms, error_message=error_kind,
                        conversation_id=None, message_id=None, input_tokens=input_tokens,
                        output_tokens=output_tokens, total_tokens=total_tokens))
