import asyncio
import json
import logging
import sys
import time
import uuid
from dataclasses import replace
from typing import Any, AsyncIterator

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.routing import APIRoute
from pydantic import ValidationError
from fastapi.responses import StreamingResponse
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import ChatAdmission, admit_chat_request, get_chat_db, get_chat_memory_context, get_chat_rag_context, get_chat_service
from app.core.domain.added_context_budget import enforce_added_context_cap
from app.core.domain.agent_runtime import (
    WEB_SEARCH_TOOL_ID,
    AgentModelCall,
    AgentRunError,
    AgentRunResult,
    AgentStopReason,
)
from app.core.domain.chat_memory import ChatMemoryContext
from app.core.domain.chat_service import ChatService
from app.core.domain.chat_types import ChatServiceResult
from app.core.domain.conversation_title import fallback_title
from app.core.utils.costs import estimate_generation_cost_usd
from app.core.domain.errors import ProviderExecutionError, ProviderTimeoutError
from app.core.domain.provider import ProviderResult
from app.core.domain.provider_errors import ProviderError
from app.core.domain.rag_generation import RagGenerationContext
from app.core.domain.types import ChatMessage
from app.core.settings import settings
from app.core.utils.limits import sanitize_error_message, truncate
from app.http.middleware.tenant import get_tenant_id
from app.http.request_context import request_uuid
from app.http import pipeline_metrics
from app.infra.db.session import get_db, get_history_sessionmaker, short_lived_history_session
from app.models.conversation import Conversation
from app.models.message import Message, MessageRole
from sqlalchemy import insert, select

from app.models.rag_request_metrics import RagRequestMetrics
from app.models.usage_event import UsageEvent
from app.schemas.chat import ChatRequest, ChatResponse, ChatStatus, RagSourceOut
from app.services.chat_response_cache import get_chat_response_cache
from app.services.chat_cache_policy import cache_bypass_reason, execution_configuration_id
from app.core.observability.routing_evidence import emit_cache_hit_evidence

logger = logging.getLogger(__name__)

class ChatAdmissionRoute(APIRoute):
    """Validate and admit /chat before FastAPI resolves side-effectful dependencies."""

    def get_route_handler(self):
        original = super().get_route_handler()

        async def admitted_handler(request: Request):
            try:
                body = await request.json()
                payload = ChatRequest.model_validate(body)
            except ValidationError as exc:
                errors = [
                    {**error, "loc": ("body", *error.get("loc", ()))}
                    for error in exc.errors()
                ]
                raise RequestValidationError(errors, body=body) from None
            except Exception:
                raise HTTPException(status_code=422, detail="Invalid request body") from None
            admission = admit_chat_request(payload, request)
            request.state.chat_admission = admission
            return await original(request)

        return admitted_handler


router = APIRouter(tags=["chat"], route_class=ChatAdmissionRoute)

_stream_cleanup_tasks: set[asyncio.Task] = set()
_STREAM_CLEANUP_TIMEOUT_S = 1.0


async def _close_stream(chunks: Any) -> None:
    close = getattr(chunks, "aclose", None)
    if not callable(close):
        return

    try:
        task = asyncio.create_task(close())
    except Exception:
        return
    _stream_cleanup_tasks.add(task)

    def observe(done: asyncio.Task) -> None:
        _stream_cleanup_tasks.discard(done)
        if not done.cancelled():
            done.exception()

    task.add_done_callback(observe)
    try:
        await asyncio.wait_for(asyncio.shield(task), timeout=_STREAM_CLEANUP_TIMEOUT_S)
    except Exception:
        pass


def _new_conversation_title(configuration: Any, first_user_message: str) -> str | None:
    """ORQ-44 Stage A: the deterministic title of a conversation being created.

    A pure function of the first user message, evaluated inside the business
    transaction that creates the conversation, so the title and the conversation
    commit or roll back together. ``None`` when the flag is off, which leaves the
    column exactly as it was before this change.
    """
    if not configuration.conversation_title_enabled:
        return None
    return fallback_title(first_user_message, configuration.conversation_title_max_chars)


async def _upgrade_title_after_commit(
    request: Any, configuration: Any, *, tenant_id: Any, conversation_id: uuid.UUID, fallback: str | None,
    first_message: str, provider_result: ProviderResult | None,
) -> None:
    """ORQ-44 Stage C: the best-effort title upgrade after a confirmed commit.

    Raises nothing except ``CancelledError``; with no upgrader configured, the flag off or no
    deterministic title, it does nothing and only Stage A behavior occurs.
    """
    try:
        upgrader = getattr(getattr(getattr(request, "app", None), "state", None), "title_upgrader", None)
        if upgrader is None or fallback is None or not configuration.conversation_title_enabled:
            return
        await upgrader.upgrade(
            tenant_id=str(tenant_id), conversation_id=conversation_id, fallback=fallback, first_message=first_message,
            chat_provider=provider_result.provider if provider_result is not None else None,
            max_chars=configuration.conversation_title_max_chars)
    except asyncio.CancelledError:
        raise
    except Exception:
        logger.warning("chat.title_step_failed", extra={"event": "chat.title_step_failed", "conversation_id": str(conversation_id)})


