"""Hermetic tests for the deterministic conversation title (ORQ-44 Stage A, T2).

The examples of the spec's "Title rules" section are test cases here, with the
boundary cases the spec requires: supplementary characters and combining marks
at the limit, and the limits of the configurable bound.
"""

from __future__ import annotations

import ast
import random
import unicodedata
from pathlib import Path

import pytest

from app.core.domain import conversation_title as title
from app.core.domain.conversation_title import (
    DEFAULT_TITLE_MAX_CHARS,
    ELLIPSIS,
    EMPTY_CONVERSATION_TITLE,
    MAX_TITLE_MAX_CHARS,
    MIN_TITLE_MAX_CHARS,
    fallback_title,
    normalize_title_text,
    validate_title_max_chars,
)


# --- Spec examples ---------------------------------------------------------------


@pytest.mark.parametrize(
    ("message", "expected"),
    [
        ("  How do I\n\nrotate AWS keys safely?  ", "How do I rotate AWS keys safely?"),
        ("> **Resumen** de ORQ-43", "Resumen de ORQ-43"),
        ("***", EMPTY_CONVERSATION_TITLE),
        ("a * b", "a b"),
        ("a\tb", "a b"),
    ],
)
def test_spec_examples(message: str, expected: str) -> None:
    assert fallback_title(message) == expected


def test_long_message_is_cut_at_a_word_boundary_with_an_ellipsis() -> None:
    message = " ".join(f"word{index:02d}" for index in range(40))
    assert len(message) > 200
    result = fallback_title(message)
    body = result[: -len(ELLIPSIS)]
    normalized = normalize_title_text(message)

    assert result.endswith(ELLIPSIS)
    assert len(result) <= DEFAULT_TITLE_MAX_CHARS
    assert normalized.startswith(body)
    assert normalized[len(body)] == " "  # the cut falls on a word boundary


def test_long_message_without_spaces_is_hard_cut_to_limit_minus_one() -> None:
    result = fallback_title("https://example.test/" + "x" * 190)
    assert len(result) == DEFAULT_TITLE_MAX_CHARS
    assert result == ("https://example.test/" + "x" * 190)[: DEFAULT_TITLE_MAX_CHARS - 1] + ELLIPSIS


# --- Normalization order and character classes -----------------------------------


def test_every_line_break_and_tab_becomes_one_space() -> None:
    for separator in ("\n", "\r", "\r\n", "\u0085", " ", " ", "\t"):
        assert normalize_title_text(f"alpha{separator}beta") == "alpha beta"


def test_control_and_format_characters_are_dropped_not_spaced() -> None:
    assert normalize_title_text("a\x00b\x0bc\x0cd\x7fe") == "abcde"
    assert normalize_title_text("zero​width ‮flip ﻿bom") == "zerowidth flip bom"


def test_markdown_characters_are_removed() -> None:
    assert normalize_title_text("`code` *bold* _it_ ~s~ # h > q [l] | t") == "code bold it s h q l t"


def test_whitespace_runs_collapse_including_unicode_spaces() -> None:
    assert normalize_title_text("a      b") == "a b"


def test_text_is_composed_to_nfc() -> None:
    assert normalize_title_text("café") == "café"


def test_quotes_are_removed_from_both_ends_only() -> None:
    assert normalize_title_text('"Rotating AWS access keys"') == "Rotating AWS access keys"
    assert normalize_title_text("«Rotating AWS keys»") == "Rotating AWS keys"
    assert normalize_title_text("‘quoted’") == "quoted"
    assert normalize_title_text("it's a \"title\" here") == "it's a \"title\" here"


@pytest.mark.parametrize("message", ["", "   \n\t ", "\"\"", "''", "* _ ~", "​​"])
def test_text_with_nothing_left_uses_the_empty_title(message: str) -> None:
    assert fallback_title(message) == EMPTY_CONVERSATION_TITLE


# --- The bound ---------------------------------------------------------------------


