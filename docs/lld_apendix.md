# LLD Appendix — LLM Chat Platform

**Companion document to:** `lld_llm_chat_platform_live_doc.md`

**Scope:** Deep technical appendices, debugging playbooks, and execution-level details

**Validity:** Up to Appendix AD


> Note:
> This appendix collection documents the technical evidence, debugging playbooks, and validation artifacts
> for the LLM Chat Platform V1.1 baseline implementation across multiple domains (schema, traceability, providers, observability).



---

## Appendix A — SQL schema & constraints (expected state)

> This section documents the **effective schema semantics** as enforced by Alembic migrations and runtime behavior.

### A.1 `conversations`

```sql
CREATE TABLE conversations (
  id UUID PRIMARY KEY,
  created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
  updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
  title TEXT NULL,
  metadata JSONB NULL,
  tenant_id VARCHAR(64) NOT NULL DEFAULT 'default'
);

CREATE INDEX ix_conversations_tenant_id_created_at
  ON conversations(tenant_id, created_at);
```

**Semantics**

* Acts as aggregation root for messages
* Created lazily on first `/chat` request
* No hard deletes assumed
* `tenant_id` added by migration `a1b2c3d4e5f6` (ORQ-18); existing rows backfilled to `'default'`

---

### A.2 `messages`

```sql
CREATE TABLE messages (
  id UUID PRIMARY KEY,
  sequence BIGINT GENERATED ALWAYS AS IDENTITY,
  conversation_id UUID NOT NULL REFERENCES conversations(id),
  role TEXT NOT NULL CHECK (role IN ('user','assistant','system')),
  content TEXT NOT NULL,
  created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
  tenant_id VARCHAR(64) NOT NULL DEFAULT 'default'
);

CREATE INDEX idx_messages_conversation_created
  ON messages(conversation_id, created_at);

CREATE INDEX ix_messages_tenant_id_created_at
  ON messages(tenant_id, created_at);
```

**Semantics**

* Ordering guaranteed by database-generated `sequence ASC`
* FK enforces existence of conversation
* `system` role reserved for orchestration
* `tenant_id` added by migration `a1b2c3d4e5f6` (ORQ-18); existing rows backfilled to `'default'`

---

### A.3 `usage_events`

```sql
CREATE TABLE usage_events (
  id UUID PRIMARY KEY,
  provider TEXT NOT NULL,
  model_version TEXT NOT NULL,
  prompt_version TEXT NOT NULL,
  request_id UUID NULL,
  conversation_id UUID NULL REFERENCES conversations(id),
  message_id UUID NULL REFERENCES messages(id),
  input_tokens INTEGER NULL,
  output_tokens INTEGER NULL,
  total_tokens INTEGER NULL,
  latency_ms INTEGER NULL,
  status TEXT NOT NULL,
  error_message TEXT NULL,
  created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX idx_usage_events_request_id ON usage_events(request_id);
CREATE INDEX idx_usage_events_conversation_ts ON usage_events(conversation_id, created_at);
CREATE INDEX idx_usage_events_message_id ON usage_events(message_id);
```

**Critical design note**

* `conversation_id` and `message_id` are **nullable by design**
* Error telemetry must never depend on business data success

---

## Appendix B — `/chat` sequence diagram (textual)

### B.1 Happy path

```
Client
  └─ POST /chat
       └─ generate request_id
       └─ start timer
       └─ BEGIN TRANSACTION
            └─ create Conversation (if needed)
            └─ flush → conversation_id
            └─ insert Message(role=user)
            └─ flush → user_message_id
            └─ execute model (stub)
            └─ insert Message(role=assistant)
            └─ flush → assistant_message_id
            └─ insert UsageEvent (with FKs)
       └─ COMMIT
       └─ return ChatResponse
```

**Guarantees**

* Atomic write-path
* No partial persistence
* Telemetry consistent with business data

---

### B.2 Error path (unexpected failure)

```
Client
  └─ POST /chat
       └─ generate request_id
       └─ BEGIN TRANSACTION
            └─ failure occurs
       └─ ROLLBACK
       └─ BEGIN (best-effort)
            └─ insert UsageEvent(status=error, no FKs)
       └─ COMMIT
       └─ re-raise exception
```

**Guarantees**

* Database consistency preserved
* Error observability retained

---

## Appendix C — Router & import map

### C.1 Canonical router layout

```
app/main.py
  ├─ include_router(ops_router, prefix="/ops")
  └─ include_router(chat_router, prefix="/chat")

app/api/routes/chat.py
  └─ router = APIRouter(tags=["chat"])
```

**Invariant**

* Only one authoritative chat router
* No shadow routers or duplicate includes

---

### C.2 Known anti-patterns (resolved)

* Importing non-existent `app.api.chat`
* Multiple routers defining `/chat`
* Dynamic router discovery

---

## Appendix D — Debug playbook

### D.1 `/chat` missing from OpenAPI

**Symptoms**

* `/chat` not present in `/openapi.json`

**Checks**

```bash
curl -s http://localhost:8001/openapi.json | jq '.paths | keys'
```

**Likely causes**

* Router not included in `main.py`
* Import-time crash in container

---

### D.2 Container exits immediately

**Symptoms**

* `docker compose ps` shows API exited

**Checks**

```bash
docker compose logs api
```

**Common causes**

* Indentation errors
* Invalid imports
* Missing dependencies

---

### D.3 FK violation on `usage_events`

**Symptoms**

```
ForeignKeyViolationError: Key (conversation_id) not present
```

**Cause**

* Logging usage events with FKs after rollback

**Resolution**

* Success telemetry inside transaction
* Error telemetry without FKs

---

### D.4 Verifying DB state

```bash
docker compose exec -T postgres psql -U llmchat -d llmchat -c \
"select role, count(*) from messages group by role;"
```

```bash
docker compose exec -T postgres psql -U llmchat -d llmchat -c \
"select provider, status, conversation_id, message_id from usage_events order by created_at desc limit 5;"
```
### D.5 RequestSizeLimitMiddleware raises `KeyError: 'receive'` under TestClient

**Symptoms**

Pytest fails on requests (typically `POST /chat`) with:

KeyError: 'receive'


originating from:

- `app/http/middleware/request_size_limit.py`

**Cause**

`BaseHTTPMiddleware` in Starlette wraps requests in a way that can make `request.scope["receive"]`
unavailable or unsafe to mutate, depending on the execution path.

**Resolution (validated)**

Use an ASGI middleware (pure `__call__(scope, receive, send)`) or guard for missing `receive`
and fall back to `call_next(request)`.

**Regression test evidence**

- `tests/api/test_chat_guardrails.py` executes via `TestClient` and must pass.
- Passing suite confirms middleware compatibility with Starlette test transport.

### D.6 `ChatService.__init__()` mismatch: missing `timeout_s`

**Symptoms**

Pytest collection/execution fails with:

TypeError: ChatService.init() missing 1 required keyword-only argument: 'timeout_s'


Trigger points observed:

- core contract tests instantiating `ChatService(provider)`
- FastAPI dependency `get_chat_service()` instantiating `ChatService(provider=get_provider())`

**Cause**

`ChatService` constructor changed to require `timeout_s` (keyword-only), but call sites were not updated.

**Resolution (validated)**

- Update all call sites to pass `timeout_s=...`
- Update contract tests accordingly
- Wire a single settings-backed value via DI layer (`app/api/deps.py`)

**Regression evidence**

- `app/tests/core/test_chat_service_contract.py`
- API tests (which hit DI): `tests/api/test_chat_guardrails.py`

---

## Appendix E — Operational sanity checklist

* [ ] Alembic current == heads
* [ ] API container running
* [ ] `/health` responds
* [ ] `/chat` persists messages
* [ ] `usage_events` populated

---

## Appendix F — End-to-End Traceability

### F.1 Purpose

This appendix documents the internal mechanics and validation rules used to achieve **end-to-end traceability** of a single `/chat` execution, reconstructed from a `request_id`.

The objective is to provide **auditable, implementation-level detail** without introducing changes to the primary write-path, schema, or public API surface.

---

### F.2 Traceability Scope

The traceability mechanism is intentionally designed as **read-only and non-invasive**:

* No changes to the `/chat` transactional flow
* No changes to Alembic migrations
* No schema recreation or backfills
* No additional public API endpoints

All reconstruction is performed via **internal services and offline scripts**, operating exclusively on persisted data.

---

### F.3 Reconstruction Flow (D1)

Given a `request_id`:

1. Retrieve all `UsageEvent` records matching the request
2. Select a `primary_event`

   * Prefer `status = success`
   * Fallback to the most recent event otherwise
3. Resolve `conversation_id` from the primary event
4. Load the associated `Conversation`
5. Load all `Message` records for the conversation

   * Ordered deterministically by `sequence ASC`
6. Reconstruct the input/output pair:

   * `output_message` resolved directly from `UsageEvent.message_id`
   * `input_message` resolved as the nearest preceding `user` message

---

### F.4 Edge Case Handling

#### Identical Timestamps

In scenarios where `user` and `assistant` messages share identical timestamps:

* Temporal comparison alone is insufficient
* Positional ordering within the deterministic message list is used
* Backward traversal ensures correct `user → assistant` pairing

This guarantees correctness under high-throughput or low-latency conditions.

---

### F.5 Enum Normalization

Both `Message.role` and `UsageEvent.status` may be represented as enums or strings depending on execution context.

A normalization step is applied:

* Enum values resolved via `.value` when present
* Fully-qualified enum strings reduced to terminal values
* All comparisons performed against lowercase canonical forms

This prevents false negatives during reconstruction and coherence checks.

---

### F.6 Coherence Checks

Each trace reconstruction produces an explicit **coherence report**.

**Checks performed**

* `usage_event_found`
* `single_usage_event`
* `success_has_fks`
* `conversation_found`
* `messages_loaded`
* `input_output_resolved`

Each check records:

* `name`
* Boolean result (`ok`)
* Optional diagnostic detail

---

### F.7 Errors vs Warnings

* **Errors** indicate invariant violations and cause trace failure
* **Warnings** indicate best-effort limitations but allow trace completion

---

### F.8 Example Output (Redacted)

```json
{
  "request_id": "<uuid>",
  "reconstruction": {
    "input_message": { "role": "user", "content": "..." },
    "output_message": { "role": "assistant", "content": "..." }
  },
  "coherence": {
    "errors": [],
    "warnings": [],
    "checks": [
      { "name": "input_output_resolved", "ok": true }
    ]
  }
}
```

---

### F.9 Design Rationale

This traceability design intentionally prioritizes:

* Determinism over heuristics
* Explicit checks over implicit assumptions
* Read-path analysis over write-path modification

The result is a trace system that is **auditable, debuggable, and safe for production environments**.



---

## Appendix G — Provider Abstraction & Determinism Evidence

### G.1 Purpose

This appendix documents the **provider abstraction layer** and the deterministic validation artifacts associated with it.

Scope and constraints:

* No changes to the `/chat` transactional write-path
* No modifications to Alembic migrations
* No changes to persistence models

The objective is to validate provider contracts **before** integrating real LLM vendors, preserving architectural invariants established in previous days.

---

### G.2 Runtime import root (important)

Inside the `api` container, the effective application root is:

```
/app/app
```


As a result:

* Top-level imports are resolved from modules such as `core`, `api`, `models`, `infra`, and `services`
* There is **no synthetic `app.*` package** in runtime

This convention applies consistently to:

* Domain code
* Runners
* Tests

**Quick verification**

Inside container:

```bash
docker compose exec -T -w /app/app api python -c "import sys; print(sys.path); import core; print(core.__file__)"
```

Host execution (repo root):

```bash
PYTHONPATH=app python -c "import core; print(core.__file__)"
```

---

### G.3 Provider abstraction

A provider is modeled via an **async-first port**, fully decoupled from HTTP and persistence concerns.

Key characteristics:

* Providers implement a single operation:

  ```
  ProviderPort.generate(input: ProviderInput) -> ProviderResult
  ```

* `ProviderInput` is domain-only and includes:

  * `request_id`
  * a sequence of domain `ChatMessage`
  * optional runtime hints

* `ProviderResult` is also domain-only and includes:

  * generated `content`
  * required metadata (`provider`, `model_version`, `prompt_version`)
  * optional metrics (`input_tokens`, `output_tokens`, `total_tokens`, `latency_ms`)

Explicit non-goals:

* No database foreign keys in `ProviderResult`
* No `status` field (request outcome is a write-path concern)

This separation preserves **best-effort telemetry** guarantees under failure conditions.



---

### G.4 StubProvider (deterministic, no IO)

A deterministic `StubProvider` is implemented to validate the provider contract prior to real integrations.

Properties:

* Output is deterministically derived from `request_id` and input content
* Configurable simulated latency
* Configurable deterministic error mode
* No external IO
* No persistent side effects

This makes both success and failure paths **fully reproducible**.

---

### G.5 ChatService (DB-agnostic orchestration)

`ChatService` is introduced as a pure orchestration layer:

Responsibilities:

* Accept domain messages
* Invoke the injected provider
* Produce an assistant domain message and provider metadata

Non-responsibilities:

* No database access
* No transaction handling
* No HTTP or FastAPI semantics

The service returns a `ChatServiceResult` containing:

* `request_id`
* `assistant_message`
* `provider_result`

This result is intentionally shaped to be consumed later by the `/chat` write-path.

---

### G.6 Reproducible runners

The following runners provide executable evidence of correctness and determinism.

**Success and error paths**:

