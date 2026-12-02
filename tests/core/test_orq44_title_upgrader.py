"""ORQ-44 Stage C (AC10 to AC14): the title step with fakes: single dispatch, slots, deadline, cancellation."""

from __future__ import annotations

import asyncio
import threading
import time
import uuid

import pytest

from app.core.domain import conversation_title_upgrade as upgrade_module
from app.core.domain.conversation_title_contract import SYSTEM_PROMPT
from app.core.domain.conversation_title_upgrade import TitleTarget, TitleUpgrader
from app.core.domain.provider import ProviderResult
from app.core.domain.provider_errors import ProviderError, ProviderErrorKind

FALLBACK = "How do I rotate AWS keys safely?"
CONVERSATION = uuid.uuid4()


class FakeProvider:
    """Counts calls; `behaviour` returns text, raises, or blocks on `release` (a thread-safe event)."""

    def __init__(self, text: str = "Rotating AWS keys", *, error: Exception | None = None, block: bool = False,
                 sleep_blocking_s: float = 0.0) -> None:
        self.calls: list = []
        self.text, self.error, self.block, self.sleep_blocking_s = text, error, block, sleep_blocking_s
        self.started, self.release = threading.Event(), threading.Event()

    async def generate(self, provider_input):
        self.calls.append(provider_input)
        self.started.set()
        if self.sleep_blocking_s:
            time.sleep(self.sleep_blocking_s)  # blocks this job's private loop, never the main one
        while self.block and not self.release.is_set():
            await asyncio.sleep(0.01)
        if self.error is not None:
            raise self.error
        return ProviderResult(content=self.text, provider="bedrock", model_version="amazon.nova-micro-v1:0",
                              prompt_version="x", input_tokens=140, output_tokens=5, total_tokens=145, latency_ms=100)

    async def stream(self, provider_input):  # pragma: no cover - must never be used
        raise AssertionError("the title path must call generate only")


class FakeWriter:
    def __init__(self, *, rows: int = 1, update_error: Exception | None = None, usage_error: Exception | None = None) -> None:
        self.updates: list[dict] = []
        self.usage: list[dict] = []
        self.rows, self.update_error, self.usage_error = rows, update_error, usage_error
        self.update_started = asyncio.Event()
        self.update_gate: asyncio.Event | None = None
        self.update_done = asyncio.Event()

    async def update_title(self, **kwargs) -> int:
        self.updates.append(kwargs)
        self.update_started.set()
        try:
            if self.update_gate is not None:
                await self.update_gate.wait()
            if self.update_error is not None:
                raise self.update_error
            return self.rows
        finally:
            self.update_done.set()

    async def record_usage(self, **kwargs) -> None:
        if self.usage_error is not None:
            raise self.usage_error
        self.usage.append(kwargs)


def make(provider: FakeProvider, writer: FakeWriter, *, max_inflight: int = 4, deadline_s: float = 1.2, clock=None) -> TitleUpgrader:
    target = TitleTarget(entry_id="title-1", provider="bedrock", make_provider=lambda: provider, extract_chars=500,
                         output_tokens=32, deadline_s=deadline_s)
    return TitleUpgrader(target, writer, max_inflight=max_inflight, **({"clock": clock} if clock else {}))


async def run(upgrader: TitleUpgrader, *, message: str = FALLBACK, chat_provider: str | None = "bedrock", fallback: str = FALLBACK) -> str:
    return await upgrader.upgrade(tenant_id="tenant-a", conversation_id=CONVERSATION, fallback=fallback,
                                  first_message=message, chat_provider=chat_provider, max_chars=60)


