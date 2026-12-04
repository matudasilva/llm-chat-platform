"""Web search against one fixed provider host (Tavily, basic depth).

The query is model-derived and may carry anything in the model's context. The
screening here stops known secret shapes only; it cannot catch transformed
values (accepted residual risk, ADR-022).
"""

from __future__ import annotations

import json
import re

import httpx

SEARCH_URL = "https://api.tavily.com/search"
MAX_QUERY_CHARS = 200
MAX_RESULTS = 5
_OPEN = "<untrusted_tool_result>\n"
_CLOSE = "\n</untrusted_tool_result>"

_SECRET_PATTERNS = tuple(
    re.compile(pattern, re.IGNORECASE)
    for pattern in (
        r"\bsk-[A-Za-z0-9_-]{16,}",
        r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b",
        r"\bAIza[0-9A-Za-z_-]{30,}",
        r"\bgh[pousr]_[A-Za-z0-9]{20,}",
        r"\btvly-[A-Za-z0-9_-]{8,}",
        r"\bxox[abposr]-[A-Za-z0-9-]{10,}",
        r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.",
        r"-----BEGIN [A-Z ]*PRIVATE KEY",
        r"\bbearer\s+[A-Za-z0-9._-]{16,}",
        r"\bauthorization\s*:\s*basic\s+[A-Za-z0-9+/=]{8,}",
        # No leading word boundary: client_secret, DB_PASSWORD and quoted keys count.
        r"(?:password|passwd|_pass\b|secret|api[_-]?key|access[_-]?key|private[_-]?key|token)[\w-]*[\"']?\s*[:=]\s*\S{6,}",
        r"\b[a-z][a-z0-9+.-]*://[^/\s:@]+:[^/\s@]+@",
    )
)


def query_refusal(query: str) -> str | None:
    """Why the query must not leave, or None."""
    if not query.strip():
        return "empty query"
    if len(query) > MAX_QUERY_CHARS:
        return f"query longer than {MAX_QUERY_CHARS} characters"
    if any(pattern.search(query) for pattern in _SECRET_PATTERNS):
        return "query looks like it contains a secret"
    return None


def as_untrusted_result(items: list[dict], max_chars: int) -> str:
    # Escaping "<" keeps result text from closing the delimiter.
    body = json.dumps(items, ensure_ascii=False).replace("<", "\\u003c")
    return f"{_OPEN}{body[: max(0, max_chars - len(_OPEN) - len(_CLOSE))]}{_CLOSE}"


async def tavily_search(
    query: str,
    *,
    api_key: str,
    timeout_s: float,
    max_chars: int,
    transport: httpx.AsyncBaseTransport | None = None,
) -> str:
    """One request, no retry, no redirect following. Raises on any non-200."""
    async with httpx.AsyncClient(
        timeout=timeout_s, follow_redirects=False, trust_env=False, transport=transport
    ) as client:
        response = await client.post(
            SEARCH_URL,
            headers={"Authorization": f"Bearer {api_key}"},
            json={"query": query, "search_depth": "basic", "max_results": MAX_RESULTS},
        )
    if response.status_code != 200:
        raise RuntimeError(f"search failed with status {response.status_code}")
    results = response.json().get("results", [])[:MAX_RESULTS]
    items = [{key: str(item.get(key, "")) for key in ("title", "url", "content")} for item in results]
    return as_untrusted_result(items, max_chars)