def _agent_call_usage(
    provider_result: ProviderResult, request_id: uuid.UUID, call: AgentModelCall
) -> UsageEvent:
    return UsageEvent(
        id=uuid.uuid4(),
        provider=provider_result.provider,
        model_version=provider_result.model_version,
        prompt_version=provider_result.prompt_version,
        status=ChatStatus.success.value,
        request_id=request_id,
        latency_ms=call.latency_ms,
        error_message=None,
        conversation_id=None,
        message_id=None,
        input_tokens=call.input_tokens,
        output_tokens=call.output_tokens,
        total_tokens=call.total_tokens,
    )


def _agent_summary(result: AgentRunResult) -> dict:
    return {
        "stop_reason": result.stop_reason.value,
        "model_call_count": len(result.model_calls),
        "tool_calls": [
            {"name": call.name, "status": call.status, "latency_ms": call.latency_ms}
            for call in result.tool_calls
        ],
    }


def _sse(event: str, data: str) -> str:
    # SSE format: event + one "data:" line per line of the payload + blank
    # line. split("\n") (not splitlines()) preserves an embedded blank line
    # and a trailing newline as their own "data:" line, both of which are
    # required for the client to reconstruct the payload exactly.
    data_lines = "\n".join(f"data: {line}" for line in data.split("\n"))
    return f"event: {event}\n{data_lines}\n\n"


def _sse_json(event: str, payload: dict) -> str:
    return _sse(event, json.dumps(payload, separators=(",", ":")))


def _error_provider_name(chat_service: ChatService, selected_provider: str | None = None) -> str:
    if isinstance(selected_provider, str) and selected_provider:
        return selected_provider
    provider = getattr(chat_service, "_provider", None)
    for attr in ("provider", "provider_name"):
        value = getattr(provider, attr, None)
        if isinstance(value, str) and value:
            return value
    return settings.provider


def _business_transaction_released(db: Any) -> bool:
    """AC11: the metrics write must not overlap an incomplete `__aexit__`.

    Lexical placement inside a `finally` is not sufficient evidence of the
    ordering AC11 requires. On the streaming path the generator can be
    finalized while suspended at the in-transaction `yield` of `chat.py:331`
    (inside `async with db.begin():`), where `__aexit__` is entered but its
    rollback need not complete -- independent validation reproduced exactly
    that with an instrumented transaction double. `in_transaction()` is the
    observable: it stays true while the release is incomplete.

    When it is still true the write is SKIPPED rather than awaited. Outcome 8
    (client disconnect) carries an explicitly weaker contract -- "zero or one
    row, both pass" -- so skipping satisfies it, while awaiting a rollback
    inside an already-cancelled context is fragile and could hang the shield.
    Outcomes 1-7 leave the `async with` normally, including the not-found
    `return`, so they report released and are unaffected.

    Tolerant by design: a session double with no transaction state has nothing
    to overlap. Ten test files define `begin()`-only doubles, and a strict
    check would fail them all while proving nothing about the ordering.
    """
    in_transaction = getattr(db, "in_transaction", None)
    if not callable(in_transaction):
        return True
    try:
        return not in_transaction()
    except Exception:  # pragma: no cover - defensive; never block the write
        return True


def _cache_bypass_reason(configuration=None) -> str | None:
    """Why the response cache must not be consulted, or `None` if it may be.

    ADR-008 §5 bypasses the cache whenever chat RAG augmentation is on,
    because `_cache_key` does not include corpus or retrieved-source
    identity. **ADR-013 §9 extended that to `ebm25_enabled`** for exactly the
    same reason -- Mode B's out-of-window evidence travels in `metadata`,
    which the key does not fingerprint -- but the extension was documented
    and never implemented (H6/AC17). In the configuration
    `conversation_history_enabled=true, ebm25_enabled=true,
    chat_rag_augmentation_enabled=false` the cache stayed live, so an answer
    built on one evidence set could be served to a later request whose
    evidence differs.

    Single-sourced here because the previous code asked the question in three
    places -- two gates plus the streaming log -- and extending one without
    the others is how the read and write halves drift apart.
    """
    return cache_bypass_reason(configuration or settings)


def _cache_admitted(chat_service: ChatService, scope: str, initial_reason: str | None, configuration=None) -> bool:
    configuration = configuration or settings
    return (
        initial_reason is None
        and _cache_bypass_reason(configuration) is None
        and getattr(chat_service, "execution_configuration_id", None) == scope
        and execution_configuration_id(configuration) == scope
    )


async def _record_budget_outcome(outcome: str) -> None:
    """Record the combined-cap enforcement's own `memory_outcome` override.

    `async def` follows the same rule as `deps._record_memory_outcome`: AC26
    forbids sync collector writers outside `pipeline_metrics.py`, bluntly,
    because a copied context silently swallowing every field is invisible at
    runtime. Last-write-wins is intended here -- this runs after the memory
    dependency's own record and deliberately supersedes it, because trimming
    at the route can invalidate what the dependency concluded.
    """
    try:
        pipeline_metrics.record(memory_outcome=outcome)
    except Exception:  # pragma: no cover - defensive; telemetry never raises
        pass


