"""AC5, AC7: every limit ends the run without an answer and starts nothing else."""

import asyncio
import threading
import time

import pytest
from langsmith import utils as langsmith_utils

from app.core.domain.agent_runtime import AgentRunError, AgentStopReason
from app.infra.agent import langchain_runtime
from tests.infra.agent.agent_support import (
    MemoryStore,
    ScriptedModel,
    SearchLog,
    answer,
    run_input,
    runtime,
    search_request,
    tool_request,
)

SEARCH = ("web_search",)


async def _fails(model, reason, *, input=None, **kwargs):
    with pytest.raises(AgentRunError) as caught:
        await runtime(model, **kwargs).run(input or run_input())
    assert caught.value.reason is reason
    return len(model.calls)


async def test_tool_run_returns_answer_usage_and_summaries():
    model = ScriptedModel(search_request(), answer())
    search = SearchLog()

    result = await runtime(model, search=search).run(run_input(tools=SEARCH))

    assert result.text == "final answer"
    assert len(result.model_calls) == 2
    assert [(call.name, call.status) for call in result.tool_calls] == [("web_search", "ok")]
    assert search.queries == ["weather today"]
    assert model.bound == [["web_search"], ["web_search"]]


async def test_without_tools_nothing_is_bound():
    model = ScriptedModel(answer())

    await runtime(model, search=SearchLog()).run(run_input())

    assert model.bound == []


async def test_unrequested_search_call_is_not_executed():
    """With no tool requested there is no executor: the run fails."""
    model = ScriptedModel(search_request(), answer())
    search = SearchLog()

    calls = await _fails(model, AgentStopReason.model_error, search=search)

    assert calls == 1 and search.queries == []


async def test_forged_tool_name_is_answered_with_an_error_and_not_executed():
    model = ScriptedModel(tool_request(("write_file", {})), answer())
    search = SearchLog()

    result = await runtime(model, search=search).run(run_input(tools=SEARCH))

    assert result.tool_calls == () and search.queries == []
    assert model.seen_messages[1][-1].status == "error"


async def test_requested_tool_that_is_not_configured_refuses_before_any_call():
    model = ScriptedModel(answer())

    assert await _fails(model, AgentStopReason.tool_error, input=run_input(tools=SEARCH)) == 0


async def test_model_call_limit():
    model = ScriptedModel(tool_request(("write_file", {})))

    calls = await _fails(model, AgentStopReason.model_call_limit,
                         input=run_input(tools=SEARCH), search=SearchLog())

    assert calls == 6


async def test_search_limit_holds_for_concurrent_calls_in_one_message():
    model = ScriptedModel(tool_request(*[("web_search", {"query": f"q{n}"}) for n in range(5)]))
    search = SearchLog()

    calls = await _fails(model, AgentStopReason.search_limit, input=run_input(tools=SEARCH), search=search)

    assert calls == 1 and len(search.queries) <= 3


async def test_tool_call_limit():
    model = ScriptedModel(search_request())
    search = SearchLog()

    await _fails(model, AgentStopReason.tool_call_limit,
                 input=run_input(tools=SEARCH, max_tool_calls=2), search=search)

    assert len(search.queries) == 2


async def test_token_limit_refuses_before_the_call():
    model = ScriptedModel(answer())

    assert await _fails(model, AgentStopReason.token_limit, input=run_input(max_total_tokens=500)) == 0


async def test_accumulated_tokens_stop_the_next_call():
    usage = {"input_tokens": 1000, "output_tokens": 100, "total_tokens": 1100}
    model = ScriptedModel(tool_request(("write_file", {}), usage=usage))

    calls = await _fails(model, AgentStopReason.token_limit,
                         input=run_input(tools=SEARCH, max_total_tokens=3600), search=SearchLog())

    assert 1 <= calls < 6


async def test_model_error_is_not_retried():
    # A retry would succeed on the second step.
    model = ScriptedModel(RuntimeError("boom"), answer())

    assert await _fails(model, AgentStopReason.model_error) == 1


async def test_tool_error_ends_the_run():
    model = ScriptedModel(search_request(), answer())
    search = SearchLog(RuntimeError("boom"))

    calls = await _fails(model, AgentStopReason.tool_error, input=run_input(tools=SEARCH), search=search)

    assert calls == 1 and len(search.queries) == 1


@pytest.mark.parametrize("usage", [None, {"input_tokens": 0, "output_tokens": 5, "total_tokens": 5}])
async def test_missing_usage_fails_and_keeps_the_reservation(usage):
    store = MemoryStore()
    model = ScriptedModel(answer(usage=usage))

    await _fails(model, AgentStopReason.usage_missing, store=store)

    assert sum(store.counters.values()) > 1000 and store.disabled == set()


