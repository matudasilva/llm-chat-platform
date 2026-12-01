"""ORQ-44 Stage C (D8, AC16): roles and the eligibility stamp on the one catalog."""

from __future__ import annotations

import json

import pytest

from app.core.domain.manual_model_catalog import ManualModelCatalog, build_chat_generation, parse_manual_model_catalog
from app.core.settings import settings

NOVA = ("bedrock", "amazon.nova-micro-v1:0", "us-east-1")
CHAT = ("bedrock", "chat-model", "us-east-1")
ALLOWED = frozenset({NOVA, CHAT})
STAMP = "8101f847ab9fbd8b77c89d03fd6c7828e2e575cb5acbddd34101c51bd3c3f656"


def entry(model_id: str, triple: tuple, **extra) -> dict:
    provider, model, location = triple
    return {"id": model_id, "enabled": True, "display_name": model_id, "description": "", "provider": provider,
            "model": model, "location": location, "max_output_tokens": 32, **extra}


def parse(*entries: dict) -> ManualModelCatalog:
    return parse_manual_model_catalog(json.dumps(list(entries)), allowed_models=ALLOWED)


def test_entries_without_the_attributes_behave_as_before() -> None:
    catalog = parse(entry("chat-1", CHAT))
    (only,) = catalog.entries
    assert only.supported_roles == ("chat",) and only.title_contract is None
    assert catalog.resolve("chat-1") is only and catalog.resolve_task("chat-1") is None
    assert [item.id for item in catalog.display()] == ["chat-1"]


def test_a_task_only_entry_is_invisible_to_the_chat_selector() -> None:
    catalog = parse(entry("chat-1", CHAT), entry("title-1", NOVA, supported_roles=["task"], title_contract=STAMP))
    assert catalog.resolve("title-1") is None  # rejected like an unknown id
    assert catalog.resolve("unknown") is None
    assert [item.id for item in catalog.display()] == ["chat-1"]
    assert catalog.resolve_task("title-1").title_contract == STAMP
    assert catalog.resolve_task("chat-1") is None  # a chat entry never serves the task role


def test_an_entry_may_serve_both_roles() -> None:
    catalog = parse(entry("both", NOVA, supported_roles=["chat", "task"]))
    assert catalog.resolve("both") is not None and catalog.resolve_task("both") is not None


def test_a_disabled_task_entry_is_not_resolved() -> None:
    disabled = {**entry("title-1", NOVA, supported_roles=["task"]), "enabled": False}
    assert parse(disabled).resolve_task("title-1") is None


@pytest.mark.parametrize("bad", [
    {"supported_roles": []}, {"supported_roles": ["admin"]}, {"supported_roles": ["task", "task"]},
    {"supported_roles": "task"}, {"supported_roles": [1]},
    {"supported_roles": ["task"], "title_contract": "abc"},
    {"supported_roles": ["task"], "title_contract": STAMP.upper()},
    {"supported_roles": ["task"], "title_contract": 5},
    {"title_contract": STAMP},  # a stamp on a chat-only entry is meaningless
    {"unknown_field": 1},
])
def test_invalid_attributes_reject_the_whole_catalog(bad: dict) -> None:
    with pytest.raises(ValueError):
        parse(entry("chat-1", CHAT), entry("title-1", NOVA, **bad))


def test_roles_never_relax_the_allowlist() -> None:
    with pytest.raises(ValueError):
        parse_manual_model_catalog(
            json.dumps([entry("title-1", NOVA, supported_roles=["task"])]), allowed_models=frozenset({CHAT}))


def test_the_generation_keeps_a_task_entry_out_of_the_models_listing() -> None:
    configuration = settings.model_copy(deep=True)
    configuration.manual_model_allowlist_json = json.dumps([list(NOVA), list(CHAT)])
    configuration.manual_model_catalog_json = json.dumps(
        [entry("chat-1", CHAT), entry("title-1", NOVA, supported_roles=["task"], title_contract=STAMP)])
    generation = build_chat_generation(configuration)
    assert [item.id for item in generation.catalog.display()] == ["chat-1"]
    assert generation.catalog.resolve_task("title-1") is not None
    assert generation.settings.replace(task_model_id="title-1").task_model_id == "title-1"
    assert generation.settings.task_model_id == ""  # the snapshot itself is never mutated
    with pytest.raises(AttributeError):
        generation.settings.replace(not_a_setting=1)