```bash
docker compose exec -T -w /app/app api sh -lc 'PYTHONPATH=/app/app python scripts/run_stub_chat.py'
```

**Determinism and sensitivity checks**:

```bash
docker compose exec -T -w /app/app api sh -lc 'PYTHONPATH=/app/app python scripts/run_stub_determinism.py'
```

---

### G.7 Contract tests (host execution)

Contract tests are intentionally pure and do not require database or container execution.

From the repository root:

```bash
pip install -r app/requirements-dev.txt
PYTHONPATH=app pytest
```

Test coverage includes:

* Provider determinism
* Provider error propagation
* Metric coherence
* ChatService behavior and error forwarding

---

### G.8 Design notes

* Provider contracts are validated **before** vendor integration
* Determinism is enforced to simplify debugging and traceability
* Observability concerns remain decoupled from business data persistence
* Integration with `/chat` is intentionally deferred to the next iteration

---

**End of Appendix G**

---

## Appendix H — `/chat` Integration Evidence

### H.1 Purpose

This appendix documents the reproducible evidence for the integration of
`ChatService` into the `/chat` write-path.

The goal of this iteration was **integration without feature expansion**:
- preserve atomicity of the write-path
- preserve flush ordering and foreign key integrity
- validate error propagation and rollback semantics
- provide concrete, repeatable evidence of correct behavior

No changes to the data model or migrations were introduced.

---

### H.2 Provider mode wiring (`STUB_PROVIDER_MODE`)

The active provider mode is controlled via the environment variable
`STUB_PROVIDER_MODE`, allowing deterministic success and failure scenarios.

This variable is injected into the `api` service via Docker Compose and is
consumed by the provider wiring layer when constructing the `StubProvider`.

**Valid values:**
- `ok` (default): provider returns a deterministic response
- `error`: provider raises an exception during generation

**Verification inside the running container:**

```bash
docker compose exec -T api sh -lc \
  'python -c "import os; print(os.getenv(\"STUB_PROVIDER_MODE\"))"'
```

This mechanism enables reproducible validation of both success and error paths
without modifying application code.

### H.3 Endpoint smoke runners (success and rollback)

Two smoke runners are provided to validate the `/chat` endpoint behavior
end-to-end, including persistence and telemetry.

#### H.3.1 Success path

Validates that:
- the user message and assistant message are persisted
- a `UsageEvent` with status `success` is emitted
- foreign keys (`conversation_id`, `message_id`) are present and valid

**Commands:**

```bash
STUB_PROVIDER_MODE=ok docker compose up -d --build

until curl -s -o /dev/null -w "%{http_code}" http://localhost:8001/openapi.json | grep -q 200; do
  sleep 1
done

PYTHONPATH=app python app/scripts/run_chat_endpoint_smoke.py
```
Expected output includes:

```bash
[OK] success path validated
```




#### H.3.2 Error path (rollback validation)

Validates that:
- a provider failure triggers a full transactional rollback
- no new messages are persisted
- a `UsageEvent` with status `error` is emitted
- foreign keys are intentionally omitted (best-effort telemetry)

**Commands:**

```bash
STUB_PROVIDER_MODE=error docker compose up -d --build

until curl -s -o /dev/null -w "%{http_code}" http://localhost:8001/openapi.json | grep -q 200; do
  sleep 1
done

STUB_PROVIDER_MODE=error PYTHONPATH=app \
  python app/scripts/run_chat_endpoint_error_smoke.py
```

Expected output includes:
```bash
[OK] error path validated (rollback + best-effort usage_event)
```
### H.4 Regression gates

The following regression checks must pass after integration:

- **Core contract tests (DB-agnostic):**

```bash
  PYTHONPATH=app pytest -q
```
- **API surface stability:**
  - `/chat` remains the single write-path
  - read-path endpoints (`/conversations`, `/usage-events`) remain unchanged
  - OpenAPI schema is preserved

Successful execution of these checks confirms that the integration
introduced no regressions and preserved all architectural invariants.

### H.5 Guardrails & provider-boundary regression gates (A2/A3)

The following checks validate that input guardrails and provider execution boundaries remain intact.

#### H.5.1 API guardrails (blank + oversized message)

Validates that `/chat` rejects invalid input deterministically:

- blank / whitespace-only message → request rejected
- message exceeding `settings.max_message_chars` → request rejected

**Command:**

```bash
PYTHONPATH=app pytest -q tests/api/test_chat_guardrails.py
```
Expected:

test suite passes

no DB writes are produced for rejected inputs

H.5.2 Provider error normalization (contract-level)

Validates that provider exceptions do not cross the ChatService boundary:

provider failure → ProviderExecutionError raised

original exception is preserved as __cause__ for debugging

Command:
```bash
PYTHONPATH=app pytest -q app/tests/core/test_chat_service_contract.py
```
Expected:

test suite passes

error type and message match the boundary contract

H.5.3 Timeout behavior (optional gate)

If a timeout-mode stub is available (or latency simulation is used),
validate that time-bounded execution produces ProviderTimeoutError.

This check is intentionally contract-level and DB-agnostic.


---

## Appendix J — Operational Hardening & Evidence

### J.1 Internal provider diagnostics logging
Evidence:
- `pytest -q tests/core/test_chat_service_timeout.py -s --log-cli-level=INFO`
- `pytest -q tests/core/test_chat_service_provider_error.py -s --log-cli-level=INFO`

Notes:
- Full exceptions are logged internally.
- Client-facing errors remain sanitized.

### J.2 Telemetry is best-effort (UsageEvent)
Evidence:
- `pytest -q tests/api/test_chat_telemetry_best_effort.py`

### J.3 Request size limit (HTTP 413)
Evidence:
- `pytest -q tests/api/test_request_size_limit.py`
Expected:
- HTTP 413
- Body: `{"detail":"Payload too large"}`

### J.4 Defensive clamps + helpers unit tests
Evidence:
- `pytest -q tests/core/test_limits_helpers.py`

Notes:
- `latency_ms` and token counters are clamped to non-negative values before persistence.

---

## Appendix K — Cost Awareness / MVP

### K.1 Purpose

This appendix documents the MVP cost awareness capability.

Scope and constraints:
- Provider-agnostic estimation based on token counts
- No external calls (no live pricing), no DB access
- No changes to `/chat` contract or write-path semantics

### K.2 Implementation surface

- Pure helper: `app/core/utils/costs.py`
  - `estimate_cost(provider, input_tokens, output_tokens) -> float`
  - Unknown providers return `0.0`
  - Negative token counts are clamped to `0`
- Static pricing table in settings:
  - `Settings.cost_rates_by_provider` (cost per 1K input/output tokens)

### K.3 Reproducible evidence

**Unknown provider + stub (expected 0.0):**

```bash
python -c "from app.core.utils.costs import estimate_cost; print('unknown:', estimate_cost('unknown', 1200, 300)); print('stub:', estimate_cost('stub', 1200, 300))"
```

Expected:
```bash
unknown: 0.0
stub: 0.0
```

**Non-zero example using a demo rate (no external calls):**
Evidence:
```bash
python - <<'PY'
from app.core.settings import settings
from app.core.utils.costs import estimate_cost

settings.cost_rates_by_provider["demo"] = type("R", (), {"input_per_1k": 1.0, "output_per_1k": 2.0})()
print("demo:", estimate_cost("demo", 1000, 500))  # expected 2.0
PY
```
Expected:
```bash
demo: 2.0
```

### K.4 Regression gate
```bash
pytest -q
```

Expected:

test suite passes (warnings allowed)
```bash
- `....................... [100%]`
app/infra/schemas/conversations.py:8
  /home/<redacted>/Cursor/llm-chat-platform/app/infra/schemas/conversations.py:8: PydanticDeprecatedSince20: Support for class-based `config` is deprecated, use ConfigDict instead. Deprecated in Pydantic V2.0 to be removed in V3.0. See Pydantic V2 Migration Guide at https://errors.pydantic.dev/2.12/migration/
    class ConversationSummary(BaseModel):

app/infra/schemas/conversations.py:18
  /home/<redacted>/Cursor/llm-chat-platform/app/infra/schemas/conversations.py:18: PydanticDeprecatedSince20: Support for class-based `config` is deprecated, use ConfigDict instead. Deprecated in Pydantic V2.0 to be removed in V3.0. See Pydantic V2 Migration Guide at https://errors.pydantic.dev/2.12/migration/
    class MessageOut(BaseModel):

app/main.py:65
  /home/<redacted>/Cursor/llm-chat-platform/app/main.py:65: DeprecationWarning: 
          on_event is deprecated, use lifespan event handlers instead.
  
          Read more about it in the
          [FastAPI docs for Lifespan Events](https://fastapi.tiangolo.com/advanced/events/).
          
    @app.on_event("startup")

.venv/lib/python3.13/site-packages/fastapi/applications.py:4576
  /home/<redacted>/Cursor/llm-chat-platform/.venv/lib/python3.13/site-packages/fastapi/applications.py:4576: DeprecationWarning: 
          on_event is deprecated, use lifespan event handlers instead.
  
          Read more about it in the
          [FastAPI docs for Lifespan Events](https://fastapi.tiangolo.com/advanced/events/).
          
    return self.router.on_event(event_type)

-- Docs: https://docs.pytest.org/en/stable/how-to/capture-warnings.html
```

## Appendix L — Structured JSON Logging

### L.1 Purpose

Provide cloud-friendly structured logging (JSON) with request correlation, without logging bodies and without affecting `/chat` semantics.

### L.2 Reproducible evidence

Command:

```bash
pytest -q tests/api/test_structured_logging.py -s --log-cli-level=INFO
```

Expected output shape:

One JSON line to stdout with:

request_id, path, method, status, latency_ms, app_env

Example:
```bash
{"request_id":"...","path":"/health","method":"GET","status":200,"latency_ms":1,"app_env":"development"}
```

## Appendix M — Offline Cost Analytics Pipeline

### M.1 Evidence

```bash
docker compose exec -T -w /app/app api sh -lc \
  'PYTHONPATH=/app/app python scripts/export_usage_events.py --limit 2000'

docker compose exec -T -w /app/app api sh -lc \
  'PYTHONPATH=/app/app python app/scripts/run_cost_report.py --in reports/usage_events.jsonl'
```

M.2 Expected output:
```bash
[OK] exported 42 usage_events -> reports/usage_events.jsonl
=== Cost Report (offline) ===
events_total=42
estimated_cost_total=0.000000

-- Cost by provider --
manual-test cost=0.000000 events=1
stub cost=0.000000 events=37
test cost=0.000000 events=4

-- Cost by status --
error cost=0.000000 events=18
ok cost=0.000000 events=4
success cost=0.000000 events=20

-- Cost by day --
2026-01-14 cost=0.000000
2026-01-15 cost=0.000000
2026-01-16 cost=0.000000
2026-01-20 cost=0.000000
2026-01-28 cost=0.000000
2026-01-29 cost=0.000000
```
M.3 Notes
* DB column is timestamp (verified via \d+ usage_events)
* Output files are written under /app/app/reports/ (gitignored).

## Appendix N — Cost Analytics Artifacts

### N.1 Purpose

Elevate the offline cost analytics pipeline to produce **reproducible, portfolio-grade artifacts**
without modifying the runtime system:

- read-only processing
- no database schema changes
- no Alembic changes
- no changes to `/chat`
- no external calls (no live pricing)
- standard library only (no pandas)

### N.2 Reproducible commands (canonical)

Export a UsageEvent sample as JSONL:

```bash
docker compose exec -T -w /app/app api sh -lc \
  'PYTHONPATH=/app/app python scripts/export_usage_events.py --limit 2000'

```

Generate offline cost reports (console + CSV artifacts):
```bash
docker compose exec -T -w /app/app api sh -lc \
  'PYTHONPATH=/app/app python app/scripts/run_cost_report.py --in reports/usage_events.jsonl'

```
### N.3 Expected artifacts

The report generator writes deterministic CSV files under reports/:

* reports/cost_by_provider.csv
* reports/cost_by_status.csv
* reports/cost_by_day.csv

All CSV files:

* include a header row
* are UTF-8 encoded
* are deterministically ordered (stable sort)
* are generated automatically on every run

CLI confirmations:

* [OK] wrote reports/cost_by_provider.csv
* [OK] wrote reports/cost_by_status.csv
* [OK] wrote reports/cost_by_day.csv

### N.4 CSV schemas

cost_by_provider.csv

Columns:

* provider
* events_count
* estimated_cost

cost_by_status.csv

Columns:

* status (canonical)
* events_count
* estimated_cost

cost_by_day.csv

Columns:

day (UTC date, ISO-8601: YYYY-MM-DD)

events_count

estimated_cost

### N.5 Canonical status normalization (report-only)

The report applies a read-only canonical mapping for aggregation:

* success -> success
* ok -> success
* error -> error
* any other / unknown -> other

This mapping is internal to the report generator.
No values are modified in the database or persisted back.

### N.6 Temporal field note

Day bucketing is derived from the event timestamp field.
The canonical temporal column in the DB is timestamp (previously verified).
The report generator remains defensive and can fall back to created_at if present in JSONL exports.


## Appendix O — Dev Ergonomics: Bind Mount + Pytest

### O.1 Purpose

Improve developer ergonomics in the local dev environment (dev-only), without changing production runtime behavior:

- bind-mount host source code into the `api` container (no rebuild needed for code changes)
- enable `pytest -q` inside the dev container by installing `app/requirements-dev.txt` (dev-only)
- keep existing transactional guarantees and `/chat` semantics unchanged

