"""ORQ-44 Stage C: the best-effort title upgrade after the business commit.

One attempt, after the conversation-creating request committed, asks the Task Model for a better
title and replaces the deterministic fallback with one conditional statement. Nothing here names a
provider: the target carries opaque values and a provider factory, and the database is behind
``TitleWriter``. Every failure leaves the fallback in place, and the step raises nothing except
``CancelledError``.

Resource rules (design `t8-stage-c-design.md`, sections 5 and 7):

* One slot per step stands for **every operation the step started**: the executor job and the
  database task. It is released only when all of them have really finished, never because an
  ``await`` was cancelled (cancelling the wrapper of a running thread does not stop the thread).
* The provider coroutine runs in a private event loop inside a thread of a dedicated executor, so
  nothing blocks the main loop or uses the shared default executor.
* One deadline covers the provider call, validation, the write and the usage record. The provider
  wait is the deadline minus a reserve; after the deadline there is a grace, then the step stops
  waiting for its database task, which finishes by itself and keeps its part of the slot.
* The write is its own task, so the cancellation of the request cannot interrupt the session
  clean-up, and an admission flag is checked immediately before the statement is issued.
"""

from __future__ import annotations

import asyncio
import logging
import threading
import time
import uuid
from collections import Counter
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import Protocol

from app.core.domain.conversation_title import validate_model_title
from app.core.domain.conversation_title_contract import PROMPT_ID, SYSTEM_PROMPT, TEMPERATURE
from app.core.domain.provider import ProviderInput, ProviderPort, ProviderResult
from app.core.domain.provider_errors import ProviderError
from app.core.domain.types import ChatMessage

logger = logging.getLogger(__name__)

RESERVE_S = 1.0  # inside the deadline: validation, the write and the usage record
GRACE_S = 1.0  # after the deadline: how long the step still waits for its database task


class TitleWriter(Protocol):
    """The two database operations of the step; each is bounded by ``timeout_s`` (checkout included)."""

    async def update_title(
        self, *, tenant_id: str, conversation_id: uuid.UUID, fallback: str, title: str, timeout_s: float,
        admitted: Callable[[], bool] | None = None,
    ) -> int: ...


    async def record_usage(
        self, *, request_id: uuid.UUID, provider: str, model_version: str, status: str, latency_ms: int,
        input_tokens: int | None, output_tokens: int | None, total_tokens: int | None,
        error_kind: str | None, timeout_s: float,
    ) -> None: ...


@dataclass(frozen=True, slots=True)
class TitleTarget:
    """The one eligible Task Model, resolved and validated at startup."""

    entry_id: str
    provider: str  # compared with the provider that served the chat (P6)
    make_provider: Callable[[], ProviderPort]  # builds the provider of one job
    extract_chars: int
    output_tokens: int
    deadline_s: float
    close: Callable[[], None] | None = None  # closes the shared client at shutdown


class _Slots:
    def __init__(self, limit: int) -> None:
        self._limit, self._used, self._lock = limit, 0, threading.Lock()

    def try_acquire(self) -> "_Hold | None":
        with self._lock:
            if self._used >= self._limit:
                return None
            self._used += 1
        return _Hold(self)

    def release(self) -> None:
        with self._lock:
            self._used -= 1

    @property
    def used(self) -> int:
        with self._lock:
            return self._used


class _Hold:
    """One slot standing for every outstanding operation of a step; released when the last finishes."""

    def __init__(self, slots: _Slots) -> None:
        self._slots, self._pending, self._lock = slots, 1, threading.Lock()  # 1 = the step's own body

    def add(self) -> None:
        with self._lock:
            self._pending += 1

    def finish(self) -> None:
        with self._lock:
            self._pending -= 1
            last = self._pending == 0
        if last:
            self._slots.release()


class _Admission:
    """Cleared on expiry or cancellation; checked immediately before the write is issued."""

    open = True


def _generate_in_private_loop(provider: ProviderPort, provider_input: ProviderInput) -> ProviderResult:
    return asyncio.run(provider.generate(provider_input))


def _consume(task: "asyncio.Task[object]") -> None:
    if not task.cancelled() and task.exception() is not None:
        logger.warning("title.persist_task_failed", extra={"event": "title.persist_task_failed"})


