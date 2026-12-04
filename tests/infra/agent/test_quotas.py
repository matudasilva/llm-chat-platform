"""AC7: spend and search caps, in memory and (opt-in) against a real Redis."""

import asyncio
import os
import uuid
from datetime import date

import pytest

from app.core.domain.agent_runtime import AgentRunError, AgentStopReason
from app.infra.agent.quotas import (
    KEY_TTL_S,
    RedisQuotaStore,
    SearchQuota,
    SpendGuard,
    parse_model_prices,
)
from tests.infra.agent.agent_support import PRICES, MemoryStore

REDIS_URL = os.environ.get("AGENT_TEST_REDIS_URL")


def _guard(store, today=lambda: date(2026, 12, 4)):
    # Price is 1 micro-USD per token, so the cap is 100 tokens.
    return SpendGuard(store, PRICES, 0.0001, today)


async def _reserve(guard, tokens):
    return await guard.reserve("bedrock", "model-a", tokens, 0)


@pytest.fixture(params=["memory", "redis"])
async def store(request):
    if request.param == "memory":
        yield MemoryStore()
        return
    if not REDIS_URL:
        pytest.skip("AGENT_TEST_REDIS_URL is not set")
    import redis.asyncio as redis

    client = redis.from_url(REDIS_URL, decode_responses=True)
    await client.flushdb()
    try:
        yield RedisQuotaStore(client)
    finally:
        await client.aclose()


async def test_spend_under_at_and_over_the_cap(store):
    guard = _guard(store)

    await _reserve(guard, 60)
    await _reserve(guard, 40)
    with pytest.raises(AgentRunError) as caught:
        await _reserve(guard, 1)

    assert caught.value.reason is AgentStopReason.spend_limit


async def test_concurrent_reservations_never_pass_the_cap(store):
    guard = _guard(store)

    results = await asyncio.gather(*[_reserve(guard, 30) for _ in range(10)], return_exceptions=True)

    assert sum(not isinstance(item, AgentRunError) for item in results) == 3


async def test_settlement_frees_only_the_unused_amount(store):
    guard = _guard(store)
    first = await _reserve(guard, 100)

    await guard.settle(first, 70, 0)
    await _reserve(guard, 30)
    with pytest.raises(AgentRunError):
        await _reserve(guard, 1)


async def test_excess_is_charged_and_disables_the_day_but_not_the_next(store):
    days = [date(2026, 12, 4)]
    guard = _guard(store, lambda: days[0])
    reservation = await _reserve(guard, 10)

    with pytest.raises(AgentRunError) as caught:
        await guard.settle(reservation, 11, 0)
    assert caught.value.reason is AgentStopReason.usage_exceeded
    with pytest.raises(AgentRunError):
        await _reserve(guard, 1)

    days[0] = date(2026, 12, 5)
    await _reserve(guard, 100)


async def test_search_cap_and_day_rollover(store):
    days = [date(2026, 12, 4)]
    quota = SearchQuota(store, 2, lambda: days[0])

    results = await asyncio.gather(*[quota.reserve() for _ in range(5)], return_exceptions=True)
    assert sum(item is None for item in results) == 2

    days[0] = date(2026, 12, 5)
    await quota.reserve()


async def test_unavailable_store_refuses_both_caps():
    failing = MemoryStore()
    failing.fail = True

    for call in (_reserve(_guard(failing), 1), SearchQuota(failing, 5).reserve()):
        with pytest.raises(AgentRunError) as caught:
            await call
        assert caught.value.reason is AgentStopReason.quota_unavailable


@pytest.mark.skipif(not REDIS_URL, reason="AGENT_TEST_REDIS_URL is not set")
async def test_redis_keys_expire():
    import redis.asyncio as redis

    client = redis.from_url(REDIS_URL, decode_responses=True)
    try:
        await client.flushdb()
        await _reserve(_guard(RedisQuotaStore(client)), 1)
        assert 0 < await client.ttl("agent:spend:2026-12-04") <= KEY_TTL_S
    finally:
        await client.aclose()


@pytest.mark.parametrize(
    "raw",
    [
        "not json",
        '[{"provider": "bedrock", "model": "m", "input_usd_per_1m": 0, "output_usd_per_1m": 1, "as_of": "2026-12-04"}]',
        '[{"provider": "bedrock", "model": "m", "input_usd_per_1m": 1, "output_usd_per_1m": 1}]',
    ],
)
def test_invalid_price_table_prices_nothing(raw):
    assert parse_model_prices(raw) == {}


def test_price_table_parses_exact_decimals():
    prices = parse_model_prices(
        '[{"provider": "bedrock", "model": "m", "input_usd_per_1m": 0.06,'
        ' "output_usd_per_1m": 0.23, "as_of": "2026-12-04"}]'
    )

    assert prices[("bedrock", "m")].cost_micro_usd(1000, 1000) == 290