### O.2 Reproducible commands (canonical)

Use a stable Compose project name to avoid project/context mismatches, and load dev-only credentials from a local env file.

Create a local env file (gitignored) from the example:

```bash
cp .env.dev.example .env.dev
# Edit .env.dev locally (do not commit)

Set the canonical dev project name:
```bash
export DEV_PROJECT=llm-chat-platform-dev
```
Bring up the dev stack (build dev image with test dependencies):
```bash
docker compose -p "$DEV_PROJECT" --env-file .env.dev -f docker-compose.dev.yml up -d --build
```

Verify bind mounts are active:
```bash
docker compose -p "$DEV_PROJECT" --env-file .env.dev -f docker-compose.dev.yml exec -T api sh -lc 'ls -la /app/app | head'
docker compose -p "$DEV_PROJECT" --env-file .env.dev -f docker-compose.dev.yml exec -T api sh -lc 'ls -la /app/tests | head'
docker compose -p "$DEV_PROJECT" --env-file .env.dev -f docker-compose.dev.yml exec -T api sh -lc 'ls -la /app/app/reports | head'
```

Verify Postgres connectivity (optional):
```bash
docker compose -p "$DEV_PROJECT" --env-file .env.dev -f docker-compose.dev.yml exec -T postgres \
  psql -U llmchat -d llmchat -c "select 1;"
```

Run test suite inside the dev container:
```bash
docker compose -p "$DEV_PROJECT" --env-file .env.dev -f docker-compose.dev.yml exec -T -w /app/app api pytest -q
```
## Appendix P — Offline Cost Pipeline Tests: Quality + Determinism

### P.1 Purpose

Add unit tests to harden the offline cost analytics pipeline:

- canonical status mapping (ok -> success, unknown -> other)
- deterministic ordering (provider/status/day)
- stable CSV schema (expected headers)
- invalid JSONL input fails with a clear error (includes line number)

### P.2 Reproducible commands (canonical)

```bash
export DEV_PROJECT=llm-chat-platform-dev

docker compose -p "$DEV_PROJECT" --env-file .env.dev -f docker-compose.dev.yml up -d --build

# Full suite (tests/ + app/tests/) inside dev container
docker compose -p "$DEV_PROJECT" --env-file .env.dev -f docker-compose.dev.yml exec -T -w /app api pytest -q

# Only the offline pipeline tests (focused run)
docker compose -p "$DEV_PROJECT" --env-file .env.dev -f docker-compose.dev.yml exec -T -w /app api \
  pytest -q tests/test_cost_report_pipeline.py
```

### P.3 Notes
Tests run the report script against temporary JSONL inputs and a temporary output directory to keep runs isolated.

pytest.ini is bind-mounted into the dev container at /app/pytest.ini to keep testpaths and cache_dir stable across runs.

---

## Appendix Q — Runtime Observability: Request/Correlation IDs + Health/Readiness

### Goal
Improve runtime operability (SRE/Platform vibes) without modifying DB schema or the `/chat` write-path.
This adds:
- Request ID + Correlation ID propagation (headers + JSON logs)
- Liveness and readiness endpoints (read-only)
- Minimal test coverage

### Q.1 Request ID + Correlation ID

**Headers**
- If request includes `X-Request-ID`, use it as-is.
- Otherwise generate a UUID as `X-Request-ID`.
- If request includes `X-Correlation-ID`, preserve it.
- Otherwise default `X-Correlation-ID = X-Request-ID`.

**Propagation**
- Both IDs are returned in response headers for every HTTP request.
- IDs are included in structured JSON access logs (top-level fields `request_id`, `correlation_id`).

**Repro checks**
```bash
# Preserves incoming IDs
curl -sS -D - -o /dev/null \
  -H "X-Request-ID: req-123" \
  -H "X-Correlation-ID: corr-456" \
  http://localhost:8001/openapi.json

# Generates IDs when missing (expect UUID values)
curl -sS -D - -o /dev/null http://localhost:8001/openapi.json

# Verify logs include request_id + correlation_id
docker compose logs -n 50 api
```
### Q.2 Health / Readiness endpoints

Liveness

GET /healthz

Always returns 200 OK

No DB / Redis calls (safe for liveness probes)

Readiness (best-effort)

GET /readyz

Performs on-demand checks with short timeouts

Returns:

200 OK when checks pass

503 Service Unavailable when any check fails

Never affects /chat and never performs checks on startup

Repro checks
```bash
curl -i http://localhost:8001/healthz
curl -i http://localhost:8001/readyz
```

### Run in dev container:
```bash
docker compose down
docker compose -f docker-compose.yml -f docker-compose.dev.yml up -d --build
docker compose -f docker-compose.yml -f docker-compose.dev.yml exec -T -w /app/app api python -m pytest -q
```
Expected:

Tests validate request/correlation IDs in headers

GET /healthz returns 200 without DB calls (unit/integration)

GET /readyz returns 200/503 using mocked readiness checker

---

## Appendix R — Real Provider MVP: OpenAI behind feature flag, no streaming

### R.1 Goal
Integrate a real LLM provider without changing the `/chat` public contract or breaking write-path atomicity.
Provider selection is controlled via environment variables. No streaming is introduced.

### R.2 Environment variables
- `PROVIDER` (default: `stub`)
  - `stub` | `openai` | `bedrock`
- `PROVIDER_TIMEOUT_S` (default: `12.0`)
- `OPENAI_API_KEY` (required only when `PROVIDER=openai`)
- `OPENAI_MODEL` (default: `gpt-4o-mini`)
- `STUB_PROVIDER_MODE` (default: `ok`)
- `STUB_SIMULATED_LATENCY_MS` (default: `0`)
- `DATABASE_URL` (required for local dev; must match the Postgres container credentials)

### R.3 Local run (dev compose)
Bring up the dev stack:

```bash
docker compose -f docker-compose.dev.yml up -d --build
docker compose -f docker-compose.dev.yml ps
```

Health/readiness:
```bash
curl -sS http://localhost:8001/healthz && echo
curl -sS http://localhost:8001/readyz && echo
```

### R.4 Database migrations (after resetting volumes)
If you recreate the Postgres volume (e.g. docker compose down -v), you must re-apply migrations:
```bash
If you recreate the Postgres volume (e.g. docker compose down -v), you must re-apply migrations:
```

### R.5 Manual /chat smoke (no streaming)
Stub provider (default):
```bash
curl -sS -X POST http://localhost:8001/chat \
  -H "Content-Type: application/json" \
  -d '{"message":"hello"}' | jq
  ```
  Expected: status=success and non-null conversation_id, user_message_id, assistant_message_id.

### R.6 OpenAI provider (real, no streaming)

Set env vars (do not commit secrets):
```bash
export PROVIDER=openai
export OPENAI_API_KEY="***"
export OPENAI_MODEL="gpt-4o-mini"
export PROVIDER_TIMEOUT_S="30.0"
```

Recreate the API container to apply env:
```bash
docker compose -f docker-compose.dev.yml up -d --force-recreate api
```
Smoke:
```bash
curl -sS -X POST http://localhost:8001/chat \
  -H "Content-Type: application/json" \
  -d '{"message":"hello"}' | jq
```
Expected behavior:

status=success when OPENAI_API_KEY is set and valid

status=error with a short safe message when the provider is not configured or fails

Response headers include X-Request-ID and X-Correlation-ID, and request_id in the JSON body matches X-Request-ID

### R.7 Notes

Changing Postgres credentials after the database volume is initialized will not update the internal user password. In dev, prefer recreating volumes (docker compose down -v) and re-running migrations.

Provider errors are normalized and sanitized; secrets and upstream payloads are not returned to clients.
```bash
::contentReference[oaicite:0]{index=0}
```
Note: If your OpenAI account has no active billing/quota, calls may return rate-limit/quota errors (handled as `status=error` with a sanitized message).


## Appendix S — Read-only Conversation Inspection Endpoints

### S.1 Purpose

Add production-style, read-only endpoints to inspect conversations and messages without modifying:
- `/chat` transactional write-path
- database schema / Alembic migrations
- atomicity guarantees

### S.2 Endpoints

1) `GET /conversations/{conversation_id}`

- 404 if not found
- Returns conversation metadata and messages ordered by `sequence ASC`
- Implementation uses two queries (conversation + messages) to avoid N+1 behavior

2) `GET /conversations`

- Pagination: `limit` (default 20, max 100), `offset` (default 0)
- Returns conversation metadata plus `message_count`
- Uses a single aggregated query (`COUNT(messages.id)`) and does not load message content

### S.3 Implementation surface

- `app/services/conversation_query_service.py`
  - Read-only SQLAlchemy async queries only
  - No FastAPI/HTTP semantics
- `app/schemas/conversations.py`
  - Response models for read-path endpoints
- `app/api/routes/conversations.py`
  - Thin HTTP layer calling query service

### S.4 Repro commands

```bash
pytest -q tests/api/test_conversations_read_endpoints.py
```
Manual smoke:
```bash
curl -sS http://localhost:8001/conversations | jq
curl -sS http://localhost:8001/conversations/<conversation_id> | jq
```
### S.5 Invariants preserved

/chat remains the only write-path

No schema changes

Read-only endpoints do not affect atomicity or telemetry behavior

Structured logging and request_id propagation remain unchanged (middleware-based)


## Appendix T — Provider Hardening: Retry & Structured Provider Logging

T.1 Purpose

Introduce resilience and production-grade observability at the provider boundary,
without modifying:

/chat transactional semantics

database schema

Alembic migrations

ProviderPort contract surface

Scope is strictly confined to the OpenAI provider adapter layer.

T.2 Retry Policy (Controlled Backoff)

The OpenAI provider now executes through retry_async(...)
using a configurable RetryPolicy.

Configuration surface (OpenAIProviderConfig):

max_attempts

backoff_base_ms

backoff_max_ms

timeout_s

Retry is applied only for transient conditions:

ProviderErrorKind.rate_limit

ProviderErrorKind.upstream

ProviderErrorKind.timeout

Non-retryable:

ProviderErrorKind.auth

ProviderErrorKind.unknown

other 4xx client errors

Design intent:

No infinite loops

No hidden implicit retries

Explicit retry boundary

T.3 HTTP + Transport Error Normalization

All upstream failures are normalized into ProviderError
before crossing the provider boundary.

Mapping rules:

Condition	ProviderErrorKind
401 / 403	auth
429	rate_limit
5xx	upstream
TimeoutException	timeout
Network / Connect errors	upstream
Other	unknown

Guarantees:

No raw httpx exceptions escape

No provider payload leakage

No API keys exposed

Stable domain-level error contract

T.4 Structured Provider Logging Events

The provider emits structured JSON logs with safe metadata.

Events emitted:

provider.request

provider.retry

provider.response

provider.error

provider.total

Included fields (safe):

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

message content

prompt payload

raw provider responses

API keys

This ensures production-grade observability
while preserving strict data safety.

T.5 Reproducible Evidence

Run full suite (stub mode):
```bash
docker compose -f docker-compose.dev.yml run --rm -e PROVIDER=stub api python -m pytest -q
```

Expected:

All tests pass
Provider retry tests validated
Provider error normalization tests validated
Structured provider logging tests validated

Optional log inspection:
```bash
docker compose logs -n 50 api
```
Expected log events include:
```bash
provider.request
provider.response
provider.retry
provider.error
provider.total
```

T.6 Architectural Impact

The provider layer evolution has progressed through multiple stages:
* Foundation → abstraction introduced
* Hardening → operational guardrails added
* Real Provider → OpenAI MVP implementation
* Resilience → resilience mechanisms + structured logging hardening

The Provider layer now acts as a hardened isolation boundary
between external LLM APIs and core application logic.

No public API changes.
No schema changes.
No write-path changes.

----

## Appendix U — Streaming SSE & Minimal UI

### U.1 Goal

Add streaming SSE to `POST /chat` behind `stream=true`, without breaking the non-stream contract,
without schema changes, and preserving write-path invariants.
Also add a minimal single-file HTML UI for local demo.

### U.2 SSE contract

When `stream=true`, `POST /chat` returns `Content-Type: text/event-stream` and emits:

- `event: token`
  - `data: <string chunk>`
- `event: done`
  - `data: {"request_id":"...","conversation_id":"...","user_message_id":"...","assistant_message_id":"...","status":"success"}`
- `event: error`
  - `data: {"error_kind":"<kind>","retryable":<bool>}`

### U.3 Persistence semantics (stream mode)

- Provider streaming happens outside any DB transaction.
- After the provider finishes, the server opens a single DB transaction and persists:
  - conversation (create/validate)
  - user message
  - assistant message (full accumulated content)
  - usage event (best-effort)
- If `conversation_id` is invalid, streaming emits `event:error` (cannot switch to an HTTP 404 after streaming begins).

### U.5 Repro commands

Canonical green test command:

```bash
docker compose -f docker-compose.dev.yml run --rm -e PROVIDER=stub api python -m pytest -q
```
Smoke streaming test:
```bash
pytest -q tests/api/test_chat_streaming.py
```
Run the API:
```bash
docker compose -f docker-compose.dev.yml up -d --build api
```

Optional manual SSE smoke:
```bash
IP=$(docker inspect -f '{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}' llm-chat-platform-dev-api-1)
curl -N --no-buffer -X POST http://$IP:8000/chat \
  -H "Content-Type: application/json" \
  -d '{"message":"hello","stream":true}'
  ```

### Streaming validation

Canonical test command:

```bash
docker compose -f docker-compose.dev.yml run --rm -e PROVIDER=stub api python -m pytest -q
```

Example curl:

```bash
curl -N -X POST http://localhost:8001/chat \
  -H "Content-Type: application/json" \
  -d '{"message":"hello","stream":true}'
