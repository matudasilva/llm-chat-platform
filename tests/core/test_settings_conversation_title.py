"""Settings of the deterministic conversation title (ORQ-44 Stage A, T3).

The bound is validated by the same function the title service uses, so a value
that would make the service raise can never reach a running process.
"""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from app.core.domain.conversation_title import (
    DEFAULT_TITLE_MAX_CHARS,
    MAX_TITLE_MAX_CHARS,
    MIN_TITLE_MAX_CHARS,
)
from app.core.settings import Settings


def test_defaults_keep_the_feature_off_with_the_spec_bound() -> None:
    settings = Settings()

    assert settings.conversation_title_enabled is False
    assert settings.conversation_title_max_chars == DEFAULT_TITLE_MAX_CHARS == 60


def test_values_parse_from_the_real_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CONVERSATION_TITLE_ENABLED", "true")
    monkeypatch.setenv("CONVERSATION_TITLE_MAX_CHARS", "80")

    settings = Settings()

    assert settings.conversation_title_enabled is True
    assert settings.conversation_title_max_chars == 80


@pytest.mark.parametrize("value", [MIN_TITLE_MAX_CHARS, 21, 60, 254, MAX_TITLE_MAX_CHARS])
def test_valid_bounds_are_accepted(value: int) -> None:
    assert Settings(conversation_title_max_chars=value).conversation_title_max_chars == value


@pytest.mark.parametrize("value", [MIN_TITLE_MAX_CHARS - 1, MAX_TITLE_MAX_CHARS + 1, 0, -1, 10_000])
def test_out_of_range_bounds_fail_startup_validation(value: int) -> None:
    with pytest.raises(ValidationError):
        Settings(conversation_title_max_chars=value)


@pytest.mark.parametrize("raw", ["abc", "", "60.5", "sixty"])
def test_non_integer_bounds_fail_startup_validation(monkeypatch: pytest.MonkeyPatch, raw: str) -> None:
    monkeypatch.setenv("CONVERSATION_TITLE_MAX_CHARS", raw)

    with pytest.raises(ValidationError):
        Settings()


def test_a_boolean_is_not_accepted_as_a_bound() -> None:
    # Pydantic coerces True to 1, which is below the minimum, so it still fails.
    with pytest.raises(ValidationError):
        Settings(conversation_title_max_chars=True)


def test_an_invalid_bound_fails_even_when_the_feature_is_off() -> None:
    with pytest.raises(ValidationError):
        Settings(conversation_title_enabled=False, conversation_title_max_chars=5)
