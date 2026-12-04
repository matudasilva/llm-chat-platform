"""Compose the agent runtime from settings. Importing this loads the framework."""

from __future__ import annotations

import functools
from typing import Any

from app.infra.agent.langchain_runtime import LangChainAgentRuntime
from app.infra.agent.model_factory import build_chat_model
from app.infra.agent.quotas import (
    RedisQuotaStore,
    SearchQuota,
    SpendGuard,
    parse_model_prices,
)
from app.infra.agent.web_search import tavily_search
from app.infra.redis_client import redis_client


def build_agent_runtime(configuration: Any) -> LangChainAgentRuntime:
    store = RedisQuotaStore(redis_client)
    key = configuration.agent_search_api_key
    search = None
    value = key.get_secret_value() if key is not None else ""
    if value:
        search = functools.partial(tavily_search, api_key=value)
    return LangChainAgentRuntime(
        model_builder=functools.partial(
            build_chat_model, vertex_project_id=configuration.vertex_project_id
        ),
        spend=SpendGuard(
            store,
            parse_model_prices(configuration.agent_model_prices_json),
            configuration.agent_daily_spend_cap_usd,
        ),
        search_quota=SearchQuota(store, configuration.agent_search_daily_cap) if search else None,
        search=search,
    )