```

Expected SSE events:

- `event: token`
- `event: done`
- `event: error`

Note: the stub provider supports simulated latency via `STUB_SIMULATED_LATENCY_MS`.

### Streaming troubleshooting

Symptom:

- `event: error`
- `data: {"error_kind":"internal"}` with `PROVIDER=openai`

Cause:

- incorrect streaming fallback masked provider errors and silently diverted execution to the non-stream path

Resolution:

- ensure the streaming path uses `ProviderStreamSession` when available and does not swallow provider exceptions

Validation:

- run the `curl -N` streaming test and confirm that `event: token` is emitted before `event: done`
- provider-to-provider fallback is valid only before the first emitted token
- once any token has been emitted, the stream must terminate with `event:error` instead of switching providers

### U.6 Artifacts / files

* app/api/routes/chat.py — streaming branch and SSE generator
* app/api/routes/ui.py — serves the UI page (removed in ORQ-20)
* app/static/chat.html — minimal UI
* tests/api/test_chat_streaming.py — streaming SSE smoke test
----

## Appendix V — AWS Bedrock via Existing Provider Abstraction

### V.1 Goal

Introduce AWS Bedrock as the second real provider without changing:

- database schema
- `ChatService` contract
- `/chat` request/response schema
- streaming persistence semantics

### V.2 Configuration surface

- `PROVIDER=bedrock`
- `BEDROCK_REGION` (required)
- `BEDROCK_MODEL` (required)
- `BEDROCK_PROMPT_VERSION` (default: `v1`)
- `BEDROCK_MAX_ATTEMPTS`
- `BEDROCK_BACKOFF_BASE_MS`
- `BEDROCK_BACKOFF_MAX_MS`
- optional explicit AWS credentials:
  - `AWS_ACCESS_KEY_ID`
  - `AWS_SECRET_ACCESS_KEY`
  - `AWS_SESSION_TOKEN`

### V.3 Provider normalization

`BedrockProvider` preserves the existing provider boundary:

- `generate()` returns a normalized `ProviderResult`
- `stream()` returns `ProviderStreamSession`
- output text is normalized from Bedrock content blocks
- usage is normalized from Bedrock usage metadata
- `model_version` is the configured Bedrock model id
- `prompt_version` is the configured Bedrock prompt version

### V.4 Error and retry boundary

Bedrock-specific failures are mapped into existing provider error kinds:

- auth
- rate_limit
- bad_request
- timeout
- upstream
- unknown

Retry remains adapter-local and is only applied to retryable provider failures.
No raw AWS payloads, request bodies, or secrets are propagated upstream.

### V.5 Validation

Focused regression command:

```bash
.venv/bin/pytest -q tests/core/test_bedrock_provider.py tests/core/test_provider_factory.py tests/core/test_settings_provider_config.py
```

Expected:

- Bedrock provider generate normalization passes
- Bedrock provider stream normalization passes
- Bedrock error normalization passes
- provider factory returns `BedrockProvider` only when required config is present
- settings validation accepts/rejects Bedrock config as documented

## Appendix W — Minimal Provider Resilience Layer

### W.1 Goal

Add a minimal provider resilience layer for MVP hardening without changing:

- database schema
- `/chat` request/response contract
- `ChatService` provider abstraction
- streaming persistence semantics

### W.2 Configuration surface

- `PRIMARY_PROVIDER=stub|openai|bedrock`
- `FALLBACK_PROVIDER=stub|openai|bedrock`
- `PRIMARY_PROVIDER` takes precedence over `provider`
- `FALLBACK_PROVIDER` takes precedence over `fallback_provider`

### W.3 Retry and fallback boundary

- retry remains confined to provider execution
- retry applies only to transient normalized failures:
  - `rate_limit`
  - `upstream`
  - `timeout`
- auth and invalid-request failures are not retried and do not trigger fallback
- fallback is single-hop only:
  - primary provider -> fallback provider

### W.4 Streaming constraint

- fallback is allowed only if the active provider fails before the first emitted token
- after any token has been emitted, fallback is not allowed
- after partial emission, the stream must terminate with `event:error`

### W.5 Validation

Focused regression command:

```bash
.venv/bin/pytest -q tests/core/test_resilient_provider.py tests/core/test_provider_factory.py tests/core/test_settings_provider_config.py tests/core/test_bedrock_provider.py tests/core/test_retry.py tests/core/test_openai_provider_retry.py tests/core/test_chat_service_contract.py tests/api/test_chat_streaming.py
```

Expected:

- retry coverage passes for transient provider failures
- fallback coverage passes for retryable exhaustion
- non-retryable failures do not trigger fallback
- streaming fallback occurs only before first token
- partial stream failures propagate terminal error without fallback
- settings precedence matches documented primary/fallback behavior

## Appendix X — Provider Observability Hardening

### X.1 Goal

Add minimal provider observability hardening for retry/fallback execution paths without changing:

- database schema
- `/chat`
- `ChatService`
- routes
- retry semantics
- functional behavior

### X.2 Cross-provider observability

`ResilientProvider` now emits:

- `provider.fallback`
- `provider.final`

Cross-provider summary fields may include:

- `fallback_used`
- `fallback_from`
- `fallback_to`
- `final_provider`
- `attempts_used`
- `failure_kind`
- `request_id` when already available
- `first_token_emitted` only in the final streaming summary

### X.3 Adapter-local enrichment

OpenAI and Bedrock adapter logs were enriched additively with:

- `failure_kind` alongside existing error classification
- `attempts_used` in `provider.total`
- `final_provider`
- `fallback_used=false` in adapter-local totals

### X.4 Bedrock streaming parity

The Bedrock inline streaming path now emits:

- `provider.stream.complete`
- `provider.stream.error`

### X.5 Focused validation

Validation tests covered:

- resilient provider observability
- OpenAI provider logging
- Bedrock provider logging

## Appendix Y — Conversation Read Endpoint Test Reliability

### Y.1 Goal

- stabilize read-endpoint test reliability
- remove environment-coupled DB/DNS dependency from the affected test module

### Y.2 Scope

- only `tests/api/test_conversations_read_endpoints.py`
- test-local stubbing at the `ConversationQueryService` boundary
- no production code changes

### Y.3 Files changed

- `tests/api/test_conversations_read_endpoints.py`

### Y.4 Validation

Commands:

- `./.venv/bin/pytest -q tests/api/test_conversations_read_endpoints.py`
- `./.venv/bin/pytest -q tests/api`

Results:

- focused module passed
- broader API run did not complete within the observed timeout window

### Y.5 Invariants preserved

- no route changes
- no domain changes
- no DB schema changes
- no provider changes
- no streaming changes

## Appendix Z — Minimal CI Baseline

### Z.1 Goal

- add a minimal pre-merge and push quality signal
- validate a narrowed deterministic pytest baseline
- validate the default Docker image build path

### Z.2 Scope

- only `.github/workflows/ci.yml`
- no production code changes
- no Dockerfile changes
- no Makefile changes

### Z.3 Commands encoded in CI

- `python -m pip install --upgrade pip`
- `python -m pip install -r app/requirements.txt -r app/requirements-dev.txt`
- `python -m pytest -q tests/core tests/api/test_health_readyz.py tests/api/test_request_ids.py tests/api/test_request_size_limit.py tests/api/test_structured_logging.py`
- `docker build -t llm-chat-platform:ci .`

### Z.4 Invariants preserved

- no runtime architecture changes
- no provider changes
- no `/chat` changes
- no `ChatService` changes
- no DB schema or migration changes
- no persistence, streaming, or telemetry behavior changes

## Appendix AA — Minimal Redis Response Cache

### AA.1 Goal

- add a minimal Redis response cache for non-streaming `/chat`
- preserve the existing transactional write-path
- keep streaming behavior unchanged
- keep Redis degradation best-effort

### AA.2 Scope

- non-streaming `/chat` requests only
- explicit cache bypass for `stream=true`
- minimal TTL-based cache behavior only
- no invalidation strategy beyond TTL
- no provider-specific cache branching

### AA.3 Effective behavior

- cache lookup occurs only in the non-streaming `/chat` path
- cache hits reuse only the minimum data required by the existing write-path
- cache misses fall through to normal provider execution
- successful non-streaming executions are written to cache only after successful transaction commit

### AA.4 Failure behavior

- Redis read failures are non-fatal
- Redis write failures are non-fatal
- request execution continues normally when Redis operations fail

### AA.5 Invariants preserved

- `/chat` remains the only write-path
- persistence remains atomic and consistent
- domain services remain provider-agnostic
- no provider-specific logic was added to routes or domain services
- no DB schema or migration changes were introduced
- no retry/fallback semantic changes were introduced
- streaming behavior remains unchanged
- telemetry remains best-effort

## Appendix AB — Signal-Based Routing Hardening

### AB.1 Goal

- harden the existing routing seam without changing the `/chat` contract
- remove free-text parsing from domain routing decisions
- keep heuristic activation reversible and shadow evaluation isolated

### AB.2 Scope

- `RoutingContext` reduced to provider-agnostic MVP signals
- application-wired signal extraction for `message_length`, `estimated_tokens`, and `primary_provider_available`
- deterministic `HeuristicRoutingPolicy` thresholds
- best-effort shadow comparison with `routing.shadow_divergence`
- additive settings and test coverage only

### AB.3 Explicit non-goals

- no ML routing
- no synchronous historical reads in the routing critical path
- no DB writes for routing or routing outcome collection
- no streaming contract changes
- no public `/chat` API changes

### AB.4 Outcome contract

The routing outcome contract is defined as a post-request shape with:

- `final_status`
- `failure_kind`
- `stream_completed`
- `latency_bucket`
- `final_provider`
- `fallback_used`

This contract is intentionally kept out of synchronous routing decisions and out of the write-path.

### AB.5 Validation evidence

Commands executed:

- `pytest -q tests/core/test_static_routing_policy.py tests/core/test_heuristic_routing_policy.py tests/core/test_provider_factory_routing.py tests/core/test_chat_service_routing.py tests/core/test_settings_provider_config.py tests/core/test_routing_signals.py`

Observed result:

- `29 passed`

### AB.6 Invariants preserved

- `StaticRoutingPolicy` remains the default routing mode
- no provider-specific logic was added to routes or domain services
- no DB schema or migration changes were introduced
- no transactional write-path changes were introduced
- streaming behavior remains unchanged
- shadow routing is best-effort and log-and-discard on failure

## Appendix AC — Routing MVP Audit Fixes

### AC.1 Goal

- resolve the post-audit MVP cleanup required before ORQ-4 closure
- remove unused routing contract fields from the MVP surface
- make `estimated_tokens` semantics explicit and defensible

### AC.2 Effective fixes

- removed `timeout_budget_s` from `RoutingContext` because it had no assigned value and no runtime use
- removed `message_count` from `RoutingContext` because it did not participate in routing decisions
- documented `estimated_tokens` as a best-effort, provider-agnostic proxy

### AC.3 Validation evidence

Commands executed:

- `pytest -q tests/core/test_static_routing_policy.py tests/core/test_heuristic_routing_policy.py tests/core/test_provider_factory_routing.py tests/core/test_chat_service_routing.py tests/core/test_routing_signals.py`

Observed result:

- `14 passed`

### AC.4 Invariants preserved

- no `/chat` public contract changes
- no streaming changes
- no DB reads or writes were added to routing
- no provider-specific logic was added to routes or domain services
- `StaticRoutingPolicy` remains the safe default

## Appendix AD — Bedrock Runtime Validation

### AD.1 Purpose

Document the successful AWS Bedrock runtime validation performed after AWS restored model access for the account.

### AD.2 Scope

This section records reproducible evidence for the Bedrock runtime path only. It does not introduce new behavior and it preserves:

- `/chat` as the only write-path
- provider-agnostic domain services
- streaming SSE behavior
- atomic persistence
- best-effort telemetry
- no provider-specific logic in routes or domain services

### AD.3 Configuration used

- AWS CLI identity: `arn:aws:iam::545009831299:user/cli-bedrock`
- Region: `us-east-1`
- Model: `nvidia.nemotron-nano-12b-v2`
- Bedrock configuration was passed to the dev API container via `docker-compose.dev.yml`
- `BEDROCK_REGION` and `BEDROCK_MODEL` were also set in the local environment

### AD.4 Reproducible commands

```bash
docker compose -f docker-compose.dev.yml ps
aws bedrock list-foundation-models --region us-east-1
aws bedrock-runtime converse --region us-east-1 --model-id nvidia.nemotron-nano-12b-v2 --messages '[{"role":"user","content":[{"text":"hello"}]}]'
curl -sS -X POST http://localhost:8001/chat -H "Content-Type: application/json" -d '{"message":"hello from Bedrock"}' | jq
curl -N --no-buffer -X POST http://localhost:8001/chat -H "Content-Type: application/json" -d '{"message":"hello from Bedrock streaming","stream":true}'
docker compose -f docker-compose.dev.yml exec -T postgres psql -U llmchat -d llmchat -c "select provider, status, model_version, input_tokens, output_tokens, total_tokens from usage_events order by timestamp desc limit 10;"
```

### AD.5 Expected results

- `aws bedrock list-foundation-models` confirms model visibility only
- `aws bedrock-runtime converse` succeeds and validates real non-streaming inference
- `/chat` non-streaming returns `status=success`
- `/chat` streaming emits SSE `token` events followed by `done`
- `messages` contains balanced user and assistant records
- `usage_events` records successful Bedrock telemetry with populated token counts

### AD.6 Evidence summary

Observed Bedrock telemetry fields in `usage_events`:

- `provider=bedrock`
- `status=success`
- `model_version=nvidia.nemotron-nano-12b-v2`
- `input_tokens`
- `output_tokens`
- `total_tokens`

The earlier platform error was `bedrock provider not configured`. The root cause was missing `BEDROCK_REGION` and `BEDROCK_MODEL` in the dev API container environment. After adding those values to `docker-compose.dev.yml` and `.env`, Bedrock worked end-to-end.

### AD.7 Troubleshooting notes

- `aws bedrock list-foundation-models --region us-east-1` only confirms availability metadata and does not validate inference
- AWS CLI `converse-stream` was not available in this environment, so streaming validation was performed through the platform `/chat` SSE path

### AD.8 Invariants preserved

- `/chat` remained the only write-path
- persistence remained atomic and consistent
- the provider layer remained provider-agnostic at the domain boundary
- streaming behavior remained intact
- telemetry remained best-effort even on failure
- no provider-specific logic was added to routes or domain services

## Appendix AE — Isolated reranker benchmark telemetry

ORQ-22 emits three experiment-only structured events through the existing Python logging seam:

- `reranker.request`: `backend`, `model`, `candidate_count`, `outcome`
- `reranker.response`: the request fields plus `latency_ms`
- `reranker.error`: the request fields plus `latency_ms` and normalized `error_kind`

The payload allowlist excludes query text, document text, credentials, and raw provider payloads.
Telemetry is best-effort: sink failure is swallowed and cannot fail or change a benchmark result.
These events are not wired into `/chat` or any production retrieval path.

## Appendix AF — ORQ-25 RAG generation and feedback evidence

### AF.1 Runtime order and transaction boundary

With `CHAT_RAG_AUGMENTATION_ENABLED=true`, `POST /chat` resolves retrieval before entering either
business persistence mode:

```text
tenant/request context
  -> short-lived DATABASE_URL_APP session
  -> RetrievalPipeline.retrieve(request_id, query)
  -> rollback auto-begun read transaction
  -> close RAG session
  -> non-stream: open the existing business transaction
     stream: create provider stream, then persist once after completion