async def _write_rag_request_metrics(
    request: Request,
    *,
    tenant_id: str,
    generation_outcome: str,
    provider_result: ProviderResult | None,
    memory_context: ChatMemoryContext,
    total_latency_ms: int,
    configuration=None,
    manual_selection: bool = False,
) -> None:
    """The single post-transaction write site's logic, shared by both paths (T14).

    Runs on the OPERATIONAL session (`chat_ops`, INSERT-only on this table per
    the split grants of `e4b7f21c9a06`) -- never the primary session, which the
    atomic write already used and released by the time this runs. Never
    raises: telemetry is best-effort (invariant 4) and must not put the
    request at risk of a metrics bug.

    Identity is server-side: `request_instance_id`/`request_id` come from the
    collector's snapshot -- the `RequestContextMiddleware`-minted identity
    (§Diseño 3) -- never from this function's own `request_id` local, which is
    the OLDER, client-influenced fallback the near-collision note in
    `request_context.py` warns about.

    `mode` reflects `settings.ebm25_enabled` at write time (H1/AC18 fix,
    2026-09-08) -- the same, only gate Mode B has anywhere in this codebase
    (`deps.py:255`), read fresh here rather than threaded through
    `memory_context`. It marks the **active configuration** for this
    request, not whether Mode B's ranking actually selected evidence: that
    finer distinction already has its own columns
    (`memory_outcome`/`ebm25_selected_count`), and folding it into `mode`
    too would make them redundant. Originally hardcoded `"A"` because
    `ebm25_enabled` did not exist until T18 shipped it -- a documented
    placeholder that outlived the flag it was waiting for.
    `ebm25_selected_count` is read back from the snapshot: it HAS a producer
    (`deps.py`'s `_record_ebm25_selected_count`, shipped by T18 and hardened by
    H9 and N-2), and the writer simply dropped it. Read with `.get`, never a
    falsy test -- **0 is a measurement**, written deliberately on three
    distinct Mode B paths: an empty out-of-window corpus (where no ranking
    happened at all), a ranked corpus starved of budget, and the degradation
    handler. NULL means only that no measurement is available, which is NOT
    the same as "Mode B never ran": telemetry is best-effort and a recorded
    value can be lost (N-2). So `.get` preserves a real distinction between
    "some Mode B path reported zero" and "nothing reported", while a falsy
    test would collapse the first into the second.
    *(H7/Class 1, 2026-09-12: this docstring previously listed the field among
    those with "no producer yet" -- true when T14 shipped, invalidated by T18,
    the same way H1's hardcoded `mode="A"` outlived its cause. Independent
    re-validation then corrected this paragraph too: it had claimed 0 meant
    "ranked and selected nothing" and that NULL proved Mode B never ran.
    Neither was exhaustive.)*

    `retrieval_outcome`/`estimated_cost_usd`/`ebm25_latency_ms`/
    `rewrite_calls`/`retrieve_calls`/`rerank_calls`/`evaluate_calls`/
    `generate_calls`/`fallback_used` stay NULL, in three distinct states
    recorded under H7 -- not one backlog:

    * `estimated_cost_usd` is now written, from the frozen price snapshot
      dated 2026-09-12 in `app/core/utils/costs.py` (operator decision). It was
      previously left NULL and recorded as *blocked on pricing, not on code*:
      `settings.cost_rates_by_provider` carried only `stub` and returned 0.0
      for any unknown provider, so writing it then would have persisted a zero
      that looks measured on every real-provider row -- contaminating the very
      evidence T23's cost comparison needs.

      Priced by `(provider, model)`, never by provider alone: a per-provider
      rate applies itself to whichever model is configured. An unpriced pair
      yields `None` and the column stays NULL, which is a different statement
      from a measured `0.0` -- the stub provider's real cost. Generation only:
      embedding calls never reach this writer and do not differentiate Mode A
      from Mode B.
    * `retrieval_outcome` is now written (AC24, 2026-09-13). Its producer is
      `RagGenerationAugmentor`, which classifies what the retrieval channel
      did -- `ok`/`empty`/`timeout`/`error` -- and `get_chat_rag_context`,
      which owns `skipped` because the feature flag is visible only there. The
      domain sets the value and never reports it; recording stays at the
      dependency boundary, as it does for memory.
    * The remaining pipeline metrics are **not implemented in this ORQ**.
      Their producers live outside `chat.py`/`deps.py`, which is exactly where
      T14 does not write: `retrieval_pipeline.py` for the stage counts,
      `ChatService` for `generate_calls`, and `deps.py` itself for
      `ebm25_latency_ms` -- so this is not one homogeneous module, and not
      every stage runs on every request either.
    * `fallback_used` is **semantically ambiguous**. §Diseño 6 lists the name
      without a definition, and this system has at least THREE distinct
      fallbacks: the provider one (`ResilientProvider`, which logs it but does
      not return it on `ProviderResult`), the reranker's return to RRF order
      (`RetrievalPipelineResult.fallback_triggered`), and
      `CascadingRerankerAdapter`'s own internal fallback (ADR-007), which is a
      different event from the second. Left unimplemented rather than resolved
      by guessing. *(Independent re-validation raised the third; an earlier
      version of this comment confidently said "two".)*
    """
    configuration = configuration or settings
    if not configuration.rag_request_metrics_enabled:
        return
    if request is None:
        return
    collector = pipeline_metrics.get_collector()
    if collector is None:
        return
    snapshot = collector.snapshot()
    raw_instance_id = snapshot.get("request_instance_id")
    if not raw_instance_id:
        return
    try:
        request_instance_id = uuid.UUID(str(raw_instance_id))
        raw_request_id = snapshot.get("request_id")
        correlation_request_id = uuid.UUID(str(raw_request_id)) if raw_request_id else None
        sessionmaker = get_history_sessionmaker(request)
        async with short_lived_history_session(sessionmaker) as db:
            async with db.begin():
                # A Core INSERT, deliberately NOT `db.add(...)`.
                #
                # The ORM emits `INSERT ... RETURNING created_at` for this
                # model, because `created_at` carries `server_default=func.now()`
                # and SQLAlchemy 2.0's `eager_defaults="auto"` fetches
                # server-generated values back on dialects that support
                # RETURNING. **RETURNING requires SELECT**, and `chat_ops` is
                # INSERT-only by design (`e4b7f21c9a06`, AC34): it cannot read
                # this table back. So every ORM write raised
                # `InsufficientPrivilegeError`, and because telemetry is
                # best-effort the exception was swallowed and NOT ONE ROW was
                # ever persisted -- silently, for as long as the flag was on.
                #
                # Found while preparing T23, whose cost evidence reads these
                # rows. The grants were right; the write path was incompatible
                # with them. AC34's tests missed it because they exercise the
                # grant with raw `text("INSERT INTO ...")`, which carries no
                # RETURNING -- the privilege, not the application's path.
                #
                # `eager_defaults=False` on the mapper was rejected: it
                # suppresses the fetch but leaves `created_at` expired on the
                # instance, so any later attribute access would emit the
                # forbidden SELECT instead. A Core insert constructs no
                # instance at all, so that trap cannot exist.
                #
                # `created_at` is unchanged -- still generated by PostgreSQL.
                # It simply stops being read back, which nothing needed.
                await db.execute(
                    insert(RagRequestMetrics).values(
                        id=uuid.uuid4(),
                        request_instance_id=request_instance_id,
                        request_id=correlation_request_id,
                        tenant_id=tenant_id,
                        mode="B" if configuration.ebm25_enabled else "A",
                        retrieval_outcome=snapshot.get("retrieval_outcome"),
                        memory_outcome=snapshot.get("memory_outcome"),
                        ebm25_selected_count=snapshot.get("ebm25_selected_count"),
                        estimated_cost_usd=None if manual_selection else estimate_generation_cost_usd(
                            provider=provider_result.provider if provider_result else None,
                            model=provider_result.model_version if provider_result else None,
                            input_tokens=(
                                provider_result.input_tokens if provider_result else None
                            ),
                            output_tokens=(
                                provider_result.output_tokens if provider_result else None
                            ),
                        ),
                        generation_outcome=generation_outcome,
                        input_tokens=(
                            provider_result.input_tokens if provider_result else None
                        ),
                        output_tokens=(
                            provider_result.output_tokens if provider_result else None
                        ),
                        total_latency_ms=total_latency_ms,
                        history_truncated=memory_context.truncated,
                        history_row_cap_reached=memory_context.history_row_cap_reached,
                    )
                )
    except Exception:
        # Telemetry must never break /chat. A raised exception here is
        # swallowed exactly like the existing UsageEvent writes.
        pass