@pytest.mark.parametrize("limit", [MIN_TITLE_MAX_CHARS, 21, DEFAULT_TITLE_MAX_CHARS, 100, MAX_TITLE_MAX_CHARS])
def test_a_message_of_exactly_the_limit_is_kept_and_one_more_is_cut(limit: int) -> None:
    exact = "a" * limit
    assert fallback_title(exact, limit) == exact
    longer = fallback_title("a" * (limit + 1), limit)
    assert longer == "a" * (limit - 1) + ELLIPSIS
    assert len(longer) == limit


@pytest.mark.parametrize("limit", [MIN_TITLE_MAX_CHARS - 1, MAX_TITLE_MAX_CHARS + 1, 0, -5, 60.0, "60", None, True])
def test_invalid_bounds_are_rejected(limit: object) -> None:
    with pytest.raises(ValueError):
        validate_title_max_chars(limit)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        fallback_title("hello", limit)  # type: ignore[arg-type]


def test_the_valid_bounds_are_the_spec_values() -> None:
    assert (MIN_TITLE_MAX_CHARS, DEFAULT_TITLE_MAX_CHARS, MAX_TITLE_MAX_CHARS) == (20, 60, 255)
    assert validate_title_max_chars(MIN_TITLE_MAX_CHARS) == 20
    assert validate_title_max_chars(MAX_TITLE_MAX_CHARS) == 255


# --- Supplementary characters and combining marks at the limit ----------------------


def test_supplementary_characters_count_as_one_code_point_each() -> None:
    result = fallback_title("\U0001f600" * 100)
    assert result == "\U0001f600" * (DEFAULT_TITLE_MAX_CHARS - 1) + ELLIPSIS
    assert len(result) == DEFAULT_TITLE_MAX_CHARS


def test_maximum_length_title_of_supplementary_characters_is_not_cut_below_the_limit() -> None:
    message = "\U0001f600" * MAX_TITLE_MAX_CHARS
    assert fallback_title(message, MAX_TITLE_MAX_CHARS) == message


def test_a_trailing_combining_mark_left_by_the_cut_is_dropped() -> None:
    # "x" plus a combining acute has no precomposed form, so NFC leaves the pair intact.
    message = "y" * 57 + "x́" + "z" * 50
    head = message[: DEFAULT_TITLE_MAX_CHARS - 1]
    assert unicodedata.combining(head[-1]), "the cut must land right after the combining mark"
    assert fallback_title(message) == "y" * 57 + "x" + ELLIPSIS


def test_a_message_of_only_combining_marks_does_not_become_a_bare_ellipsis() -> None:
    assert fallback_title("́" * 100) == EMPTY_CONVERSATION_TITLE


# --- Properties over awkward inputs ------------------------------------------------

_ALPHABET = list("ab c\n\t\"'`*_~#>[]|") + [
    "é", "é", "x́", "​", "‮", "\x00", "\x0b", "\u0085", " ", " ",
    "\U0001f600", "中", "«", "»", "‘", "”",
]


def test_every_result_is_a_bounded_clean_single_line() -> None:
    rng = random.Random(44)
    for _ in range(500):
        message = "".join(rng.choice(_ALPHABET) for _ in range(rng.randint(0, 400)))
        limit = rng.choice([MIN_TITLE_MAX_CHARS, 37, DEFAULT_TITLE_MAX_CHARS, 255])
        result = fallback_title(message, limit)

        assert result and len(result) <= limit
        assert result == fallback_title(message, limit)  # deterministic
        assert all(unicodedata.category(ch) not in {"Cc", "Cf"} for ch in result)
        assert not any(ch in result for ch in "\n\r\t\u0085  `*_~#>[]|")
        assert "  " not in result
        assert result == result.strip()


# --- Domain isolation ----------------------------------------------------------------


def test_the_module_imports_only_the_standard_library_it_needs() -> None:
    source = Path(title.__file__).read_text(encoding="utf-8")
    imported = {
        alias.name.split(".")[0]
        for node in ast.walk(ast.parse(source))
        if isinstance(node, ast.Import)
        for alias in node.names
    } | {
        node.module.split(".")[0]
        for node in ast.walk(ast.parse(source))
        if isinstance(node, ast.ImportFrom) and node.module
    }
    assert imported == {"__future__", "unicodedata"}