```

The retrieval timeout covers the complete pipeline. Any failure returns an empty RAG context and
generation proceeds. Because resolution finishes before the streaming response is created,
retrieval cannot fail after token emission and does not alter provider fallback semantics.

### AF.2 Metadata and source contract

The canonical provider metadata shape is:

```json
{
  "rag": {
    "schema_version": "rag-generation-v1",
    "sources": [
      {
        "citation": "S1",
        "document_id": "<uuid>",
        "chunk_id": "<uuid>",
        "rank": 1,
        "truncated": false,
        "content": "<bounded chunk text>"
      }
    ]
  }
}
```

The provider prompt receives content; public JSON and SSE `done` receive only the citation label,
document/chunk identifiers, and rank. Logs receive neither query nor chunk text. Defaults are five
sources, 4,000 characters per source, 12,000 total context characters, and a 30-second whole-
pipeline timeout. All limits must be positive.

### AF.3 Feedback contract

```text
PUT /chat/messages/{assistant_message_id}/feedback
{"rating":"up"}  or  {"rating":"down"}
```

The route updates the existing successful assistant UsageEvent. Identical retries keep
`feedback_updated_at` unchanged; a changed rating advances it. Tenant mismatch and an invalid
target are indistinguishable `404` responses, while multiple matching historical UsageEvents
return `409`. The migration is additive and reversible and enforces `up`/`down` with a database
check constraint.

### AF.4 Focused validation

The deterministic suites are located in:

- `tests/core/test_rag_generation.py`
- `tests/core/test_settings_chat_rag.py`
- `tests/api/test_chat_rag_generation.py`
- `tests/api/test_chat_rag_dependency.py`
- `tests/api/test_chat_feedback.py`

Real-Postgres migration checks remain opt-in through the existing `postgres` marker and
`RAG_TEST_DATABASE_URL` convention.

## Appendix AG — ORQ-39 closure and ORQ-40 status

Status reconciled on 2026-10-07. ORQ-39 closed locally as **INCONCLUSIVE** during
T5 preparation: `bound_gate` could not certify the complete T6 plan. No
registration, power analysis or held-out evaluation was completed. Development
remains exploratory, establishing neither efficacy nor inefficacy of semantic
memory. Closure is not comprehensive acceptance: the preserved matrix contains
16 PASS, 15 FAIL (unfulfilled or incompletely demonstrated requirements) and
8 NOT_APPLICABLE. The documentary trace is not execution of a complete terminal
validator and makes no empirical underpower claim.

Historical local evidence is under
`.framework/orqs/ORQ-39-conversational-semantic-memory/evidence/checks/documentary-closure/`:
`closure-report.md`, `decision-trace.json`, `acceptance-matrix.json`,
`task-status.json` and `validation.json`. That snapshot records 217 passing
hermetic tests; these were not rerun for this documentation reconciliation.
It also discloses six pre-existing honesty findings in the ignored predecessor
spec. Its then-provisional successor and pending Git actions describe the
closure-time snapshot, not the current state. PR #13 subsequently merged into
`main` at `0c4e776f91f91949d9d17e3e97da6fdd9dc76397`.

At the 2026-10-07 snapshot, ORQ-40 was reserved and **Planned / Plan**, with its own dataset, held-out,
hypothesis and prospective registration. A uses E-BM25 over out-of-window turns;
B uses dense retrieval over exactly those turns; C uses dense retrieval over
deterministic query-blind facts from those turns, including distractors. The
primary endpoint is delivered evidence coverage after common packing. The
12000-character total budget is an independent prospective ORQ-40 decision,
not a conclusion from ORQ-39. There is no reader, generation, LLM extractor or
lifecycle. The instrument, design review and checkpoint remain incomplete;
implementation and execution were not authorized. This is the historical plan
snapshot; see the administrative disposition below for current status.

No semantic-memory runtime integration occurred. This documentary update
changes no production contract, scientific contract, dataset, result, frozen
parameter, runtime, migration or CI configuration. Governance synchronization
receipts belong in the local ORQ-40 handoff under the hybrid artifact policy;
neither Git integration nor documentary closure alone implies Fully Synced.

### ORQ-40 administrative disposition (2026-10-08)

The operator administratively closed ORQ-40 as **BLOCKED / RESEARCH LINE
DEFERRED**. The scientific neutrality gate remains BLOCKED and has no scientific terminal
state. No retrieval or development/held-out evaluation ran. The earlier local
encoder smoke test is not scientific evaluation; this administrative closure
ran no models or embeddings and created no checkpoint, registration or freeze
decision. No runtime-readiness claim follows. This disposition
preserves the sealed corpus (2,704 files; 157,254,367 bytes) and all prior
technical artifacts, including the frozen counts Fd=3,158 and Fh=12,856.

Reopening would require all three items: demonstrated independence of
conceptual groups; resolution of query/fact-template lexical alignment or an
acceptable documented bound; and completed human entailment and EN/ES review,
plus explicit operator reauthorization before any evaluation. There is no
automatic reopening. ORQ-40 provides zero scientifically usable evidence for a
new capability; static facts remain disabled. No research follow-up, runtime
measurement or traffic splitting is initiated. The approved sequence remains
ORQ-40 → Production Retrieval Graduation → Routing Evidence Dataset → Offline
ML Routing Baseline (only if signal) → AI Green. As of 2026-10-08, Production
Retrieval Graduation was the next proposed step, unreserved ORQ-41, and could
use only prior accumulated evidence-backed retrieval capabilities. Unsupported
capabilities remained disabled; flags and rollback were mandatory, and runtime
readiness was explicitly unclaimed until demonstrated in graduation. Carry ORQ-37 debt
forward: failed or unmeasured gates remain failed or unmeasured. Define
operational acceptance criteria before measuring isolation, context delivery,
failure behavior, latency, cost, streaming and rollback. The administrative
deferral records all three conditions: concrete blockers (the three evidence
items above), unsupported capabilities remain disabled, and no runtime
readiness claim. All system invariants remain unchanged.

### Post-ORQ-41 status (2026-11-12)

ORQ-41 Production Retrieval Graduation completed its authorized 168-request
operational campaign: USD 4.00469664 settled under the USD 5.00 cap, with 338
ledger entries and a `CAMPAIGN_CLOSED` receipt. Governance was read back as
Fully Synced. This operational result is not a scientific graduation claim;
the result supports only the approved operational workload and does not claim
scientific retrieval quality or general runtime readiness. ORQ-42 Routing
Evidence Dataset is the next proposed step and remains an unreserved roadmap
placeholder. The Offline ML Routing Baseline remains conditional on ORQ-42
producing useful signal.

### Routing planning update (2026-11-14)

ORQ-42 Routing Evidence Dataset is now reserved at `46a1b45` on
`orq/ORQ-42-routing-evidence-dataset`. Its scope is bounded offline evidence:
capability eligibility, calibrated quality and cost/latency comparison against
a fixed-model baseline. Planning does not authorize implementation, candidate
models, paid measurements or production policy activation. Existing static
routing and retry/fallback/SSE behavior remain unchanged. ORQ-43 remains
conditional; RAG remediation and future AI Green work remain separate.

## Appendix AH — ORQ-42 T10-T11 preparatory implementation (2026-11-17)

The revised ORQ-42 authorization covers a bounded T10-T11 subdelivery. The
implementation adds optional Vertex generation settings (`vertex_project_id`,
`vertex_location`, `vertex_model`, `vertex_max_output_tokens`, prompt version,
retry count and backoff values), lazy Application Default Credentials (ADC)
token loading, and an isolated Vertex adapter for REST generation and
incremental streaming. The adapter uses `google-auth[requests]==2.62.2` and
keeps credential discovery out of application startup.

ADC resolution reads the explicitly configured credential file or the standard
local ADC file, then falls back to attached compute identity. It does not invoke
the Cloud SDK/gcloud CLI or infer a project; the Vertex project remains an
explicit setting. Executable federation credentials, including nested
executable sources, are rejected before library loading. Credential files are
assumed deployment-controlled and not concurrently replaced: the executable
source check and google-auth loader open the file separately. A narrow
`DeprecationWarning` filter in the local ADC file test covers the current
`load_credentials_from_file` deprecation. The timeout bounds the caller's wait,
but Python cannot forcibly stop an already-running credential worker thread; the
in-flight operation is shared rather than duplicated.

These are preparatory adapter capabilities only. Settings continues to accept
`stub`, `openai` and `bedrock` as primary/fallback providers and rejects
`vertex`; direct factory construction also returns a disabled Vertex provider.
The adapter is not eligible for `/chat`, runtime fallback or production
activation. No deterministic routing integration, cache behavior change, live
inference, paid comparison, model selection, runtime-readiness claim or ORQ
closure follows from this subdelivery. Prior offline-planning text above is
retained as historical scope.

The following joint hermetic regression command completed with **133 passed in
0.36s** under `-W error`:

```sh
.venv/bin/python -m pytest -q tests/core/test_google_adc.py tests/core/test_vertex_config.py tests/core/test_vertex_provider.py tests/core/test_settings_provider_config.py tests/core/test_provider_factory.py tests/core/test_provider_factory_routing.py tests/core/test_static_routing_policy.py tests/core/test_heuristic_routing_policy.py tests/core/test_routing_signals.py tests/core/test_chat_service_routing.py tests/core/test_resilient_provider.py tests/core/test_provider_rag_payloads.py tests/core/test_retry.py -W error
```

It used fake ADC credentials and `httpx.MockTransport`; no live credentials,
inference, or external network were used. A fresh focused run of
the three T10-T11 test modules completed with **78 passed in 0.24s** under
`-W error`.

The native Terra implementation review approved only this isolated,
runtime-disabled T10-T11 preparation. It had reduced same-provider independence
and was not an external bridge attestation. Review evidence is recorded at
`.framework/orqs/ORQ-42-routing-evidence-dataset/execution-review/t10-t11-terra-review.md`.
Neither test run nor review establishes cache or cross-layer cancellation
readiness, deployed identity/IAM eligibility, live model quality, billing,
runtime activation or ORQ closure. At the time of this subdelivery, T12-T16
were not authorized.

## Appendix AI — ORQ-42 bounded T12 preparation (2026-11-17)

T12 adds a neutral observation seam over the same `ProviderInput` instance used
for provider resolution and generation. The canonical provider-message preview
reuses the shared memory/RAG formatter without recording the C1 prompt-mapping
observation; the dispatch formatter still records its existing mapping once.
The internal `RoutingContext` can carry immutable `EnvelopeSignals`: canonical
character and UTF-8 byte totals, message count, history/memory/RAG presence,
requested output and a deterministic fingerprint of canonical roles/text,
requested controls and stream mode. These are descriptive inputs, not token
counts, model-quality evidence, telemetry or content logging.

Envelope observation is opt-in on the application context builder and defaults
off. The standalone deterministic policy defaults to exact static-policy
delegation and has no production assessment producer. Its isolated alternative
rule requires bound capacity assessments and matching quality evidence; tests
exercise that contract with synthetic values only. This establishes no real
destination eligibility or quality. Settings
continues to accept only the existing `static` and `heuristic` runtime policies,
and direct composition rejects the new policy mode. Vertex remains ineligible
as a runtime provider. No deterministic policy is activated, and T12 changes no
cache, route, provider port, persistence, SSE or cross-layer stream-ownership
behavior.

The ORQ owner's final joint hermetic regression run completed with **271 passed
in 0.64s** under `-W error`; the exact command is recorded in the local ORQ
implementation evidence. A fresh Terra review approved T12 preparation only,
with reduced same-provider independence, and its focused validation completed
with **112 passed** under `-W error`. Review record:
`.framework/orqs/ORQ-42-routing-evidence-dataset/execution-review/t12-terra-review-r2.md`.
R2 supersedes the earlier review. The implementation record and review confirm
that these tests use synthetic local assessments only and establish no
production eligibility, quality, cache or cross-layer ownership readiness.
At the time of this subdelivery, T13-T16, candidate/model selection, inference,
paid comparison, activation, deployment, commits and ORQ closure were not
authorized.

## Appendix AJ — ORQ-42 bounded T13 cache and evidence preparation (2026-11-17)

T13 extends cache admission and request-level evidence while preserving the
existing `/chat` write path, response-cache key/payload shape, provider contract,
and streaming behavior. The application cache policy preserves the existing RAG
then EBM25 bypass precedence and adds bypasses for deterministic routing and
Vertex primary/fallback configuration. Streaming remains unconditionally
bypassed. These new configuration cases remain runtime-ineligible; they do not
activate deterministic routing or Vertex.

Production `/chat` composition takes one deep Settings snapshot for provider
resolution, routing-context construction, timeout, and provider construction. An
opaque execution-configuration identifier derived from safe cache/policy settings
binds the resulting `ChatService` to that snapshot. Cache lookup and accepted-hit
handling require the service binding, captured scope, and current scope to match
with no cache bypass. The route rechecks before scheduling a write and immediately
before post-commit write dispatch. A hit returned after its admission becomes
stale is discarded. The existing tenant namespace and cache key remain unchanged;
these checks do not repair legacy key omissions, validate historical entries, or
revoke Redis work after dispatch.

Cached responses retain their stored content and provider/model identity in the
existing result path, but cached token and latency fields are null so they are not
represented as current inference usage. Accepted hits emit a separate best-effort
evidence record with no current selection, generation, cached source identity,
usage, cost, or fallback. The legacy `UsageEvent` schema and writer are unchanged
and coerce those null token counts to zero; the durable row still has no cache
flag. Normal successful cache-hit turns continue through the existing atomic
persistence transaction.

Generation evidence is emitted best-effort as allowlisted JSON in the log message
and describes the actual generation attempt, including selected identity, explicit
fallback dispatch when known, nullable usage, and service timing. Final provider
and model identity is retained only when the upstream pair exactly matches the
configured selected or fallback pair; an injected provider without a routing
decision or an unrecognized version alias therefore has null final identity and
no corresponding cost estimate. Token counters may still be reported when valid.
This is a privacy/trust boundary, not a model registry or alias-resolution system.
Raw prompts, answers, metadata, credentials, raw exception text, and cache-hit
source identity are excluded. A dated price snapshot may estimate final-generation
cost only after a successful result with a trusted identity pair, valid usage, and
a known rate. Unknown values remain null; request-total and failed-attempt charges
remain unknown. Evidence is not a record of persistence success or provider
billing. Existing routing, provider-error, retry/fallback, token, done, and error
semantics are preserved.

The owner joint hermetic regression run on the reviewed T13 implementation passed
**319 tests in 0.70s** under `-W error`; the exact command and review evidence are
recorded in the local ORQ implementation record. A separate focused native Terra
run passed **57 tests** across cache admission, evidence, service/factory routing
and resilience. Review independence is reduced because it used the operator-
selected native Terra path. Both runs used local test doubles; no live credentials,
inference, external model calls or runtime activation were used. These tests do not
establish production readiness, model quality, billed amounts, or write/cache
correctness outside the covered cases. T14-T16, candidate/model selection, live
inference, paid comparison, activation, deployment, commits and ORQ closure were
outside this preparation. At that point legacy heuristic caching was not repaired
or newly certified; see Appendix AL for the later bounded correction and limits.

## Appendix AK — ORQ-42 bounded T14 stream ownership (2026-11-17)

T14 corrects stream ownership across the route, service, resilience wrapper,
and existing OpenAI and Bedrock adapters. Explicit close covers sessions before
the first pull, repeated or concurrent close, pending and later pulls, and
acquired primary or fallback sessions. Cancellation does not initiate fallback;
fallback remains unavailable after a fragment. The service delegates shared
final-result isolation to the provider, so it cannot guarantee isolation for a
provider that does not protect its own shared result. Shared injected clients
remain open.

On finalization or disconnect the route starts shielded cleanup and waits up to
one second. If cleanup stalls or route cancellation recurs, the task remains
retained and its outcome is observed; cleanup failure does not replace the
original error or cancellation. Upstream cleanup can remain pending until it
cooperates. A blocking SDK call or worker thread can outlive asyncio cancellation;
late Bedrock acquisition is cleaned up after the call returns. These guarantees
do not establish that remote generation stopped.

The owner joint hermetic regression passed **231 tests** under `-W error`.
Independent implementation review passed with **98 focused tests** under default
warning handling; review independence is reduced by the same-provider path.
The tests use local doubles and do not establish live provider behavior or production readiness. No paid
calls or production activation were performed for this work. Provider contracts,
SSE framing, atomic persistence and the no-fallback-after-fragment rule remain
unchanged.

T15 subsequently assessed reachability and existing evidence without live calls
and retained **KEEP_STATIC**. Normal request paths do not supply an output-token
reservation, real capacity and quality assessments are absent, and the trigger's
reachability remains unknown. The evidence does not justify a live comparison.
This is an evidence decision, not proof that the trigger cannot occur.

## Appendix AL — Post-T16 bounded cache-key isolation (2026-11-17)

Following the historical T13 and T16 evidence and limits, the response-cache
fingerprint now uses version 2 and includes the routing policy, message-length and
estimated-token thresholds, primary-provider availability, and Bedrock region.
It also retains the configured primary/fallback providers, model choices, Bedrock
prompt version and stub mode, alongside the assembled bounded message window.
The tenant namespace remains `chat:response:{tenant_id}:{sha256}`. Version 2
produces cold misses for legacy entries; there is no Redis deletion or migration.

This is a bounded configuration distinction, not complete execution isolation:
account identity and timeout, retry/fallback and dynamic health behavior are not
captured. Existing bypasses and eligibility limits remain in force. The owner
regression passed **99 tests** under `-W error`. Independent review approved the
scoped initial-selection isolation, with **47 focused tests** passing under
`-W error`; review independence is reduced by the same-provider path. These
results do not establish full AC17 cache isolation or supersede the historical
limits of T13 and T16.

## Appendix AM — ORQ-42 validation result (2026-11-18)

The operator-directed AC17 amendment narrows cache acceptance to documented
configuration identity and admission bounds; the original broader condition and
its partial review remain historical. Formal validation left ORQ-42 **Blocked /
Validate**: AC12 still needs candidate-specific eligibility evidence and AC15
still needs explicit capacity-boundary and unreachable-trigger tests. The
disposition remains KEEP_STATIC; no live quality, account readiness or routing
activation is implied.

The local CI-equivalent pytest run passed **970 tests**, with **276 skipped**;
the focused hermetic run passed **382 tests** with `-W error`. The historical
GitHub Actions CI success for the existing HEAD predates the uncommitted
implementation and does not validate it. The native independent review has
reduced same-provider independence. No paid comparison, commit, deployment or
governance sync occurred during validation.

## Appendix AN — AC12 and AC15 isolated remediation (2026-11-18)

After the blocked validation recorded above, an isolated matcher was added for
caller-trusted candidate records. It checks exact project, model, location and
transport and independently bounds configured and requested output against a
supplied ceiling. Invalid or duplicate records fail closed. The record identity
does not authenticate its issuer; the matcher is not connected to runtime
composition or Vertex output serialization and establishes no real model, IAM,
quota, account or quality eligibility.

Separate tests exercise the dormant policy using arbitrary synthetic capacity
units, including equality, one-above and a finite input set where the alternative
is unreachable. These are fixture properties, not model token limits or proof of
real trigger reachability. The owner joint hermetic run passed **395 tests** under
`-W error`; a fresh native Terra review passed **102 focused tests** under
`-W error`, with reduced same-provider independence. Final criterion disposition
remains pending. KEEP_STATIC remains operational and no real model, credential,
paid call, deployment or closure was authorized by this remediation.

## Appendix AO — ORQ-43 manual catalog implementation

The global catalog is empty by default and is validated with effective settings
as one startup generation. Optional `/chat` model selection bypasses cache and
cross-provider fallback; Vertex requires the separate default-off gate. Static
and fallback Vertex guards remain. Manual routing evidence keeps unknown final
identity and cost null; the legacy usage writer still maps unknown counts to
zero.

Hermetic HTTP tests exercise invalid admission before side effects, two tenants,
cache bypass, stream and non-stream execution, an in-flight generation change,
output caps and failure without fallback. The real Vertex adapter is exercised
through a mock HTTP transport and fake token provider, including context and
usage finalization. These tests make no paid calls and do not establish live
model eligibility, account access, capacity, quality or price.

## Appendix AP — ORQ-44 Stage A deterministic conversation titles (2026-11-30)

Stage A persists a deterministic title with each new conversation (§15.11). The title service is a
pure standard-library function; the routes only call it where they already construct the
`Conversation`, inside the existing transaction of both `/chat` paths. No model, executor, queue,
extra transaction, endpoint, schema change, dependency or provider logic was added, and
`CONVERSATION_TITLE_ENABLED` is `false` by default.

Evidence:

* Title rules: 39 tests (`tests/core/test_conversation_title.py`), including boundaries,
  supplementary characters and a seeded property test; six deliberate mutations of the rules were
  each caught.
* Settings: 18 tests cover the defaults, environment parsing and the 20 to 255 bound at startup.
* Routes: 14 tests drive the real `/chat` (streaming and non-streaming) and `/conversations`
  routes through a real SQLAlchemy session on SQLite: persistence, the configured bound, rollback
  after an injected database failure, continuation and legacy rows never gaining a title, the
  flag-off baseline (same SSE sequence, `done` keys and usage events), two-tenant isolation and
  the absence of any rename endpoint.
* PostgreSQL: 10 tests, executed and not skipped, against `pgvector/pgvector:pg16` (PostgreSQL
  16.14) migrated to Alembic head `e4b7f21c9a06`, where `conversations.title` is
  `character varying(255)`. They cover persistence in a real transaction, a 255-character title of
  supplementary characters read back unchanged, the column boundary (255 accepted, 256 rejected),
  rollback after a trigger-injected failure in both modes, and two-tenant isolation. The CI
  workflows do not run `postgres`-marked tests, so this evidence is local.
* Whole backend tree, hermetic: 2,324 passed, 340 skipped.
* Frontend (`llm-chat-platform-web`): the sidebar shows the title in place of the message count
  and keeps the short id; a null, empty, whitespace-only or absent title keeps the previous label;
  110 tests pass (98 before), with lint and type checks clean.
* Manual local run: against a local PostgreSQL, with the stub provider and with the real chat
  providers, the sidebar showed each conversation's title, equal to its first message by design.

Not established: any deployment, a CI database job, a browser-rendered visual check by the agent,
and any model-generated title (that is Stage C, Appendix AQ).

## Appendix AQ — ORQ-44 Stage C conversation title upgrade (2026-12-01)

Stage C adds one best-effort step after the business commit that asks one eligible catalog model for
a title and replaces the deterministic one with a single conditional `UPDATE` (§15.12, ADR-021). It
is **implemented dark**: no catalog entry, `TASK_MODEL_ID`, credential permission or deployment was
added, so nothing in any environment changes until the operator separately enables it.

What changed in the code: catalog roles and the `title_contract` stamp in
`manual_model_catalog.py` (entries without the attributes behave as before); the provider-neutral
contract and stamp in `conversation_title_contract.py`; the step in `conversation_title_upgrade.py`
(slots standing for every started operation, a private event loop in a dedicated executor, one
deadline, a write task independent of the request's cancellation); startup resolution in
`title_model_factory.py`; the SQL writer in `app/infra/db/conversation_titles.py`; one additive
optional `runtime_client` argument and the adapter profile in `provider_factory.py`; the model-output
rule in `conversation_title.py`; five settings; two call sites in `chat.py` and the lifespan
wiring. No adapter, schema, migration, endpoint, SSE event or dependency changed.

Evidence (no paid call, no provider contacted):

* New tests: 145 (40 contract, output rule and catalog; 40 factory, adapter payload and settings;
  24 step; 4 boundaries; 26 routes on SQLite; 11 on PostgreSQL). Whole backend tree, hermetic:
  2,466 passed, 351 skipped (previously 2,332 and 340); with real PostgreSQL enabled: 2,509 passed,
  308 skipped, the remaining skips needing `CHAT_OPS_*` credentials of other work.
* Eligibility: every element of the contract (provider, model, location, adapter profile,
  prompt text, extract length, output cap lower and higher, temperature) changes the stamp; an
  entry with the `task` role but no valid stamp, a stamp copied to another entry, a disabled entry,
  a Vertex entry, a flag off or an unresolved id never builds a client and never calls a provider;
  task-only ids are invisible to chat selection and `/models`.
* Cost and attempts: a retryable provider error produces exactly one `converse` call (the adapter
  would otherwise retry); the request carries the v5 text, the first user message cut at 500
  characters, temperature 0.0 and `maxTokens` 32; the Bedrock payload test pins the adapter profile
  together with the exact request key set.
* Resources: a slot is not released when an awaiting wrapper is cancelled (the job's thread keeps
  running), the database task survives the cancellation of the request, the step stops waiting at
  deadline plus grace, and a blocking job does not stall the main event loop.
* Routes, both modes: the title is upgraded after the commit; `done` was already delivered when the
  provider is called and nothing follows it; a disconnect after `done` abandons the step and the
  fallback stays; in non-streaming a disconnect does not cancel it; failures keep the deterministic
  title with the same status, body and SSE sequence; a failed chat never starts the step.
* PostgreSQL, executed and not skipped, against `pgvector/pgvector:pg16` with the production pool
  defaults (5 plus 10): the statement is bound to tenant, id and fallback and leaves `updated_at`
  untouched; concurrent conversations are each upgraded; `statement_timeout` is set from the
  remaining deadline and the connection returns to the pool; cancelling the request during the
  `UPDATE` neither cuts it nor frees the slot early; and the shared-pool test holds four title
  statements on row locks (the in-flight limit) while eleven concurrent chat-like transactions and a
  real `/chat` request commit (capacity 15). The request-metrics row exists when the title provider is
  called, `total_latency_ms` excludes the title delay and every other metrics field equals the
  flag-off value; the step still runs when the metrics write fails; competing updates change a
  conversation exactly once; and a maximum-length title of supplementary characters round-trips.
* Mutation check: 20 deliberate defects in the production code (predicates, `updated_at`,
  `statement_timeout`, slot accounting, shielding, the provider-match gate, input and cap handling,
  the stamp elements, the roles filter, the attempt limit, the timeout bound, the commit flag) were
  caught by a failing or never-ending test, except two variants of the guard on the commit flag,
  which are equivalent because a failed chat has no provider result and the provider-match gate
  also stops it.

Not established: any live Bedrock call from this code path (the validation of the model and prompt
is the separate T7b record), any deployment or enablement, a CI database job (CI does not run
`postgres`-marked tests, so the PostgreSQL evidence is local), the permission of the application role
to invoke the model, and the sidebar showing an upgraded title in a browser.

## Appendix AR — ORQ-46 Conversation History Enablement: local tooling (2026-12-05)

Scope: provisioning, preflight, connection budget and activation probes. No `app/` change, no
migration, no cloud change, no paid call. Conversation history remains disabled.

Validation:

* PostgreSQL 15, 16, 17 and 18, disposable containers: 27 provisioning and preflight tests on
  each, executed and not skipped.
* Preflight wrapper against a disposable server: normal run, wrong password and unknown host;
  output file mode 0600, host and user masked in errors.
* Connection budget: four instances minimum, database and application role limits, every input
  required; a test pins the assumed pool size (15) and single server process.
* Template gate, read-only on the deployed service before any change: template matches the
  serving revision.
* Probe spend bound: public AWS price list (us-east-1, version 20261204184017), priority tier for
  Nemotron Nano 3, 6 billed attempts per chat request (3 application x 2 SDK). Worst case USD
  0.0119 per request, 0.262 for 22 and 0.476 for 40; cap USD 1. No paid call made.
* Hermetic: probe runner, connection budget and Cloud Run report tests; CI subset passing.
* Real application with the stub provider and a local database: access statuses, cross-tenant
  not-found shape in both response modes, and degradation after revoking `SELECT`.
* History isolation tests at the deployed commit `1e08991`: 61 passed.
* Redis, from deployed logs: cache reads and writes failed because the configured host name did
  not resolve (last error seen 2026-12-02). The client builds a `redis://` URL only, while the
  provider documents TLS as mandatory. Open item; not fixable by configuration alone.
