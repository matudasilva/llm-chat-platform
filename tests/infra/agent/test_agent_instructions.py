"""Prompt version agent-v2: deterministic date, search guidance and token accounting."""

from datetime import datetime, timedelta, timezone

import pytest

from app.core.domain.agent_runtime import AGENT_PROMPT_VERSION, AgentRunError, AgentStopReason
from app.infra.agent import langchain_runtime
from tests.infra.agent.agent_support import (
    ScriptedModel,
    SearchLog,
    answer,
    run_input,
    runtime,
    search_request,
)

NOW = datetime(2026, 12, 7, 22, 45, tzinfo=timezone.utc)


async def _instructions(tools=(), now=NOW, **limits) -> str:
    model = ScriptedModel(answer())
    agent = runtime(model, search=SearchLog())
    agent.clock = lambda: now
    await agent.run(run_input(tools=tools, **limits))
    first = model.seen_messages[0][0]
    assert first.type == "system"
    return first.content


def test_prompt_version_is_v2():
    assert AGENT_PROMPT_VERSION == "agent-v2"


async def test_states_the_utc_date_and_the_unknown_time_zone():
    text = await _instructions()

    assert "Monday, 2026-12-07 22:45 UTC" in text
    assert "time zone is unknown" in text
    assert "Never invent references, dates, URLs or quantitative data." in text


async def test_a_clock_in_another_zone_is_converted_to_utc():
    local = NOW.astimezone(timezone(timedelta(hours=-3)))

    assert "2026-12-07 22:45 UTC" in await _instructions(now=local)


async def test_the_default_clock_is_the_current_utc_time():
    model = ScriptedModel(answer())
    before = datetime.now(timezone.utc)
    await runtime(model).run(run_input())
    after = datetime.now(timezone.utc)

    text = model.seen_messages[0][0].content
    assert any(f"{moment:%Y-%m-%d %H:%M} UTC" in text for moment in (before, after))


async def test_search_guidance_only_when_the_tool_is_bound():
    with_search = await _instructions(tools=("web_search",))
    without_search = await _instructions()

    assert "at most 3 searches" in with_search
    assert "exact URLs returned by web_search" in with_search
    assert "No web search is available" not in with_search
    assert "No web search is available" in without_search
    assert "at most" not in without_search and "Use web_search" not in without_search


async def test_the_stated_budget_is_the_enforced_one():
    assert "at most 2 searches" in await _instructions(tools=("web_search",), max_searches=2)


@pytest.mark.parametrize("tools", [(), ("web_search",)])
async def test_untrusted_result_rule_is_kept(tools):
    assert langchain_runtime.UNTRUSTED_RESULT_RULE in await _instructions(tools=tools)


async def test_instructions_are_sent_on_every_call_of_the_run():
    model = ScriptedModel(search_request(), answer())
    agent = runtime(model, search=SearchLog())
    await agent.run(run_input(tools=("web_search",)))

    assert [messages[0].type for messages in model.seen_messages] == ["system", "system"]
    assert model.seen_messages[0][0].content == model.seen_messages[1][0].content


async def test_token_bound_covers_the_instructions():
    model = ScriptedModel(answer())
    agent = runtime(model, search=SearchLog())
    await agent.run(run_input(tools=("web_search",)))
    sent = model.seen_messages[0]
    prompt_bytes = len(sent[0].content.encode())
    bound = langchain_runtime._input_bound(sent, [])
    assert bound - langchain_runtime._input_bound(sent[1:], []) >= prompt_bytes

    # A budget that fits the request without the instructions refuses the call.
    refused = ScriptedModel(answer())
    limit = langchain_runtime._input_bound(sent[1:], []) + 100  # 100 = the entry's output maximum
    with pytest.raises(AgentRunError) as caught:
        await runtime(refused).run(run_input(max_total_tokens=limit))
    assert caught.value.reason is AgentStopReason.token_limit and refused.calls == []
