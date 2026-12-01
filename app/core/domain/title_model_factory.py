"""ORQ-44 Stage C: resolve the one eligible Task Model at startup, or leave only the deterministic title.

Three separate checks, all of which must pass: capability (the entry has the `task` role),
enablement (`enabled`, the allowlist and the provider gates, already applied when the catalog
generation was built) and eligibility (the stamp recorded on the entry equals the contract
computed from the effective settings). Any failure keeps Stage C off for the life of the process,
with one log line carrying a fixed reason; it never raises and never calls a provider.
"""

from __future__ import annotations

import logging
from typing import Any

from app.core.domain.conversation_title_contract import APPROVED_CONTRACT_STAMPS, title_contract_hash
from app.core.domain.conversation_title_upgrade import RESERVE_S, TitleTarget, TitleUpgrader, TitleWriter
from app.core.domain.provider_factory import build_title_provider, build_title_runtime_client, title_adapter_profile

logger = logging.getLogger(__name__)


def _off(reason: str) -> None:
    logger.warning("title.model_ineligible", extra={"event": "title.model_ineligible", "reason": reason})
    return None


def build_title_upgrader(generation: Any, writer: TitleWriter) -> TitleUpgrader | None:
    cfg = generation.settings
    if not cfg.conversation_title_enabled or not cfg.task_model_id:
        return None  # only the deterministic title (Stage A)
    entry = generation.catalog.resolve_task(cfg.task_model_id)
    if entry is None:
        return _off("task_model_unresolved")
    profile = title_adapter_profile(entry.provider)
    if profile is None:
        return _off("adapter_without_profile")
    expected = title_contract_hash(
        provider=entry.provider, model=entry.model, location=entry.location, adapter_profile=profile,
        extract_chars=cfg.conversation_title_extract_chars, output_tokens=cfg.conversation_title_output_tokens)
    if entry.title_contract != expected:
        return _off("title_contract_mismatch")
    if expected not in APPROVED_CONTRACT_STAMPS:
        return _off("contract_not_approved")
    # One adapter attempt and the title provider timeout: a retryable error must cost one call.
    title_cfg = cfg.replace(
        provider_timeout_s=max(cfg.conversation_title_deadline_s - RESERVE_S, 0.05),
        bedrock_max_attempts=1, vertex_max_attempts=1)
    try:
        client = build_title_runtime_client(title_cfg, provider=entry.provider, model=entry.model, location=entry.location)
    except Exception:
        return _off("client_unavailable")

    def make_provider():
        return build_title_provider(
            title_cfg, provider=entry.provider, model=entry.model, location=entry.location,
            output_cap=cfg.conversation_title_output_tokens, runtime_client=client)

    close = getattr(client, "close", None)
    target = TitleTarget(
        entry_id=entry.id, provider=entry.provider, make_provider=make_provider,
        extract_chars=cfg.conversation_title_extract_chars, output_tokens=cfg.conversation_title_output_tokens,
        deadline_s=cfg.conversation_title_deadline_s, close=close if callable(close) else None)
    return TitleUpgrader(target, writer, max_inflight=cfg.task_model_max_inflight)
