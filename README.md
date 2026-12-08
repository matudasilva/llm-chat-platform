# LLM Chat Platform

Reference architecture for an enterprise-ready LLM Chat backend, focused on transactional guarantees, observability, traceability, and cost-aware operation.

This project models how AI-powered workloads should be integrated and operated in production-like environments with:

* Provider-agnostic orchestration
* Fully transactional write-path design
* Deterministic trace reconstruction
* Structured JSON logging
* Offline cost analytics
* Explicit operational boundaries

> This project intentionally prioritizes architectural clarity, invariants, and operational correctness over feature velocity.

---

## Architecture Diagram

![LLM Chat Platform architecture](docs/rendered/architecture/module-boundaries-v2.svg)

See [`docs/rendered/architecture/`](docs/rendered/architecture/) for the request flow, provider abstraction and streaming sequence diagrams.
The [RAG lifecycle diagram](docs/rendered/architecture/rag-lifecycle-v1.svg) shows offline corpus ingestion and request-time retrieval separately.

---

## Core Principles

### 1. Transactional Integrity First

`/chat` is the **single authoritative write-path**.

Each request uses a single DB transaction in non-stream mode.
When `stream=true`, tokens are streamed via SSE first and persistence happens in a single DB transaction after the provider completes.

1. Persist user message
2. Invoke provider via `ChatService`
3. Persist assistant message
4. Persist `UsageEvent`

On failure:

* Business writes are rolled back
* Error telemetry is emitted best-effort (without foreign keys)

No partial persistence is allowed.

---

### 2. Provider-Agnostic Architecture

Providers implement an async-first contract:

- `ProviderPort.generate(input: ProviderInput) -> ProviderResult`
- `ProviderPort.stream(input: ProviderInput) -> ProviderStreamSession`

#### Vertex adapter preparation (ORQ-42 T10-T11)

The isolated Vertex generation adapter and optional `VERTEX_*` settings are
preparatory only. The global primary/fallback selection set remains `stub`, `openai`,
and `bedrock`; Settings rejects Vertex as a primary or fallback provider, and
direct factory construction returns a disabled provider. ADC discovery and
refresh are lazy inside the adapter. At that stage these changes did not make Vertex eligible
for `/chat` or runtime fallback. ORQ-43 subsequently added the catalog-only
exception described below; global primary and fallback guards remain.

`ChatService` orchestrates execution but:

* Has no DB access
* Has no HTTP semantics
* Has no transaction control

This preserves strict separation between domain orchestration and persistence.

#### Provider Resilience Boundary

#### Global manual model catalog (ORQ-43)

`GET /models` returns a `models` array of enabled entries using only `id`,
`display_name`, and `description`. `POST /chat` accepts an optional `model_id`; omission or null
keeps configured routing. An invalid or disabled ID returns 422 before chat
session acquisition, retrieval, inference, or SSE. The server validates one
startup-only catalog/settings generation; the default catalog is empty. Operators
configure `MANUAL_MODEL_CATALOG_JSON` and `MANUAL_MODEL_ALLOWLIST_JSON`;
`MANUAL_VERTEX_ENABLED` defaults to false.

A selected entry uses exactly one configured Bedrock or Vertex adapter, with its
output bound, no cross-provider fallback, and no response-cache reads or writes.
Vertex additionally requires the default-off manual gate; global Vertex primary
and fallback settings remain rejected. ADC is lazy. Manual evidence retains
known token counts but leaves final model identity and cost unknown without a
trusted version mapping. Hermetic coverage does not establish model eligibility
or authorize live or paid use. See [ADR-020](docs/adr/020-global-manual-model-catalog.md).

The provider layer acts as a hardened isolation boundary between external LLM APIs and core domain logic.

Features:

* Controlled retry with exponential backoff
* Retry only for transient failures (429, 5xx, timeout)
* Optional single-hop fallback between configured providers
* No retry for auth or client errors
* Full HTTP + transport error normalization into `ProviderError`
* Structured provider logging events:
  - provider.request
  - provider.retry
  - provider.response
  - provider.error
  - provider.total

Guarantees:

* No API keys leaked
* No raw provider payloads propagated
* No message content logged
* No changes to `/chat` contract
* Fallback remains provider-local and invisible to `ChatService`
* Streaming fallback is allowed only before the first emitted token
* No provider fallback occurs after partial stream emission