* Before ORQ-47 activation: Redis recovery and TLS support are mandatory prerequisites.
* The default model and its fallback are not covered by the probes.

Not established: recall with a real model, the deployed PostgreSQL version, role state and
connection limit, any behaviour of the deployed service with history enabled.

Review: the implementation review was done by a fresh agent of the same provider as the author
(Codex was unavailable), so its independence is reduced and it is accepted provisionally. A later
focused Codex review (effective privileges, provisioning and preflight SQL, budget enforcement and
the template gate) approved after two fixes: the budget accepted three instances, and CREATE on
system schemas was not checked. It did not repeat the full implementation review.

### AR.1 — Activation executor and first activation attempt (2026-12-05)

`scripts/chat_ops/activate.py` runs the authorized activation and its rollback. It is
operator-launched and takes database credentials from prompts.

Attempt accounting (operator decision): the run that stopped at the live `chat_ops` check counts as
attempt 1 of the two allowed by the contract. It had provisioned the role, then was rolled back:
no revision, key version, traffic change, probe or paid call. The next run is `--attempt 2`, the
last one. Runs that stopped before any change are not counted. The contract was not modified.

Cause of that stop: a pooled database host was given, and the role connection limit was not
enforced through it. The executor now refuses pooled hosts.

Signal protection during rollback (commit `0dfe7e3`): before it, a rollback started by an ordinary
failure could be cut short by Ctrl-C or a hang-up, leaving history enabled in the service
template. Now every catchable terminating or stopping signal is ignored while rolling back,
rollback subprocesses run in their own session with default dispositions, failed terminal or log
writes are tolerated, and handlers are restored afterwards.

