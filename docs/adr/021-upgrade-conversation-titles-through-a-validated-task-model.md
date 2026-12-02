# ADR-021: Upgrade Conversation Titles Through a Validated Task Model After Commit

**Date:** 2026-12-01
**Status:** Accepted. Enabled on 2026-12-02 in the Cloud Run service `llm-chat-platform` (`us-central1`; ADR-005 documents it as staging) through `TASK_MODEL_ID` and the catalog entry with the approved stamp. The frontend runs locally.
**Reference ORQ:** ORQ-44
**Related decisions:** ADR-006, ADR-014, ADR-015, ADR-016, ADR-017, ADR-019 and ADR-020

---

## Context

New conversations get a deterministic title at creation (ORQ-44 Stage A, persisted inside the business transaction). Stage B selected a model to improve that title: Amazon Nova Micro passed the frozen decision rule on the messages used while tuning, its cost bound (P5) is recorded for one exact inference contract, and prompt v5 met the same rule on ten fresh unseen messages after prompt v4 had not. The upgrade must not weaken the platform invariants: `/chat` is the only write path, persistence stays atomic, streaming stays unbroken and nothing is emitted after a partial stream, providers stay behind the existing contract, telemetry is best-effort, and chat latency, pool and cost stay bounded.

An independent review of the Stage A implementation left one condition open: a configuration change must not be able to send titles to a model that was never validated for titles.

## Decision

We add one best-effort step after the confirmed commit of a request that creates a conversation, which asks a single catalog model for a title and, if the output is valid, replaces the fallback title with one conditional statement. The step is one function called from two places in the existing route, with no new endpoint, event, worker, queue, schema or dependency.

1. **Task Model through the one catalog.** Catalog entries gain an optional `supported_roles` (default `["chat"]`). `TASK_MODEL_ID` resolves only entries with `task` (`ManualModelCatalog.resolve_task`); chat selection and `/models` see only `chat`, so a task-only id is rejected like an unknown id. Roles never relax `enabled`, the allowlist or the provider gates.
2. **Eligibility is a stamp bound to the exact title contract.** An optional `title_contract` on the entry must equal the SHA-256 of the effective contract computed in code (`conversation_title_contract.py`): provider, model, location, adapter profile (API, tier and modality, declared by the adapter layer and pinned by the payload test), generate-only (no streaming), prompt id and SHA-256, strategy S1 (first user message, 500 characters), output cap 32 and temperature 0.0. Any difference, lower or higher, makes the model ineligible and the step falls back without a call or an error. Capability, enablement and eligibility are three separate checks and all must pass. Eligibility also requires that the stamp be in `APPROVED_CONTRACT_STAMPS`, a set controlled by code and containing only the validated Nova Micro contract with prompt v5: a stamp that is merely self-consistent, produced for another model, location or contract by configuration, is ineligible. The only validated entry is Nova Micro (`amazon.nova-micro-v1:0`, `us-east-1`, Bedrock Converse); its stamp is `8101f847ab9fbd8b77c89d03fd6c7828e2e575cb5acbddd34101c51bd3c3f656`.
3. **Provider work in a dedicated executor with one shared client, adapters untouched.** One runtime client for the eligible entry is built at startup (a boto3 low-level client is safe to share across threads; the default session is touched only then) and passed through the `runtime_client` argument the Bedrock adapter already accepts, via one additive optional argument on the manual resolver. The provider coroutine runs in a private event loop inside a thread of a dedicated executor limited by `TASK_MODEL_MAX_INFLIGHT` (default 4, at most half of the primary pool capacity), so nothing blocks the main loop or uses the shared default executor and the worst case is one thread per in-flight job. A step's slot stands for its executor job and its database task and is released only when both have finished (cancelling an awaiting wrapper does not stop a thread).
4. **One write.** `UPDATE` of `title` only, bound to tenant, conversation id and the persisted fallback, with `updated_at` kept, on the primary sessionmaker through an overridable seam, run as its own task under one outer step deadline (the pool checkout and the PostgreSQL `statement_timeout` take the remaining time). Conversations have no row-level security; the tenant predicate is the control, as in the rest of the chat path (ADR-006).
5. **Telemetry is written only while admission is open.** After a cancellation or the deadline no new usage write is started; the loss is counted (`usage_lost`). A call cancelled while in flight is also counted as lost; no token count or cost is estimated for it. Persisted-write and slot release rules are unchanged.
6. **Deterministic fallback and bounded cost.** One attempt per conversation (the resolver gets a settings copy with one adapter attempt, so a retryable error produces one paid call), a 3.0 s deadline of which 2.0 s is the provider timeout, `maxTokens` 32. The stop measure is an empty `TASK_MODEL_ID`. Each attempted call is a best-effort `UsageEvent` (`prompt_version` `conversation-title-v1`) with a whitelist only.
7. **Scope.** Nova Micro is the only qualified Task Model, under prompt v5 and strategy S1. No other model, no cross-provider fallback, no generic task framework. Merging this change does not enable the Task Model: that needs a catalog entry carrying the stamp, `TASK_MODEL_ID`, the application role's permission to invoke the model, and the operator's separate authorization.

