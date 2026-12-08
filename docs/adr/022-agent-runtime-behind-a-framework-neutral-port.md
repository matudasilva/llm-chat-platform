# ADR-022: Agent Runtime Behind a Framework-Neutral Port

**Date:** 2026-12-04
**Status:** Accepted. Implemented, disabled by default; not deployed or activated.
**Reference ORQ:** ORQ-47
**Related decisions:** ADR-001 (resumes the deferred orchestrator), ADR-017, ADR-020, ADR-021

---

## Context

`/chat` is the only write path and `ProviderPort` has no tool-calling fields. A tool-using
agent loop is needed without writing one per provider and without coupling the domain to a
framework.

## Decision

1. The domain defines `AgentRuntimePort` with framework-neutral input and result types
   (`app/core/domain/agent_runtime.py`).
2. The first adapter, in `app/infra/agent/`, uses LangChain `create_agent` with no framework
   middleware and no checkpointer or store. The tools bound to the model and the tools the
   executor can dispatch both equal the request allowlist, asserted by test; there is no
   filesystem, shell, subagent or todo tool.
3. Models are bound by an infrastructure model factory from catalog entries carrying the
   `agent` role, with SDK retries disabled. `ProviderPort` and plain chat are unchanged.
4. The runtime never persists. `ChatService.stream_agent` returns the same session shape as
   plain streaming, so the existing atomic persistence of the route is reused.
5. Agent mode is streaming only and buffered: no token is emitted until the final answer
   exists. Event types stay `token`/`done`/`error`; `done` gains an optional `agent` object.
6. Limits are enforced at the model client and the tool boundary, not by the framework loop.
   Model spend and searches use shared daily reservations in Redis that fail closed. The only
   tool is web search, behind its own request opt-in.

## Consequences

Positive: the framework is replaceable behind one port; with the flag off, behaviour is the
previous one and agent libraries are not imported.

Two properties the framework does not give by itself, held by the adapter and tested:

- Tool calls from one model message can run concurrently, so tool and search limits are
  checked and counted without yielding.
- `langchain-core` brings the `langsmith` client, which environment variables can switch on to
  export prompts and results. Tracing is forced off for every run.

Negative:

- A second model-client path: no `ResilientProvider` fallback or routing evidence in agent
  mode, and no retrieval or response cache.
- No incremental output. The first agent request of a process pays the library import (about
  one second measured in the image).
- Failed runs leave usage only in logs and spans.
- The daily limits are maximums with known ways to exceed them (below).
- Image grows by about 123 MB.
- The conversation title upgrade (ADR-021) is outside the agent's execution and cost boundary
  (below).

## Ways a limit can be exceeded

- **Redis data lost or evicted:** the day's model-spend and search counters restart at zero.
- **Provider bills more than the byte-length bound:** that call, and every call already reserved on
  any instance when the first excess is settled, can each pass its reservation.
- **Settlement not recorded or partial** (Redis unavailable, instance lost, or the script failing
  part-way): usage within the reservation stays over-counted; an excess may be left uncounted, or
  counted without disabling agent mode. The run still fails on an excess.
- **Call abandoned at the deadline or on disconnect:** it keeps running and is billed; its
  reservation is kept.
- **Several instances:** the in-flight bound is per instance; the daily caps are shared.
- **Stale price entry:** the spend cap under-counts.
- **Monthly search credits:** the daily search cap may not fit the provider's free allowance.

For any concurrency and settlement outcome, billed model spend per UTC day is at most the cap times
(1 + the largest ratio of a call's excess to its reservation). No finite maximum is claimed for that
ratio. Provider budget alerts notify; they do not limit spend.

## Conversation title upgrade boundary

When `CONVERSATION_TITLE_ENABLED` is on, a `/chat` request that creates a conversation, agent mode
included, makes one more model call after the commit and after the stream: one attempt on the task
model, bounded by its own settings (first-message extract, output tokens and deadline; ADR-021). It
is not counted in the agent's model-call, token or deadline limits, and its cost is neither reserved
nor counted against the daily agent spend cap. The agent limits are specified per request, so for a
new conversation this is a deviation from that wording, not a compliant reading: such a request can
make one model call more than the limit.

## Alternatives considered

- Extend `ProviderPort` with tool calling: contract change and a custom loop.
- Deep Agents OSS, the first choice: rejected for now by the ORQ-47 spike (0.7.44).
  `FilesystemMiddleware` cannot be removed and requires `read_file`, which stays dispatchable
  and is blocked only by a model-keyed, process-global exclusion profile that the library says
  is not a security surface. With default settings a forged `write_file` or `task` call
  succeeded. It remains a possible later adapter behind the same port, subject to the same gate.
- Read-only MCP tools in this step: deferred until an authenticated tenant exists;
  `langchain-mcp-adapters` also requires `mcp<2` while the repository pins `mcp` 2.x.