Limits: not covered are `SIGKILL`, `SIGSTOP`, program-fault signals, out-of-memory kills, a logout
that kills the whole session, suspend, power or network loss, a signal sent directly to a
subprocess, and the instant between a failure and the start of the protection. An interrupt that
cuts a change short does not wait for that change to finish. There is no distributed recovery:
if the executor dies, the operator recovers manually.

Validation: ORQ-46 hermetic tests 117 passed; full local suite 2596 passed, 378 skipped. The
executor has not completed an activation against the cloud.

Review: focused Codex review of this change only; three rounds requested changes (log write
failure, uncovered signals, ignored dispositions inherited by subprocesses), then approved,
including a final test-only correction. Contract compliance confirmed by the reviewer.

Open item found here, resolved in AR.2: a rotation failing before traffic moved could leave
instances of the serving revision with different keys.

### AR.2 — Separate secret for the rotated key (2026-12-05)

Cause: the serving revision reads the key as `latest`. Cloud Run resolves environment secrets at
instance start and `latest` is the most recently created version, so adding a version split the
instances of one revision, on failure and briefly on success.

Decision (operator approved): the executor puts the rotated key in a second secret (suffix
`-orq46`), pinned by version in every new revision; the old secret gets no new version. Rejected:
republishing the old value (instances started in between keep the new key); pinning the serving
revision first (adds a revision the contract does not authorize); accepting the risk. No `app/`
change; the application still reads one `STAGING_KEY`. Same revisions as before: rollback,
candidate, fault and the never-invoked template restore. The contract is unchanged.

Also: `secretAccessor` on the new secret only for the runtime account; a 7-minute wait for the
grant (documented as typically 2 minutes, 7 or longer possible); old versions disabled only after
every revision with traffic or a tag reads the new secret; each new revision and the template gate
compare the secret name and version, which the Cloud Run report does not.

Dependency check, read-only, before the change: no other service, revision outside this service,
or job references the key secret; the web client asks for the key at run time and does not know
the secret name. Cloud Functions and Cloud Build APIs are disabled. Consumers outside these
sources cannot be ruled out.

Not verified against the cloud: secret creation, the grant, the wait being sufficient, and
`--update-secrets` replacing an existing reference (the per-revision check stops before traffic
moves if it does not). Operator procedure and recovery: `README.md`, "Key rotation during
activation".

Validation and review: ORQ-46 hermetic tests 141 passed; full local suite 2620 passed, 378
skipped. Focused Codex review of this diff: two rounds requested changes (one finding withdrawn by
the reviewer, one fixed: a key not read as `latest` is now refused), then approved with contract
compliance confirmed. The reviewer could not execute tests in its read-only sandbox.

### AR.3 — Activation result: accepted (2026-12-05)

Conversation History Enablement is operational in the deployed backend.

Runs (all operator-launched; times UTC):

| Time | Result | Counted |
|---|---|---|
| 15:32, 15:39 | Stopped in preflight, wrong application role; nothing changed | No |
| 15:46 | Attempt 1: stopped at the live `chat_ops` check (pooled host); rolled back, confirmed 15:52 | Yes |
| 17:15 | Stopped in preflight, database authentication failed; nothing changed | No |
| 17:16 | Attempt 2 (last allowed): **ACCEPTED**, final confirmation 18:01 | Yes |

Revisions of the accepted attempt: rollback `00025-hif`; candidate `00027-jak` (serving, 100%);
fault `00029-hep` (never given traffic, deleted); template restore `00025-2bd` (never invoked).
Previous revision `00021-66p`: no traffic, reads the disabled key.

Results, from the executor log and probe state:

* `chat_ops` provisioned and verified, connection limit enforced; 1 connection in use after the
  probes.
* Connection budget before each step: computed total 117 to 119 against a ceiling of 717.
* Access checks on every revision with traffic or a tag: 64 checks each, 0 failed.
* Credential check: no recall and a degradation log with `SELECT` revoked; recall after restore.
* Continuity 5/5, isolation 4/4, degradation 2/2. Thresholds unchanged.
* Rollback drill to `00025-hif` and back: passed in both directions.
* Paid requests: 22 of 40; worst case charged USD 0.262 of 1.
* Key rotated to the second secret; earlier key version disabled at 17:25.

Read-only checks after the run: traffic, revision and template secret references match; template
deployment gate exits 0; no error-severity log since the final gate (checked about 20 minutes
after it); `--plan` refuses a further activation.

Post-activation database preflight (operator-run, read-only, the same day): PostgreSQL 16.16, head
`e4b7f21c9a06`; `chat_ops` can log in, `CONNECTION LIMIT 5`, no elevated attributes or
memberships; direct grants are `SELECT` on `conversations` and `messages`, `CONNECT` and `USAGE`
on `public`; the `PUBLIC` baseline is identical to the pre-activation run and passes. It does not
repeat the whole-database verification, which ran during the activation.

Operational limits: serving revision capped at 1 instance; `chat_ops` limited to 5 connections;
traffic pinned by revision name; rollback only to `00025-hif`, never to `00021-66p` or earlier;
the service still reports the deleted fault revision as latest ready; the executor cannot run
again on this service. Recall is verified with the capped probe model only. Redis state was not
observed (the probe traffic bypassed the cache) and the client still has no TLS support.

Not established by this run: the default model and fallback with history, behaviour under load,
and recovery of the executor from the cases listed in AR.1.

### AR.4 — Dependency audit and suite on reproducible environments (2026-12-05)

Finding: CI and the `Dockerfile` install from `app/requirements.txt` and
`app/requirements-dev.txt`, not from `app/requirements.lock`.

| Environment | Against the 67 pins of the lock | Full suite | ORQ-46 PostgreSQL 16 tests |
|---|---|---|---|
| Local developer environment | 25 equal, 30 different, 12 missing (OpenTelemetry stack included) | 2620 passed, 378 skipped (earlier runs) | Not rerun |
| Disposable, from the lock | 67 equal | 2620 passed, 378 skipped; CI subset 1432 passed, 276 skipped | 27 passed |
| Disposable, versions of the deployed image (from its publish log) | 24 equal, 43 different | 2620 passed, 378 skipped | 27 passed |

All on Python 3.13. The two disposable environments add only the test tools; the
`httpx==0.27.2` pin of `requirements-dev.txt` contradicts the lock and was left out. The lock and
the declared dependencies were not changed. The 378 skipped tests were not run, except the 27
listed. CI has not run on the ORQ-46 commits: they are not pushed.

Limitation: a rebuilt image can resolve versions different from the deployed ones, and the lock
describes neither. Redis client defaults: `rediss://` uses TLS with 5 s timeouts on 8.0.1 (lock)
and on the deployed version; the application still builds `redis://` only.

### AR.5 — Manual frontend check and evidence gaps (2026-12-05)

Complementary functional validation, reported by the operator with two screenshots: through the
real frontend, with the rotated key, the model answered a question about the first message of the
conversation by quoting it. The screenshots do not show the model, tenant or conversation id. It
does not replace any acceptance criterion and says nothing about unobserved models.

Evidence not available: the contract asks for the retention and access terms of every provider
that can receive history to be recorded before activation. The providers and their published
sources were listed before activation, marked as still to be confirmed. No dated record of that
confirmation exists.

### AR.6 — Provider terms, verified after activation (2026-12-05)

The activation ran **without** a dated confirmation of provider terms. This check was made later,
on 2026-12-05, from official documentation; it is not evidence of what was confirmed before
activation. Account-level settings were not inspected.

| Path that can receive history | Published terms | Source |
|---|---|---|
| OpenAI Responses, `gpt-4.1-mini` (fallback) | No training unless opted in. Abuse logs up to 30 days, longer in stated cases. `store` defaults to true: response data kept at least 30 days and visible in the account dashboard. The application does not set `store` | https://developers.openai.com/api/docs/guides/your-data ; https://developers.openai.com/api/reference/resources/responses/methods/create |
| Bedrock Converse, Nemotron Super (default), Nemotron Nano, Nova Micro (us-east-1) | No training, no sharing with model providers. Under the `default` retention mode AWS may retain data for abuse detection; invocation logging is off by default | https://docs.aws.amazon.com/bedrock/latest/userguide/data-retention.html ; https://aws.amazon.com/bedrock/faqs/ |
| Vertex, `gemini-3.5-flash-lite` (global) | No training without permission. In-memory cache up to 24 hours. Flagged prompts may be logged up to 90 days with human review, depending on the customer agreement. No data residency on the global endpoint | https://docs.cloud.google.com/vertex-ai/generative-ai/docs/vertex-ai-zero-data-retention ; https://docs.cloud.google.com/gemini-enterprise-agent-platform/models/abuse-monitoring |