async def test_usage_above_the_reservation_charges_it_and_disables_the_day():
    store = MemoryStore()
    huge = {"input_tokens": 500_000, "output_tokens": 5, "total_tokens": 500_005}

    await _fails(ScriptedModel(answer(usage=huge)), AgentStopReason.usage_exceeded, store=store)

    assert list(store.counters.values()) == [500_005] and len(store.disabled) == 1
    assert await _fails(ScriptedModel(answer()), AgentStopReason.spend_limit, store=store) == 0


async def test_settlement_lowers_the_reservation_to_the_real_cost():
    store = MemoryStore()

    await runtime(ScriptedModel(answer()), store=store).run(run_input())

    assert list(store.counters.values()) == [15]


@pytest.mark.parametrize(
    ("kwargs", "reason"),
    [
        ({"prices": {}}, AgentStopReason.spend_limit),
        ({"cap_usd": 0.0001}, AgentStopReason.spend_limit),
    ],
)
async def test_no_call_without_price_or_budget(kwargs, reason):
    assert await _fails(ScriptedModel(answer()), reason, **kwargs) == 0


async def test_no_call_when_the_store_is_unavailable():
    store = MemoryStore()
    store.fail = True

    assert await _fails(ScriptedModel(answer()), AgentStopReason.quota_unavailable, store=store) == 0


async def test_call_timeout_never_exceeds_the_remaining_deadline():
    model = ScriptedModel(answer())

    await runtime(model).run(run_input(deadline_s=5.0))

    assert 0 < model.build_timeouts[0] <= 5.0


async def test_search_timeout_is_computed_after_the_quota_reservation():
    class SlowSearchReservation(MemoryStore):
        async def reserve(self, key, disabled_key, amount, cap):
            if cap == 30:  # the search quota; model spend reservations are in micro-USD
                await asyncio.sleep(0.5)
            return await super().reserve(key, disabled_key, amount, cap)

    search = SearchLog()
    model = ScriptedModel(search_request(), answer())

    await runtime(model, store=SlowSearchReservation(), search=search).run(
        run_input(tools=("web_search",), deadline_s=3.0))

    assert 0 < search.timeouts[0] <= 2.5


def _blocked(release: threading.Event):
    def step():
        release.wait(30)
        return answer()

    return step


async def test_deadline_abandons_the_call_and_starts_nothing_else():
    release = threading.Event()
    store = MemoryStore()
    model = ScriptedModel(_blocked(release), answer())

    await _fails(model, AgentStopReason.deadline, input=run_input(deadline_s=0.3), store=store)
    release.set()
    # AC5: watch the call log until the deadline plus 5 seconds.
    await asyncio.sleep(5.0)

    assert len(model.calls) == 1
    assert sum(store.counters.values()) > 1000  # the reservation is kept


async def test_per_call_timeout_before_the_deadline_is_a_model_error():
    release = threading.Event()
    model = ScriptedModel(_blocked(release))
    try:
        await _fails(model, AgentStopReason.model_error, input=run_input(call_timeout_s=0.1))
    finally:
        release.set()


async def test_abandoned_calls_never_exceed_the_in_flight_bound():
    release = threading.Event()
    model = ScriptedModel(_blocked(release))
    try:
        for _ in range(langchain_runtime.MAX_IN_FLIGHT):
            await _fails(model, AgentStopReason.deadline, input=run_input(deadline_s=0.2))
        for _ in range(3):
            await _fails(model, AgentStopReason.busy)
        assert len(model.calls) == langchain_runtime.MAX_IN_FLIGHT
    finally:
        release.set()

    deadline = time.monotonic() + 5
    while not langchain_runtime._slots.acquire(blocking=False):
        assert time.monotonic() < deadline, "slot was not freed when the call ended"
        await asyncio.sleep(0.01)
    langchain_runtime._slots.release()


async def test_cancellation_stops_the_loop():
    release = threading.Event()
    store = MemoryStore()
    search = SearchLog()

    def slow_tool_request():
        release.wait(30)
        return search_request()

    model = ScriptedModel(slow_tool_request, answer())
    session = await runtime(model, store=store, search=search).stream(
        run_input(tools=SEARCH, deadline_s=1.0)
    )
    consumer = asyncio.create_task(session.chunks.__anext__())
    while not model.calls:
        await asyncio.sleep(0.01)

    consumer.cancel()
    with pytest.raises(asyncio.CancelledError):
        await consumer
    release.set()
    # AC5: watch the call log until the deadline plus 5 seconds.
    await asyncio.sleep(6.0)

    assert len(model.calls) == 1 and search.queries == []


