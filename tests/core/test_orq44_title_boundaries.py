"""ORQ-44 Stage C boundaries (AC13, AC16): no provider logic outside the adapter layer; one caller of the Task Model."""

from __future__ import annotations

import inspect
import re
from pathlib import Path

from app.api.routes import chat

APP = Path(__file__).resolve().parents[2] / "app"
PROVIDER_WORDS = re.compile(r"\b(bedrock|vertex|boto3|botocore|converse|openai|nova)\b", re.I)


def _source(relative: str) -> str:
    return (APP / relative).read_text(encoding="utf-8")


def test_the_step_the_contract_and_the_output_rule_name_no_provider() -> None:
    for relative in ("core/domain/conversation_title_upgrade.py", "core/domain/conversation_title_contract.py",
                     "core/domain/conversation_title.py", "infra/db/conversation_titles.py"):
        assert PROVIDER_WORDS.search(_source(relative)) is None, relative


def test_the_route_helper_of_the_step_names_no_provider() -> None:
    assert PROVIDER_WORDS.search(inspect.getsource(chat._upgrade_title_after_commit)) is None


def test_only_the_title_factory_resolves_the_task_model_and_only_the_lifespan_builds_it() -> None:
    users = {"resolve_task(": set(), "build_title_runtime_client(": set(), "build_title_upgrader(": set()}
    for path in APP.rglob("*.py"):
        text = path.read_text(encoding="utf-8")
        for needle, found in users.items():
            if needle in text:
                found.add(path.relative_to(APP).as_posix())
    assert users["resolve_task("] == {"core/domain/manual_model_catalog.py", "core/domain/title_model_factory.py"}
    assert users["build_title_runtime_client("] == {"core/domain/provider_factory.py", "core/domain/title_model_factory.py"}
    assert users["build_title_upgrader("] == {"core/domain/title_model_factory.py", "main.py"}


def test_the_chat_selector_and_the_chat_resolver_never_see_the_task_role() -> None:
    assert "resolve_task" not in _source("api/deps.py") and "resolve_task" not in _source("api/routes/models.py")