Differences from what was listed before activation: OpenAI application-state storage was missing,
and the Google logging period was not stated. Standing limit: sensitive information must not be
put in conversations. Changing `store` is an application change, outside ORQ-46.

### AR.7 — Accepted deviation: provider terms (operator, 2026-12-05)

The contract requires provider retention and access terms recorded before activation. History was
activated without a dated confirmation of them. The operator accepted this deviation on
2026-12-05, after the fact, together with the conditions of AR.6 (OpenAI default response storage
included), as a limit of the current environment: personal use, non-sensitive data. This is an
accepted deviation, not compliance with the original requirement. Remediation is in the roadmap.

### AR.8 — Validation outcome and local closure (2026-12-05)

One independent review of the evidence returned **changes required**, and that verdict stands.
It passed AC2, AC3 and AC6. AC5, AC7 and AC8 were reviewed as partial; evidence was added
afterwards and not re-reviewed. **AC1 and AC4 are not met**: no connection-budget observation was
retained before the rollback drill, nor the per-revision check outputs, and provider terms were not
confirmed before activation. The operator accepted both deviations on 2026-12-05 and closed
ORQ-46 locally. This is not compliance with those criteria. Learning registered: capture every
gate's measurement and result automatically before an infrastructure transition.

---

**End of appendix — complements the live LLD document**

---

## Appendix AS — ORQ-47 agent runtime implementation (2026-12-04)

Implementation of ADR-022. Evidence is local and hermetic or against throwaway containers; no
real model or search provider was called, and nothing was deployed or activated.

* Dependency gate: only `boto3`, `botocore`, `certifi` and the development `httpx` pin changed;
  25 packages added. Image 392,140,366 to 515,509,774 bytes; median startup to `/health`
  1230 ms to 1276 ms.
* Adapter gate: Deep Agents 0.7.44 left `read_file` dispatchable; `create_agent` binds and
  dispatches only the allowlist.
* Hermetic suite: 2551 passed, 363 skipped. Two ignored evidence files from earlier ORQs are
  needed for 78 of those tests and were copied into a temporary clone.
* Redis quota scripts: `tests/infra/agent/test_quotas.py` with `AGENT_TEST_REDIS_URL`, 16
  passed.
* Local end-to-end run (real PostgreSQL, Redis and server; scripted model and search): tool and
  existing-conversation requests persisted, another tenant was refused, feedback returned 200,
  and no model call or search followed a client disconnect during the silent period.

Follow-up after the implementation review (2026-12-04): in-flight admission is per run;
abnormal stop reasons are rejected; billed output is derived from the reported total; the
search screen covers prefixed, suffixed and quoted secret assignments; no model call starts
after a run is closed; request metrics sum all agent calls; the agent tests run in CI.

Hermetic suite after the follow-up: 2576 passed, 363 skipped. CI has not run on this branch.

Local live smoke (2026-12-04, operator authorized; supersedes the "no real provider" statement
above): four `/chat` agent requests on Bedrock Nemotron Nano 3 30B and Vertex Gemini 3.5
Flash-Lite ended in `done` with persisted messages; both search cases made one successful search.
Estimated cost USD 0.0006. One Nemotron arithmetic answer did not contain the expected number.
Nothing was deployed or activated.

Redis TLS and dependency reproducibility (2026-12-05). Branch pushed; CI, Guardrails and
Governance Reconciliation succeeded on `4ee0cf3` (1411 passed, 284 skipped in the CI subset).

* Reproducibility debt recorded by ORQ-46 (installs did not follow the lock, and the lock did not
  describe the deployed image): resolved on this branch, effective on `main` only after merge.
  `requirements.txt` applies the lock; all 67 versions of the serving image are in it, plus 25
  packages the agent runtime adds; the base image is the digest of that build. `make lock-check`
  regenerates it and a test pins the digest and the files CI and the image install. Not pinned:
  artifact hashes, `apt-get` packages, test-only tools.
* Merged with `main` `2ae87f8` in a throwaway clone: 2736 passed, 390 skipped; the 27
  conversation-history PostgreSQL 16 tests passed.
* Redis TLS (`REDIS_SSL`): hermetic tests for validation, time bounds and degradation; quota
  scripts run against a local TLS-only Redis; an image with an unreachable TLS Redis boots,
  answers `/health` and logs `redis.tls.unavailable`. Not tested against the managed service.
* Found open, then remediated by T10 below: a stalled name resolution for the Redis host starved
  the shared resolver threads. With the production event loop and a resolver that never answers,
  0.5 pings per second were enough to make lookups of another host fail. Existing settings only
  raise the load it tolerates.

Nothing was deployed or activated.

### T10: containment of Redis name resolution (2026-12-06)

* Cause and options: the event loop in production (uvloop) resolves names on a few threads that
  PostgreSQL and provider calls also use, and giving up on a lookup does not free its thread.
  The asyncio loop was evaluated first and does not contain it (new PostgreSQL connections still
  timed out, up to 7.1 s). Only a separate resolution plus a 1 s bound on cache operations met the
  criteria.
* Mechanism: `app/infra/redis_resolution.py`. One lookup per host and port, in a child process
  started from one thread of its own, with a 3 s deadline counted from registration, killed and
  collected when it passes; callers on any event loop share it; no result cache and no retry;
  scoped IPv6 skipped; one 5 s connect deadline; the socket goes to the returned address and TLS
  verifies the configured host name. The child asks the kernel to kill it if its parent dies
  (`PR_SET_PDEATHSIG` through `ctypes`, Linux only); an alarm is the backstop. A connection that
  joins a lookup begun before a DNS change can receive the previous address; a lookup past its
  deadline is not joined and delivers no address. No absolute bound is claimed on process start and
  collection; a child in an uninterruptible state would keep Redis unavailable (never observed).
  If the kernel refuses `PR_SET_PDEATHSIG` the lookup fails and the startup ping reports
  `redis.tls.unavailable`; it is not a readiness gate for later instances.
  The Redis host name is passed as a child-process argument and is visible to processes in the
  same container; this residual is accepted.
* Cache: each response-cache read or write ends within 1 s as a miss or a logged error. Agent
  budgets stay fail-closed (2 s per quota operation). The `/chat` write transaction is unchanged.
* Validation on the definitive code, in the image built from the lock, local PostgreSQL by name, stub
  provider, a DNS server that never answers the Redis host, 30 non-streaming and 5 streaming clients
  for 90 s on one CPU: 1,335 plain and 477 streaming requests, none failed, slowest 3.10 s;
  15 of 15 new PostgreSQL connections in 0.00 s; 3,624 persisted message pairs for 3,624 successful
  requests; 2,670 cache errors logged; agent quota refused within 1.05 s; recovery 0.0 s after the
  resolver answered. The same run on the unmodified branch: 270 plain requests, median 10.1 s,
  slowest 15.2 s, new PostgreSQL connections timing out (6 of 6, 8 s). Healthy operation is
  unchanged (95th percentile 0.158 s, 227.6 requests per second). Blackhole DNS, 20 s, 10 pings per
  second: 0 of 8 lookups of another host failed (8 of 8 for the unmodified client), Redis operations
  ended at 3.02 s, one thread and one child at most, first success 2 s after the server answered.
* Documented limitation, accepted by the operator: while Redis is unreachable plain chat keeps
  working but throughput falls to about 6% of healthy (14 against 227 requests per second) because
  each cache operation holds a request for up to 1 s. Not full availability.
* Technical debt, not solved: the cache read of non-streaming chat runs inside the write
  transaction and holds its database connection while Redis answers (recorded in the roadmap).

### Settlement exposure (2026-12-07)

An unrecorded settlement leaves the reservation counted but may leave excess uncounted. A Redis
script can also increment the counter and fail before setting the disable marker; its earlier
writes are not rolled back. Calls already reserved when an excess settles can each exceed their
reservations. Later reservations remain within the counter's cap. For these settlement and
concurrency outcomes, billed spend per UTC day is at most the cap times one plus the largest
ratio of a call's excess to its reservation; no finite maximum is claimed for that ratio.
Provider budget alerts notify and do not limit spend. Counter loss, stale prices and abandoned
calls are separate residual risks.
* Tests: `tests/infra/test_redis_resolution.py` (14: sharing across four loops, deadline from
  registration with delayed start and collection, recovery, previous address, abandoned callers,
  scoped IPv6, abrupt parent death, late results on a busy loop), `tests/infra/test_redis_containment.py`
  (9: cache, quota and other hosts under a stalled lookup; connect, handshake and response stalls
  for reads and writes; plain request persisting one pair; address changes; TLS checks) and the
  updated `tests/infra/test_redis_tls.py`. Mutations were checked: removing the 1 s bound or the
  parent-death call fails them.

Nothing was deployed or activated.

### Traffic assignment preflight (D35, 2026-12-07)

The inherited deployment preflight blocks once a no-traffic candidate makes the service template
differ from the serving revision, and has no path to a retry from that state.
`scripts/agent_ops/traffic_preflight.py` adds, read only: `assign` before a planned traffic
assignment, `redeploy` for a no-traffic retry or recovery of a known difference, and `verify` after
a rollback. The inherited preflight, the log gate and the Redis check are unchanged, and an
emergency rollback does not depend on the new control.

* Local tests: `tests/scripts/agent_ops/test_traffic_preflight.py` with synthetic descriptions that
  follow the field names of the running service.
* Not verified: the control has not run against the service. Template equality after a deployment
  by image digest has not been observed; the first `to-flag-off` PASS gates the first traffic
  assignment.

Nothing was deployed or activated.

### First run of the activation controls against the service (2026-12-07)

Two defects appeared that synthetic tests had not shown, on a candidate without traffic:

* The log gate filtered log names without the `run.googleapis.com%2F` prefix, so every read was
  empty and every phase blocked. The gate failed closed. The names and their tests were corrected.
* A deployment by the published digest, a multi-platform index, leaves the index in the service
  template while the revision records the `linux/amd64` manifest. The traffic preflight blocked on
  the template. Candidates are deployed by the platform manifest digest; one recovery deployment
  from that state was authorized by the operator outside the redeployment exception.

No traffic had moved.

### Activation and rollback drill (2026-12-07)

The agent mode default stays `false`; it is enabled on the deployed acceptance service, which has
no end users. Image: `linux/amd64` manifest
`sha256:5ff9b107c4e2e8f78a2e8dcc2f40726ad28d7fbe71215745a2976119b2bcef11`, built from merge `229b147`.
The activation controls ran from the corrected gate on merge `132f805`.

| Step | Result |
|---|---|
| Managed Redis over TLS, operator check | PASS |
| Flag-off candidate: `ready`, `assign` | PASS |
| Flag-on candidate: `ready`, `cache`, `agent`, `assign` | PASS |
| Flag-on serving: `final`, `confirm` | PASS |
| Rollback drill: `assign` (`drill`), traffic move, `verify` | PASS |
| After the drill: plain request succeeds, agent request answers 422 | observed |
| Reactivation: `assign`, `final`, `confirm` | PASS |
| After reactivation: agent run with web search on both agent models | completed |

Operator manual acceptance and formal validation are pending.

### Operator acceptance and agent instructions v2 (2026-12-07)

Operator manual acceptance of the activated service: 8 pass, 1 partial, 1 fail. A read-only
diagnosis found no contract violation: no current date was given to any model; search is a
permission with automatic tool choice; the failed search request reached the per-request limit;
conversation history was complete. Prompt version `agent-v2` adds the UTC date, search guidance,
the search budget and citation rules without changing limits, quotas, settlement or tool choice.

Deployment of `agent-v2` (merge `7334781`, `linux/amd64` manifest
`sha256:b35f9e20ff8791b60184fd689b9838740d45fcde7c56a0d8b08550394d32eee8`): flag-off and flag-on gates,
traffic preflight, `final`, `confirm`, rollback drill, `verify` and reactivation all passed.

Paid check, one run per model and question (5 runs, 8 searches, about USD 0.01): both models gave the
correct date without searching; Nemotron searched when asked and Gemini declined to state an
unsupported temperature. Both still answered the latest Python version wrongly, and one cited host
does not resolve. Accuracy of search answers is not shown to have improved.

### ORQ-47 functional acceptance of agent-v2 (2026-12-08)

The operator ran five checks on the serving revision: 3 pass, 2 partial.

| Check | Result |
|---|---|
| Current date, Bedrock model | pass (correct UTC date) |
| Current date, Vertex AI model | pass (correct UTC date) |
| Search allowed but not needed | partial: Gemini answered correctly in one call without searching; Nemotron did not solve 25 x 16, asked needless clarifications and mixed languages |
| Web search and sources | partial: Nemotron asked needless clarifications, showed `ask`/`final` tags and gave an outdated Python version without searching; Gemini hit the search limit once, then used two searches and missed the latest patch release |
| Conventional chat, both models | pass |

The unused-search note and the search limit message worked. The operator accepted the
implementation functionally with these quality limitations, and no further prompt change is planned
in ORQ-47. This acceptance is not independent validation and does not by itself satisfy the
acceptance criteria. Formal validation and governance sync are pending. Follow-up candidates are
registered in the project roadmap.