Stream sessions are closed across the route, service, resilience layer and
OpenAI/Bedrock adapters, including before the first pull. The route waits up to
one second for cleanup and retains an unfinished cleanup task for observation.
A stalled cleanup or blocking SDK thread can continue beyond cancellation; this
does not establish that remote generation has stopped. See
[Appendix AK](docs/lld_apendix.md#appendix-ak--orq-42-bounded-t14-stream-ownership-2026-11-17).

---

### 3. Runtime vs Operations Separation

* No DB checks at API startup
* Migrations are never auto-run
* Alembic is executed explicitly
* Docker healthchecks handle readiness

The API process lifecycle remains deterministic.

---

## Observability & Traceability

### Structured JSON Logging

One JSON log line is emitted per HTTP request:

```json
{"request_id":"...","path":"/health","method":"GET","status":200,"latency_ms":1,"app_env":"development"}
```

Characteristics:

* Correlated via `request_id`
* No request/response bodies logged
* Logs to stdout (cloud-friendly)
* No vendor lock-in
* No impact on `/chat` semantics

---

### Structured Provider Logging

In addition to HTTP-level logs, the provider adapter emits structured JSON events for operational diagnostics:

Events:

* provider.request
* provider.retry
* provider.response
* provider.error
* provider.total
* provider.fallback
* provider.final

These logs include safe metadata only:

- request_id
- provider
- model
- attempt
- max_attempts
- status_code
- latency_ms

`provider.request` through `provider.total` are adapter-local lifecycle events. `ResilientProvider` adds
cross-provider operational summaries via `provider.fallback` and `provider.final`.

Additional fields available in cross-provider events include:

- attempts_used
- failure_kind
- final_provider
- fallback_used

`provider.total` remains adapter-local.
`provider.final` is the cross-provider summary and may include `fallback_from`, `fallback_to`, and
`first_token_emitted` for streaming when relevant.

No user message content or secrets are logged.

This enables production-grade observability without compromising data safety.

---

### Deterministic Trace Reconstruction

Every `/chat` execution can be reconstructed from a `request_id`:

* Input message
* Output message
* Latency
* Provider metadata
* Status

This is implemented as a **read-only analysis layer**, without modifying the write-path or schema.

---

### Offline Cost Analytics

The platform includes:

* Provider-agnostic cost estimation (`estimate_cost`)
* Static per-provider token rates (configurable)
* Read-only export pipeline over `usage_events`
* Offline aggregation (cost by provider, status, day)

Characteristics:

* No external pricing calls
* No billing coupling
* No schema changes
* Fully reproducible via scripts

This enables deterministic cost reasoning from recorded token usage.

---

## Data Model (Operational View)

### Conversation

Logical chat session container.

### Message

Ordered by `(conversation_id, created_at)`.

### UsageEvent

Foundation for:

* Telemetry
* Cost estimation
* Observability
* Failure audit
* Optional tenant-scoped answer feedback (`up`/`down`)

Nullable foreign keys allow error telemetry without breaking atomicity.

---

## Tech Stack

* FastAPI (async API)
* PostgreSQL
* SQLAlchemy 2.0 (async)
* Alembic
* Docker / Docker Compose
* Redis (best-effort response cache for non-streaming `/chat` requests)

---

## Repository Structure

```
app/
  main.py
  api/
  core/
  infra/
  models/
  services/
  scripts/

alembic/
docs/
experiments/
```

---

## Running the Platform

```bash
git clone <repo>
cd llm-chat-platform
cp .env.example .env
docker compose up -d
```

Health check:

```
GET /health
```
### CORS (frontend consumption, ORQ-19.6)

`CORSMiddleware` is enabled for browser-based frontends (e.g. `llm-chat-platform-web`, dev server on `:5173`).

- **`CORS_ALLOW_ORIGINS`** — comma-separated list of allowed origins. Default `http://localhost:5173` when unset or blank; there is no "block all origins" mode via this variable.
- Fixed (not configurable via env): `allow_credentials=False` (the tenant travels via the `X-Tenant-ID` header, not cookies), `allow_methods=["GET", "POST", "PUT", "OPTIONS"]`, `allow_headers=["Content-Type", "X-Tenant-ID"]` (no `Authorization` — real auth is out of scope, see ORQ-19 non-goals).
- **Middleware order matters:** `CORSMiddleware` is registered *after* `TenantMiddleware` in `app/main.py` (`add_middleware()` is LIFO, so the last one registered runs outermost). This makes `CORSMiddleware` the outermost layer: `OPTIONS` preflights are answered directly and never reach `TenantMiddleware`, while actual requests — including SSE streaming — still pass through `TenantMiddleware` first, which keeps the tenant `ContextVar` set for the whole streamed response. This order reuses the LIFO learning documented for ORQ-18 (see ADR-003); no new ADR was needed for ORQ-19.6.

---

## Conversation Inspection Endpoints

The platform exposes read-only endpoints to inspect persisted conversations:

- `GET /conversations?limit=20&offset=0`
  - Returns conversation metadata plus `message_count` (no message content).
- `GET /conversations/{conversation_id}`
  - Returns conversation metadata plus ordered messages (`created_at ASC`).

Both responses include the nullable `title` (ORQ-44) as their last key. It is `null` for
conversations created before the feature or while `CONVERSATION_TITLE_ENABLED` is off, and a stored
title is returned whether or not the flag is on.

Constraints:

- No write operations
- `/chat` remains the single authoritative write-path
- No database schema changes

---

## External Read Capabilities Demo

Two read-only endpoints are available for operator exploration and integration:

- **Web Read:** `GET /web-read?url=<url>` — Fetch and parse web page content
- **Notion Read:** `GET /notion-read/page?page_id=<page_id>` — Fetch Notion page metadata

**Try the demo:**

```bash
# Start Jupyter notebook
jupyter notebook demo_read_capabilities.ipynb
```

Then open the notebook and execute cells to:
- Explore both endpoints interactively
- See request/response shapes
- Test error handling
- Verify endpoint health

**Documentation:**

- Endpoint guide and configuration: `docs/external_read_capabilities.md`
- Troubleshooting common errors: `docs/troubleshooting_external_read.md`
- Error decision table and runbook: `docs/error_decision_table.md`

---

## Controlled Notion Read via MCP (MVP)

Optional read-only capability for accessing Notion page metadata via the Model Context Protocol (MCP).

**Endpoint:** `GET /notion-read/page?page_id=<id>`

**Capabilities (MVP):**

* Read Notion page metadata only (page_id, title, url, created_time, last_edited_time)
* Allowlist enforcement: only configured page IDs are readable
* ID normalization: dashes removed for consistent comparison
* Response sanitization: no page text, blocks, or internal Notion fields

**Setup (requires external notion-mcp-read subprocess):**

```bash
# Clone with submodule
git clone --recursive <repo>

# Configure in .env
NOTION_READ_ENABLED=true
NOTION_MCP_ENABLED=true
NOTION_API_TOKEN=<notion_integration_token>
NOTION_ROOT_PAGE_ID=<root_page_id>
NOTION_ALLOWED_PAGE_IDS=<comma-separated-ids>
NOTION_MCP_SERVER_COMMAND=node
NOTION_MCP_SERVER_ARGS=["/notion-mcp-server/dist/server.js"]
NOTION_MCP_SERVER_CWD=/notion-mcp-server
NOTION_MCP_TIMEOUT_S=10

# Start services
docker compose up -d
```

When running the API in Docker, the image includes Node.js and mounts the local `notion-mcp-read` checkout at `/notion-mcp-server` so the subprocess can be spawned inside the API container.

**HTTP Status Codes:**

* 200: Success (metadata returned)
* 422: Missing or invalid query params
* 403: Page ID not in allowlist
* 502: MCP protocol or upstream Notion API error
* 504: MCP request timeout
* 503: MCP subprocess unavailable
* 500: Unexpected error

**Design Principles:**

* Separate read-only endpoint (never modifies `/chat` or persistence)
* Process-level singleton MCP client (initialized at app startup via `app.lifespan()`)
* Hardcoded tool allowlist (notion_get_page only, no dynamic discovery)
* Error separation by layer (client/service/route for observability)
* Graceful degradation: endpoint unavailable does not affect `/readyz` or `/chat`

**Deferred (Phase 2):**

* Page text extraction (requires block reading)
* Database queries
* Pagination
* Readiness includes MCP health check

---

## Controlled Notion Write MVP

Write-only capability for allowlisted Notion write operations via MCP.

**Endpoints:**

* `POST /notion-write/page` — Create or update Notion page content
* `POST /notion-write/row` — Add or update row in a Notion database

**Design Principles:**

* Allowlist-based access control (configured via environment)
* Static validation of write patterns before execution
* Best-effort audit logging of write operations
* Separate endpoints remain isolated from `/chat` and core persistence
* `/chat` remains the single authoritative write-path
* All write operations follow static safety analysis

---

## Provider Configuration

Provider selection:

* `PROVIDER=stub|openai|bedrock`
* `PRIMARY_PROVIDER=stub|openai|bedrock` (overrides `PROVIDER` / `provider`)
* `FALLBACK_PROVIDER=stub|openai|bedrock` (overrides `fallback_provider`)

Stub provider knobs:

* `STUB_PROVIDER_MODE=ok|error`
* `STUB_SIMULATED_LATENCY_MS=<int>`

OpenAI provider knobs:

* `OPENAI_API_KEY` (required when `PROVIDER=openai`)
* `OPENAI_MODEL`
* `PROVIDER_TIMEOUT_S`
* `OPENAI_MAX_ATTEMPTS`
* `OPENAI_BACKOFF_BASE_MS`
* `OPENAI_BACKOFF_MAX_MS`

Bedrock provider knobs:

* `BEDROCK_REGION` (required when `PROVIDER=bedrock`)
* `BEDROCK_MODEL` (required when `PROVIDER=bedrock`)
* `BEDROCK_PROMPT_VERSION`
* `BEDROCK_MAX_ATTEMPTS`
* `BEDROCK_BACKOFF_BASE_MS`
* `BEDROCK_BACKOFF_MAX_MS`
* `AWS_ACCESS_KEY_ID` / `AWS_SECRET_ACCESS_KEY` / `AWS_SESSION_TOKEN` (optional; standard AWS credential resolution also applies)

Provider configuration is centralized in `app/core/settings.py`.
Primary/fallback precedence is handled in settings validation and consumed by the provider factory.

### Tenant Selection

Pass the `X-Tenant-ID: <tenant>` request header to scope the request to a specific tenant. Omitting the header (or sending an invalid value) silently falls back to `"default"`. JWT-based extraction (`tenant_id` claim in a Bearer token) is also supported as a second priority.

### Routing Policy

The platform includes a config-gated routing seam with multiple modes:

* `static` (default): All requests use the primary provider
* `heuristic`: Signal-based model selection based on provider-agnostic request signals
* Shadow divergence logging: Best-effort logging of routing signal divergence for observability

T12 preparation adds an opt-in canonical envelope preview and a standalone dormant
deterministic policy. The application builder defaults observation off, and runtime
policy selection rejects the new mode.

T13 adds configuration-bound admission guards to the existing non-stream response
cache and best-effort, content-free routing evidence for generation and accepted
cache hits. RAG/EBM25 and streaming retain their existing bypasses; deterministic
routing and Vertex primary/fallback configuration also bypass cache admission while
remaining runtime-ineligible. A cache hit carries no current inference usage, and
the legacy usage writer records its null token counts as zero. No routing mode is
activated.

**Note:** ML-based routing (logistic regression for cheap-vs-smart model selection) is deferred. The current runtime uses only the heuristic routing seam with `static` as the default policy.

### Redis over TLS

`REDIS_SSL=false` (default) connects with `redis://`, as local development does.
`REDIS_SSL=true` connects with `rediss://`: the certificate chain and the host name
are always verified and no setting disables that. `REDIS_PASSWORD` may contain any
character. Client defaults apply: 5 s to connect, 5 s per response, no retry. The
response cache stays best-effort and agent budgets stay fail-closed. With TLS on,
startup pings Redis once (at most 5 s) and logs `redis.tls.ready` or
`redis.tls.unavailable`; it never stops startup.

The Redis host name is resolved by a short-lived child process (`app/infra/redis_resolution.py`),
started from one thread of its own and killed 3 s after the lookup was registered, so a name
server that never answers cannot occupy the event loop's shared lookup threads that PostgreSQL
and provider calls also use. At most one lookup runs per host; the connection then goes to the
returned address and TLS still verifies the configured host name. Each response-cache read or
write is bounded to 1 s. The mechanism relies on Linux (`PR_SET_PDEATHSIG`) and does not change
the `/chat` write transaction.
The Redis host name is passed as a child-process argument and is visible to processes in the
same container.

Behaviour while Redis is unreachable: agent mode refuses, cache operations become misses, and
plain chat keeps answering **with a significant degradation**: each cache operation can delay a
request by up to 1 s, and in the measured load (30 clients, local PostgreSQL, stub provider)
throughput fell to about 6% of healthy (14 against 227 requests per second), with every request
still succeeding in under 3.2 s. This is a documented residual risk, not full availability. The
cache read of a non-streaming request runs inside the write transaction, so its database
connection is held for that time; this is recorded as separate technical debt. TLS to Redis has
been tested locally only.

## Migrations

```bash
docker compose exec -w /app/app api alembic current
docker compose exec -w /app/app api alembic upgrade head
```

Migrations are never executed automatically.

---

## Testing

Canonical green command:

```bash
docker compose -f docker-compose.dev.yml run --rm -e PROVIDER=stub api python -m pytest -q
```

Minimal CI baseline:

* GitHub Actions workflow: `.github/workflows/ci.yml`
* Narrowed deterministic pytest baseline:

```bash
python -m pytest -q \
  tests/core \
  tests/api/test_health_readyz.py \
  tests/api/test_request_ids.py \
  tests/api/test_request_size_limit.py \
  tests/api/test_structured_logging.py \
  tests/api/test_orq47_agent_chat.py \
  tests/infra/agent \
  tests/infra/test_redis_tls.py
```

* Default Docker build validation:

```bash
docker build -t llm-chat-platform:ci .
```

Current coverage includes:

* `/chat` non-stream regression
* Streaming SSE smoke test (`token`, `done`, `error`)
* Non-streaming `/chat` Redis cache hit, miss, bypass, and failure behavior
* Read-only conversation inspection endpoints
* Health and readiness endpoints
* Request ID propagation
* Request size limit enforcement
* Structured logging behavior
* Telemetry best-effort guarantees
* Cost estimation logic
* RAG generation bounds, failure degradation, structured citations, and cache bypass
* Tenant-scoped, idempotent chat feedback

---

## Architectural Guarantees

* `/chat` remains the only write-path
* One transaction per request
* Provider failures never corrupt business data
* Observability is non-invasive
* No cost logic is coupled to provider execution
* No schema drift through analytics layers

### Chat RAG generation (ORQ-25)

`POST /chat` can consume the ORQ-23 retrieval pipeline behind the independent
`CHAT_RAG_AUGMENTATION_ENABLED=false` default. Retrieval completes through the tenant-scoped
`DATABASE_URL_APP` session before the business transaction opens or the SSE response starts.
Timeouts and failures degrade to normal generation without retrieved context.

The normalized sources travel through `ProviderInput.metadata`; provider adapters materialize the
same bounded, untrusted-evidence system context without provider-specific route or domain logic.
Non-stream JSON and the existing SSE `done` event expose only `citation`, `document_id`, `chunk_id`,
and `rank`. When augmentation is enabled, Redis response-cache reads and writes are bypassed.

### Conversation history (ORQ-38 substrate / ORQ-37 rollout)

`CONVERSATION_HISTORY_ENABLED=false` by default controls whether `/chat` loads a bounded,
tenant-scoped window of prior messages and sends it to the provider before the current message.
The assembler limits this window to 20 messages and 12,000 characters. History loading uses the
separate operational database role through `DATABASE_URL_OPS`; read failures degrade to empty
history. This feature is independent of document RAG (`CHAT_RAG_AUGMENTATION_ENABLED`) and the
E-BM25 memory channel (`EBM25_ENABLED`).

#### Deployed state (ORQ-46)

History is **enabled** in the deployed backend since 2026-12-05. The local default stays `false`.

| Item | State |
|---|---|
| Serving revision | `llm-chat-platform-00027-jak`, 100% of traffic by name, no tags, maximum 1 instance |
| Rollback revision | `llm-chat-platform-00025-hif`: history off, rotated key, maximum 1 instance |
| Application key | Second secret (suffix `-orq46`), version 1; the earlier key version is disabled |
| History connection | `DATABASE_URL_OPS` secret, version 1, role `chat_ops` (`CONNECTION LIMIT 5`) |

Rollback, which turns history off and keeps the rotated key:

```bash
gcloud run services update-traffic <service> --region <region> \
  --to-revisions=llm-chat-platform-00025-hif=100
```

Never route traffic to `llm-chat-platform-00021-66p` or an earlier revision: they read the
disabled key and cannot start instances. The service template keeps history enabled after a
rollback, so the deployment gate below fails until template and serving revision agree again.

Traffic is assigned by revision name: a new revision receives none until it is assigned.

#### Enablement tooling (ORQ-46)

The tooling that enabled it:

| Path | Purpose |
|---|---|
| `scripts/chat_ops/preflight.sql` | Read-only database state, `PUBLIC` baseline and connection counts |
| `scripts/chat_ops/run_preflight.sh` | Runs the preflight from a disposable `psql` container; masks credentials in errors |
| `scripts/chat_ops/cloud_preflight.py` | Read-only Cloud Run state; `--require-clean-template` fails when a deployment would inherit something other than what is serving |
| `scripts/chat_ops/connection_budget.py` | Gate: four instances, every limit required, at most 80% of the usable limit |
| `scripts/chat_ops/provision.sql`, `verify.sql` | Create and verify the read-only `chat_ops` role (`CONNECTION LIMIT 5`) |
| `scripts/history_probes/run_probes.py` | Activation probes, bounded to 40 requests and USD 1 |
| `scripts/chat_ops/activate.py` | Operator-run activation and rollback; changes the deployed service only with explicit authorization |

The SQL files need `psql` 15 or later and were tested on PostgreSQL 15 to 18. Without a local
client, run them from the `pgvector/pgvector:pg16` image with the `PG*` variables passed through
and `scripts/` mounted read-only.

Before any deployment of the service:

```bash
python3 scripts/chat_ops/cloud_preflight.py --service <name> --region <region> --require-clean-template
```

##### Key rotation during activation

The activation already ran; the executor refuses to run again on the current service (history is
configured and the second secret exists). The behaviour below describes that run and its recovery.

The executor does not add a version to the secret the service currently reads as `latest`: Cloud
Run resolves environment secrets when an instance starts, so a new version would give instances of
one revision different keys. It creates a second secret, named after the current one with the
suffix `-orq46`, lets only the runtime account read it, waits 7 minutes for that grant to
propagate, and pins its version in every new revision. The old secret's versions are disabled only
after every revision with traffic or a tag reads the new one. It refuses to start if the second
secret already exists. Superseded revisions can no longer start instances: never route traffic
back to them.

After an accepted activation, or a rollback that happened after traffic moved, update the local
frontend. In your own terminal:

```bash
gcloud run services describe <service> --region <region> \
  --format='value(spec.template.spec.containers[0].env)'   # secret name and version of STAGING_KEY
gcloud secrets versions access <version> --secret=<secret-name>
```

In `llm-chat-platform-web`, keep `VITE_REQUIRE_STAGING_KEY=true`, open a new browser tab (the
stored key lasts for the tab session) and enter the value in the staging gate. Do not write the key
to a file, a log or an issue.

Recovery after a stopped run (`activation.log` in the work directory says which case applies):

| Case | State | Operator action |
|---|---|---|
| Stopped before traffic moved, `rolled back and confirmed` | Previous revision serves; current key unchanged | Nothing for the frontend. Delete the unused `-orq46` secret before any other run |
| Stopped after traffic moved, `rolled back and confirmed` | Rollback revision serves; only the new key works | Update the frontend as above |
| `ROLLBACK INCOMPLETE`, exit 3, or the executor was killed | Unknown | Read traffic, tags and the `STAGING_KEY` reference of the serving revision; the frontend needs that secret and version. Deploy nothing until the template matches it (`cloud_preflight.py --require-clean-template`). Disable no key version that a revision with traffic or a tag reads |

Known limits:

- Recall with a real model was verified only through the capped `nemotron-nano-3` entry. The
  default model and its fallback are not verified with history.
- The serving revision is capped at 1 instance; raising it needs a reviewed change.
- The history connection limit is 5; beyond it history silently degrades to empty.
- Redis connectivity is not established: the last recorded failures are from 2026-12-02 and the
  activation traffic bypassed the cache. The client has no TLS option. Redis recovery and TLS
  must both be done before agent mode (ORQ-47) is activated.
- Any `X-Tenant-ID` is accepted from a key holder: operator-only use until end-user
  authentication exists.
- The plain application log drops structured extras, so `chat_memory.degraded` carries no
  `request_id` or reason; it can only be matched to a request by tenant and time.
- In streaming mode the provider is called before the ownership check, so a rejected
  cross-tenant request can still incur inference cost.
- `chat_ops` as provisioned here has no write grant. Enabling `RAG_REQUEST_METRICS_ENABLED`
  would drop metrics until a reviewed grant is added, and a database where migration
  `e4b7f21c9a06` already granted one (the local compose setup) fails the privilege check.

Lightweight feedback updates the successful assistant `UsageEvent` through
`PUT /chat/messages/{message_id}/feedback` with `{"rating":"up"}` or `{"rating":"down"}`.
The target is tenant-scoped; identical retries are no-ops, and no Conversation or Message is
created or modified.

### Conversation titles (ORQ-44 Stage A)

`CONVERSATION_TITLE_ENABLED=false` by default. When enabled, a conversation created by `/chat` gets
a title derived deterministically from its first user message: Unicode NFC, line breaks and control
characters removed, Markdown formatting characters stripped, whitespace collapsed, and a cut at a
word boundary with a trailing `…` to at most `CONVERSATION_TITLE_MAX_CHARS` code points (default
60; valid range 20 to 255, the width of `conversations.title`; an invalid value fails startup). A
message with nothing printable left yields `New conversation`.

The title comes from `app/core/domain/conversation_title.py` (standard library only, no model
call) and is written with the `Conversation` row inside the existing transaction of both the
streaming and the non-streaming path, so it commits or rolls back with the conversation. It is
never recomputed or backfilled: continuing a conversation, and every conversation created while the
flag was off, keep the stored value (`null` for legacy rows). There is no rename or title endpoint
and no schema change (the column has existed since the initial migration). With the flag off, the
only difference from the previous behavior is the additive `title: null` in the read endpoints.

### Conversation titles and model-generated titles (ORQ-44, Stage A and Stage C)

Deterministic titles are on in the deployed backend (`CONVERSATION_TITLE_ENABLED=true`). The
model-generated upgrade uses Amazon Nova Micro as the Task Model (`TASK_MODEL_ID=nova-micro-title`)
on the existing Cloud Run service, under the validated contract (prompt v5, strategy S1: the first
user message, 500 characters; `maxTokens` 32; temperature 0.0; one attempt; 3 s deadline; in-flight
limit 4). It is recorded for the exact contract only: the catalog entry carries the `title_contract`
stamp `8101f847ab9fbd8b77c89d03fd6c7828e2e575cb5acbddd34101c51bd3c3f656`, and the code accepts only
stamps in its approved set. Nova Micro is not listed in the chat model selector.

The title is written after the conversation-creating request commits, in one conditional `UPDATE`
(tenant, conversation id and the stored deterministic title). Any failure keeps the deterministic
title. Each attempted call is a best-effort usage event with `prompt_version` `conversation-title-v1`,
separate from the Chat Model's usage. Emptying `TASK_MODEL_ID` turns the upgrade off without a code
change. See `docs/adr/021-upgrade-conversation-titles-through-a-validated-task-model.md`.

**Deployment shape (as operated for ORQ-44).** The backend runs on Google Cloud Run (service
`llm-chat-platform`, `us-central1`; ADR-005 documents it as the staging environment). The frontend
runs locally from `llm-chat-platform-web`, pointing at that backend, because the Vercel deployment
is disabled. Browser access to the backend needs the staging key. Secure frontend deployment and
end-user authentication are a separate roadmap item, not part of this feature.


### Agent mode (ORQ-47, disabled by default)

See the [activation runbook](docs/agent-runtime-activation.md) for Redis checks,
revision evidence and operator rollback.

An opt-in `/chat` request can run a bounded tool-using agent behind a framework-neutral port
(`AgentRuntimePort`, ADR-022; LangChain `create_agent` adapter in `app/infra/agent/`). Plain
chat is unchanged. It is enabled only on the deployed acceptance service, which has no end users
(activation evidence in the appendix); the default stays off. A local smoke on 2026-12-04 ran one question without tools
and one with search against Bedrock Nemotron Nano 3 30B and Vertex Gemini 3.5 Flash-Lite.

**Request.** `{"stream": true, "model_id": "<id>", "agent": true, "agent_search": false}`.
It is refused with 422, before any spend, unless `AGENT_MODE_ENABLED=true`, the request
streams, and `model_id` names a catalog entry with both the `chat` and `agent` roles.
`agent_search` also needs a configured search key.

**Response.** Buffered: one `token` event with the whole answer, then `done` with an `agent`
object (`stop_reason`, `model_call_count`, tool name, status and latency). Any limit or
failure before a final answer gives an `error` event with `error_kind` `agent_<reason>` and
persists nothing. History is included; retrieval, the response cache and provider fallback
are not used.

**Instructions (prompt version `agent-v2`).** The same text for every provider: the current UTC
date and time with the user's time zone stated as unknown, and no invented references, dates,
URLs or figures. With search bound, the model is told when to search, its search budget, to cite
the URLs returned and to say when they do not support a claim; without it, not to claim a search.
These are instructions, not guarantees: tool choice stays automatic and answers are not verified.
Plain chat receives none of this.

**Per-request maximums:** 6 model calls, 6 tool calls, 3 searches, 8,000 characters per tool
result, 90 s deadline, 120,000 tokens, 30 s per call. At most 2 agent runs per instance; a
further request is refused as `agent_busy` before it spends. A model call abandoned at a
deadline or disconnect keeps its slot until it ends.

| Setting | Default | Meaning |
|---|---|---|
| `AGENT_MODE_ENABLED` | `false` | Master switch |
| `AGENT_MODEL_PRICES_JSON` | `[]` | `provider`, `model`, `input_usd_per_1m`, `output_usd_per_1m`, `as_of`; no price, no call |
| `AGENT_DAILY_SPEND_CAP_USD` | `1.0` | Shared UTC-day cap, at most 1 |
| `AGENT_SEARCH_API_KEY` | unset | Tavily key; search is off without it |
| `AGENT_SEARCH_DAILY_CAP` | `30` | Shared UTC-day searches, at most 30 |

Each model call reserves its worst-case cost in Redis before it is sent. Missing usage, or
usage above the reservation, fails the run; excess also disables agent mode for that day.
Output tokens are taken as total minus input when the provider's counters say less. A response
that stops for any reason other than completion, tool use or the token cap (safety, content
filter, unknown) fails the run and is not persisted. Without Redis no call is made.

**Search and your data.** `agent_search` consents to sending any text the model derives from
the message, the history or earlier results to the search provider: nothing in context is
guaranteed to stay inside. Queries are limited to 200 characters and screened for common
secret shapes, which does not catch transformed values. Use no sensitive information. Search
uses basic depth on one fixed host without redirects or retries. Before activation, verify the
provider's free monthly credits and disable paid use; if that cannot be confirmed, leave the
key unset.

**Known ways a limit can be exceeded:**

| Risk | Effect | Mitigation |
|---|---|---|
| Redis data lost or evicted | The day's spend and search counters restart | Provider budget alerts notify but do not limit spend; no paid search on the provider account |
| Provider bills more than the byte-length bound | A call and every call already reserved when its excess settles can each pass their reservation | Excess charged on return and agent mode disabled for the day, subject to settlement failures below |
| Settlement not recorded or partial | A reservation may remain over-counted; an unrecorded excess leaves agent mode enabled, and an excess incremented before a script failure may be counted without the disable marker | Later reservations remain within the cap. The run fails on excess, settlement is not retried, and failure is logged |
| Call abandoned at the deadline or on disconnect | It keeps running and is billed | Reservation kept; per-instance in-flight bound |
| Several instances | The in-flight bound is per instance | Daily caps are shared |
| Stale price entry | The cap under-counts | `as_of` recorded; re-check before activation |
| Monthly search credits | 30 a day may not fit a free monthly allowance | Verify before activation; the account must refuse, not charge |

For the settlement and concurrency exposure, daily billed spend is at most the cap times
one plus the largest ratio of a call's excess to its reservation, with or without the
disable marker. No finite maximum is claimed for that excess ratio. This bound does not
cover counter loss, stale prices, or billing after an abandoned call beyond its reservation.

## Non-Goals

This project intentionally does not:

* Provide a frontend application or build pipeline in this repo
  * The frontend lives in the separate `llm-chat-platform-web` repo (ORQ-19)
  * `GET /ui`, the old single-file demo UI, was removed in ORQ-20 (deprecated since ORQ-19.6); the frontend lives in the separate `llm-chat-platform-web` repo
* Optimize model quality
* Provide frontend components
* Act as a SaaS product
* Implement billing

It is a correctness-first backend reference system.

---

## Completed Work & Strategic Roadmap

### Offline semantic-memory research status (updated 2026-10-08)

ORQ-39 closed locally as **INCONCLUSIVE** because `bound_gate` could not certify
the complete held-out plan. Registration, power analysis and held-out evaluation
were not completed. Development remains exploratory and establishes neither
efficacy nor inefficacy; the acceptance matrix retains unmet or incompletely
demonstrated requirements. PR #13 was merged into `main` at
`0c4e776f91f91949d9d17e3e97da6fdd9dc76397`, without semantic-memory runtime integration.

ORQ-40's corpus-neutrality gate remains **BLOCKED**. On 2026-10-08, the operator
administratively closed the ORQ as **BLOCKED / RESEARCH LINE DEFERRED**; this
is not a scientific terminal state, evaluation, freeze decision or runtime-readiness
claim. The corpus remains sealed (2,704 files; 157,254,367 bytes; Fd=3,158;
Fh=12,856). Reopening requires demonstrated conceptual-group independence,
resolution or acceptable documented bounds for query/fact-template lexical
alignment, completed human entailment and EN/ES review, and explicit operator
reauthorization. ORQ-40 provides zero scientifically usable evidence for a new
capability; static facts remain disabled. No automatic reopening or follow-up
is initiated. At that 2026-10-08 planning point, the next proposed step was
Production Retrieval Graduation (ORQ-41). See
[Appendix AG](docs/lld_apendix.md#appendix-ag--orq-39-closure-and-orq-40-status)
for evidence and claim boundaries.

### Current retrieval and ORQ-42 status (updated 2026-11-18)

ORQ-41 Production Retrieval Graduation completed and reached **Fully Synced** on
2026-11-12. Its paid operational campaign completed 168 requests within the approved
USD 5 cap. This result covers the approved operational workload; it does not establish
scientific retrieval quality or general runtime readiness. ORQ-42's scope was revised
on 2026-11-16 to deterministic LLM routing and Vertex chat configuration. It is
In Progress / Implement as of 2026-11-18 after the blocked validation of AC12
and AC15. Their isolated remediation adds a candidate-record matcher and
synthetic policy boundary tests; real candidate eligibility and trigger
reachability remain unknown. T10-T11 prepared passive Vertex settings,
lazy ADC authentication and an isolated generation adapter. Bounded T12 preparation
adds test-opt-in neutral envelope observation and a standalone dormant deterministic
policy. The application observer defaults off, Settings/direct composition reject
the new policy mode, and Vertex primary/fallback selection remains disabled. T13
adds request-snapshot-bound cache admission and best-effort generation/cache-hit
evidence; it does not enable deterministic routing or Vertex. Paid comparison and
production activation remain outside this subdelivery. T14 adds bounded stream
ownership correction; its independent implementation review passed with reduced
same-provider independence. T15's read-only assessment retained **KEEP_STATIC**:
the normal request paths do not supply an output-token reservation, real capacity
and quality assessments are absent, and the trigger's reachability is unknown.
No live comparison is justified by the available evidence. A post-T16 bounded cache-key update now distinguishes routing policy, thresholds,
primary availability and Bedrock region. The owner regression passed 99 tests under
`-W error`; independent review approved the scoped initial-selection isolation with
47 focused tests passing under `-W error`, with reduced same-provider independence.
The broader AC17 cache-isolation claim remains unestablished. See
[Appendix AL](docs/lld_apendix.md#appendix-al--post-t16-bounded-cache-key-isolation-2026-11-17)
and [Appendix AK](docs/lld_apendix.md#appendix-ak--orq-42-bounded-t14-stream-ownership-2026-11-17).

### External Read Capabilities (Completed)

✅ **Consolidated via ORQ-14 (Closure: 2026-05-08)**

- Web Read (`GET /web-read`): Operator-ready read-only capability for fetching web page content
- Notion Read (`GET /notion-read/page`): Operator-ready read-only capability for fetching Notion page metadata via MCP
- Notion MCP Runtime: Evidence of subprocess initialization and Notion API access (ORQ-13, validated 2026-05-08)
- Documentation: Unified endpoint guide, troubleshooting runbook, error decision table, executable Jupyter demo

**Key Facts:**
- Both endpoints remain completely separate from `/chat`
- `/chat` remains the only authoritative write-path
- Zero changes to ChatService, ProviderPort, providers, persistence, streaming, or routing
- All invariants preserved; zero regression

### Closed ORQs — Governance Phase (V1.x)

✅ **ORQ-15 — Notion Write Safety Contract:** Static validation of potential write patterns; safety analysis before execution; no live writes.
✅ **ORQ-16 — Controlled Notion Write MVP:** Live `POST /notion-write/page` + `POST /notion-write/row` endpoints; allowlist-gated, best-effort audit logging.
✅ **ORQ-16.1 — Notion Write Validator Fix:** Status type validation blocker (TEST 4) fixed in `NotionWriteValidator`; unblocked ORQ-16 closure.
✅ **ORQ-17 — Phase 0 Closure:** Final baseline audit, AGENTS.md governance invariants, tag `v1.1-stable`.

### Multitenancy Foundation (ORQ-18, Closed 2026-06-30)

`tenant_id` is now a first-class dimension across the entire write path:

- **Data models:** `tenant_id VARCHAR(64) NOT NULL DEFAULT 'default'` on `conversations` and `messages`; composite index `(tenant_id, created_at)`.
- **Request context:** `TenantMiddleware` (pure ASGI — *not* `BaseHTTPMiddleware`, which resets ContextVars before SSE body is consumed). Extraction priority: `X-Tenant-ID` header → JWT Bearer claim `tenant_id` → fallback `"default"`. At the time of this ORQ it was the outermost middleware layer; as of ORQ-19.6, `CORSMiddleware` is now outermost (see below) — `TenantMiddleware` is unaffected otherwise.
- **Cache isolation:** Redis key format is `chat:response:{tenant_id}:{sha256}`; its fingerprint covers the assembled message window passed to the cache (bounded prior messages plus the current message), not an unbounded conversation. The version 2 fingerprint also includes configured provider and model choices, Bedrock prompt version and region, stub mode, routing policy and thresholds, and primary-provider availability. Legacy keys are cold misses; no Redis deletion or migration is performed. Account identity, timeout, retry/fallback behavior and dynamic health are not captured. Document RAG and E-BM25 augmentation bypass cache reads and writes.
- **Telemetry:** `TenantContextFilter` on the root log handler injects `tenant_id` into every `provider.*`, `chat.*`, and `cache.*` log record without touching those modules.
- **Cross-tenant enforcement:** App-layer guard — `conv.tenant_id != tenant_id → 404` in both streaming and non-streaming paths.
- **Deferred:** Full RLS enforcement and corpus scoping (ORQ-21). See [ADR-003](docs/adr/003-multitenancy-transversal-foundation.md).

### Frontend Tenant-Aware Layer (ORQ-19, Closed 2026-07-03)

Minimal chat frontend delivered in the separate [`llm-chat-platform-web`](../llm-chat-platform-web) repo (React + Vite + TypeScript), consuming this backend's existing `/chat` and `/conversations` contracts unmodified:

- Tenant-aware chat with token-by-token streaming, sanitized markdown rendering, cancellation, and distinct handling for SSE-level errors, pre-stream HTTP errors, and network/CORS failures.
- Tenant selector (persisted in `localStorage`) that clears in-memory conversation state and reloads history on switch — verified cross-tenant isolation manually with two tenants in two browser tabs sharing the same profile.
- Conversation history sidebar (`GET /conversations`) with load/continue an existing conversation and "New conversation".
- Backend-side change (ORQ-19.6, this repo): `CORSMiddleware` added — see [CORS section](#cors-frontend-consumption-orq-196) above — and `GET /ui` was marked deprecated (removed later in ORQ-20).
- Verified end-to-end in a real (headless) browser against this backend, not just unit tests. `llm-chat-platform-web` ships 66 frontend tests; this repo gained 13 backend tests for CORS/tenant-order and settings parsing (265 total).
- Deferred: real auth/JWT verification, deploy (ORQ-20), the routing/classifier side panel from the design mockup (ORQ-22/23).

**Later (Sequenced)**
- Deploy pipeline (ORQ-20)
- Internal Docs Retrieval / RAG Baseline with per-tenant corpus scoping (ORQ-21)
- Routing/classifier panel (ORQ-22/23)

**Required before any third-party access** (accepted temporarily, for personal use only)
- Authentication and tenant authorization: the tenant header is client-asserted
- Tenant scoping of `GET /usage-events` and of `UsageEvent` (deferred by ADR-003, still open)

**Agent follow-ups (not scheduled)**
- Current date in plain chat (shared prompt rendering and cache keys)
- A distinct `error_kind` for the daily search limit
- Answering with partial results when the search budget ends (changes the limit contract)
- Math rendering and a structured source list in the web client
- Systematic model evaluation, search grounding quality and a Tavily versus Exa comparison
- Capability-aware model routing and deterministic calculation tools

### Explicitly Not Implemented

- ML-based routing (logistic regression for cheap-vs-smart model selection; deferred for later implementation)
- Generic `/chat` tool integration: agent mode (ORQ-47) offers web search only and is disabled by default
- RAG evaluation harness, golden-set expansion, and contextual-retrieval A/B testing
- Generic MCP tools runtime (read/write endpoints remain specific)
- Browser automation
- Real-time collaboration

---

## Documentation

* `docs/lld_llm_chat_platform_live_doc.md` — live low-level design
* `docs/lld_apendix.md` — deep technical appendices & reproducible evidence

## Architecture Decisions

Non-trivial architecture decisions are recorded as ADRs in `docs/adr/`:

| ADR | Title | Status |
|-----|-------|--------|
| [001](docs/adr/001-capabilities-first-over-execution-orchestrator.md) | Capabilities-first over execution-orchestrator | Accepted |
| [002](docs/adr/002-orq17-phase0-closure-resequencing.md) | ORQ-17 Phase 0 closure resequencing | Accepted |
| [003](docs/adr/003-multitenancy-transversal-foundation.md) | Multitenancy transversal foundation | Accepted |
| [004](docs/adr/004-tenant-scoping-read-endpoints.md) | Tenant scoping for read endpoints — application-layer filter | Accepted |
| [005](docs/adr/005-paas-provider.md) | PaaS provider for staging deployment | Accepted |
| [006](docs/adr/006-rag-corpus-embeddings-and-rls.md) | RAG corpus, embeddings, and RLS | Accepted |
| [007](docs/adr/007-reranker-availability-cascade.md) | Reranker availability cascade | Accepted |
| [008](docs/adr/008-rag-generation-and-feedback-boundaries.md) | RAG generation and feedback boundaries | Accepted |

See `docs/adr/README.md` for the full ADR workflow and template.

## Architecture diagram workflow

Architecture diagrams live under `docs/rendered/architecture/` as hand-authored SVGs, one per concern. They are design-time artifacts used for architectural context during implementation, refactoring, and documentation work, not product or runtime functionality.

There is no Mermaid source behind them: each SVG is its own source of truth, edited directly. This removes the render step where the previous diagrams silently drifted from the code.

When architecture, request flow, provider behavior, streaming or fallback behavior, or persistence flow changes, the corresponding diagram should be reviewed and updated if needed. See `docs/rendered/architecture/README.md` for the full rules.

## License

Released under the [MIT License](LICENSE). Copyright (c) 2026 Matias Da Silva.

---

**This repository is designed as a production-minded LLM backend reference system.**