@router.post("", response_model=ChatResponse)
async def chat(
    payload: ChatRequest,
    # `Request | None = None`, not a bare required `Request`: FastAPI still
    # injects the real ASGI request via this type annotation regardless of
    # the default, and the default is what lets every existing direct
    # unit-call test -- the same convention `rag_context`/`memory_context`
    # already use for calls that bypass DI -- keep calling `chat(...)`
    # without constructing one. `_write_rag_request_metrics` treats `None`
    # as "skip the write" (T14).
    request: Request = None,  # type: ignore[assignment]
    admission: ChatAdmission = Depends(admit_chat_request),
    db: AsyncSession = Depends(get_chat_db),
    chat_service: ChatService = Depends(get_chat_service),
    rag_context: RagGenerationContext = Depends(get_chat_rag_context),
    memory_context: ChatMemoryContext = Depends(get_chat_memory_context),
) -> ChatResponse:
    start = time.perf_counter()
    request_id = request_uuid()
    effective_admission = admission if isinstance(admission, ChatAdmission) else None
    configuration = effective_admission.settings if effective_admission is not None else settings
    tenant_id = effective_admission.tenant_id if effective_admission is not None else get_tenant_id()

    status = ChatStatus.error
    error_message: str | None = None
    # T14: set at each terminal point; the write-site finally reads it.
    generation_outcome: str | None = None
    metrics_provider_result: ProviderResult | None = None
    new_title: str | None = None  # ORQ-44 Stage C: the deterministic title persisted at creation
    title_step_ready = False  # set only after the business transaction committed
    is_new_conversation = payload.conversation_id is None
    conversation_id = payload.conversation_id or uuid.uuid4()
    user_message_id: uuid.UUID | None = None
    assistant_message_id: uuid.UUID | None = None
    assistant_content: str | None = None
    cache = get_chat_response_cache()
    if not isinstance(rag_context, RagGenerationContext):
        # Direct unit calls bypass FastAPI dependency resolution.
        rag_context = RagGenerationContext()
    if not configuration.chat_rag_augmentation_enabled:
        # The route remains fail-closed if a dependency override supplies
        # context while the independent rollout flag is disabled.
        rag_context = RagGenerationContext()
    if not isinstance(memory_context, ChatMemoryContext):
        # Direct unit calls bypass FastAPI dependency resolution.
        memory_context = ChatMemoryContext()
    if not configuration.conversation_history_enabled:
        # The same fail-closed reset the RAG channel has, for the independent
        # memory flag: an override must not be able to inject memory into the
        # prompt while the rollout flag is off.
        memory_context = ChatMemoryContext()
    # H2/AC14: the ONE point where the combined added-context cap is enforced.
    # It runs here, after both fail-closed resets and before anything reads
    # either context, because this is the only place all three contributors
    # are visible at once -- the memory dependency cannot see the documental
    # channel, and enforcing it from there left the cap breachable twice.
    # Both /chat paths consume the single `provider_metadata` assembled below,
    # so one call covers streaming and non-streaming by construction.
    memory_context, rag_context, budget_outcome = enforce_added_context_cap(
        memory_context=memory_context,
        rag_context=rag_context,
        current_message=payload.message,
        max_chars=configuration.chat_prompt_max_added_context_chars,
    )
    if budget_outcome is not None:
        # Recorded here rather than in the domain function: the outcome the
        # memory dependency recorded earlier is stale once this trims what it
        # selected, and leaving a stale telemetry field standing is precisely
        # the defect H1 was.
        await _record_budget_outcome(budget_outcome)
    # Prior turns precede the current message. They enter the messages list
    # rather than `metadata`, so `_cache_key` fingerprints them by
    # construction (§Diseño 7) -- two conversations sharing a last user
    # message no longer collide on either cache gate.
    memory_messages = list(memory_context.messages)
    # T18: the two metadata sources are independent optional dicts, merged
    # into one -- `metadata["rag"]` (documental) and `metadata["memory"]`
    # (Mode B out-of-window evidence) coexist as sibling keys, and
    # `messages_for_provider` (T17) renders whichever are present, in its own
    # fixed order. `None` when neither channel has anything to contribute,
    # unchanged from before T18.
    provider_metadata = {
        **(memory_context.provider_metadata or {}),
        **(rag_context.provider_metadata or {}),
    } or None
    public_sources = [
        RagSourceOut(
            citation=source.citation,
            document_id=source.document_id,
            chunk_id=source.chunk_id,
            rank=source.rank,
        )
        for source in rag_context.sources
    ]

    agent_entry = (
        effective_admission.entry if effective_admission is not None and effective_admission.agent else None
    )
    if agent_entry is not None:
        # Fail closed if a dependency override supplied retrieval context.
        provider_metadata = memory_context.provider_metadata or None
        public_sources = []

    if getattr(payload, "stream", False):
        stream_bypass_reason = (
            "manual_selection"
            if effective_admission is not None and effective_admission.cache_bypass
            else _cache_bypass_reason(configuration) or "streaming"
        )
        cache.log_bypass(reason=stream_bypass_reason)

        async def event_generator() -> AsyncIterator[str]:
            generation_outcome: str | None = None
            metrics_provider_result: ProviderResult | None = None
            new_title: str | None = None
            title_step_ready = False
            logger.info(
                "chat_streaming_start request_id=%s conversation_id=%s is_new=%s",
                str(request_id),
                str(conversation_id),
                str(is_new_conversation),
            )
            start_stream = time.perf_counter()
            chunks: list[str] = []
            stream_session = None
            stream_chunks = None

            try:
                # 1) Stream from provider (no DB, no transaction)
                stream_kwargs: dict[str, Any] = {
                    "request_id": request_id,
                    "messages": [
                        *memory_messages,
                        ChatMessage(role="user", content=payload.message),
                    ],
                }
                if provider_metadata is not None:
                    stream_kwargs["provider_metadata"] = provider_metadata
                if agent_entry is None:
                    stream_session = await chat_service.stream_chat(**stream_kwargs)
                else:
                    # Refuse a foreign or unknown conversation before any spend.
                    # A column read keeps the object out of the identity map, so
                    # the check inside the write transaction reads fresh state.
                    if not is_new_conversation:
                        async with db.begin():
                            owner = await db.scalar(
                                select(Conversation.tenant_id).where(Conversation.id == conversation_id)
                            )
                        if owner != tenant_id:
                            generation_outcome = "not_found"
                            yield _sse_json("error", {"error_kind": "not_found"})
                            return
                    stream_session = await chat_service.stream_agent(
                        **stream_kwargs,
                        tenant_id=tenant_id,
                        model=agent_entry,
                        tool_ids=(WEB_SEARCH_TOOL_ID,) if effective_admission.agent_search else (),
                    )
                stream_chunks = stream_session.chunks

                async for chunk in stream_chunks:
                    yield _sse("token", chunk)

                stream_result = await stream_session.get_final_result()

                # 2) Persist AFTER provider finishes (single atomic transaction)
                assistant_text = stream_result.assistant_message.content
                assistant_content_final = truncate(
                    assistant_text,
                    configuration.max_assistant_chars,
                )

                user_msg_id = uuid.uuid4()
                assistant_msg_id = uuid.uuid4()

                async with db.begin():
                    # Conversation: create or validate (tenant-scoped)
                    if is_new_conversation:
                        new_title = _new_conversation_title(configuration, payload.message)
                        conv = Conversation(
                            id=conversation_id,
                            tenant_id=tenant_id,
                            title=new_title,
                        )
                        db.add(conv)
                        await db.flush()
                    else:
                        conv = await db.get(Conversation, conversation_id)
                        if conv is None or conv.tenant_id != tenant_id:
                            generation_outcome = "not_found"
                            yield _sse_json("error", {"error_kind": "not_found"})
                            return

                    # Persist user message
                    db.add(
                        Message(
                            id=user_msg_id,
                            conversation_id=conversation_id,
                            tenant_id=tenant_id,
                            role=MessageRole.user,
                            content=payload.message,
                        )
                    )
                    await db.flush()

                    # Persist assistant message
                    db.add(
                        Message(
                            id=assistant_msg_id,
                            conversation_id=conversation_id,
                            tenant_id=tenant_id,
                            role=MessageRole.assistant,
                            content=assistant_content_final,
                        )
                    )
                    await db.flush()

                    # Usage event best-effort (success)
                    latency_ms = max(0, int((time.perf_counter() - start_stream) * 1000))

                    provider_result = (
                        stream_result.provider_result.provider_result
                        if stream_result.provider_result is not None
                        else None
                    )
                    metrics_provider_result = provider_result
                    generation_outcome = "ok"
                    agent_result = getattr(stream_result, "agent", None)
                    if agent_result is not None and provider_result is not None:
                        # Request metrics cover every model call of the run.
                        calls = agent_result.model_calls
                        metrics_provider_result = replace(
                            provider_result,
                            input_tokens=sum(call.input_tokens for call in calls),
                            output_tokens=sum(call.output_tokens for call in calls),
                            total_tokens=sum(call.total_tokens for call in calls),
                        )

                    try:
                        db.add(
                            UsageEvent(
                                id=uuid.uuid4(),
                                provider=(
                                    provider_result.provider if provider_result else "unknown"
                                ),
                                model_version=(
                                    provider_result.model_version
                                    if provider_result
                                    else "unknown"
                                ),
                                prompt_version=(
                                    provider_result.prompt_version
                                    if provider_result
                                    else "unknown"
                                ),
                                status=ChatStatus.success.value,
                                request_id=request_id,
                                latency_ms=(
                                    provider_result.latency_ms
                                    if provider_result
                                    and provider_result.latency_ms is not None
                                    else latency_ms
                                ),
                                error_message=None,
                                conversation_id=None,
                                message_id=assistant_msg_id,
                                input_tokens=(
                                    provider_result.input_tokens if provider_result else None
                                ),
                                output_tokens=(
                                    provider_result.output_tokens if provider_result else None
                                ),
                                total_tokens=(
                                    provider_result.total_tokens if provider_result else None
                                ),
                            )
                        )
                    except Exception:
                        pass

                    # Earlier model calls of an agent run share the request id and
                    # carry no message link, so feedback still resolves one row.
                    if agent_result is not None:
                        try:
                            for call in agent_result.model_calls[:-1]:
                                db.add(_agent_call_usage(provider_result, request_id, call))
                        except Exception:
                            pass

                # ORQ-44 Stage C: the business transaction committed; the step runs after the stream closes.
                title_step_ready = is_new_conversation and new_title is not None

                # 3) Done
                done_extra = {} if agent_result is None else {"agent": _agent_summary(agent_result)}
                yield _sse_json(
                    "done",
                    {
                        **done_extra,
                        "request_id": str(request_id),
                        "conversation_id": str(conversation_id),
                        "user_message_id": str(user_msg_id),
                        "assistant_message_id": str(assistant_msg_id),
                        "status": "success",
                        "sources": [source.model_dump(mode="json") for source in public_sources],
                    },
                )

            except AgentRunError as e:
                generation_outcome = "error"
                yield _sse_json(
                    "error",
                    {
                        "error_kind": f"agent_{e.reason.value}",
                        "retryable": e.reason is AgentStopReason.busy,
                    },
                )
                return
            except ProviderError as e:
                generation_outcome = "error"
                yield _sse_json(
                    "error",
                    {
                        "error_kind": getattr(e.kind, "value", str(e.kind)),
                        "retryable": bool(getattr(e, "retryable", False)),
                    },
                )
                return
            except Exception:
                generation_outcome = "error"
                logger.exception(
                    "chat_streaming_unhandled_error request_id=%s conversation_id=%s",
                    str(request_id),
                    str(conversation_id),
                )
                yield _sse_json("error", {"error_kind": "internal"})
                return
            finally:
                original_exception = sys.exc_info()[1]
                if stream_chunks is not None:
                    try:
                        await _close_stream(stream_chunks)
                    except asyncio.CancelledError:
                        if original_exception is None:
                            raise
                # AC18 outcome 8: on client disconnect the generator is
                # finalized under cancellation, and any unshielded `await`
                # here can be aborted before it completes. `asyncio.shield`
                # lets the write survive that -- best-effort, zero-or-one row,
                # per the weaker contract outcome 8 carries. Every other
                # outcome (1-7) reaches this normally and the write is
                # effectively synchronous.
                if not _business_transaction_released(db):
                    # AC11: the release did not complete (the generator was
                    # finalized at the in-transaction yield). Outcome 8 permits
                    # zero rows; overlapping an incomplete `__aexit__` is what
                    # it does not permit. Expressed as if/else rather than an
                    # early `return`: a `return` inside a `finally` swallows
                    # whatever exception is in flight -- here the very
                    # `CancelledError` raised by the interrupted `__aexit__`.
                    logger.warning(
                        "chat.metrics_write_skipped",
                        extra={
                            "event": "chat.metrics_write_skipped",
                            "request_id": str(request_id),
                            "reason": "business_transaction_not_released",
                        },
                    )
                else:
                    try:
                        await asyncio.shield(
                            asyncio.wait_for(
                                _write_rag_request_metrics(
                                    request,
                                    tenant_id=tenant_id,
                                    generation_outcome=generation_outcome or "cancelled",
                                    provider_result=metrics_provider_result,
                                    memory_context=memory_context,
                                    total_latency_ms=max(
                                        0, int((time.perf_counter() - start_stream) * 1000)
                                    ),
                                    configuration=configuration,
                                    manual_selection=effective_admission is not None and effective_admission.cache_bypass,
                                ),
                                timeout=configuration.rag_request_metrics_timeout_s,
                            )
                        )
                    except Exception:
                        pass
                # ORQ-44 Stage C: only after a confirmed commit and with nothing in flight (a disconnect
                # reaches this block as an exception, so the step is then abandoned).
                if title_step_ready and original_exception is None:
                    await _upgrade_title_after_commit(
                        request, configuration, tenant_id=tenant_id, conversation_id=conversation_id,
                        fallback=new_title, first_message=payload.message, provider_result=metrics_provider_result)

        return StreamingResponse(event_generator(), media_type="text/event-stream")

    try:
        cache_write_result: ChatServiceResult | None = None
        # Single transaction: either everything is persisted, or nothing is.
        _messages = [*memory_messages, ChatMessage(role="user", content=payload.message)]
        async with db.begin():
            # 1) Conversation: create or validate (tenant-scoped)
            if is_new_conversation:
                new_title = _new_conversation_title(configuration, payload.message)
                conv = Conversation(
                    id=conversation_id,
                    tenant_id=tenant_id,
                    title=new_title,
                )
                db.add(conv)
                await db.flush()
            else:
                conv = await db.get(Conversation, conversation_id)
                if conv is None or conv.tenant_id != tenant_id:
                    generation_outcome = "not_found"
                    raise HTTPException(status_code=404, detail="conversation_id not found")

            # 2) Persist user message
            user_msg = Message(
                id=uuid.uuid4(),
                conversation_id=conversation_id,
                tenant_id=tenant_id,
                role=MessageRole.user,
                content=payload.message,
            )
            db.add(user_msg)
            await db.flush()
            user_message_id = user_msg.id

            # 3) Execute model (via ChatService)
            service_result = None
            bypass_reason = "manual_selection" if effective_admission is not None and effective_admission.cache_bypass else _cache_bypass_reason(configuration)
            cache_scope = execution_configuration_id(configuration)
            if not _cache_admitted(chat_service, cache_scope, bypass_reason, configuration):
                cache.log_bypass(reason=bypass_reason or "configuration_unbound")
            else:
                service_result = await cache.get(
                    request_id=request_id, messages=_messages, tenant_id=tenant_id,
                    configuration=configuration,
                )
                if service_result is not None:
                    if _cache_admitted(chat_service, cache_scope, bypass_reason, configuration):
                        try:
                            emit_cache_hit_evidence(request_id=request_id, source_result=service_result)
                        except Exception:
                            pass
                    else:
                        service_result = None
            if service_result is None:
                run_kwargs: dict[str, Any] = {
                    "request_id": request_id,
                    "messages": _messages,
                }
                if provider_metadata is not None:
                    run_kwargs["provider_metadata"] = provider_metadata
                service_result = await chat_service.run(**run_kwargs)
                if _cache_admitted(chat_service, cache_scope, bypass_reason, configuration):
                    cache_write_result = service_result

            assistant_content = truncate(
                service_result.assistant_message.content,
                configuration.max_assistant_chars,
            )
            provider_result = service_result.provider_result

            # 4) Persist assistant message
            assistant_msg = Message(
                id=uuid.uuid4(),
                conversation_id=conversation_id,
                tenant_id=tenant_id,
                role=MessageRole.assistant,
                content=assistant_content,
            )
            db.add(assistant_msg)
            await db.flush()
            assistant_message_id = assistant_msg.id

            status = ChatStatus.success
            generation_outcome = "ok"
            metrics_provider_result = provider_result

            # 5) UsageEvent WITH valid FKs (best-effort)
            latency_ms = max(0, int((time.perf_counter() - start) * 1000))

            def _as_int_or_zero(v) -> int:
                try:
                    return max(0, int(v or 0))
                except Exception:
                    return 0

            input_tokens = _as_int_or_zero(provider_result.input_tokens)
            output_tokens = _as_int_or_zero(provider_result.output_tokens)
            total_tokens = _as_int_or_zero(provider_result.total_tokens)

            # Telemetry must never break the request.
            try:
                ev = UsageEvent(
                    id=uuid.uuid4(),
                    provider=provider_result.provider,
                    model_version=provider_result.model_version,
                    prompt_version=provider_result.prompt_version,
                    status=status.value,
                    request_id=request_id,
                    latency_ms=latency_ms,
                    error_message=None,
                    conversation_id=None,
                    message_id=assistant_message_id,
                    input_tokens=input_tokens,
                    output_tokens=output_tokens,
                    total_tokens=total_tokens,
                )
                db.add(ev)
            except Exception:
                pass

        # commit OK (exit db.begin)
        if cache_write_result is not None and _cache_admitted(chat_service, cache_scope, bypass_reason, configuration):
            await cache.set(
                messages=_messages, result=cache_write_result, tenant_id=tenant_id,
                configuration=configuration,
            )
        # ORQ-44 Stage C: only when the committed turn is answered normally (an error response never starts the step).
        title_step_ready = is_new_conversation and new_title is not None

        return ChatResponse(
            request_id=request_id,
            conversation_id=conversation_id,
            user_message_id=user_message_id,
            assistant_message_id=assistant_message_id,
            assistant_content=assistant_content,
            sources=public_sources,
            status=status,
            error_message=None,
        )

    except HTTPException:
        raise

    except (ProviderTimeoutError, ProviderExecutionError) as e:
        generation_outcome = "timeout" if isinstance(e, ProviderTimeoutError) else "error"
        error_message = sanitize_error_message(str(e), configuration.max_error_message_chars)

        try:
            await db.rollback()
        except Exception:
            pass

        latency_ms = max(0, int((time.perf_counter() - start) * 1000))

        try:
            async with db.begin():
                db.add(
                    UsageEvent(
                        id=uuid.uuid4(),
                        provider=_error_provider_name(
                            chat_service,
                            effective_admission.entry.provider
                            if effective_admission is not None and effective_admission.entry is not None
                            else None,
                        ),
                        model_version="local",
                        prompt_version="v0",
                        status=ChatStatus.error.value,
                        request_id=request_id,
                        latency_ms=latency_ms,
                        error_message=error_message,
                        conversation_id=None,
                        message_id=None,
                    )
                )
        except Exception:
            pass

        return ChatResponse(
            request_id=request_id,
            conversation_id=conversation_id,
            user_message_id=None,
            assistant_message_id=None,
            assistant_content=None,
            status=ChatStatus.error,
            error_message=error_message,
        )

    except Exception as e:
        generation_outcome = "error"

        logger.exception(
            "chat_unhandled_error request_id=%s conversation_id=%s",
            str(request_id),
            str(conversation_id),
        )
        error_message = sanitize_error_message("internal error", configuration.max_error_message_chars)

        try:
            await db.rollback()
        except Exception:
            pass

        latency_ms = max(0, int((time.perf_counter() - start) * 1000))

        try:
            async with db.begin():
                db.add(
                    UsageEvent(
                        id=uuid.uuid4(),
                        provider=_error_provider_name(
                            chat_service,
                            effective_admission.entry.provider
                            if effective_admission is not None and effective_admission.entry is not None
                            else None,
                        ),
                        model_version="local",
                        prompt_version="v0",
                        status=ChatStatus.error.value,
                        request_id=request_id,
                        latency_ms=latency_ms,
                        error_message=sanitize_error_message(str(e), configuration.max_error_message_chars),
                        conversation_id=None,
                        message_id=None,
                    )
                )
        except Exception:
            pass

        return ChatResponse(
            request_id=request_id,
            conversation_id=conversation_id,
            user_message_id=None,
            assistant_message_id=None,
            assistant_content=None,
            status=ChatStatus.error,
            error_message=error_message,
        )

    finally:
        # Same AC11 guard as the streaming path. No in-transaction yield exists
        # here, so this is expected to be a no-op; it is applied because AC11
        # states the obligation for BOTH sites, not only the one with a known
        # counterexample.
        if not _business_transaction_released(db):
            logger.warning(
                "chat.metrics_write_skipped",
                extra={
                    "event": "chat.metrics_write_skipped",
                    "request_id": str(request_id),
                    "reason": "business_transaction_not_released",
                },
            )
        else:
            try:
                await asyncio.wait_for(
                    _write_rag_request_metrics(
                        request,
                        tenant_id=tenant_id,
                        generation_outcome=generation_outcome or "error",
                        provider_result=metrics_provider_result,
                        memory_context=memory_context,
                        total_latency_ms=max(0, int((time.perf_counter() - start) * 1000)),
                        configuration=configuration,
                        manual_selection=effective_admission is not None and effective_admission.cache_bypass,
                    ),
                    timeout=configuration.rag_request_metrics_timeout_s,
                )
            except Exception:
                pass
        # ORQ-44 Stage C: after the request-metrics write and before the response is returned, only
        # after a confirmed commit and with nothing in flight.
        if title_step_ready and sys.exc_info()[1] is None:
            await _upgrade_title_after_commit(
                request, configuration, tenant_id=tenant_id, conversation_id=conversation_id, fallback=new_title,
                first_message=payload.message, provider_result=metrics_provider_result)