async def settled(upgrader: TitleUpgrader, expected: int = 0, timeout: float = 3.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if upgrader.inflight == expected:
            return True
        await asyncio.sleep(0.01)
    return False


@pytest.fixture(autouse=True)
def _close(request):
    created: list[TitleUpgrader] = []
    original = TitleUpgrader.__init__

    def tracking(self, *a, **kw):
        original(self, *a, **kw)
        created.append(self)
    TitleUpgrader.__init__ = tracking  # type: ignore[method-assign]
    yield
    TitleUpgrader.__init__ = original  # type: ignore[method-assign]
    for item in created:
        item.shutdown()


@pytest.mark.parametrize("chat_provider", [None, "stub", "vertex", "openai"])
async def test_only_the_provider_that_served_the_chat_may_be_used(chat_provider) -> None:
    provider, writer = FakeProvider(), FakeWriter()
    assert await run(make(provider, writer), chat_provider=chat_provider) == "skipped:provider_mismatch"
    assert provider.calls == [] and writer.updates == [] and writer.usage == []


async def test_one_call_with_the_exact_request_then_one_conditional_update() -> None:
    provider, writer = FakeProvider("«Rotating AWS keys»"), FakeWriter()
    upgrader = make(provider, writer)
    assert await run(upgrader, message="m" * 600) == "upgraded"
    (request,) = provider.calls  # a single effective inference call
    assert [m.role for m in request.messages] == ["system", "user"]
    assert request.messages[0].content == SYSTEM_PROMPT
    assert request.messages[1].content == "m" * 500  # strategy S1: the first user message only, cut at 500
    assert request.temperature == 0.0 and request.max_tokens == 32
    (update,) = writer.updates
    assert (update["tenant_id"], update["conversation_id"], update["fallback"], update["title"]) == (
        "tenant-a", CONVERSATION, FALLBACK, "Rotating AWS keys")
    (usage,) = writer.usage
    assert usage["status"] == "success" and usage["provider"] == "bedrock" and usage["error_kind"] is None
    assert (usage["input_tokens"], usage["output_tokens"], usage["total_tokens"]) == (140, 5, 145)
    assert usage["request_id"] == request.request_id  # its own id, never the chat's
    assert await settled(upgrader)


async def test_the_title_equal_to_the_fallback_is_not_written() -> None:
    provider, writer = FakeProvider(FALLBACK), FakeWriter()
    assert await run(make(provider, writer)) == "unchanged"
    assert writer.updates == [] and writer.usage[0]["status"] == "success"


@pytest.mark.parametrize("text", ["", "   ", "(empty response)", "line one\nline two", "x" * 61, "***"])
async def test_an_invalid_output_keeps_the_fallback_and_is_recorded(text: str) -> None:
    provider, writer = FakeProvider(text), FakeWriter()
    assert await run(make(provider, writer)) == "failed:invalid_output"
    assert writer.updates == [] and writer.usage[0]["status"] == "error" and writer.usage[0]["error_kind"] == "invalid_output"


async def test_a_provider_error_keeps_the_fallback_and_records_a_fixed_kind() -> None:
    error = ProviderError(kind=ProviderErrorKind.rate_limit, message="secret provider text", provider="bedrock")
    provider, writer = FakeProvider(error=error), FakeWriter()
    assert await run(make(provider, writer)) == "failed:rate_limit"
    assert writer.updates == []
    usage = writer.usage[0]
    assert usage["status"] == "error" and usage["error_kind"] == "rate_limit"
    assert "secret" not in repr(usage)  # never provider text, extracts, prompts or titles


async def test_the_provider_timeout_is_recorded_as_a_timeout_and_the_job_keeps_its_slot() -> None:
    provider, writer = FakeProvider(block=True), FakeWriter()
    upgrader = make(provider, writer, deadline_s=1.2)  # provider timeout 0.2 s, reserve 1.0 s
    try:
        assert await run(upgrader) == "failed:timeout"
        assert writer.usage[0]["status"] == "timeout" and writer.updates == []
        assert upgrader.inflight == 1  # the thread is still running: the slot is not released by the timeout
    finally:
        provider.release.set()
    assert await settled(upgrader)


async def test_cancelling_the_await_does_not_release_the_slot() -> None:
    provider, writer = FakeProvider(block=True), FakeWriter()
    upgrader = make(provider, writer)
    task = asyncio.create_task(run(upgrader))
    while not provider.started.is_set():
        await asyncio.sleep(0.005)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert upgrader.inflight == 1  # the job is still running in its thread
    assert writer.updates == [] and writer.usage == []
    assert upgrader.counters["usage_lost"] == 1  # the cancelled call's usage is counted as lost, never estimated
    provider.release.set()
    assert await settled(upgrader)


async def test_at_the_limit_the_step_is_skipped_without_a_call() -> None:
    first, writer = FakeProvider(block=True), FakeWriter()
    upgrader = make(first, writer, max_inflight=1)
    holder = asyncio.create_task(run(upgrader))
    while not first.started.is_set():
        await asyncio.sleep(0.005)
    assert await run(upgrader) == "skipped:no_slot"
    assert len(first.calls) == 1
    first.release.set()
    await holder
    assert await settled(upgrader)


async def test_a_blocking_job_never_stalls_the_main_event_loop() -> None:
    provider, writer = FakeProvider(sleep_blocking_s=0.4), FakeWriter()
    upgrader = make(provider, writer, deadline_s=3.0)
    gaps: list[float] = []

    async def heartbeat() -> None:
        last = time.monotonic()
        while True:
            await asyncio.sleep(0.01)
            now = time.monotonic()
            gaps.append(now - last)
            last = now

    beat = asyncio.create_task(heartbeat())
    await asyncio.sleep(0.05)
    gaps.clear()
    assert await run(upgrader) == "upgraded"
    beat.cancel()
    assert max(gaps) < 0.15, max(gaps)  # the 0.4 s of blocking ran in the job's own loop thread


async def test_the_database_task_survives_the_cancellation_and_holds_the_slot() -> None:
    provider, writer = FakeProvider(), FakeWriter()
    writer.update_gate = asyncio.Event()
    upgrader = make(provider, writer)
    task = asyncio.create_task(run(upgrader))
    await asyncio.wait_for(writer.update_started.wait(), 2)
    task.cancel()  # the request is cancelled while the UPDATE is in flight
    with pytest.raises(asyncio.CancelledError):
        await task
    assert not writer.update_done.is_set()  # the statement was not cut
    assert upgrader.inflight == 1  # and the slot stays held for it
    writer.update_gate.set()
    await asyncio.wait_for(writer.update_done.wait(), 2)
    assert await settled(upgrader)


async def test_the_step_stops_waiting_after_the_grace_while_the_task_keeps_its_slot(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(upgrade_module, "GRACE_S", 0.1)
    provider, writer = FakeProvider(), FakeWriter()
    writer.update_gate = asyncio.Event()
    upgrader = make(provider, writer, deadline_s=1.2)
    started = time.monotonic()
    assert await run(upgrader) == "failed:persist_unfinished"
    assert time.monotonic() - started < 1.2 + 0.1 + 0.3  # deadline plus grace, never the 30 s of a pool checkout
    assert upgrader.inflight == 1
    writer.update_gate.set()
    assert await settled(upgrader)


async def test_after_the_deadline_no_update_is_admitted() -> None:
    ticks = iter([0.0, 5.0])
    clock = lambda: next(ticks, 5.0)  # noqa: E731 - started at 0, everything after the provider is past the deadline
    provider, writer = FakeProvider(), FakeWriter()
    assert await run(make(provider, writer, clock=clock)) == "skipped:expired"
    assert writer.updates == [] and writer.usage == []  # no usage write after the deadline: the loss is counted


async def test_no_row_matched_means_nothing_was_overwritten() -> None:
    provider, writer = FakeProvider(), FakeWriter(rows=0)
    assert await run(make(provider, writer)) == "not_applied"


async def test_a_failing_write_or_usage_record_never_raises() -> None:
    writer = FakeWriter(update_error=RuntimeError("database down"), usage_error=RuntimeError("also down"))
    upgrader = make(FakeProvider(), writer)
    assert await run(upgrader) == "failed:write"
    assert upgrader.counters["usage_lost"] == 1
    assert await settled(upgrader)


async def test_an_internal_failure_is_contained() -> None:
    target = TitleTarget(entry_id="t", provider="bedrock", make_provider=lambda: (_ for _ in ()).throw(RuntimeError("boom")),
                         extract_chars=500, output_tokens=32, deadline_s=1.2)
    writer = FakeWriter()
    upgrader = TitleUpgrader(target, writer, max_inflight=2)
    try:
        assert await run(upgrader) == "failed:internal"
        assert writer.usage[0]["status"] == "error" and writer.updates == []
        assert await settled(upgrader)
    finally:
        upgrader.shutdown()


async def test_after_shutdown_the_step_fails_closed_and_closes_the_client() -> None:
    closed: list[bool] = []
    target = TitleTarget(entry_id="t", provider="bedrock", make_provider=lambda: FakeProvider(), extract_chars=500,
                         output_tokens=32, deadline_s=1.2, close=lambda: closed.append(True))
    upgrader = TitleUpgrader(target, FakeWriter(), max_inflight=2)
    upgrader.shutdown()
    assert closed == [True]
    assert (await run(upgrader)).startswith("failed:")
    assert await settled(upgrader)


async def test_no_usage_is_written_once_admission_has_closed_and_the_loss_is_counted() -> None:
    from app.core.domain.conversation_title_upgrade import _Admission

    writer = FakeWriter()
    upgrader = make(FakeProvider(), writer)
    admission = _Admission()
    admission.open = False  # cancelled or expired before the usage record
    hold = upgrader._slots.try_acquire()
    assert hold is not None
    await upgrader._persist(hold, admission, time.monotonic() + 10, "tenant-a", CONVERSATION, FALLBACK, None, None,
                            "error", "timeout", 5, uuid.uuid4())
    assert writer.usage == [] and writer.updates == []
    assert upgrader.counters["usage_lost"] == 1
    assert upgrader.inflight == 0  # the persistence task released its part of the slot
