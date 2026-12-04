"""Daily agent caps shared across instances, enforced before each paid call.

Amounts are integer micro-USD. Every failure to reach the store refuses the
call (fail closed).
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
from dataclasses import dataclass
from datetime import date, datetime, timezone
from decimal import Decimal
from typing import Any, Callable, Protocol

from app.core.domain.agent_runtime import AgentRunError, AgentStopReason

logger = logging.getLogger(__name__)

KEY_TTL_S = 48 * 60 * 60
STORE_TIMEOUT_S = 2.0

# KEYS: counter, disabled marker. ARGV: amount, cap, ttl.
RESERVE_SCRIPT = """
if redis.call('EXISTS', KEYS[2]) == 1 then return 0 end
local current = tonumber(redis.call('GET', KEYS[1]) or '0')
if current + tonumber(ARGV[1]) > tonumber(ARGV[2]) then return 0 end
redis.call('INCRBY', KEYS[1], ARGV[1])
redis.call('EXPIRE', KEYS[1], ARGV[3])
return 1
"""

# KEYS: counter, disabled marker. ARGV: delta, disable flag, ttl.
SETTLE_SCRIPT = """
redis.call('INCRBY', KEYS[1], ARGV[1])
redis.call('EXPIRE', KEYS[1], ARGV[3])
if ARGV[2] == '1' then redis.call('SET', KEYS[2], '1', 'EX', ARGV[3]) end
return 1
"""


class QuotaStore(Protocol):
    async def reserve(self, key: str, disabled_key: str, amount: int, cap: int) -> bool:
        ...

    async def settle(self, key: str, disabled_key: str, delta: int, disable: bool) -> None:
        ...


class RedisQuotaStore:
    def __init__(self, client: Any) -> None:
        self._client = client

    async def reserve(self, key: str, disabled_key: str, amount: int, cap: int) -> bool:
        granted = await asyncio.wait_for(
            self._client.eval(RESERVE_SCRIPT, 2, key, disabled_key, amount, cap, KEY_TTL_S),
            STORE_TIMEOUT_S,
        )
        return int(granted) == 1

    async def settle(self, key: str, disabled_key: str, delta: int, disable: bool) -> None:
        await asyncio.wait_for(
            self._client.eval(
                SETTLE_SCRIPT, 2, key, disabled_key, delta, "1" if disable else "0", KEY_TTL_S
            ),
            STORE_TIMEOUT_S,
        )


def utc_today() -> date:
    return datetime.now(timezone.utc).date()


@dataclass(frozen=True, slots=True)
class ModelPrice:
    input_usd_per_1m: Decimal
    output_usd_per_1m: Decimal
    as_of: date

    def cost_micro_usd(self, input_tokens: int, output_tokens: int) -> int:
        # USD per 1M tokens times tokens is micro-USD.
        return math.ceil(
            self.input_usd_per_1m * input_tokens + self.output_usd_per_1m * output_tokens
        )


def parse_model_prices(raw: str) -> dict[tuple[str, str], ModelPrice]:
    """Parse the configured prices; any invalid entry discards the whole table."""
    try:
        prices = {}
        for item in json.loads(raw, parse_float=Decimal):
            price = ModelPrice(
                Decimal(item["input_usd_per_1m"]),
                Decimal(item["output_usd_per_1m"]),
                date.fromisoformat(item["as_of"]),
            )
            rates = (price.input_usd_per_1m, price.output_usd_per_1m)
            if not all(rate.is_finite() and rate > 0 for rate in rates):
                raise ValueError("price must be positive")
            prices[(item["provider"], item["model"])] = price
        return prices
    except Exception:
        logger.error("agent.model_prices_invalid")
        return {}


@dataclass(frozen=True, slots=True)
class SpendReservation:
    day: date
    price: ModelPrice
    input_tokens: int
    output_tokens: int
    amount: int


class SpendGuard:
    def __init__(
        self,
        store: QuotaStore,
        prices: dict[tuple[str, str], ModelPrice],
        cap_usd: float,
        today: Callable[[], date] = utc_today,
    ) -> None:
        self._store = store
        self._prices = prices
        self._cap = int(Decimal(str(cap_usd)) * 1_000_000)
        self._today = today

    @staticmethod
    def _keys(day: date) -> tuple[str, str]:
        return f"agent:spend:{day.isoformat()}", f"agent:disabled:{day.isoformat()}"

    async def reserve(
        self, provider: str, model: str, input_tokens: int, output_tokens: int
    ) -> SpendReservation:
        """Reserve the worst-case cost of one call, or refuse it."""
        price = self._prices.get((provider, model))
        if price is None:
            raise AgentRunError(AgentStopReason.spend_limit)
        day = self._today()
        amount = price.cost_micro_usd(input_tokens, output_tokens)
        try:
            granted = await self._store.reserve(*self._keys(day), amount, self._cap)
        except Exception as exc:
            raise AgentRunError(AgentStopReason.quota_unavailable) from exc
        if not granted:
            raise AgentRunError(AgentStopReason.spend_limit)
        return SpendReservation(day, price, input_tokens, output_tokens, amount)

    async def settle(self, reservation: SpendReservation, input_tokens: int, output_tokens: int) -> None:
        """Lower the reservation to the real cost, or charge the excess.

        Usage above the reservation disables agent mode for that day and fails
        the run. If the store cannot be updated the reservation is kept.
        """
        actual = reservation.price.cost_micro_usd(input_tokens, output_tokens)
        exceeded = (
            actual > reservation.amount
            or input_tokens > reservation.input_tokens
            or output_tokens > reservation.output_tokens
        )
        delta = actual - reservation.amount
        if exceeded:
            delta = max(delta, 0)
        try:
            await self._store.settle(*self._keys(reservation.day), delta, exceeded)
        except Exception:
            logger.error("agent.spend_settle_failed")
        if exceeded:
            raise AgentRunError(AgentStopReason.usage_exceeded)


class SearchQuota:
    def __init__(self, store: QuotaStore, daily_cap: int, today: Callable[[], date] = utc_today) -> None:
        self._store = store
        self._cap = daily_cap
        self._today = today

    async def reserve(self) -> None:
        """Count one search before it is sent; it stays counted whatever happens."""
        day = self._today().isoformat()
        try:
            granted = await self._store.reserve(
                f"agent:search:{day}", f"agent:search_disabled:{day}", 1, self._cap
            )
        except Exception as exc:
            raise AgentRunError(AgentStopReason.quota_unavailable) from exc
        if not granted:
            raise AgentRunError(AgentStopReason.search_limit)
