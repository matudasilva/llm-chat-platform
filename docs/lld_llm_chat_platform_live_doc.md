# Low Level Design (LLD)

## LLM Chat Platform

**Status:** Stable baseline — LLM Chat Platform V1.1 implementation

---

## 0. Implementation Summary

**Research boundary (historical, 2026-10-07):** ORQ-39 closed locally as
INCONCLUSIVE after
`bound_gate` blocked the complete held-out plan; registration, power analysis
and held-out evaluation were not completed. Exploratory development establishes
neither semantic-memory efficacy nor inefficacy, and outstanding acceptance
requirements remain. PR #13 merged at `0c4e776f91f91949d9d17e3e97da6fdd9dc76397`
without semantic-memory runtime integration. ORQ-40 was reserved, Planned / Plan,
with an incomplete retrieval-only instrument and no implementation or execution
authorization. On 2026-10-08, the operator administratively closed ORQ-40 as
**BLOCKED / RESEARCH LINE DEFERRED** while the scientific neutrality gate remains BLOCKED.
No scientific terminal state, evaluation, freeze or runtime-readiness claim is
made. The sealed corpus and all prior technical artifacts are preserved.
Reopening requires demonstrated conceptual-group independence, an acceptable
resolution or bound for query/fact-template lexical alignment, completed human
entailment and EN/ES review, and explicit operator reauthorization. ORQ-40
provides zero scientifically usable evidence for a new capability; static facts
remain disabled, with no automatic reopening. At the 2026-10-08 planning point,
Production Retrieval Graduation (ORQ-41) completed and reached **Fully Synced**
on 2026-11-12 after its 168-request operational campaign. ORQ-42's scope was
revised on 2026-11-16 to deterministic LLM routing and Vertex chat configuration.
It is In Progress / Implement as of 2026-11-18 following remediation of the
blocked AC12/AC15 findings. An isolated matcher checks caller-trusted candidate
records, and synthetic tests exercise policy boundaries; neither establishes
real eligibility or trigger reachability. T10-T11 prepared passive Vertex
settings, lazy ADC authentication and an isolated generation adapter. Bounded T12
preparation adds an optional canonical-envelope observation seam and a standalone
dormant deterministic policy. Observation is off by default; Settings and direct
composition reject the new policy mode, while Vertex remains ineligible for runtime
primary/fallback selection. T13 adds cache admission bound to the request's private
Settings snapshot and best-effort generation/cache-hit evidence. Cache hits do not
report cached token counts as current inference usage; the legacy usage writer
coerces those null counts to zero. No deterministic policy is activated, and paid
comparison and production activation are not included. T14 corrects stream
ownership as described in Appendix AK. The T15 read-only assessment retained
**KEEP_STATIC**: normal request paths do not supply an output-token reservation,
real capacity and quality assessments are absent, and trigger reachability is
unknown. The available evidence does not justify a live comparison. A post-T16 bounded cache-key update distinguishes routing policy, thresholds,
primary availability and Bedrock region. The owner regression passed 99 tests under
`-W error`; independent review approved the scoped initial-selection isolation with
47 focused tests passing under `-W error`, with reduced same-provider independence.
The broader AC17 cache-isolation claim remains unestablished. See
[Appendix AL](lld_apendix.md#appendix-al--post-t16-bounded-cache-key-isolation-2026-11-17).
Prior offline-planning scope remains
historical; implementation evidence is in [Appendix AH](lld_apendix.md#appendix-ah--orq-42-t10-t11-preparatory-implementation),
[Appendix AI](lld_apendix.md#appendix-ai--orq-42-bounded-t12-preparation),
[Appendix AJ](lld_apendix.md#appendix-aj--orq-42-bounded-t13-cache-and-evidence-preparation),
and [Appendix AK](lld_apendix.md#appendix-ak--orq-42-bounded-t14-stream-ownership-2026-11-17).
ORQ-41's campaign result supports only the approved operational workload, not
scientific retrieval quality or general runtime readiness.

The LLM Chat Platform implements the following core capabilities:

### Persistence Foundations

* PostgreSQL connectivity and SQLAlchemy 2.0 async engine/session baseline
* Alembic configured for async migrations with deterministic chain integrity
* Docker Compose environment for development and production

### Data Models

* `conversations` + `messages` table structure with ordered message persistence
* Message role enum (`user|assistant|system`)
* `usage_events` table for best-effort telemetry and cost tracking

### Transactional Chat Write Path

The `/chat` endpoint implements a fully transactional write-path:
* Persists user message
* Invokes provider via `ChatService`
* Persists assistant message
* Persists `UsageEvent`
* All writes execute atomically within a single database transaction

### Traceability and Provider Abstraction

* Request ID propagation end-to-end for trace reconstruction
* `ProviderPort` abstraction with validated Stub, OpenAI, and Bedrock runtime adapters
* Vertex adapter selectable only through the default-off ORQ-43 manual catalog gate; global primary and fallback remain guarded
* `ChatService` orchestration layer with no database coupling
* `/chat` delegates to `ChatService` while preserving transaction semantics

### Signal-Based Routing

* `RoutingContext` captures provider-agnostic MVP signals (message length, estimated tokens, provider availability)
* `HeuristicRoutingPolicy` uses deterministic signal thresholds for model selection
* `routing.decision` events include signal metadata for observability
* Best-effort shadow divergence logging for comparative routing analysis
* `StaticRoutingPolicy` remains the default activation mode
* T12 adds optional `EnvelopeSignals` over the canonical provider preview and a standalone deterministic policy whose default delegates to static routing; application observation is off and Settings/direct composition reject the new mode
* T13 binds cache admission to a private request Settings snapshot and adds best-effort generation and accepted-cache-hit evidence; manual selections use the conservative identity and cache rules in ADR-020. Deterministic routing and global Vertex primary/fallback remain runtime-ineligible

---

## 1. Purpose of this document

This Low Level Design (LLD) documents the **actual implemented V1.1 baseline** of the LLM Chat Platform.

It is intentionally:

* Implementation-driven (not aspirational)
* Consistent with decisions taken under real execution constraints
* Suitable for senior technical review
* Updated incrementally to preserve historical design context

This document evolves with the codebase.

---

## 2. Scope

### In-scope (implemented)

* API service built with FastAPI
* PostgreSQL persistence with SQLAlchemy 2 async
* Alembic migration chain stabilized and reproducible
* DEV/PROD environment split
* Liveness and readiness endpoints
* `/chat` endpoint with transactional persistence semantics
* Streaming SSE on `POST /chat` behind `stream=true`
* Read-only inspection endpoints for conversations and usage events
* Minimal LLMOps telemetry (`usage_events`)
* Provider abstraction with validated stub plus hardened OpenAI and Bedrock adapters
* Config-gated routing seam with static default, signal-based heuristic policy, and best-effort shadow observability

### Out-of-scope (explicit non-goals for the current baseline)

* Full frontend application / SPA / build pipeline
* Background workers / queues
* Authentication, authorization
* Quotas, rate limiting
* Metrics aggregation dashboards
* Additional provider implementations beyond the current validated surface

---

## 3. Architectural goals

* Build a **correct, traceable and evolvable** chat backend
* Separate **runtime** concerns from **operational** responsibilities
* Ensure **database integrity and auditability** from day one
* Avoid premature abstractions while keeping extension points explicit

### 3.1 Runtime architecture

#### Layers

* API layer (FastAPI routers) — request validation, HTTP semantics, streaming SSE
* Domain layer — `ChatService` orchestration and provider contract
* Infrastructure layer — SQLAlchemy async session lifecycle, persistence wiring, and DB models
* Provider layer — validated stub provider plus hardened OpenAI and Bedrock adapters
* Observability layer — HTTP structured logs, provider structured logs, usage telemetry
* Routing signal preparation layer — application-wired extraction of `message_length`, `estimated_tokens`, and `primary_provider_available` before policy evaluation
  * `estimated_tokens` is a best-effort, provider-agnostic proxy used only for routing heuristics
  * it does not represent exact tokenization for OpenAI, Bedrock, or any other provider

#### Request correlation

* Request ID is propagated through middleware and request context
* `/chat` responses include `request_id` for traceability
* Operational analysis and trace reconstruction use `request_id` as the primary correlation key

---

---

## 4. Tech stack

* FastAPI (async)
* PostgreSQL
* Redis (best-effort response cache for non-streaming `/chat`)
* SQLAlchemy 2.0 async
* Alembic
* Docker + Docker Compose

---

## 5. Glossary

* **Write-path**: the set of DB writes performed during a request.
* **Happy path**: a successful request execution.
* **Best-effort logging**: telemetry attempts that must never break the main business path.
* **Chain integrity (Alembic)**: the migration graph resolves deterministically from repo to DB.

---

## 6. Environment separation

### 6.1 Production

* Immutable Docker image
* Application code copied via:

```dockerfile
COPY app /app/app
```

* No bind mounts
* Deterministic runtime

### 6.2 Development

* `docker-compose.dev.yml`
* Bind mount: `./app:/app/app`
* Host UID/GID propagation
* Enables rapid iteration on:

  * ORM models
  * Alembic revisions
  * import paths

### 6.3 Scripts

* `scripts/dev_up.py` — bring up dev overlay
* `scripts/dev_down.py` — bring down dev overlay

---

## 7. Repository structure

Reference structure (may evolve, but invariants remain):

```text
app/
  main.py
  api/
    ops.py
    runtime_ops.py
    routes/
      chat.py
      conversations.py
      usage_events.py
      ui.py
  schemas/
    chat.py
    conversations.py
  core/
    domain/
    providers/
    utils/
    settings.py
  http/
    middleware/
  infra/
    db/
    schemas/
  models/
    conversation.py
    message.py
    usage_event.py
  services/
    conversation_query_service.py
    readiness.py
    trace.py
    usage_events.py
    usage_logger.py
  static/
    chat.html
  scripts/

tests/
  api/
  core/

docs/
  lld_llm_chat_platform_live_doc.md
  lld_apendix.md

---

## 8. Configuration strategy”

### 8.1 Single source of truth

* `settings.database_url` is authoritative
* Both runtime and Alembic resolve DB URL from the same settings

### 8.2 Environment variables (typical)

* APP_ENV: development|production
* LOG_LEVEL: INFO|DEBUG|...
* DATABASE_URL: postgresql+asyncpg://...
* REDIS_HOST, REDIS_PORT, REDIS_DB, REDIS_PASSWORD: Redis (best-effort non-streaming response cache; agent quotas, fail-closed)
* REDIS_SSL: false (default, `redis://`) | true (`rediss://`, certificate and host name verified; startup logs `redis.tls.ready|unavailable`)
* Redis name resolution (`app/infra/redis_resolution.py`): a child process killed at a 3 s deadline from registration, one lookup per host, so a stalled lookup cannot starve the shared resolver threads; each cache read/write is bounded to 1 s. While Redis is unreachable plain chat keeps answering with a significant throughput degradation (about 6% of healthy in the measured load); not full availability. Linux only
* The Redis host name is a child-process argument visible to processes in the same container.
* Agent spend: an unrecorded settlement can leave an excess uncounted; a partially failed Redis script can count it without setting the disable marker. Calls already reserved when the first excess settles can each exceed their reservations. Later reservations remain within the counter's cap. For this settlement and concurrency exposure, billed spend per UTC day is at most the cap times one plus the largest ratio of a call's excess to its reservation; no finite maximum is claimed for that ratio. Counter loss, stale prices and abandoned calls remain separate risks. Provider budget alerts notify and do not limit spend.
* PROVIDER: stub|openai|bedrock
* PRIMARY_PROVIDER: optional primary provider override; takes precedence over `PROVIDER`
* FALLBACK_PROVIDER: optional single-hop fallback provider override; takes precedence over `fallback_provider`
* PROVIDER_TIMEOUT_S: provider execution timeout
* OPENAI_API_KEY: required when PROVIDER=openai
* OPENAI_MODEL: OpenAI model selection
* BEDROCK_REGION: required when PROVIDER=bedrock
* BEDROCK_MODEL: required when PROVIDER=bedrock
* BEDROCK_PROMPT_VERSION: normalized prompt version for Bedrock metadata
* BEDROCK_MAX_ATTEMPTS: Bedrock retry cap
* BEDROCK_BACKOFF_BASE_MS: Bedrock retry base delay
* BEDROCK_BACKOFF_MAX_MS: Bedrock retry max delay
* AWS_ACCESS_KEY_ID / AWS_SECRET_ACCESS_KEY / AWS_SESSION_TOKEN: optional explicit AWS credentials
* STUB_PROVIDER_MODE: ok|error
* STUB_SIMULATED_LATENCY_MS: deterministic stub latency

---

## 9. Database layer

### 9.1 Engine and session

* SQLAlchemy 2.0 async engine
* `AsyncSession` provided via FastAPI dependency injection

### 9.2 Transaction boundaries

* Explicit boundaries using:

```python
async with db.begin():
    ...
```

Design intent:

* Business writes happen as one atomic unit
* Telemetry can be coupled to business writes (happy path)
* Telemetry must decouple on error paths

---

## 10. Data model

### 10.1 conversations

Represents a logical chat session.

Fields:

* `id: UUID (PK)`
* `created_at`
* `updated_at`
* `title` (nullable, `VARCHAR(255)`; written once, at creation, by the deterministic title
  service when `CONVERSATION_TITLE_ENABLED` is on — see §15.11)
* `metadata` (nullable, JSONB)

Semantics:

* Created lazily on first message
* Acts as aggregation root for messages

### 10.2 messages

Represents a message inside a conversation.

Fields:

* `id: UUID (PK)`
* `conversation_id: UUID (FK -> conversations.id)`
* `role: enum(user|assistant|system)`
* `content: text`
* `created_at`

Indexes:

* `(conversation_id, created_at)` for ordered retrieval

Semantic contract:

* `user`: human input
* `assistant`: model output
* `system`: control context

### 10.3 usage_events

Minimal LLMOps telemetry entity.

Fields:

* `id: UUID (PK)`
* `provider: text`
* `model_version: text`
* `prompt_version: text`
* `request_id: UUID (nullable)`
* `conversation_id: UUID (nullable FK)`
* `message_id: UUID (nullable FK)`
* `input_tokens: int (nullable)`
* `output_tokens: int (nullable)`
* `total_tokens: int (nullable)`
* `latency_ms: int (nullable)`
* `status: text` (current: `success|error`; legacy may exist)
* `error_message: text (nullable)`
* `timestamp/created_at: timestamptz`

Indexes (expected / implemented):

* `request_id`
* `(conversation_id, timestamp)`
* `message_id`

Design intent:

* Capture who/what/when/how-long/result
* Foundation for observability and auditability

---

## 11. Alembic migration strategy

### 11.1 Rules

* Migrations are **operational**, never automatic at runtime
* Canonical execution environment is the `api` container

### 11.2 Chain integrity

Invariants:

* Single active head
* Historical branchpoints preserved via no-op revisions
* Merge revisions recorded

Practical consequence:

* All files under `alembic/versions/` must be committed
* Rebuilding images without committed revisions can desynchronize:

  * DB `alembic_version`
  * repository migration graph

### 11.3 Canonical commands

```bash
docker compose exec -T -w /app/app api alembic current
```

```bash
docker compose exec -T -w /app/app api alembic heads
```

```bash
docker compose exec -T -w /app/app api alembic upgrade head
```

---

## 12. API layer

### 12.1 Application entrypoint

* `app/main.py` defines:

  * logging configuration
  * FastAPI instance
  * router inclusion

### 12.2 Routers

* `/health` (legacy process-level liveness)
* `/healthz` (liveness)
* `/readyz` (readiness)
* `/ops/health` (operations surface)
* `/chat` (core write path; non-stream JSON by default, SSE when `stream=true`)
* `/conversations`
* `/conversations/{conversation_id}`
* `/usage-events`

Routers are:

* included explicitly in `main.py`
* prefixed at inclusion time where applicable
* kept thin, with orchestration and query logic delegated to domain/services layers

---

## 13. Schemas (Pydantic)

### 13.1 ChatRequest

Fields:

* `conversation_id: UUID | None`
* `message: str` (required)
* `stream: bool = False`

Validation policy:

* `message` is required
* extra fields are rejected (strict)
* non-stream mode remains the default behavior

### 13.2 ChatResponse

Fields:

* `request_id: UUID`
* `conversation_id: UUID`
* `user_message_id: UUID | None`
* `assistant_message_id: UUID | None`
* `assistant_content: str | None`
* `status: success|error`
* `error_message: str | None`

---

## 14. `/health` endpoint

### 14.1 Contract

`GET /health`

* Confirms process is alive
* Preserved as a lightweight legacy health surface

Additional operational endpoints are also implemented:

* `GET /healthz` — liveness probe
* `GET /readyz` — readiness probe with best-effort dependency checks
* `GET /ops/health` — operations-oriented health surface

Dependency readiness is not enforced at API startup.
Runtime checks remain explicit and read-only.

---

## ORQ-43 — global manual catalog

`GET /models` returns enabled catalog entries with `id`, `display_name`, and
`description`. The optional `model_id` in `POST /chat` selects an enabled
server-owned entry for that message; null or omission retains configured
routing. Unknown, disabled and malformed IDs fail with 422 before chat database,
RAG, memory, cache or provider work and before SSE headers. Startup validates a
single immutable catalog/settings generation; the catalog defaults to empty.

Manual selection binds tenant, entry, settings and output cap to the request,
uses one Bedrock or Vertex adapter without cross-provider fallback, and bypasses
response cache. Vertex is available only through an enabled catalog entry and
its default-off gate; global primary/fallback guards remain. ADC is lazy.
Evidence reports known tokens but leaves manual final identity and cost unknown
without a trusted mapping. This is implementation coverage, not model
eligibility or authorization for paid or live inference. See
[ADR-020](adr/020-global-manual-model-catalog.md) and Appendix AO.

## 15. `/chat` endpoint

### 15.1 Responsibilities

Non-stream mode (`stream=false`, default):

* Generate `request_id`
* Create or validate `Conversation`
* Persist user message
* Execute model logic via `ChatService`
* Persist assistant message
* Persist `UsageEvent`
* Return JSON response

Streaming mode (`stream=true`):

* Generate `request_id`
* Resolve or allocate `conversation_id`
* Stream provider output through SSE
* Accumulate assistant content in memory
* Persist conversation + messages + usage after provider completion
* Emit final SSE completion event

In both modes, `/chat` remains the only authoritative write-path.

### 15.2 Execution order (non-stream)

1. Start timer
2. Generate `request_id`
3. `async with db.begin()`
4. Resolve conversation
5. Insert `Message(role=user)`; flush
6. Execute model via `ChatService.run(...)`
7. Insert `Message(role=assistant)`; flush
8. Insert `UsageEvent` (FKs valid)
9. Commit transaction
10. Return JSON response

### 15.3 Use of `flush()`

`flush()` is used to ensure:

* primary keys are materialized
* FK constraints can be satisfied
* ordering is deterministic

Important:

* `flush()` does not commit
* commit occurs when transaction ends successfully

### 15.4 Error handling policy

On unexpected exceptions in non-stream mode:

* enforce rollback
* record best-effort error `UsageEvent` without FKs
* re-raise exception or return sanitized error semantics, depending on boundary

Rationale:

* avoids “error while logging the error”
* decouples observability from business data success
* preserves business-data atomicity even when provider execution fails



#### Input guardrails and execution boundaries

The `/chat` write-path enforces **early guardrails** and **explicit execution boundaries**
to protect both persistence integrity and provider isolation.

**Input-level guardrails (A2):**

- Blank or whitespace-only messages are rejected at schema validation level
- Maximum message length is enforced at schema level (`MAX_MESSAGE_CHARS`)
- Requests exceeding maximum payload size are rejected by HTTP middleware
  (`RequestSizeLimitMiddleware`) *before* reaching application logic

These checks ensure that invalid or abusive input never enters:
- the database transaction
- the provider execution boundary

**Execution-level guardrails (A3):**

- Provider execution is wrapped by `ChatService` with an explicit timeout
- Provider failures are normalized into domain errors:
  - `ProviderTimeoutError`
  - `ProviderExecutionError`
- Provider internals and raw exceptions are never leaked across the service boundary

Design rationale:

- Guardrails fail fast and deterministically
- Business transactions remain atomic
- Telemetry must never break the main execution path
- Provider instability cannot corrupt persistence state


### 15.5 Stub provider semantics

* Deterministic response behavior for non-stream execution
* Deterministic streaming behavior for `stream=true`
* Configurable simulated latency
* Configurable deterministic error mode
* No external LLM calls
* Token accounting may be absent or synthetic depending on test scenario

The stub exists to validate persistence, telemetry, provider contracts, and streaming semantics before relying on external providers.

### 15.6 Update — ChatService integration and provider boundary

`/chat` delegates provider execution to `ChatService`.

Rules:

* `ChatService` has no database access
* `ChatService` has no transaction control
* `ChatService` normalizes provider failures into domain-level errors
* success-path `UsageEvent` fields are derived from `ProviderResult`
* error-path telemetry remains best-effort and may omit foreign keys

This preserves a clean execution boundary between:

* HTTP layer
* transactional persistence
* provider orchestration


### 15.7 Streaming mode

Streaming is opt-in via `stream=true`.

When enabled, `POST /chat` returns `Content-Type: text/event-stream` and emits:

* `event: token`
  * `data: <string chunk>`
* `event: done`
  * `data: <json>`
* `event: error`
  * `data: <json>`

#### Execution order (stream=true)

1. Resolve `request_id`
2. Resolve or allocate `conversation_id`
3. Start SSE response
4. Execute provider streaming via `ChatService.stream_chat(...)`
5. The provider returns `ProviderStreamSession`
6. Emit `token` events from `ProviderStreamSession.chunks` as chunks arrive
7. Accumulate assistant content in memory
8. After provider completion, call `ProviderStreamSession.get_final_result()`
9. Open a single DB transaction
10. Create or validate conversation
11. Persist user message
12. Persist assistant message using the full accumulated content
13. Persist `UsageEvent` best-effort
14. Emit `done`
15. End stream

#### Persistence semantics

Streaming provider execution happens outside the database transaction.

The final persistence phase still uses a single DB transaction for:

* conversation
* user message
* assistant message
* usage event (best-effort)

This preserves atomicity for database writes while avoiding long-lived transactions during streaming.

`ProviderStreamSession` exposes:

* `chunks: AsyncIterator[str]`
* `get_final_result() -> ProviderStreamResult`

`ProviderStreamResult` contains:

* `content`
* `provider_result`

`ProviderResult` is authoritative for streaming telemetry and metadata:

* `input_tokens`
* `output_tokens`
* `total_tokens`
* `model_version`
* `prompt_version`
* `latency_ms`

Downstream layers do not reconstruct these values.

#### Streaming failure handling

`ChatService.stream_chat(...)` must not swallow provider exceptions.

Streaming fallback is only valid when a provider does not implement `stream()`.
If a provider exposes streaming, `ProviderStreamSession` is authoritative and provider errors must propagate through the streaming path instead of falling back to non-stream execution.
Provider-to-provider fallback is allowed only before the first emitted token.
Once any stream chunk has been emitted, fallback is no longer allowed and the stream must terminate with error.

Streaming chunk size is not guaranteed and depends on upstream provider emission behavior.

#### Stream ownership and cleanup

The resilience layer owns the acquired primary or fallback session and its
driver; the service wraps the acquired iterator, and the route closes it on
stream finalization or disconnect. Explicit close works before the first pull,
wakes pending pulls, and prevents later pulls. Repeated or concurrent close
shares cleanup. Cancellation does not initiate fallback, and final-result waiters
are not given a fabricated success. The service delegates final-result isolation
to the upstream provider; it cannot guarantee isolation for a provider that does
not protect its own shared result.

The OpenAI and Bedrock adapters own their acquired response streams and consumer
tasks. Injected clients remain shared. The route waits up to one second for
shielded cleanup and retains and observes the task if cleanup remains pending or
the route is cancelled again. Cleanup errors do not replace the original error
or cancellation. A stalled upstream close can remain pending until it cooperates;
an SDK call or worker thread already running can outlive asyncio cancellation.
Late Bedrock acquisition is cleaned up after the call returns. None of this
proves that remote generation has stopped. The current T14 implementation has
hermetic regression evidence; independent implementation review passed with
reduced same-provider independence.

#### Important tradeoff

The client may receive streamed tokens before the final DB transaction commits.

If final persistence fails:

* the stream emits `event: error`
* no conversation/messages are committed

#### Fallback semantics

`ChatService.stream_chat(...)` supports defensive fallback behavior only for providers that do not implement streaming.

### 15.8 RAG generation augmentation (ORQ-25)

Chat RAG is controlled exclusively by `CHAT_RAG_AUGMENTATION_ENABLED` and is disabled by default.
It is independent from `RAG_ENABLED` (corpus operations) and `RETRIEVAL_PIPELINE_ENABLED` (the
read-only `POST /rag/retrieve` endpoint). Enabling chat augmentation requires `DATABASE_URL_APP`
so retrieval uses the unprivileged role and existing corpus RLS policy.

Before either the non-stream business transaction or the streaming provider session begins, the
request dependency:

1. opens a short-lived RAG session;
2. builds and executes the existing `RetrievalPipeline` under a whole-operation timeout;
3. ranks and bounds source content by source count, per-source characters, and total characters;
4. rolls back any auto-begun read transaction and closes the RAG session; and
5. passes the normalized envelope to `ChatService` through `ProviderInput.metadata`.

Any construction, embedding, vector-store, rewrite, evaluator, or timeout failure produces an
empty context and normal generation continues. The degradation log contains identifiers and an
exception class only, never query or chunk content. Retrieval is therefore complete before any
SSE token can be emitted and cannot change the established fallback boundary.

OpenAI, Bedrock, and Stub consume the same validated metadata through a shared prompt formatter.
Retrieved content is marked as untrusted evidence and is never treated as instructions. The model
is asked for answer-only output with best-effort `[S#]` markers; no visible `<think>` scratchpad is
requested.

Successful non-stream responses and SSE `done` payloads expose a `sources` array containing only
`citation`, `document_id`, `chunk_id`, and `rank`. Chunk content is not returned or logged. The
current Redis response cache is bypassed for every request while chat RAG is enabled, including
degraded and no-result executions, because its key has no corpus/source identity.

### 15.9 Conversation history (ORQ-38 substrate / ORQ-37 rollout)

`CONVERSATION_HISTORY_ENABLED` is `false` by default and independently controls
whether `/chat` loads prior messages for the supplied conversation. The tenant-scoped
read uses the separate operational role configured by `DATABASE_URL_OPS`; failures
degrade to empty history. `ConversationHistoryAssembler` bounds the prior-message
window to 20 messages and 12,000 characters, before the current user message. The
combined added-context budget is enforced separately. This message-based history
channel is independent of document RAG (`CHAT_RAG_AUGMENTATION_ENABLED`) and the
E-BM25 memory channel (`EBM25_ENABLED`).

Prior messages are supplied before the current message on both streaming and
non-streaming `/chat` paths. Because the Redis key fingerprints the assembled message
list, this bounded history is represented in the key. The key also includes bounded
configuration fields described in the cache isolation addendum. The cache is bypassed
when document RAG or E-BM25 augmentation is enabled.

Deployed state (ORQ-46, 2026-12-05): history is enabled in the deployed backend, read through
the `chat_ops` role (SELECT on `conversations` and `messages`, `CONNECTION LIMIT 5`) with the
connection string in a managed secret. The serving revision is capped at one instance. Tenant
isolation rests on the ownership check and tenant predicate, without RLS, and the tenant header
is not authenticated. Recall was verified with one capped model only. Evidence and rollback:
appendix AR.3 and `README.md`, "Conversation history".

### 15.10 Lightweight chat feedback (ORQ-25)

`PUT /chat/messages/{message_id}/feedback` accepts `rating: "up" | "down"` and updates nullable
`feedback` and `feedback_updated_at` fields on the existing successful `UsageEvent` linked to an
assistant message. The query joins through `Message.tenant_id`; missing, invalid, error-event, and
cross-tenant targets all return the same `404`. Historical ambiguity returns `409`. Repeating the
same rating leaves its timestamp unchanged, while changing it advances the timestamp.

The endpoint remains under the literal `/chat` write surface and never inserts or modifies a
Conversation or Message. It preserves UsageEvent cardinality, status, token, cost, and trace
semantics. CORS explicitly permits `PUT` for browser clients.

### 15.11 Conversation title (ORQ-44 Stage A)

When `CONVERSATION_TITLE_ENABLED` is `true` (default `false`), the `/chat` route builds the new
`Conversation` with the title returned by `fallback_title()`
(`app/core/domain/conversation_title.py`, standard library only). It is a pure function of the
first user message and `CONVERSATION_TITLE_MAX_CHARS` (default 60, valid range 20 to 255,
validated at startup by the same module): NFC normalization, line breaks and tab to spaces,
control and format characters dropped, Markdown formatting characters removed, whitespace
collapsed, quotation marks stripped from both ends, then a cut at the last space within
`limit - 1` code points with a trailing `…`. An input with nothing printable left becomes
`New conversation`.

The title is assigned where each path already constructs the `Conversation`: inside the existing
`db.begin()` of the non-streaming path, and in the persistence transaction of the streaming path,
which runs after the provider stream has closed and before `done`. No second transaction, task,
executor, provider call or endpoint is involved, so the title is atomic with the conversation: a
failure that rolls the turn back leaves no conversation and no title. Existing conversations are
not retitled or backfilled, and continuing a conversation never touches `title`. SSE events and
payloads, cache behavior and tenant scoping are unchanged, and the read endpoints (§21.3) return
`title` additively. A model-generated title is the separate Stage C behavior of §15.12 and is not
part of this one.

### 15.12 Conversation title upgrade (ORQ-44 Stage C)

After the business transaction of a request that creates a conversation has committed, and only
then, `/chat` makes one best-effort attempt to replace the deterministic title with one generated by
the Task Model (`conversation_title_upgrade.py`; the routes call a single function and name no
provider). In streaming the step runs in the generator's `finally` after the request-metrics write,
so `done` has already been delivered and nothing is emitted after it; in non-streaming it runs at
the end of the existing `finally`, before the response is returned. A disconnect during the step in
streaming cancels it (the fallback stays); in non-streaming a disconnect does not cancel the
handler, so the deadline is the only bound.

**Eligibility.** Capability (`supported_roles` contains `task`), enablement (`enabled`, the
allowlist and the provider gates) and eligibility (the `title_contract` stamp on the catalog entry
equals the SHA-256 of the contract computed in `conversation_title_contract.py`) are three
separate checks resolved once at startup (`title_model_factory.py`); a failure leaves only the
deterministic title, with one log line carrying a fixed reason. The contract covers provider,
model, location, the adapter's request profile (`converse;standard-tier;text-only`, pinned by the
payload test), generate-only, prompt id and SHA-256 (v5), strategy S1, extract length, output cap
and temperature, so a different value of any of them, lower or higher, invalidates the stamp.

**Execution.** One `runtime_client` is built at startup through the adapter's own construction and
shared; the provider coroutine runs in a private event loop inside a thread of a dedicated
executor limited by `TASK_MODEL_MAX_INFLIGHT`. The provider is built through
`build_manual_provider_resolver` with a settings copy that sets one adapter attempt and the title
provider timeout. One slot stands for the executor job and the database task and is released only
when both finished. The write is its own task, so a cancelled request cannot interrupt the session
clean-up: `UPDATE conversations SET title = :title, updated_at = updated_at WHERE id AND tenant_id
AND title = :fallback` on the primary sessionmaker (seam `app.state.title_sessionmaker`), with
the remaining deadline as pool-checkout bound and PostgreSQL `statement_timeout`. Conversations
have no row-level security: the tenant predicate is the control. One deadline (3.0 s; the provider
wait is at most 2.0 s) covers the call, the write and the usage record; after it the step waits
at most one more second for its database task.

**Telemetry.** Each attempted call is a best-effort `UsageEvent` written only while admission is open (after a cancellation or the deadline it is not written and the loss is counted in `usage_lost`; a call cancelled in flight is counted the same way, with no estimated tokens or cost) (`prompt_version`
`conversation-title-v1`, its own request id, no message id) holding only provider, model version,
status, latency, token counts and a fixed error kind. No code path logs or stores provider text,
extracts, prompts or titles beyond the title itself.

---

## 16. Observed failure modes (and resolutions)

### 16.1 Missing `/chat` in OpenAPI

Cause:

* router import/inclusion inconsistencies

Resolution:

* single authoritative router file
* explicit inclusion in `main.py`

### 16.2 Import-time crash in Docker

Cause:

* stale imports pointing to non-existent modules

Resolution:

* removed ambiguous paths
* enforced explicit `app.api.routes.chat`

### 16.3 FK violations when logging usage events

Cause:

* usage logging attempted with conversation_id that did not exist (rolled back / not created)

Resolution:

* usage event on success inside the same transaction
* error usage events without FKs

### 16.4 Indentation/syntax errors halting container

Cause:

* indentation error after `except` statement

Resolution:

* strict formatting and container log verification

---

## 17. Operational workflows

### 17.1 Standard bring-up

```bash
cp .env.example .env
docker compose up -d
```

### 17.2 DEV bring-up (bind mounts)

```bash
./scripts/dev_up.py
```

### 17.3 Verify migrations

```bash
docker compose exec -T -w /app/app api alembic current
```

```bash
docker compose exec -T -w /app/app api alembic heads
```

### 17.4 Verify chat write path

```bash
curl -s -X POST http://localhost:8001/chat \
  -H "Content-Type: application/json" \
  -d '{"message":"hola"}' | jq
```

DB verification:

```bash
docker compose exec -T postgres psql -U llmchat -d llmchat -c \
"select role, count(*) from messages group by role order by role;"
```

```bash
docker compose exec -T postgres psql -U llmchat -d llmchat -c \
"select provider, status, conversation_id, message_id, timestamp from usage_events order by timestamp desc limit 5;"
```

### 17.5 Minimal CI validation baseline

GitHub Actions workflow:

* `.github/workflows/ci.yml`

Narrowed deterministic pytest baseline:

```bash
python -m pytest -q \
  tests/core \
  tests/api/test_health_readyz.py \
  tests/api/test_request_ids.py \
  tests/api/test_request_size_limit.py \
  tests/api/test_structured_logging.py
```

Default Docker build validation:

```bash
docker build -t llm-chat-platform:ci .
```

---

## 18. Current guarantees

### 18.1 Observability

#### HTTP structured logging

* One JSON log line is emitted per HTTP request
* Mandatory fields include: `request_id`, `path`, `method`, `status`, `latency_ms`, `app_env`
* Request and response bodies are not logged
* Logs are emitted to stdout

#### Provider structured logging

* The provider layer emits structured lifecycle events
* Typical events include:
  * `provider.request`
  * `provider.retry`
  * `provider.response`
  * `provider.error`
  * `provider.total`
  * `provider.fallback`
  * `provider.final`
* Logged metadata is intentionally safe and excludes user content, prompt payloads, raw provider responses, and secrets
* Adapter-local lifecycle logs remain confined to concrete provider adapters
* `ResilientProvider` emits the cross-provider operational summary via `provider.fallback` and `provider.final`
* In streaming mode, `first_token_emitted` is included only in the final cross-provider summary when relevant

#### Traceability

* `request_id` is propagated end-to-end
* `/chat` execution can be reconstructed deterministically from persisted business data and telemetry
* Trace reconstruction remains read-only and does not modify runtime semantics

#### Request protection

* Middleware-level request size limits protect the API process from oversized payloads
* Guardrail failures are explicit and test-validated

#### Offline analytics

* Persisted `usage_events` support read-only offline export and aggregation
* Cost estimation remains provider-agnostic and decoupled from runtime execution

### 18.1 Current guarantees

* `/chat` remains the only authoritative write-path
* Non-stream mode persists business data inside one transaction
* Stream mode persists business data only after provider completion
* Successful non-stream requests produce:

  * `Conversation`
  * `Message(user)`
  * `Message(assistant)`
  * `UsageEvent` with FK references

* Successful stream requests produce the same persisted entities after streaming completes
* Failure does not corrupt database integrity
* Failure does not block telemetry capture (best-effort)
* Provider failures are normalized at the domain boundary
* Request/response observability remains non-invasive
* Alembic chain remains reproducible

---

## 19. Next evolution steps

* Harden provider configuration through centralized settings
* Reduce provider-specific environment parsing in factory code
* Improve streaming telemetry consistency
* Consider richer SSE completion payloads
* Introduce auth, quotas, and rate limiting in future controlled phases
* Expand operational documentation without changing core invariants

---

## 20. Appendix

### 20.1 Design discipline

* Keep runtime behavior deterministic
* Keep migrations explicit
* Keep traceability mandatory
* Keep changes incremental and reviewable

### 20.1 Tests (async-first)

#### Canonical green command

`docker compose -f docker-compose.dev.yml run --rm -e PROVIDER=stub api python -m pytest -q`

#### Test stack

* `httpx.AsyncClient`
* `ASGITransport`
* `LifespanManager` to ensure startup and shutdown hooks execute

#### Coverage targets (current)

* `/chat` non-stream regression
* Streaming SSE smoke test (`token` + `done`)
* Non-streaming `/chat` cache hit, miss, bypass, and graceful Redis failure behavior
* Conversations read endpoints
* Health and readiness endpoints
* Request ID propagation
* Request size limit enforcement
* Structured logging behavior
* Telemetry best-effort behavior under failure

#### Intent

The test suite validates runtime invariants without weakening the architecture-first boundary between:

* HTTP layer
* provider orchestration
* persistence
* observability



---

## 21. Read-path, Auditing, and End-to-End Traceability

### 21.1 Objective

Enable full read access, auditing, and end-to-end traceability of the system, while keeping the write-path (`POST /chat`) **fully intact** and without modifying Alembic migrations or base models.

### 21.2 Reaffirmed Invariants

* `/chat` remains a single atomic transaction
* Alembic migrations are not modified
* No tables are recreated
* Telemetry rules:

  * success → `UsageEvent` with foreign keys (`conversation_id`, `message_id`)
  * error → `UsageEvent` best-effort (foreign keys optional)
* DEV / PROD split remains intact

### 21.3 Read-path — Conversations

Implemented and validated endpoints:

* `GET /conversations`

  * pagination (`limit`, `offset`)
  * ordered by `created_at`
  * returns metadata only (no messages)
  * includes the nullable `title` as its last key (ORQ-44, §15.11)

* `GET /conversations/{id}`

  * returns 404 if not found
  * loads conversation and associated messages
  * deterministic ordering (`sequence ASC`)
  * includes the nullable `title` as its last key (ORQ-44, §15.11)

### 21.4 Read-path — Usage Events (Auditing)

* `GET /usage-events`
* Functional filters:

  * `from` / `to` (ISO datetime)
  * `provider`
  * `model_version`
  * `request_id`
  * `conversation_id`
  * `status`
* Pagination (`limit`, `offset`)
* Deterministic ordering (`timestamp desc`, `id desc`)
* `timestamp` is the canonical temporal field (not `created_at`)

### 21.5 End-to-End Traceability (D1)

A complete execution reconstruction was implemented **without introducing new endpoints**, using an internal script / service.

Given a `request_id`:

* All related `UsageEvent` records are retrieved
* A `primary_event` is selected (preference: `success`)
* `conversation_id` is resolved
* Associated messages are reconstructed (`user` → `assistant`)
* Coherence is verified across:

  * input
  * output
  * provider
  * model_version
  * prompt_version

Results:

* Successful reconstruction even in edge cases (identical timestamps)
* Explicit coherence checks
* Warnings only in best-effort scenarios

### 21.6 Closing Status

* Conversations are readable and fully reconstructible
* UsageEvents are queryable and auditable
* End-to-end traceability is defensible
* Development infrastructure is robust
* Write-path remains 100% untouched

---

**Document reflects the stable V1.1 baseline implementation.**


---

## 22. Provider Abstraction & DB-agnostic Orchestration

### 22.1 Objective

Introduce a provider abstraction layer and an orchestration service that remain fully decoupled from:

- FastAPI / HTTP concerns
- SQLAlchemy / database persistence
- Alembic migration chain

This prepares the system for real LLM provider integration without contaminating the transactional write-path (`POST /chat`).

### 22.2 ProviderPort contract (async-first)

A provider is modeled as an async-first port:

- `ProviderPort.generate(input: ProviderInput) -> ProviderResult`
- `ProviderPort.stream(input: ProviderInput) -> ProviderStreamSession`

**ProviderInput (domain-only)**

- `request_id` (UUID): correlation id, propagated end-to-end
- `messages`: domain `ChatMessage[]` (provider-agnostic)
- optional runtime hints: `temperature`, `max_tokens`, `metadata`

**ProviderResult (domain-only)**

- `content` (generated text)
- required metadata: `provider`, `model_version`, `prompt_version`
- optional metrics: `input_tokens`, `output_tokens`, `total_tokens`, `latency_ms`
- optional `raw` payload for local debugging (not persisted by default)

**Non-goals**

- ProviderResult intentionally does **not** carry DB foreign keys (`conversation_id`, `message_id`)
- `status` is not a provider concern; it is a write-path concern and is determined by request execution outcome

Rationale: preserve best-effort telemetry rules and keep observability decoupled from business-data success.

### 22.3 StubProvider (deterministic, no IO)

A deterministic stub provider is implemented to validate the contract before integrating real providers:

- deterministic output derived from `request_id` + last input message
- configurable simulated latency
- configurable deterministic error mode
- deterministic streaming support
- no external IO and no persistent side effects

This makes success, failure, and streaming paths fully reproducible.

### 22.4 ChatService (pure orchestration)

`ChatService` orchestrates:

- input messages → provider invocation → assistant output message
- optional provider streaming via `ProviderStreamSession` → incremental chunk emission to the API layer and authoritative final result retrieval

Rules:

- no database access
- no transaction management
- no FastAPI/HTTP semantics

The service returns a `ChatServiceResult` containing:

- `request_id`
- `assistant_message` (domain message to be persisted later by `/chat`)
- `provider_result` (metadata/metrics used later for `UsageEvent` emission)

This service is integrated into `/chat`.

**Execution boundary guarantees:**

- `ChatService` is the exclusive execution boundary for providers
- All provider calls are:
  - time-bounded
  - exception-normalized
  - isolated from persistence concerns

`ChatService` guarantees that:

- successful execution returns a valid `ChatServiceResult`
- timeouts raise normalized provider timeout errors
- provider failures raise normalized execution errors
- raw provider exceptions never cross the boundary
- streaming mode may fall back defensively when a provider does not expose valid streaming behavior

This allows `/chat` to reason only in terms of:

- success vs error
- rollback vs commit
- telemetry emission strategy
- non-stream JSON vs streaming SSE response mode


### 22.5 Evidence (runners and tests)

Reproducibility artifacts include:

- `app/scripts/run_stub_chat.py` (ok path + error path)
- `app/scripts/run_stub_determinism.py` (determinism + sensitivity checks)
- contract tests (no DB):
  - `app/tests/core/test_stub_provider_contract.py`
  - `app/tests/core/test_chat_service_contract.py`

Later validated integration evidence includes:

- `/chat` success and rollback smoke runners
- request ID propagation tests
- readiness tests
- streaming smoke test:
  - `tests/api/test_chat_streaming.py`


---

## Addendum — Operational Hardening & Evidence

Operational robustness and reproducibility have been strengthened
without modifying architectural invariants or public contracts.

### Scope

The following guarantees were reinforced:

* `/chat` remains the single transactional write-path
* No database schema or Alembic changes were introduced
* Provider abstraction and DB-agnostic boundaries remain unchanged

### Changes

* Internal diagnostic logging added at provider boundaries
  * Full exception traces are logged internally
  * Client-facing responses remain sanitized
* Best-effort telemetry hardened
  * Telemetry failures never break the `/chat` request
  * Defensive clamping applied to latency and token metrics
* Request guardrails extended
  * Payload size limits enforced at middleware level
  * Explicit `413 Payload Too Large` behavior validated via tests

### Evidence

Reproducible evidence and verification commands are documented in
`lld_apendix.md`, including:

* Provider timeout and execution error logging
* Telemetry best-effort behavior under failure
* Request size limit enforcement

## Addendum — Structured JSON Logging

### Scope

Add minimal, enterprise-ready structured logging to improve observability, without changing
runtime semantics or transactional guarantees.

### Changes

* Added ASGI middleware emitting one JSON log line per HTTP request to stdout
* Mandatory fields: `request_id`, `path`, `method`, `status`, `latency_ms`, `app_env`
* No request/response bodies are logged
* Correlation uses `request_id` (state/header) or generates a UUID for logging only

### Evidence

Reproducible commands and expected output shape are documented in `lld_apendix.md`
(Appendix L).

## Addendum — Offline Cost Analytics Pipeline

### Scope

Introduce an offline, read-only analytics layer over persisted `usage_events`
to enable cost exploration without modifying runtime semantics.

### Changes

* Added `scripts/export_usage_events.py`
  - Read-only export of `usage_events` to JSONL
  - No write operations
* Added `scripts/run_cost_report.py`
  - Offline aggregation using `estimate_cost`
  - No database access
* Outputs written under `/app/app/reports/` (gitignored)
* No migrations introduced
* No changes to `/chat` write-path semantics

### Notes

* DB column name is `timestamp` (verified via `\d+ usage_events`)
* Export layer maps DB `timestamp` → JSON field `timestamp`
* Pipeline is deterministic and reproducible

### Evidence

Reproducible commands and expected output are documented in
`lld_apendix.md` (Appendix M).


## Addendum — Provider Hardening (Resilience & Structured Logging)

### Scope

Resilience mechanisms and structured observability have been integrated
into the real OpenAI provider implementation, without modifying:

/chat transactional semantics

database schema

Alembic migration chain

ProviderPort contract surface

The changes are strictly confined to the provider adapter layer.

Retry & Backoff Policy

The OpenAI provider now executes through retry_async(...)
with a configurable RetryPolicy.

Configurable parameters (via OpenAIProviderConfig):

max_attempts

backoff_base_ms

backoff_max_ms

Retry is applied only for transient failures:

ProviderErrorKind.rate_limit

ProviderErrorKind.upstream

ProviderErrorKind.timeout

Non-retryable errors:

ProviderErrorKind.auth

ProviderErrorKind.unknown

other 4xx client errors

This ensures controlled retry behavior without infinite loops
or hidden implicit retries.

Error Normalization Boundary

All transport and HTTP errors are normalized into ProviderError
before crossing the provider boundary.

Mapping guarantees:

Condition	ProviderErrorKind
401 / 403	auth
429	rate_limit
5xx	upstream
TimeoutException	timeout
Network errors	upstream
other	unknown

Raw HTTP payloads, provider-specific exceptions,
and API keys are never propagated upstream.

This preserves a stable domain-level error contract.

Structured Provider Logging

The OpenAI provider emits structured operational logs
for resilience diagnostics and traceability.

Emitted events:

provider.request

provider.retry

provider.response

provider.error

provider.total

Safe metadata included:

provider

model

request_id

messages_count

attempt

max_attempts

status_code

latency_ms

error_kind

retryable

Explicitly NOT logged:

user message content

prompt payload

raw provider responses

API keys

Design intent:

Enable production-grade observability

Maintain strict data safety guarantees

Avoid logging sensitive content

### Architectural Impact

The provider layer evolution has completed with the following progression:

* Foundation → abstraction introduced
* Hardening → operational guardrails added
* Resilience → resilience mechanisms + structured logging integrated

The Provider layer now acts as a hardened isolation boundary
between external LLM APIs and core application logic.

## Addendum — Streaming SSE & Minimal UI

### Scope

Opt-in SSE streaming on `POST /chat` and a minimal static demo UI have been implemented,
without modifying database schema, Alembic migrations, or the default non-stream JSON contract.

### Changes

* `POST /chat` now supports `stream=true`
* Streaming emits SSE events:
  * `token`
  * `done`
  * `error`
* Streaming provider execution occurs outside the DB transaction
* Final persistence happens in a single DB transaction after provider completion
* Minimal demo UI added at `GET /ui`
* Streaming smoke test added

### Preserved invariants

* `/chat` remains the only write-path
* Non-stream mode preserves single-transaction semantics
* Streaming does not require schema changes
* Provider orchestration remains DB-agnostic
* Observability remains non-invasive

## Addendum — Bedrock as Second Real Provider

### Scope

Provider extensibility has been validated by introducing AWS Bedrock through the existing provider abstraction,
without modifying the database schema, `ChatService` contract, or `/chat` request/response schemas.

### Changes

* `PROVIDER=bedrock` is wired through `build_provider(...)`
* `BedrockProvider.generate(...)` returns normalized `ProviderResult`
* `BedrockProvider.stream(...)` returns `ProviderStreamSession`
* Bedrock usage is normalized into `input_tokens`, `output_tokens`, `total_tokens`
* `model_version` is derived from configured `BEDROCK_MODEL`
* `prompt_version` is derived from configured `BEDROCK_PROMPT_VERSION`
* Bedrock errors are normalized into existing `ProviderErrorKind` values
* Structured provider logging remains safe and provider-local

### Preserved invariants

* No provider-specific logic leaked into domain or route layers
* Streaming persistence still occurs after provider completion in one DB transaction
* `/chat` and `UsageEvent` contracts remain unchanged
* Retry behavior remains adapter-local and constrained to retryable provider failures

## Addendum — Minimal Provider Resilience Layer

### Scope

Provider execution has been hardened with a minimal resilience layer, without changing the database schema,
`/chat` contract, `ChatService` abstraction, or streaming persistence semantics.

### Changes

* Retry remains provider-local and is applied only to transient normalized failures
* A minimal `ProviderPort` wrapper adds single-hop fallback between configured providers
* Primary/fallback selection is configuration-driven through `PRIMARY_PROVIDER` / `FALLBACK_PROVIDER`
* `PRIMARY_PROVIDER` takes precedence over `provider`
* `FALLBACK_PROVIDER` takes precedence over `fallback_provider`
* Streaming fallback is allowed only before the first emitted token
* No fallback occurs after partial stream emission; the stream propagates an error instead

### Preserved invariants

* `ChatService` remains provider-agnostic
* Provider-specific resilience logic remains outside routes and domain orchestration
* Persistence remains single-write only after provider completion in stream mode
* No new provider error kinds were introduced

### Validation

Focused tests cover:

* retry behavior for transient provider failures
* fallback after retryable failure exhaustion
* no fallback for non-retryable failures
* fallback before first stream token only
* terminal error propagation after partial stream emission
* configuration precedence for primary/fallback selection

## Addendum — Provider Observability Hardening

### Scope

Provider observability has been hardened with a minimal additive scope, without changing database schema,
`/chat`, `ChatService`, route behavior, retry semantics, or functional behavior.

### Changes

* Structured retry/fallback observability was extended in the provider layer
* `ResilientProvider` now emits:
  * `provider.fallback`
  * `provider.final`
* Cross-provider summaries may include:
  * `fallback_used`
  * `fallback_from`
  * `fallback_to`
  * `final_provider`
  * `attempts_used`
  * `failure_kind`
  * `request_id` when already available
  * `first_token_emitted` only in the final streaming summary
* OpenAI and Bedrock adapter logs were enriched additively with `failure_kind`, `attempts_used`, `final_provider`, and `fallback_used=false` in adapter-local totals
* Bedrock inline streaming now emits `provider.stream.complete` and `provider.stream.error` for parity with the main streaming path

### Preserved invariants

* Adapter-local lifecycle logs remain adapter-local
* `provider.final` is the only cross-provider operational summary
* Streaming fallback remains allowed only before the first emitted token
* No provider-specific logic moved into `ChatService` or routes

### Validation

Validation covered:

* resilient provider observability
* OpenAI provider logging
* Bedrock provider logging

## Addendum — Read Endpoint Test Reliability Hardening

The `tests/api/test_conversations_read_endpoints.py` test has been stabilized with a minimal test-local change:

* Scope is limited to that test module
* Test-local stubbing at the `ConversationQueryService` boundary removed the environment-coupled DB/DNS dependency from the test
* No production code, route, domain, DB schema, provider, or streaming behavior changed
* `./.venv/bin/pytest -q tests/api/test_conversations_read_endpoints.py` passed
* `./.venv/bin/pytest -q tests/api` was attempted, but did not complete within the observed timeout window

## Addendum — Minimal CI Baseline

A minimal GitHub Actions CI baseline has been added through `.github/workflows/ci.yml`:

* Scope is limited to repository automation only
* A single `validate` job runs on push and pull request events
* CI installs `app/requirements.txt` and `app/requirements-dev.txt`
* CI runs a narrowed deterministic pytest baseline instead of the full suite
* CI validates the default Docker build path with `docker build -t llm-chat-platform:ci .`
* No production code, Dockerfile, Makefile, runtime behavior, provider behavior, `/chat`, `ChatService`, DB schema, persistence, streaming, or telemetry behavior changed
* GitHub-hosted execution is defined by the workflow; observed CI results depend on GitHub Actions runs

## Addendum — Minimal Redis Response Cache

A minimal best-effort Redis response cache has been implemented for non-streaming `POST /chat`:

* Scope is limited to non-streaming `/chat`
* Streaming requests bypass cache reads and writes explicitly
* Cache lookup failures and cache write failures are non-fatal
* Only successful non-streaming executions are eligible for cache writes
* Cache writes occur only after successful transaction commit
* Cache payload is intentionally minimal and only reconstructs the data required by the existing non-streaming write-path
* No DB schema, provider implementation, `ChatService`, `ResilientProvider`, retry/fallback semantics, or streaming semantics changes were introduced

## Addendum — Multitenancy Foundation (ORQ-18, Closed 2026-06-30)

`tenant_id` was introduced as a first-class dimension across all layers. The V1.1 baseline is extended but otherwise unchanged.

**Data models:** `tenant_id VARCHAR(64) NOT NULL DEFAULT 'default'` added to `conversations` and `messages`; composite index `(tenant_id, created_at)` on each. Migration `a1b2c3d4e5f6` is reversible (downgrade drops index then column). `UsageEvent` is excluded — deferred pending cost-pipeline analysis.

**Request context:** `TenantMiddleware` implemented as a pure ASGI class (not `BaseHTTPMiddleware`). The `BaseHTTPMiddleware` approach was ruled out because its `dispatch()` `finally` block resets the ContextVar before the SSE response body is consumed by the client. Pure ASGI `await self.app(scope, receive, send)` does not return until the full body is sent, keeping the ContextVar valid for the lifetime of any streaming response. Extraction priority: `X-Tenant-ID` request header → JWT Bearer `tenant_id` claim (best-effort, no signature verification) → fallback `"default"`. At the time of this ORQ, `TenantMiddleware` was registered last in `app/main.py` (Starlette LIFO ordering → outermost layer). **Superseded by ORQ-19.6:** `CORSMiddleware` is now registered after it and is the new outermost layer — see the CORS addendum below.

**Cache isolation:** The key is tenant-namespaced as `chat:response:{tenant_id}:{sha256}`. At this ORQ, the fingerprint covered the message list available to `/chat`; current behavior fingerprints the assembled bounded prior-message window plus the current message, not an unbounded conversation. The version 2 fingerprint also includes configured provider and model choices, Bedrock prompt version and region, stub mode, routing policy and thresholds, and primary-provider availability. Legacy keys are cold misses; no Redis deletion or migration is performed. Account identity, timeout, retry/fallback behavior and dynamic health are not captured. Document RAG and E-BM25 augmentation bypass cache reads and writes.

**Telemetry:** `TenantContextFilter` (a `logging.Filter` subclass) attached to the root `StreamHandler`. Python's `callHandlers()` applies handler-level filters to propagated records from all child loggers, so `provider.*`, `chat.*`, and `cache.*` events receive `tenant_id` automatically without modifying those modules.

**Cross-tenant enforcement:** App-layer check — `conv.tenant_id != tenant_id → 404` in both streaming and non-streaming paths of `/chat`.

**Deferred:** PostgreSQL RLS, JWT signature verification, `UsageEvent.tenant_id`. Full decision record: [ADR-003](../adr/003-multitenancy-transversal-foundation.md).

## Addendum — CORS for Frontend Consumption (ORQ-19.6)

`CORSMiddleware` (`fastapi.middleware.cors`) was added so the `llm-chat-platform-web` frontend (browser, dev server on `:5173`) can call the API cross-origin, including the streaming `POST /chat` and `GET /conversations`/`GET /conversations/{id}`.

**Final middleware order in `app/main.py`** (`add_middleware()` is LIFO — the last one registered runs outermost/first):

```
CORSMiddleware            (outermost — added last)
  -> TenantMiddleware
    -> StructuredJsonLoggingMiddleware
      -> RequestSizeLimitMiddleware
        -> RequestContextMiddleware   (innermost — added first)
```

**Why this order:** `OPTIONS` preflight requests (triggered by the custom `X-Tenant-ID` header on every frontend request) must be answered without ever touching tenant-resolution logic — Starlette's `CORSMiddleware` short-circuits and returns a response directly for preflight requests without calling into the wrapped app, so putting it outermost means `TenantMiddleware` never runs for a preflight. Real requests (`GET`, `POST`, including the SSE stream) pass through `CORSMiddleware` first (which only adds response headers, it doesn't block the actual request server-side) and then into `TenantMiddleware`, which keeps the tenant `ContextVar` set for the lifetime of the streamed response exactly as before. This reuses the LIFO ordering understanding already documented for `TenantMiddleware` in the addendum above — no new ADR was needed for this ordering.

**Configuration (`Settings.cors_allow_origins`, env `CORS_ALLOW_ORIGINS`):** comma-separated list of allowed origins, parsed via `split(",")` + `strip()` per entry, empty entries dropped. Unset or blank falls back to `["http://localhost:5173"]` — there is intentionally no "block all origins" mode reachable through this variable.

**Fixed, not configurable via env:** `allow_credentials=False` (the tenant travels via the `X-Tenant-ID` header, not browser credentials/cookies — no session state to protect); `allow_methods=["GET", "POST", "OPTIONS"]`; `allow_headers=["Content-Type", "X-Tenant-ID"]` (no `Authorization` — real auth/JWT signature verification remains explicit deferred debt from ORQ-18, unrelated to this addition).

**Deprecation:** `GET /ui` (the single-file demo UI) is marked deprecated as of this ORQ — it now logs a `deprecated_endpoint_used` warning on every request. It is not removed; removal is tracked for ORQ-20 once the new frontend is the sole runtime surface.

**Unaffected:** `/chat` contract and SSE event semantics, `ChatService`, `ProviderPort`/`ResilientProvider`, persistence/transaction boundaries, and `TenantMiddleware`'s own extraction/fallback logic are all unchanged by this addition.

## Addendum — Agent Runtime (ORQ-47, disabled by default)

Decision record: `docs/adr/022-agent-runtime-behind-a-framework-neutral-port.md`.

### Components

* `app/core/domain/agent_runtime.py`: `AgentRuntimePort`, neutral types, limits, stop reasons.
* `app/infra/agent/`: `create_agent` adapter, model factory, search client and daily quotas.
  Imported only for agent requests.
* `ChatService.stream_agent`: renders messages with the existing prompt rendering and returns
  the plain streaming session shape.

### Request flow

1. Admission refuses an invalid opt-in with 422 before any dependency spends or reads.
2. History is assembled as for plain chat; retrieval is skipped.
3. For an existing conversation a short ownership read refuses unknown or foreign ids.
4. The agent takes one of 2 per-instance run slots, then runs outside any database
   transaction; its output is buffered. A blocked or unknown stop reason fails the run.
5. The existing transaction re-checks ownership and persists one user and one assistant
   message, one usage row linked to the assistant message and one unlinked row per earlier
   model call, all with the same `request_id`.

### Instructions

The adapter builds the system text of each run (`system_prompt`, version `agent-v2` in usage
rows) from an injectable UTC clock, the enforced search maximum and whether `web_search` is
bound. It is part of the messages sent on every model call, so the byte-length token bound and
the spend reservation include it.

### Preserved invariants

`/chat` stays the only write path; `ProviderPort`, plain chat and the SSE event types are
unchanged; no migration; telemetry stays best-effort; no fallback after emission.

## Appendices

Detailed execution-level documentation, debugging playbooks, and deep technical references
are maintained in a separate companion document:

- **LLD Appendix — LLM Chat Platform (Debug & Deep Dive)**

This separation is intentional to keep the core LLD focused on architecture and decisions,
while allowing the appendix to evolve with operational learnings and real-world failures.


**This document reflects the stable V1.1 implementation baseline.**
**Execution-level details and debugging notes are tracked in the Appendix.**
