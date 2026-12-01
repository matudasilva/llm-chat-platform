"""ORQ-44 Stage C: the title contract, its stamp and the model-output rule (AC9, AC13)."""

from __future__ import annotations

import hashlib

import pytest

from app.core.domain import conversation_title_contract as contract
from app.core.domain.conversation_title import validate_model_title
from app.core.domain.provider_factory import BEDROCK_TITLE_PROFILE

V5_SHA256 = "ca0210bd85ef57d927ba348d8fe65baecde5abcce7fe3a82e4a3b966756f432b"
NOVA_MICRO_STAMP = "8101f847ab9fbd8b77c89d03fd6c7828e2e575cb5acbddd34101c51bd3c3f656"
BASE = dict(provider="bedrock", model="amazon.nova-micro-v1:0", location="us-east-1",
            adapter_profile=BEDROCK_TITLE_PROFILE, extract_chars=500, output_tokens=32)


def test_the_prompt_is_exactly_the_validated_v5_text() -> None:
    text = contract.SYSTEM_PROMPT
    assert len(text) == 555
    assert hashlib.sha256(text.encode("utf-8")).hexdigest() == V5_SHA256 == contract.PROMPT_SHA256
    assert "do not present a suspected cause or an unverified diagnosis as established fact" in text
    assert text.endswith("The title must be at most 50 characters.")
    assert "English when unclear" not in text and "Reply in English" not in text  # no English-default rule


def test_the_nova_micro_stamp_is_pinned() -> None:
    assert contract.title_contract_hash(**BASE) == NOVA_MICRO_STAMP


@pytest.mark.parametrize("change", [
    {"provider": "vertex"}, {"model": "amazon.nova-lite-v1:0"}, {"location": "us-west-2"},
    {"adapter_profile": "converse;priority-tier;text-only"},
    {"extract_chars": 499}, {"extract_chars": 501},
    {"output_tokens": 31}, {"output_tokens": 33},  # a lower cap is as ineligible as a higher one
])
def test_every_element_of_the_contract_changes_the_stamp(change: dict) -> None:
    assert contract.title_contract_hash(**{**BASE, **change}) != NOVA_MICRO_STAMP


def test_a_changed_prompt_or_temperature_changes_the_stamp(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(contract, "SYSTEM_PROMPT", contract.SYSTEM_PROMPT + " ")
    assert contract.title_contract_hash(**BASE) != NOVA_MICRO_STAMP
    monkeypatch.undo()
    monkeypatch.setattr(contract, "TEMPERATURE", 0.1)
    assert contract.title_contract_hash(**BASE) != NOVA_MICRO_STAMP


def test_the_contract_is_generate_only_and_names_strategy_s1() -> None:
    effective = contract.effective_contract(**BASE)
    assert effective["streaming"] is False and effective["strategy"] == "S1" and effective["temperature"] == 0.0
    assert effective["prompt_id"] == "conversation-title-v1"


@pytest.mark.parametrize(("raw", "expected"), [
    ("«Rotating AWS keys»", "Rotating AWS keys"),
    ("  Rotating AWS keys  ", "Rotating AWS keys"),
    ("(empty response)", None),
    ("", None), ("   ", None), ("***", None),
    ("First line\nSecond line", None),
    ("First line\r\n\r\nSecond", None),
    ("First Second", None),
    ("Title\n\n", "Title"),
    ("x" * 60, "x" * 60),
    ("x" * 61, None),  # model output is never truncated
])
def test_the_model_output_rule(raw: str, expected: str | None) -> None:
    assert validate_model_title(raw, 60) == expected