async def test_a_failed_tool_call_cancels_its_siblings_before_they_send():
    """Relies on the graph cancelling parallel tool tasks; pinned here."""

    class SlowSecondReservation(MemoryStore):
        searches = 0

        async def reserve(self, key, disabled_key, amount, cap):
            if key.startswith("agent:search"):
                self.searches += 1
                if self.searches > 1:
                    await asyncio.sleep(0.3)
            return await super().reserve(key, disabled_key, amount, cap)

    class FailingSearch(SearchLog):
        async def __call__(self, query, **kwargs):
            self.queries.append(query)
            raise RuntimeError("search down")

    search = FailingSearch()
    model = ScriptedModel(
        tool_request(("web_search", {"query": "a"}), ("web_search", {"query": "b"}))
    )

    await _fails(model, AgentStopReason.tool_error, input=run_input(tools=SEARCH),
                 search=search, store=SlowSecondReservation())
    await asyncio.sleep(0.8)

    assert search.queries == ["a"]


async def test_nothing_new_starts_after_a_limit():
    model = ScriptedModel(search_request())
    search = SearchLog()

    await _fails(model, AgentStopReason.tool_call_limit,
                 input=run_input(tools=SEARCH, max_tool_calls=1, deadline_s=1.0), search=search)
    seen = (len(model.calls), len(search.queries))
    await asyncio.sleep(6.0)

    assert (len(model.calls), len(search.queries)) == seen == (2, 1)


async def test_tracing_environment_cannot_export_a_run(monkeypatch):
    monkeypatch.setenv("LANGSMITH_TRACING", "true")
    monkeypatch.setenv("LANGCHAIN_TRACING_V2", "true")
    langsmith_utils.get_env_var.cache_clear()
    seen = []

    def observe():
        seen.append(langsmith_utils.tracing_is_enabled())
        return answer()

    try:
        assert langsmith_utils.tracing_is_enabled() is True
        await runtime(ScriptedModel(observe)).run(run_input())
    finally:
        monkeypatch.undo()
        langsmith_utils.get_env_var.cache_clear()

    assert seen == [False]


async def test_admitted_run_is_not_refused_midway_and_the_extra_run_spends_nothing():
    """The in-flight bound admits whole runs: no spend before a `busy` refusal."""
    gate = asyncio.Event()

    class GatedSearch(SearchLog):
        async def __call__(self, query, **kwargs):
            self.queries.append(query)
            await gate.wait()
            return "<untrusted_tool_result>\n[]\n</untrusted_tool_result>"

    search = GatedSearch()
    running = [
        asyncio.create_task(
            runtime(ScriptedModel(search_request(), answer()), search=search).run(run_input(tools=SEARCH))
        )
        for _ in range(2)
    ]
    while len(search.queries) < 2:
        await asyncio.sleep(0.01)
    store = MemoryStore()
    extra = ScriptedModel(answer())

    assert await _fails(extra, AgentStopReason.busy, store=store) == 0
    assert store.counters == {}
    gate.set()

    assert [result.text for result in await asyncio.gather(*running)] == ["final answer"] * 2
    assert (await runtime(extra).run(run_input())).text == "final answer"


@pytest.mark.parametrize(
    "metadata",
    [{}, {"finish_reason": "SAFETY"}, {"finish_reason": "RECITATION"},
     {"stopReason": "content_filtered"}, {"stopReason": "guardrail_intervened"}],
)
async def test_abnormal_or_unknown_finish_is_charged_and_not_returned(metadata):
    message = answer()
    message.response_metadata = metadata
    store = MemoryStore()

    await _fails(ScriptedModel(message), AgentStopReason.model_error, store=store)

    assert sum(store.counters.values()) == 15


async def test_output_is_derived_from_the_total_when_counters_are_partial():
    store = MemoryStore()
    model = ScriptedModel(answer(usage={"input_tokens": 10, "output_tokens": 2, "total_tokens": 40}))

    result = await runtime(model, store=store).run(run_input())

    assert [(c.input_tokens, c.output_tokens) for c in result.model_calls] == [(10, 30)]
    assert sum(store.counters.values()) == 40


async def test_content_without_any_output_tokens_is_missing_usage():
    model = ScriptedModel(answer(usage={"input_tokens": 10, "output_tokens": 0, "total_tokens": 10}))

    await _fails(model, AgentStopReason.usage_missing)


async def test_no_call_starts_after_cancellation_while_the_client_is_being_built():
    building, release = threading.Event(), threading.Event()

    class SlowBuild(ScriptedModel):
        def build(self, entry, *, timeout_s):
            building.set()
            release.wait(5)
            return self

    model = SlowBuild(answer())
    task = asyncio.create_task(runtime(model).run(run_input()))
    await asyncio.to_thread(building.wait, 5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    release.set()
    await asyncio.sleep(0.3)

    assert model.calls == []
