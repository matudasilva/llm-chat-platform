"""Deterministic conversation titles (ORQ-44 Stage A, T2).

A new conversation gets a short title derived from its first user message,
with no model call, no I/O and no provider knowledge: this is local text
processing only. The rules are the ones fixed in the ORQ-44 spec, section
"Title rules", and are applied in this order:

1. **Normalization.** Unicode NFC; line breaks and tabs become spaces; the
   remaining control and format characters are dropped; the Markdown characters
   backtick, asterisk, underscore, tilde, hash, greater-than, brackets and pipe are removed; whitespace runs collapse to one space;
   one pass removes the listed quote characters from both ends.
2. **Fallback.** A message that normalizes to nothing becomes
   ``EMPTY_CONVERSATION_TITLE``. A longer title is cut at the last space within
   the first ``max_chars - 1`` code points (a hard cut when there is no space),
   loses any trailing combining mark and ends with an ellipsis, so the result
   never exceeds ``max_chars`` code points.

Lengths are counted in Unicode code points, which is how the supported
PostgreSQL ``VARCHAR(n)`` column counts them. The bound itself is validated here
so that the settings layer and this function share one definition of "valid".

The module deliberately imports nothing but the standard library: domain
services must not depend on concrete providers, and Stage A has no model call.
"""

from __future__ import annotations

import unicodedata

DEFAULT_TITLE_MAX_CHARS = 60
MIN_TITLE_MAX_CHARS = 20
# Size of ``conversations.title``; a longer title could not be stored.
MAX_TITLE_MAX_CHARS = 255
EMPTY_CONVERSATION_TITLE = "New conversation"
ELLIPSIS = "…"

# U+000A, U+000D, U+0085, U+2028 and U+2029 are the line breaks of the spec.
_LINE_BREAKS_AND_TAB = {ord(character): " " for character in "\t\n\r\u0085  "}
_MARKDOWN_CHARACTERS = str.maketrans("", "", "`*_~#>[]|")
# U+0022, U+0027, U+2018, U+2019, U+201C, U+201D, U+00AB and U+00BB.
_QUOTE_CHARACTERS = "\"'‘’“”«»"
_DROPPED_CATEGORIES = frozenset({"Cc", "Cf"})


def validate_title_max_chars(max_chars: int) -> int:
    """Return ``max_chars`` when it is a valid title bound, otherwise raise ``ValueError``."""
    if isinstance(max_chars, bool) or not isinstance(max_chars, int):
        raise ValueError("title max chars must be an integer")
    if not MIN_TITLE_MAX_CHARS <= max_chars <= MAX_TITLE_MAX_CHARS:
        raise ValueError(
            f"title max chars must be between {MIN_TITLE_MAX_CHARS} and {MAX_TITLE_MAX_CHARS}"
        )
    return max_chars


def normalize_title_text(text: str) -> str:
    """Normalize free text into a single plain line, following the spec order."""
    composed = unicodedata.normalize("NFC", text).translate(_LINE_BREAKS_AND_TAB)
    printable = "".join(
        character for character in composed if unicodedata.category(character) not in _DROPPED_CATEGORIES
    )
    collapsed = " ".join(printable.translate(_MARKDOWN_CHARACTERS).split())
    return collapsed.strip(_QUOTE_CHARACTERS).strip()


def fallback_title(first_user_message: str, max_chars: int = DEFAULT_TITLE_MAX_CHARS) -> str:
    """Return the deterministic title for a conversation's first user message.

    Always non-empty, a single line and at most ``max_chars`` code points.
    """
    validate_title_max_chars(max_chars)
    normalized = normalize_title_text(first_user_message)
    if not normalized:
        return EMPTY_CONVERSATION_TITLE
    if len(normalized) <= max_chars:
        return normalized
    head = normalized[: max_chars - 1]
    last_space = head.rfind(" ")
    if last_space > 0:
        head = head[:last_space]
    while head and unicodedata.combining(head[-1]):
        head = head[:-1]
    # Not covered by the written rules: a message made only of combining marks
    # would otherwise yield a title that is just an ellipsis.
    return head + ELLIPSIS if head else EMPTY_CONVERSATION_TITLE


MODEL_EMPTY_SENTINEL = "(empty response)"
# The spec's line breaks (U+000A, U+000D, U+0085, U+2028, U+2029), all folded to one for counting lines.
_LINE_BREAKS_TO_NEWLINE = {ord(character): "\n" for character in "\r\u0085\u2028\u2029"}


def validate_model_title(raw: str, max_chars: int = DEFAULT_TITLE_MAX_CHARS) -> str | None:
    """Apply the model-output rule of the spec; ``None`` keeps the deterministic fallback.

    Trim; reject the empty-output sentinel and more than one non-empty line;
    normalize as for the fallback; reject an empty result or one longer than
    ``max_chars``. A model title is never truncated.
    """
    validate_title_max_chars(max_chars)
    trimmed = raw.strip()
    if not trimmed or trimmed == MODEL_EMPTY_SENTINEL:
        return None
    if sum(1 for line in trimmed.translate(_LINE_BREAKS_TO_NEWLINE).split("\n") if line.strip()) > 1:
        return None
    title = normalize_title_text(trimmed)
    if not title or len(title) > max_chars:
        return None
    return title