class TitleUpgrader:
    def __init__(
        self, target: TitleTarget, writer: TitleWriter, *, max_inflight: int,
        executor: ThreadPoolExecutor | None = None, clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._target, self._writer, self._clock = target, writer, clock
        self._slots = _Slots(max_inflight)
        self._executor = executor or ThreadPoolExecutor(max_workers=max_inflight, thread_name_prefix="title-task")
        self.counters: Counter[str] = Counter()
        self._tasks: set[asyncio.Task[str]] = set()  # strong references: the loop keeps tasks only weakly

    @property
    def inflight(self) -> int:
        return self._slots.used

    def shutdown(self) -> None:
        self._executor.shutdown(wait=False, cancel_futures=True)
        if self._target.close is not None:
            try:
                self._target.close()
            except Exception:
                logger.warning("title.client_close_failed", extra={"event": "title.client_close_failed"})

    def _skip(self, reason: str) -> str:
        self.counters[f"skipped:{reason}"] += 1
        logger.info("title.step_skipped", extra={"event": "title.step_skipped", "reason": reason})
        return f"skipped:{reason}"

    async def upgrade(
        self, *, tenant_id: str, conversation_id: uuid.UUID, fallback: str, first_message: str,
        chat_provider: str | None, max_chars: int,
    ) -> str:
        """Try to upgrade the title of the conversation just created; returns a fixed outcome code."""
        if chat_provider is None or chat_provider != self._target.provider:
            return self._skip("provider_mismatch")  # an unknown provider is ineligible (P6)
        hold = self._slots.try_acquire()
        if hold is None:
            return self._skip("no_slot")
        admission = _Admission()
        try:
            return await self._run(hold, admission, tenant_id, conversation_id, fallback, first_message, max_chars)
        except asyncio.CancelledError:
            self.counters["cancelled"] += 1
            raise
        except Exception:
            self.counters["failed:internal"] += 1
            logger.warning("title.step_failed", extra={"event": "title.step_failed", "conversation_id": str(conversation_id)})
            return "failed:internal"
        finally:
            admission.open = False
            hold.finish()

    async def _run(
        self, hold: _Hold, admission: _Admission, tenant_id: str, conversation_id: uuid.UUID,
        fallback: str, first_message: str, max_chars: int,
    ) -> str:
        target, clock = self._target, self._clock
        started = clock()
        deadline = started + target.deadline_s
        request_id = uuid.uuid4()  # never the chat's: trace and feedback never see this call
        provider_input = ProviderInput(
            request_id=request_id,
            messages=[ChatMessage(role="system", content=SYSTEM_PROMPT),
                      ChatMessage(role="user", content=first_message[: target.extract_chars])],  # strategy S1
            temperature=TEMPERATURE, max_tokens=target.output_tokens,
        )
        result: ProviderResult | None = None
        status, error_kind = "success", None
        try:
            provider = target.make_provider()
            hold.add()
            try:
                future = self._executor.submit(_generate_in_private_loop, provider, provider_input)
            except BaseException:
                hold.finish()
                raise
            future.add_done_callback(lambda _future: hold.finish())  # also fires if cancelled before it starts
            result = await asyncio.wait_for(asyncio.wrap_future(future), max(target.deadline_s - RESERVE_S, 0.05))
        except asyncio.CancelledError:
            # Cancelled while the call was in flight: its usage cannot be recorded. Counted, never estimated.
            self.counters["usage_lost"] += 1
            logger.warning("title.usage_lost", extra={"event": "title.usage_lost", "request_id": str(request_id)})
            raise
        except TimeoutError:
            status, error_kind = "timeout", "timeout"
        except ProviderError as exc:
            status, error_kind = "error", str(getattr(exc.kind, "value", "unknown"))
        except Exception:
            status, error_kind = "error", "internal"
        latency_ms = max(0, int((clock() - started) * 1000))

        title = None
        if result is not None:
            title = validate_model_title(result.content, max_chars)
            if title is None:
                status, error_kind = "error", "invalid_output"
        new_title = title if title is not None and title != fallback else None

        hold.add()
        task = asyncio.create_task(self._persist(
            hold, admission, deadline, tenant_id, conversation_id, fallback, new_title, result,
            status, error_kind, latency_ms, request_id))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        task.add_done_callback(_consume)
        done, _ = await asyncio.wait({task}, timeout=max(deadline + GRACE_S - clock(), 0.0))
        if not done:
            self.counters["persist_unfinished"] += 1
            return "failed:persist_unfinished"
        return task.result()

    async def _persist(
        self, hold: _Hold, admission: _Admission, deadline: float, tenant_id: str, conversation_id: uuid.UUID,
        fallback: str, title: str | None, result: ProviderResult | None, status: str, error_kind: str | None,
        latency_ms: int, request_id: uuid.UUID,
    ) -> str:
        """The step's database work; a separate task, so a cancelled request cannot cut the session clean-up."""
        clock = self._clock
        outcome = f"failed:{error_kind}" if error_kind else "unchanged"
        try:
            if title is not None:
                if admission.open and clock() < deadline:
                    try:
                        rows = await self._writer.update_title(
                            tenant_id=tenant_id, conversation_id=conversation_id, fallback=fallback, title=title,
                            timeout_s=max(deadline - clock(), 0.001),
                            admitted=lambda: admission.open and clock() < deadline)
                        outcome = "upgraded" if rows == 1 else "not_applied"
                    except Exception:
                        outcome = "failed:write"
                else:
                    outcome = "skipped:expired"
            if admission.open and clock() < deadline:
                try:
                    await self._writer.record_usage(
                        request_id=request_id, provider=result.provider if result else self._target.provider,
                        model_version=result.model_version if result else "unknown", status=status,
                        latency_ms=result.latency_ms if result is not None and result.latency_ms is not None else latency_ms,
                        input_tokens=result.input_tokens if result else None,
                        output_tokens=result.output_tokens if result else None,
                        total_tokens=result.total_tokens if result else None,
                        error_kind=error_kind, timeout_s=max(deadline - clock(), 0.05))
                except Exception:
                    self.counters["usage_lost"] += 1
                    logger.warning("title.usage_lost", extra={"event": "title.usage_lost", "request_id": str(request_id)})
            else:
                # Admission closed by cancellation or the deadline: no new usage write; the loss is counted once.
                self.counters["usage_lost"] += 1
                logger.warning("title.usage_lost", extra={"event": "title.usage_lost", "request_id": str(request_id)})
            self.counters[outcome] += 1
            logger.info("title.step", extra={
                "event": "title.step", "outcome": outcome, "conversation_id": str(conversation_id),
                "request_id": str(request_id), "prompt_version": PROMPT_ID, "latency_ms": latency_ms,
                "title_chars": len(title) if title else 0})
            return outcome
        finally:
            hold.finish()