## Consequences

### Positive

- Titles improve for conversations served by the Task Model's provider while chat latency, atomicity and the SSE contract are unchanged: `done` is delivered before the step starts and nothing is emitted after it.
- A model, location, prompt, cap, extract length or adapter request shape that was not validated cannot receive titles (fail closed).
- No adapter change, no schema change and no new dependency; the stop measure is configuration only.

### Negative / Trade-offs

- The stamp must be recomputed and recorded by the operator whenever any element of the contract changes; this is deliberate.
- A shared client lives for the whole process (rebuilt at startup after a credential rotation), and the title worker threads are bounded by the in-flight limit.
- Non-streaming requests that create a conversation wait up to the deadline plus a grace period for the step; in streaming the stream body ends later than `done`, which the client must not treat as an abort.
- Titles are only generated for conversations served by the Task Model's provider (P6).
- A disconnect during the step in streaming abandons it (the fallback stays and its usage record may be lost); in non-streaming a disconnect does not cancel the handler.
- The admission check runs after the connection checkout and immediately before the statement is issued; a cancellation during the checkout therefore prevents the statement, while a statement already issued may still commit (the fallback or the upgraded title, never partial).
- Shutdown closes the shared client without waiting for jobs still in flight (`wait=False`). Such a job ends as a provider error and keeps the fallback; the risk is accepted.

## Alternatives considered

### Alternative A: Executor injection into the adapters

Add an executor parameter to the Bedrock and Vertex adapters. Rejected: changes frozen adapters for no gain. Also rejected: building a client per job inside the worker, which would use `boto3`'s process-wide default session from several threads while the chat path builds its own on the main thread; one shared startup client avoids the race and the 311 ms per-call construction stall that was measured.

### Alternative B: A separate eligibility setting or a code constant of approved models

A second JSON keyed by model and location, or model names in code. Rejected: a second place to keep in sync with the catalog, or provider names in code that the domain must not hold, with a code change per approval.

### Alternative C: Background worker, queue or title generation inside the business transaction

Rejected by the operator and by the invariants: workers and queues are out of scope, and a provider call inside the transaction breaks atomicity and latency.

## Rollback

Empty `TASK_MODEL_ID` (or switch `CONVERSATION_TITLE_ENABLED` off): only the deterministic title remains, with no deploy of code. Removing the catalog entry or its stamp has the same effect.

## Evidence

- Code: `app/core/domain/conversation_title_contract.py`, `conversation_title_upgrade.py`, `title_model_factory.py`, `app/infra/db/conversation_titles.py`, the catalog roles in `manual_model_catalog.py`, the additive resolver argument in `provider_factory.py` and the two call sites in `app/api/routes/chat.py`.
- Tests: `tests/core/test_orq44_title_contract.py`, `test_orq44_task_catalog.py`, `test_orq44_title_factory.py`, `test_orq44_title_upgrader.py`, `tests/api/test_conversation_title_upgrade.py` and the PostgreSQL file `tests/api/test_conversation_title_upgrade_postgres.py` (including the shared-pool saturation test).
- Validation of the model and prompt: ORQ-44 `design/t7b-v5-validation.md` (D2 met for prompt v5; prompt v4 not met) and `design/b-model-eligibility.md` Item 1a (P5).
