**Authorship:** operator + agent (derived from the Notion Master Project Document and V2 ORQ history)
**Date:** 2026-07-21
**Version:** v1

# Roadmap — LLM Chat Platform

> Ordering is subject to revision. Deviating is not drift as long as the change is
> recorded in an ADR. The authoritative live state lives in the Notion Master
> Project Document; this file is the local AIT V3 planning surface.

## Current next steps — 2026-12-04

Registered by ORQ-45 (Strategic Roadmap & Autonomous Execution Planning), approved by
the operator on 2026-12-04. It supersedes items 2–6 of the Minimum Usable Platform
track below; the 2026-11-29 section is kept as history. Numbers are provisional and are
claimed by `fw-plan` only when each ORQ opens. Nothing here authorizes implementation,
dependency installation, paid calls or production activation.

**Amendment (2026-12-05, ORQ-46):** ORQ-46 was reduced to Conversation History Enablement, which
is operational in the deployed backend. RAG moves to a later ORQ with the same safeguards (see
§Independent roadmap items).

**Amendment (2026-12-08, ORQ-47):** ORQ-47 is closed with accepted deviations and merged
(`e20bb69`). Agent mode is active in production on the code before the validation corrections;
the search and Vertex timeout corrections are not deployed. See §Decisions closed by ORQ and
§Agent runtime candidates.

### Reuse-first daily-use track — registered 2026-12-04

| ORQ (provisional) | Title | Hard dependencies |
|---|---|---|
| ORQ-46 | RAG & Conversation History Enablement | ORQ-45 |
| ORQ-47 | Framework-Agnostic Agent Runtime (web search, tool calling; read-only MCP deferred) | ORQ-45 |
| ORQ-48 | Document Upload & Agentic RAG | ORQ-46, ORQ-47 |
| ORQ-49 | Secure Access & Frontend | ORQ-45 |
| ORQ-50 | Agent Observability & Evaluation | ORQ-47 |
| ORQ-51 | Proactive & Scheduled Agents | ORQ-47, ORQ-49 |
| ORQ-52 | Daily Usage & Stabilization | ORQ-48, ORQ-49 |

1. **ORQ-46 and ORQ-47 run in parallel** (at most two active ORQs, one orchestrator),
   conditional on a worktree dry run; otherwise they run in sequence. ORQ-46 merges and
   deploys first; ORQ-47 rebases and deploys after, with its agent flag off until
   validated. If one ORQ is blocked, the other's authorized work continues unless a
   material dependency exists. Later pairs: ORQ-48 with ORQ-49, then ORQ-50 with ORQ-51.
2. **ORQ-46 starts with conversation history**, before RAG: least-privilege operational
   database role, the operational connection string as a managed secret, the history
   flag, and end-to-end continuity validation in the deployed backend. Then RAG: corpus
   scope decision (the production corpus is empty), operational acceptance criteria
   defined before measuring, inherited ORQ-37 gates (failed or unmeasured, not waived),
   explicit operator approval for the production change, and a demonstrated rollback.
   It also covers the Redis connectivity errors and the database connection-limit check
   listed under §Independent roadmap items.
3. **ORQ-47 agent runtime, reuse-first.** A minimal `AgentRuntimePort` in the domain with
   a LangChain `create_agent` adapter as the first implementation; `/chat` stays the only write path
   and `ProviderPort` is unchanged for plain chat. Agent models are bound from catalog
   entries through an infrastructure model factory, as a direction conditional on
   ADR-022 (written in ORQ-47's PR). Agent mode initially has no `ResilientProvider`
   fallback or routing evidence, and no new fallback mechanism is built. The runtime must
   respect the model catalog, authorization, tenant isolation, budgets, telemetry and
   cost control. The SSE contract
   stays `token`/`done`/`error`; tool activity is summarized in additive `done` keys.
   Tools: web search (Tavily only, behind a provider-neutral contract, paid use off, hard
   daily cap enforced before the call by a concurrency-safe control; official free tiers,
   prices and terms verified before its spec; other providers possible later), read-only MCP, and the existing read capabilities only where their
   allowlists are approved. Caps on model calls, tool calls, wall time and cost,
   egress allowlists and a prompt-injection boundary ship with the first integration.
   **Amendment (2026-12-04, ORQ-47 planning):** read-only MCP, Notion included, is deferred
   until end-user authentication exists (ORQ-49), because the tenant header is not
   authenticated. **Pending incorporation:** schedule it after ORQ-49, and re-check the
   `mcp` version compatibility of any adapter library then.
   **Amendment (2026-12-04, ORQ-47 T1):** Deep Agents failed the tool-allowlist gate, so
   LangChain `create_agent` is the first adapter. Deep Agents stays a possible later adapter
   behind the same port, subject to the same gate.
4. **Observability and evaluation.** OpenTelemetry stays the instrumentation standard.
   Arize Phoenix (local) and NVIDIA NeMo Agent Toolkit are explicit ORQ-50 candidates;
   NeMo adoption is decided there after training results and a bounded evaluation. No LangSmith Plus, no
   LiteLLM or other gateway without a demonstrated need.
5. **Frontend and access.** assistant-ui and the managed authentication vendor are
   decided in ORQ-49. **Document upload (ORQ-48)** keeps the earlier safeguards: PDF text,
   TXT and Markdown, tenant and conversation isolation, citations, the existing RAG
   pipeline, no OCR, and no new vector engine or infrastructure without approval.
6. **Execution model.** Supervision by exception: the orchestrator works autonomously
   within the approved scope, constraints and budget; mandatory framework gates are
   never deferred or batched away; there are no routine confirmations; material decisions
   are grouped in a target of three decision packets per ORQ. Model delegation: Sonnet orchestrates, Haiku takes
   low-complexity work, deterministic scripts replace models where possible, Codex
   (Terra/Luna) when available and verifiable, cross-provider when it cuts cost or adds
   independence, Opus only for exceptional problems, with no automatic escalation or
   unproductive retries. The model actually used is recorded. Each ORQ records delivery metrics (calendar time,
   operator interventions and time, agent tokens, review rounds, model escalations,
   reused versus custom capabilities, integration conflicts).
7. **Estimates (hypotheses, not commitments).** About 47 engineering days in total;
   with two parallel ORQs, about 26–30 working days to a daily-use-ready platform
   (end of ORQ-51) and about 36–40 to stabilization (ORQ-52 needs at least ten
   calendar days of real use).

## Current next steps — 2026-11-29

Historical since 2026-12-04: items 2–6 of the track below are superseded by the
reuse-first daily-use track above. The Bedrock model lifecycle watch registered at the
end of the track is still pending.

1. **ORQ-43 is Closed Locally and active in production.** The global manual
   model catalog (Nemotron Nano 3 on Bedrock and Gemini 3.5 Flash-Lite on
   Vertex, output cap 1024) is served by Cloud Run revision 00020 from release
   `v1.2.0`; the default route is unchanged. AC8 and AC9b were met with
   disclosed limits (budget-alert delivery untested, Vertex usage tier
   unverified, an unexplained invoice residual). Keep `/chat` as the only write
   path and preserve backend validation, tenant isolation, provider
   abstraction, atomic persistence, best-effort telemetry, SSE and
   technical-fallback semantics.
2. **Finish the ORQ-43 administrative tail.** Sync to the Notion Master Project
   Document and ORQ Dashboard, decide the six `refresh_pending` diagrams, and
   confirm the new learning scopes. The web selector is committed in the
   separate frontend repository and is not yet deployed to a hosted target.
3. **Keep retrieval debt separate.** ORQ-41's technical limitations and the
   bounded RAG production-path follow-up remain their own work; they are not
   prerequisites to changing ORQ-43's model selector or reason to expand this
   ORQ. Update 2026-11-29: the operator decided this follow-up is its own ORQ
   (RAG Production Enablement), sequenced after Conversation Title Generation;
   see the Minimum Usable Platform track below.
4. **Defer learned routing and AI Green.** Consider the ML-routing placeholder
   only after measured evidence shows a residual gap simple rules cannot
   address. AI Green remains future work; no energy/CO2e measurement or
   carbon-aware operation is part of ORQ-43. Placeholder numbers do not reserve
   ORQs.

### Minimum Usable Platform track — registered 2026-11-29

Operator-directed order for reaching daily use of the platform (dogfooding)
before adding architectural complexity or advanced optimization. Items are
unreserved placeholders: numbers are assigned only when `fw-plan` claims them,
and only the first item is open for planning. None of them authorizes
implementation, paid calls or production activation.

1. **Task Model Foundation & Conversation Title Generation** (ORQ-44, planned
   2026-11-30). A short conversation title shown in the web sidebar, delivered
   in stages. Stage A: a deterministic title persisted in the existing
   transaction, exposed by the conversations API and shown in the sidebar, with
   `/chat` and streaming unaffected. Stage B: Amazon Nova Micro selected as the
   principal Task Model against that baseline under the frozen criteria, its
   cost-bound evidence still pending. Stage C: an optional best-effort model
   upgrade after commit, conditional on that evidence and on a validation with
   unseen messages, and not part of the immediate implementation. Chat Model,
   Task Model and local text processing are separate roles over one catalog with
   an optional `supported_roles` attribute. Manual rename and every other Task
   Model use are out of scope.
2. **RAG Production Enablement** (separate ORQ, operator decision 2026-11-29).
   Enable the existing RAG path in production behind its flags. It inherits the
   failed or unmeasured ORQ-37 gates without waiving them, defines operational
   acceptance criteria before measuring, requires explicit operator approval for
   the production change, and demonstrates rollback. The production corpus
   scope is decided at its planning. It is not opened concurrently with the
   implementation of item 1 unless the operator decides otherwise.
3. **Document Upload and Conversation-Scoped RAG.** Attach PDF (text), TXT and
   Markdown files from the chat, reusing the existing RAG pipeline with tenant
   and conversation isolation and citations. No OCR, advanced multimodal
   processing, new vector engine or new infrastructure without approval. It
   depends on item 2.
4. **Multi-Provider Web Search Integration.** A provider-independent search
   contract with Tavily first, Exa second and Parallel as a future candidate,
   activated manually from the chat. A deterministic `free_tier_first` provider
   policy (no LLM selects the provider) with independent per-provider budgets
   enforced by a concurrency-safe control rather than best-effort telemetry;
   paid use off by default; prompt-injection protection for external sources.
   Official free tiers, prices, billing requirements, usage APIs, spend limits
   and terms are verified before its spec.
5. **Native Tool Calling.** Designed only after web search is consolidated:
   provider-agnostic tool contracts with bounded iterations, time and cost, and
   streaming compatibility. No MCP, LangGraph or multi-agent orchestration yet.
6. **Daily Usage and Stabilization.** An evidence-gathering period (UX, answer
   and retrieval quality, latency, cost, operational failures) that decides
   priorities before resuming advanced memory, routing or RAG optimization.

Separate item, registered 2026-11-30 (not part of the track): **Bedrock model
lifecycle watch.** Bedrock publishes end-of-life floors that fall inside the next
months. The legacy default model named in the appendix and the price snapshot
(`nvidia.nemotron-nano-12b-v2`) is Legacy with EOL 2027-03-30; a read-only check
on 2026-11-30 found production using a different default (`nvidia.nemotron-super-3-120b`,
EOL no sooner than 2027-03-11), whose rates are missing from the price snapshot.
Schedule a lifecycle and price-snapshot review through `fw-replan`; ORQ-44 changes
nothing here.

The sequence below contains historical planning snapshots. It does not authorize
implementation, paid calls or production activation.

## Phase 0 — V1.1 clean closure — ✅ done

Left V1.1 without blocking debt and installed the anti-drift machinery: `docs/adr/`
with the same-PR rule, a CI reconciliation check, ORQ history reconciliation, and
the `v1.1-stable` tag.

## Phase 1 — V2 core — ✅ substantially delivered

- Retroactive ADR-001: capabilities-first instead of orchestrator-first.
- External capabilities: controlled web read, Notion read via MCP, Notion write
  behind a safety contract.
- Foundational multitenancy (ADR-003): `tenant_id` on `Conversation`/`Message`,
  pure-ASGI `TenantMiddleware` registered last (Starlette LIFO), `ContextVar`
  propagation, tenant-namespaced cache keyed on the message list passed to it.
  **Correction (2026-08-10, manual testing during ORQ-26 review):** ADR-003 and
  this roadmap both described the fingerprint as hashing "the full message
  list", read by a prior version of this bullet as full conversation history.
  It is not: `app/api/routes/chat.py` has never built that list with more than
  the single incoming message, in any commit. The fingerprint fix was real (a
  list-shaped hash instead of a bare string) but had nothing to omit, because
  no history was ever assembled upstream of it. See the new "still open" item
  below.
- Cross-tenant read-path leak closed via service-layer scoping (ADR-004).
- Local test suite hermetized.
- Minimal chat frontend, tenant-aware, in a separate repository; SSE framing
  and GFM tables. **Correction (2026-08-10):** the "message-order fix" here
  was frontend-only — `useChat.ts` sorts with a role-based tie-breaker when
  `created_at` ties (same transaction, same `func.now()`), documented at the
  time as `ORQ-19.1`'s workaround with the real backend fix named as
  "ORQ-19.2" and deferred. `ORQ-19.2` was never claimed. The backend's own
  `ORDER BY created_at ASC, id ASC` (`app/services/conversation_query_service.py:47`)
  still ties on a random UUID when timestamps match, so any client reading the
  API directly (not through the frontend workaround) can still see a reply
  ordered before the question that produced it. See the new "still open" item
  below.
- Dev→Prod Option A (ADR-005): image pipeline to GHCR, thin deploy repository,
  staging on PaaS with serverless Postgres and Redis, end-to-end SSE verified.

**Still open in this phase:**
- Execution Orchestrator + Tool Calling Engine, and the `ChatService` refactor
  that uses them — deferred by ADR-001, not cancelled.
- Default provider moved off `stub` to a live-validated OpenAI/Bedrock. Partial
  evidence: manually re-validated live against both Bedrock and OpenAI on
  2026-08-10 (ordinary chat + the multi-turn-memory probe below), but that was
  ad hoc testing during a review session, not a dedicated ORQ's evidence — this
  item stays open until one exists.
- ~~Backend sequencing via `GENERATED ALWAYS AS IDENTITY`~~ — **closed by
  ORQ-28** (2026-08-10) for every message written after its migration, not open
  debt. **Correction (2026-09-01):** this bullet survived ORQ-28's closure
  unchanged and was still being read as an unclaimed follow-up; it was cited as
  open debt during the ORQ-38 replan before being checked against source.
  Verified: `Message.sequence` is `BigInteger, Identity(always=True)`
  (`app/models/message.py:31-34`), added by migration `f1e2d3c4b5a6`, and every
  reader orders by it (`app/services/conversation_query_service.py:47`).
- **Messages predating migration `f1e2d3c4b5a6` have no defensible historical
  ordering guarantee.** That migration used `add_column` with
  `Identity(always=True)`, so PostgreSQL assigned identity values to the rows
  that already existed in physical heap order — an order that does not
  represent, and cannot be assumed to represent, real chronological order. The
  ordering guarantee delivered by ORQ-28 is therefore **forward-only**. This is
  a standing platform constraint, not merely context for one ORQ: any consumer
  that reconstructs conversation order across that migration boundary inherits
  it. Recorded here 2026-09-01, having previously gone unrecorded anywhere.
  ORQ-38 documents this constraint and builds only forward on it; it does not
  analyse, classify or repair the affected rows, and must not fabricate a
  retroactive order (operator decision 2026-09-02, superseding the analysis
  obligation recorded here on 2026-09-01 — see "Legacy conversation-order
  characterization" in Phase 2). No additional migration is presumed.
- **Conversation history is never sent to the provider.** Moved to Phase 2 as
  RAG work (operator decision 2026-08-10) — see "Conversational memory via RAG"
  below. Kept as a one-line pointer here, not restated, so a reader scanning
  Phase 1 debt still finds it (ORQ-15 single-source-of-fact: the description
  lives in Phase 2 only).
- **RLS on `conversations`/`messages` remains unenforced.** Already referenced
  in Phase 2 item 1 above and `docs/adr/004-tenant-scoping-read-endpoints.md`
  and `docs/adr/006-rag-corpus-vector-store.md` §RLS discussion (single source
  of fact, not restated here) — recorded in this list only so it is visible
  next to the other still-open Phase 1 items rather than requiring a reader to
  already know to look inside ORQ-21's bullet. Verified live 2026-08-10:
  `relrowsecurity = false` on both tables.
- **`usage_events.tenant_id` is still missing.** No column exists on
  `usage_events` (verified live 2026-08-10). Deferred since ORQ-18.2 pending a
  cost-pipeline analysis that was never scheduled as its own ORQ.

## Phase 2 — Retrieval (RAG) + Routing — next

RAG enters as a **separate read capability**; it does not touch the `/chat`
invariant.

1. **RAG baseline** — split by the operator across two ORQs (see ORQ-21 §Scope):
   - ✅ done (ORQ-21, closed locally 2026-08-03): pgvector on the existing
     Postgres behind a `VectorStorePort`; API-first `EmbeddingPort`
     (OpenAI `text-embedding-3-small`, 1536 dims); hybrid retrieval (semantic +
     keyword, RRF fusion); tenant-scoped corpus and Postgres RLS against a
     genuinely unprivileged role (settles the ADR-004 §5 deferral for the RAG
     corpus specifically — `conversations`/`messages` RLS is still open, see
     `docs/adr/004-tenant-scoping-read-endpoints.md`).
   - ✅ done (ORQ-22, closed locally and merged 2026-08-04): isolated reranking
     benchmark measured the RRF baseline, GCP, AWS, and Qwen over one frozen
     dataset. The evidence outcome is recorded once in §Decisions closed by ORQ;
     ADR-006 remains unamended.
   - ✅ done (ORQ-23, fully synced 2026-08-05, merged to `main`): query rewrite
     via `ProviderPort` → `hybrid_search` → the incumbent AWS reranker (per
     the closed ORQ-22 outcome above, `us-west-2`) → a lightweight,
     conditional post-rerank evaluator (no agentic loop, count-based `R < M`
     trigger, never `relevance_score`), exposed as a new tenant-scoped read
     endpoint (`POST /rag/retrieve`). Still disconnected from `/chat` and
     `rag_enabled`/`retrieval_pipeline_enabled` stay `False` by default —
     activation is a deploy-time decision, not part of this ORQ. Golden-set
     regression 10/10 (rewrite ON and OFF, real corpus). Narrower than
     earlier drafts of this bullet — see below for what moved out. Split
     adopted from the Notion master doc ("LLM Chat Platform — Documento
     Maestro de Proyecto", v1.2, 2026-08-03) §10 items 11–13, which
     supersedes the single bundled "follow-up ORQ" this bullet used to
     describe.
   - ✅ done (ORQ-24, fully synced 2026-08-06, merged to `main`): reranker availability —
     `CascadingRerankerAdapter` makes GCP Vertex the primary production
     reranker, AWS Bedrock the automatic fallback. Triggered by ORQ-23's
     closure-pass finding that AWS Bedrock Rerank's account quota for
     `amazon.rerank-v1:0` is a hard, non-adjustable 2 requests/minute
     (`aws_quota_finding.md`) — confirmed in both `us-west-2` and
     `ca-central-1`, so region choice does not relieve it. ORQ-22's tied
     benchmark meant no quality trade-off in switching primaries. See
     `docs/adr/007-reranker-availability-cascade.md`. This ORQ claims the
     number the "RAG generation" bullet below previously held; that item
     renumbers to ORQ-25, and the evaluation-harness item renumbers to
     ORQ-26.
   - ✅ done (ORQ-25, fully synced 2026-08-07, merged to `main`): `/chat`
     generation now assembles an augmented prompt with retrieved chunks via
     `ProviderInput.metadata`, emits structured `sources` in non-stream JSON
     and SSE `done`, and supports lightweight answer feedback by updating the
     existing `UsageEvent`. Local browser validation also confirmed the
     separate `llm-chat-platform-web` client can consume the augmented stream
     over CORS, inspect the final `sources` payload, and submit feedback.
     This is where the answer-generation step and its system prompt landed —
     the item originally flagged as "not yet scoped in any ORQ" by
     `fw-replan` (2026-08-03), previously numbered ORQ-24. **Closure correction
     (2026-08-07):** "merged to `main`" covers the backend only. The frontend
     half of this ORQ is commit `f79f920` in `llm-chat-platform-web`, still
     unpushed; ORQ-26 carries pushing it as a prerequisite.
   - The master doc's single "Evaluation and harness" item was **split into
     three draft slices by the operator on 2026-08-07**, after an Early Design
     Review found the combined scope violated this roadmap's own ORQ-23
     precedent. Only ORQ-26 was claimed under that draft sequence. Later
     operator decisions assigned ORQ-27 to conversational-memory research and
     ORQ-28 to deterministic message ordering; the answer-quality draft
     returned to the unnumbered backlog and contextual retrieval moved to the
     current ORQ-30 draft slot.
   - ✅ done (ORQ-26, 5 review rounds — round 4 blocked on a corpus-fingerprint
     gap that round 5 closed and re-verified live with all three test DSNs and
     `pgvector` installed — merged to `main` 2026-08-10): frozen bilingual golden
     set derived from `experiments/reranking/ground_truth.jsonl` — already 30
     bilingual pairs with labels declared before retrieval ran, so the master
     doc's "expand to 30 prompts" is satisfied and the work is promoting them to
     a first-class asset. Retriever metrics `recall@10`, `MAP@10`, `MRR@10` in
     an MLflow-compatible Postgres schema created outside the Alembic chain.
     Answers one question: under a frozen configuration, does the deterministic
     candidate generator retrieve the labelled documents?

     **Correction (2026-08-08, external review round 2):** this bullet said
     "answers one question: is the retriever the problem?". That overclaims.
     The harness measures `PgVectorStore.hybrid_search` alone; production
     retrieval also rewrites the query and reranks, so a good score here does
     not clear the production path and a poor one does not by itself indict it.
     Claims about production retrieval belong to a future answer-quality
     proposal, not to ORQ-26. See ADR-009.

     **Correction (2026-08-07):** an earlier revision of this bullet said the
     tautological golden-set prompt 5 was "carried as `q016`". That conflated
     two different sets. ADR-006 embeds all ten of ORQ-21's prompts verbatim
     (§Retrieval golden set) and ADR-006 is itself ingested, so each of those
     ten matches its own expected document lexically — that is the R3 defect.
     None of the 30 reranking queries appears in ADR-006, verified by exact
     string search; `q015`/`q016` asks a legitimate question that happens to
     expect ADR-006. So the derived set needs no replacement pair, and ORQ-26
     instead asserts the general property: no golden-set query text may appear
     in any ingested document.

     The readable citation label (`source_path` on `RagSourceOut`) is *not*
     part of this ORQ. The metrics resolve `source_path` with a post-query
     lookup and zero production diff, exactly as
     `experiments/reranking/build_dataset.py` already does, so the two do not
     share a dependency. It remains an unscheduled follow-up, to ride along
     with a future ORQ that already touches the retrieval path.

     **Numbering correction (2026-08-10):** ORQ-28 was claimed and closed for
     deterministic message ordering. The operator then explicitly authorized
     reusing the inactive ORQ-27 reservation for conversational memory after
     verifying it contained no unique product commits; this is an override and
     intentionally does not call `fw_claim_orq_number.py`. ORQ-29 is now
     canonically reserved for the independently gated dual-memory successor;
     subsequent draft labels start at ORQ-30, and ORQ-28 is never reusable.
   - ✅ **ORQ-27 — CALMem-inspired episodic conversational memory experiment**
     (**CLOSED / VALIDATED, 2026-08-13; Gate 1 `NO_GO`**): the frozen
     teacher-forced offline experiment executed correctly, but the selected D1
     strategy passed only 16/20 conjunctive clauses. It failed registered
     preservation of recall and fact consistency versus bounded-history B,
     ambiguous-follow-up recall, and p95 TTFT. Gate 2 and Gate 3 were not
     authorized, no production runtime changed, ORQ-27 must not reopen, and its
     consumed held-out remains sealed. The verdict rejects D1 under that
     protocol; it does not reject all episodic memory or semantic memory.
   - ⏹ **ORQ-29 — Dual conversational memory successor** (**CLOSED LOCALLY,
     2026-08-14; `DEVELOPMENT INCONCLUSIVE — TARGET LONG-CONTEXT REGIME NOT
     EXERCISED`**): the approved development-only calibration completed with
     traceable evidence, but bounded-history B truncated in `0/48` steps,
     retained required gold evidence in `48/48`, and reached only `13.34%`
     maximum usable-capacity pressure. ORQ-29 therefore stopped before final
     pre-registration: no held-out was generated or accessed, no Gate 1
     `GO/NO_GO` verdict exists, and Gate 2/Gate 3 remain unauthorized. Results
     are frozen against post-hoc recalibration or reinterpretation. Any
     successor must use a different approved hypothesis, protocol, ORQ number,
     and completely new held-out. See ADR-010.
   - **Unnumbered candidate — RAG answer quality:** preserve the former ORQ-29
     draft as backlog: RAGAS `faithfulness` and `response_relevancy`,
     judge-stability evidence, and diagnostic separation between retrieval and
     generation. It has no reservation, branch, or implementation approval.
   - **ORQ-30 — Long-context conversational memory under operational context
     pressure — CLOSED — DEVELOPMENT STOP — REGISTERED 48-CONVERSATION
     CONFIRMATION UNDERPOWERED** (claimed by `ait-orq-number-ORQ-30`):
     independent successor to the closed ORQ-29, with a different hypothesis
     and protocol for evidence that is verifiably outside a bounded history
     window. This assignment supersedes the earlier unclaimed “Contextual
     retrieval A/B” placeholder; that experiment has no ORQ number or
     implementation authorization. **Closed 2026-08-20:** the valid
     replacement development execution showed event-level BM25 recovering
     out-of-window evidence (E-BM25 16/32 primary versus bounded-history B
     0/32, gold delivery 32/32, zero cross-tenant or cross-conversation
     delivery), but the effect was entirely heterogeneous by language — 16/16
     Spanish, 0/16 English — and the registered 48-conversation confirmation
     was underpowered. There was no pre-registration, held-out, confirmatory
     execution, Gate, or `GO`/`NO_GO` verdict; ORQ-30 must not reopen and its
     development evidence must not be reinterpreted as confirmatory. Full
     numbers and hashes:
     `.framework/orqs/ORQ-30-long-context-conversational-memory/closure.md`
     (single source of fact, not restated here). The EN/ES asymmetry is
     carried forward as ORQ-31 below.
   - **ORQ-31 — English-language failure diagnosis after ORQ-30 — CLOSED
     LOCALLY — FIRST OFFLINE DIVERGENCE LOCALIZED** (`ait-orq-number-ORQ-31`,
     closed 2026-08-21): the bounded diagnostic successor to ORQ-30 ran
     entirely offline, at zero provider/model/embedding cost, by
     deterministically reproducing ORQ-30's frozen E-BM25 replacement-development
     pipeline (dataset identity, 128/128 rebuilt requests, 64/64 primary
     request-hash matches — all confirmed against the recorded evidence).
     Retrieval and context assembly delivered the required gold evidence in
     16/16 primary steps for **both** languages; the frozen scorer reproduced
     the recorded outcome in 32/32 cases. The first observable EN/ES
     divergence in pipeline order is at **generation behaviour**: 16/16
     English primary steps recorded a uniform `abstain` decision, versus 16/16
     Spanish primary steps recording a correct answer. This is an
     **association, not a validated cause** — language stays confounded with
     `conversation_index`, and the underlying event/filler corpus content is
     English in both language groups, so only the query surface varies by
     language. ORQ-31 does not establish that query language causes the
     generation behaviour, does not reopen ORQ-30, and did not modify ORQ-30's
     evidence (integrity manifest identical open/close). Full evidence:
     `.framework/orqs/ORQ-31-english-failure-diagnosis/validation.md`
     (single source of fact, not restated further here).
   - **ORQ-32 — Controlled EN/ES generation-behaviour probe under matched
     retrieval success — CLOSED LOCALLY — LANGUAGE SWAP PARTIALLY REPRODUCES
     DIVERGENCE** (`ait-orq-number-ORQ-32`, closed 2026-08-25): the bounded,
     within-conversation matched-pair probe ORQ-31 proposed as its follow-up.
     For each of ORQ-30's 16 conversations, both primary steps were re-asked
     in the opposite language — same conversation, same delivered evidence
     (gold event delivered in 32/32 swapped requests), same frozen
     retrieval/assembly/framing code, only the query's language changed —
     dispatched for real (32 OpenAI `gpt-4o-mini-2024-07-18` calls, ≈USD
     0.0093 actual cost, well under the authorized USD 0.10 ceiling). Result:
     the Spanish-corpus→English-question direction reproduced ORQ-31's
     divergence fully (16/16 flipped to abstain); the English-corpus→
     Spanish-question direction reproduced it mostly, not fully (14/16
     flipped to a correct answer; conversations 01 and 04, step `_S00`
     only, did not flip). Per the classification rule fixed in the spec
     before dispatch, this mixed result closes as **partial**, not full,
     reproduction. This is a **stronger, more directly matched association
     than ORQ-31's, but still not a validated cause** — the design removes
     ORQ-31's `conversation_index` and corpus-language confounds by reusing
     the same conversation for both conditions, but the two-pair residual
     (n=2, no repeated sampling, one step type) leaves an interaction
     between query language and conversation-specific content unruled-out.
     ORQ-32 does not reopen ORQ-30 or ORQ-31, and neither's evidence was
     modified (integrity manifests identical open/close for both). Full
     evidence: `.framework/orqs/ORQ-32-controlled-en-es-generation-probe/validation.md`
     (single source of fact, not restated further here).
   - The shared-index partitioning trigger stays deferred until ORQ-26 shows
     measured recall degradation on the shared HNSW index — unchanged from
     ADR-006 §4.
   - **ORQ-33 — Conversational RAG Memory: residual diagnosis and minimal fix
     candidate — CLOSED LOCALLY — RESIDUAL DIAGNOSED, SAMPLING VARIANCE
     OBSERVED** (`ait-orq-number-ORQ-33`, closed 2026-08-26): repeated
     ORQ-32's exact recorded request 10 times each for the 2 residual pairs
     (conversations 01, 04) and 2 flipped controls (conversations 00, 02),
     40 OpenAI `gpt-4o-mini-2024-07-18` calls, ≈USD 0.0116 actual cost. The
     two residuals turned out to be qualitatively different, not one
     phenomenon: conversation 01 (`DEV_01_S00_LANGSWAP`) showed 9/10 answer,
     1/10 abstain — **run-to-run generation variability**, not a stable
     divergence; conversation 04 (`DEV_04_S00_LANGSWAP`) showed 10/10
     abstain — a **stable residual** repeated sampling does not explain. An
     offline structural comparison (token count, delivered-event-id
     sequence, full prompt text) against the 2 flipped controls found no
     structural or content anomaly beyond the expected per-conversation
     suffix — inconclusive on its own. Terminal label selected mechanically
     by the precommitted rule (triggered because at least one residual's
     samples included an answer) and does **not** mean both residuals were
     explained — conv04 remains open. No production fix validated; no
     causal claim made for either pair. Full evidence:
     `.framework/orqs/ORQ-33-memory-residual-diagnosis/validation.md`
     (single source of fact, not restated further here).
   - **ORQ-34 — Final offline residual characterization
     (`DEV_04_S00_LANGSWAP`) — CLOSED LOCALLY — NO ACTIONABLE OFFLINE
     MECHANISM FOUND** (`ait-orq-number-ORQ-34`, closed 2026-08-27): the
     bounded, offline-only, zero-provider-call characterization of ORQ-33's
     one remaining stable residual (conversation 04, `_S00`/"atlas",
     en→es direction) against its two nearest flipped controls
     (conversations 00, 02), across all 12 precommitted dimensions (token
     count, event ordering, gold-event position, BM25 rank/score, lexical
     overlap, old-vs-current evidence position, competing-nonce count,
     serialization after suffix normalization, id/suffix patterns,
     conv04-only text patterns, normalized request-body diff, post-
     normalization distinguishability). Every dimension came back
     indistinguishable from both controls, each finding independently
     recomputed twice with identical results; USD 0.00 spent, zero
     provider/model/embedding calls. Per the precommitted terminal rule,
     this closes as `CLOSED — NO ACTIONABLE OFFLINE MECHANISM FOUND`, not
     `OFFLINE DISCRIMINATOR FOUND` — no causal hypothesis is recorded, none
     is warranted. **This closes the memory-experimentation diagnostic
     line ORQ-30 opened.** Conversation 04's abstention cause remains
     genuinely unknown and stays documented as such — this is an accepted,
     disclosed limitation of the `E-BM25` candidate (§ORQ-35 below), not a
     solved problem and not a reason to reopen diagnosis. No further
     diagnostic ORQ on this residual is authorized by this closure: no more
     repeated sampling, no broader sweep, no further offline inspection
     without a new, previously-justified discriminator (operator directive,
     2026-08-27 — see `.framework/orqs/ORQ-34-conv04-offline-characterization/validation.md`
     for the full bounded conclusion, single source of fact, not restated
     further here). Does not reopen or reinterpret ORQ-30 through ORQ-33.
     Claiming this number (`ait-orq-number-ORQ-34`) collided with the
     placeholder number previously held by the confirmatory-evaluation
     candidate below — renumbered to ORQ-35 as a direct consequence
     (operator-confirmed 2026-08-26), cascading through the then-numbered
     ORQ-36/37/38/39 below; no other ordering or scope change. Those four
     were renumbered again on 2026-08-28 — see the reordering decision in
     the log below.
   - **ORQ-35 — Conversational RAG Memory: confirmatory evaluation**
     (claimed, `ait-orq-number-ORQ-35`; **terminated in Plan, not
     executed**): intended to answer whether Conversational RAG Memory is
     finally validated. Terminal state `BLOCKED — NO CONFIRMATORY
     EVALUATION IS POSSIBLE WITH THE INHERITED APPARATUS`. Two rounds of
     independent design review established, against source rather than
     against the protocol charter's prose, that the inherited confirmatory
     apparatus cannot support a population inference at any sample size:
     `development.py`'s generator is index-parameterized only, so any `n`
     conversations are `n` renamings of a single item, and the frozen
     `GO` comparison passes deterministically. No pre-registration was
     frozen, no dataset generated, no provider call made, zero cost, no
     production change, and **no `GO`/`NO_GO` exists**. The Conversational
     RAG Memory line therefore closes **without confirmatory validation**;
     its standing evidence is development-grade only (ORQ-30) plus the
     ORQ-31–34 diagnostics. Full record, including the retracted
     Spanish-only scope: `.framework/orqs/ORQ-35-memory-confirmatory-evaluation/spec.md`;
     decision entry in the log below. Superseded design detail, retained
     only as the historical reason the ORQ was opened: `E-BM25` was
     resolved as the single defensible candidate — the only arm
     with positive out-of-window development evidence (ORQ-30: 16/32 vs.
     `B`'s 0/32, 32/32 gold-event delivery), its configuration unchanged in
     tracked code across ORQ-30–34, and no fix or variant was ever
     formulated against it (ORQ-33/34 both closed without a fix
     candidate). That candidate resolution is not overturned by this
     termination — it is simply never put to a confirmatory test.
   - **ORQ-36 — Cross-model diagnostic replication of the EN/ES asymmetry —
     CLOSED LOCALLY — `B9 INCONCLUSIVE_INTERMEDIATE`**
     (`ait-orq-number-ORQ-36`, closed 2026-08-28): asked whether the EN/ES
     behaviour observed with GPT-4o-mini reproduces when only the generation
     model changes. **It did not resolve either way.** Arm 0
     (`gpt-4o-mini-2024-07-18`, harmonized) reproduced the asymmetry strongly
     (`Δ_base = 0.9375`) and opened the gate; Stage 1 (`gemini-2.5-flash`,
     Vertex) closed `VALID` with `Δ = -0.3125` — **opposite in sign** to the
     baseline, and neither a reproduction, a clean non-reproduction, nor a
     clean reversal under the preregistered ±0.50 thresholds; Stage 2
     (`amazon.nova-lite-v1:0`, Bedrock) produced **no scientific result at
     all** — 19/32 main-comparison responses came back wrapped in Markdown
     code fences under prompt-only JSON instructions, past the preregistered
     non-conforming threshold, closing that arm `INVALID_NON_CONFORMING` for a
     reason unrelated to the EN/ES question. It was deliberately **not**
     retried: a systematic ~40% formatting failure is a model-behaviour
     finding, not a transient one, and re-dispatching it would have been the
     post-hoc adjustment the design prohibits. Per the preregistered terminal
     rule this lands on the unconditional catch-all `B9`. **Explicitly not
     established:** that the asymmetry is model-independent, model-specific,
     or caused by any mechanism — and nothing whatsoever about Nova Lite's
     EN/ES behaviour. Real spend ≈ USD 0.377, well under the USD 1.50
     cumulative ceiling. Full decision trace:
     `.framework/orqs/ORQ-36-cross-model-en-es-replication/comparison.md`
     (single source of fact, not restated further here). Sequenced
     **ahead of ORQ-37 (RAG in Production)** by operator decision
     (2026-08-28): whether multilingual generation reliability is
     model-sensitive is an input to how production evaluation is designed, and
     that input is largely wasted if it arrives after the observability and
     evaluation surface is already built. This reverses the earlier sequencing,
     which placed it after production hardening.
     It remains **diagnostic and descriptive**: it cannot produce a
     productization `GO`/`NO_GO` and does not repair ORQ-35's limitation, so
     ORQ-37 must not be held indefinitely on it — if this ORQ stalls, is
     invalidated, or closes at the Arm 0 gate, ORQ-37 proceeds on its own
     production-readiness criteria. The two may run concurrently if
     `max_concurrent_orqs` allows (currently `2`, with `Blocked` ORQs not
     counting).
     Three arms over the **frozen** 32 `request_body_excluding_credentials`
     of ORQ-32: Arm 0 re-anchors `gpt-4o-mini-2024-07-18`; Stage 1 is Gemini
     2.5 Flash (Vertex AI); Stage 2 is Amazon Nova Lite (AWS Bedrock). No new
     retrieval, embeddings, dataset or sweeps; no production change; ORQ-30–35
     untouched. One call per request for the main comparison, plus a focused
     `k=10` replication of `DEV_04_S00_LANGSWAP` with `DEV_00_S00_LANGSWAP` as
     its **single** control (operator decision 2026-08-28: `conv02` is **not**
     added — `conv00` alone establishes the model's answer propensity, which
     is the only calibration the `k=10` needs; minimum sufficient scope).
     Repeated sampling is confined to those two cells. 52 calls per arm.
     Structured output is harmonized by **removing the provider-side
     mechanism in all three arms** — the JSON instruction already lives in the
     prompt text, and the three vendors' JSON modes have different binding
     strength, so equalizing at "none" is the only equal-force option;
     `non_conforming` becomes a first-class metric with a preregistered
     threshold that can invalidate an arm's comparison. Prompt semantics
     unchanged.
     **Arm 0 is a hard gate (operator decision 2026-08-28):** if the
     harmonized GPT-4o-mini arm does not reproduce the asymmetry after
     `response_format` is removed, the ORQ closes there and **Gemini and Nova
     are not executed** — without a comparable baseline there is nothing for a
     cross-model replication to replicate. Later stages may abort an earlier
     one for invalidity or cost, but may **never** modify a subsequent stage's
     prompts, dataset, metrics, scoring, comparable parameters, `k=10`
     protocol or terminal rule. Hard cost cap per arm, checked before each
     dispatch.
     Interpretation is capped at: *"On this fixed stimulus set, the observed
     EN/ES behaviour reproduces or does not reproduce under model
     substitution."* It must **not** assert model independence or
     generalization to other prompts or datasets. **Correction (2026-08-28,
     ORQ-36 design review R2):** this entry previously required the ORQ to
     state that the effective number of distinct items is 1, carried over from
     ORQ-35's finding about the 48-conversation confirmatory set. That figure
     is false of the 32-row artifact ORQ-36 actually consumes. Counted from
     `swapped-requests.json`: 2 fact families, each bound to one step id
     (`ATLAS`⟺`S00`, `BEACON`⟺`S01`), in 4 surface forms, each replicated 8
     times by conversation index — and the two question directions use
     disjoint conversation sets (0–7 and 8–15), so the language contrast is
     confounded with conversation identity. ORQ-36 must state that structure,
     not the inherited "1". ORQ-35's own finding is unaffected: it concerned a
     different subset and stands as recorded.
     Requires the operator override recorded in the decisions log below,
     because the `k=10` touches the conversation-04 residual that ORQ-34's
     closure declared off-limits.
   - **ORQ-38 — Conversation History Substrate** (closed 2026-09-03,
     `Fully Synced`, merged as `ae9e280`; 17/17 acceptance criteria met;
     **execution prerequisite of ORQ-37 despite carrying a higher number** —
     see the numbering decision in the log below): build the minimal
     production substrate that returns deterministically ordered, tenant-safe
     conversation history, without integrating `E-BM25` and without touching
     prompts. It exists because ORQ-37's Block B has no substrate to stand on:
     verified 2026-09-01 by exhaustive grep, every `/chat` path builds exactly
     `[ChatMessage(role="user", content=payload.message)]`
     (`app/api/routes/chat.py:113` streaming, `:257` non-streaming), and
     `ChatService` only forwards what it is given — so no conversation history
     is assembled anywhere in the request path, and `E-BM25`, whose entire
     purpose is recovering out-of-window evidence from a long history, would
     have nothing to retrieve from.
     Scope: (1) a provider-agnostic domain component that assembles ordered
     history from persistence, mirroring `RetrievalPipeline`'s no-DB/no-HTTP
     shape; (2) query-level tenant scoping —
     `list_messages_for_conversation()` accepts `tenant_id` and never uses it
     in the `WHERE`, so today's safety is caller-enforced by the
     `get_conversation` guard at `app/api/routes/conversations.py:68`, not
     query-enforced, and a new caller that omits the guard would leak
     silently, so the adapter validates ownership itself before reading
     messages rather than relying on an external guard; (3) assembly bounds;
     (4) deterministic order and cross-tenant / cross-conversation isolation
     tests; (5) an ADR.
     **Deterministic message ordering is explicitly not reimplemented** —
     ORQ-28 closed it; see the corrected Phase 1 bullet above.
     **Historical-data constraint (operator directive, 2026-09-01; scope
     amended 2026-09-02):** the guarantee is forward-only, because
     `f1e2d3c4b5a6` assigned identity values to pre-existing rows in heap
     order. This ORQ **states** that constraint and builds forward on it. It
     does **not** analyse, classify or repair pre-migration rows, and must
     **not** fabricate a retroactive order — three design-review rounds each
     defeated a different mechanism for characterizing them, so that work
     moved out (see "Legacy conversation-order characterization" below). **No
     additional migration is assumed.**
     Non-scope: `E-BM25`; wiring history into generation (that is ORQ-37
     Block B); prompts; providers/models; RAG strategy changes; streaming
     semantics; routing; reopening ORQ-30–36; and any characterization of
     historical message order.
   - **Legacy conversation-order characterization** (unclaimed, no number
     reserved): a read-only ORQ that would characterize the ordering of
     messages predating `f1e2d3c4b5a6`. Split out of ORQ-38 by operator
     decision (2026-09-02) after R1, R2 and R3 each defeated a different
     detection mechanism: `created_at` cannot corroborate order because
     `func.now()` is transaction-stable, equivalence classes are blind to the
     intra-turn inversion ORQ-28 actually fixed, and the legacy boundary
     cannot be inferred from the data in either direction. **Not a
     prerequisite of ORQ-37**, and to be opened only if ORQ-37's scope turns
     out to depend on the answer. A commit date is not evidence of when a
     migration ran against a dataset and must not be used as a data boundary.
   - **ORQ-37 — RAG in Production** (claimed, `ait-orq-number-ORQ-37`):
     end-to-end observability and hardening following ORQ-26/27 baseline
     metrics. Prerequisites: ORQ-23, 24, 25 operationally stable, baselines
     established, **ORQ-38 (Conversation History Substrate) closed — satisfied
     2026-09-03**, so the substrate Block B needs now exists — **and** the
     Conversational RAG Memory investigation closed (ORQ-33, ORQ-34, and
     ORQ-35 above) — per operator priority decision (2026-08-25), production
     hardening work follows the memory investigation's close rather than
     running ahead of it. That prerequisite is now met: the line is closed,
     though **without** a confirmatory validation. **This ORQ inherits no
     confirmatory decision — ORQ-35 produced no `GO`/`NO_GO` and authorized
     nothing** (see ORQ-35 above). The available memory evidence is
     development-grade (ORQ-30) plus the ORQ-31–34 diagnostics, and
     **`E-BM25` is not scientifically confirmed**.
     **Scope correction (2026-09-01):** this ORQ integrates `E-BM25` into
     the production runtime for controlled evaluation — it is not a
     conditional evaluation that may end without integration. Premise,
     verbatim, to be carried into `spec.md` unchanged: *"E-BM25 is being
     integrated for controlled production evaluation under uncertainty, not
     because it has been scientifically confirmed."* The integration must
     never be presented, documented or communicated as confirmatory
     validation, as scientific evidence that the candidate works, or as the
     execution of a decision made elsewhere; any claim about its
     effectiveness stays bounded by the development-grade evidence that
     actually exists (ORQ-30 plus the ORQ-31–34 diagnostics). If this ORQ's
     own production-readiness gates fail, the outcome is that the
     integration is disabled or reverted — a valid, in-scope terminal
     state — not that the integration was skipped. `E-BM25` today exists
     only in `experiments/long_context_conversational_memory/`, never wired
     to any runtime path; "integration" means bringing it, behind a feature
     flag, into the request path `/chat` already governs.
     This ORQ remains explicitly not where candidate selection, retrieval
     strategy, multilingual generation behaviour, abstention mitigation,
     prompt tuning, or retry policy get decided or re-litigated (operator
     directive, 2026-08-27) — the memory line is closed, and this ORQ is
     not the place to reopen it.
     Scope, two blocks (2026-09-01): **Block A** — production readiness of
     the already-integrated documental RAG pipeline (ORQ-21/23/24/25):
     complete OpenTelemetry instrumentation (`retrieve → rerank → generate`
     spans — including the emission the master doc assigned to the
     evaluation item, moved here so instrumentation is designed once with
     its backend), Phoenix/Grafana dashboard, adversarial robustness
     hardening, cost/latency tuning. **Block B** — controlled production
     integration of `E-BM25` behind its own feature flag, under the same
     invariants as Block A (`/chat` single write-path, atomic persistence,
     provider-agnostic domain, best-effort telemetry, SSE streaming intact,
     tenant isolation, no silent semantic change) plus: immediate rollback
     without a destructive migration, and observability able to distinguish
     retrieval/memory success from generation failure, latency, cost and
     operational failures for the integrated path specifically. Both blocks
     share the same gate categories — isolation, correctness, latency,
     cost, observability, rollback — evaluated independently per block.
     **Future cost-comparability requirement (2026-09-01):** `E-BM25`'s
     flag must define two operationally comparable modes — Mode A
     (`ebm25_enabled=false`, traditional documental RAG) and Mode B
     (`ebm25_enabled=true`, same base pipeline plus `E-BM25`) — toggling
     `E-BM25` alone, never changing model, provider, generation config,
     documental pipeline, reranker or fallback policy as a side effect
     (single-boolean-diff acceptance criterion). Every request's telemetry
     must record which mode was active, so a future cost/quality comparison
     can be reconstructed without ambiguous inference; the concrete metric
     set (estimated cost, input/output tokens, total latency, `E-BM25`-
     attributable latency, per-stage call counts, fallback usage,
     operational outcome) and its storage (extended `UsageEvent` vs. a
     dedicated table) are resolved in `spec.md` at `/fw-plan`, not fixed
     here. Doubles as the rollback mechanism (disabling `E-BM25` is the
     same toggle, not a separate procedure). Explicitly out of scope: automatic
     traffic splitting, experiment orchestration, or a full A/B platform —
     manual, config-driven activation is sufficient for this ORQ.
     Design Review prompt deferred pending Module 5 of
     the RAG course. Numbered ORQ-27 before the 2026-08-07 split, then ORQ-31
     until reassigned to the English-failure diagnosis (2026-08-20), then
     ORQ-32 until claimed by the controlled EN/ES probe (2026-08-25), then
     ORQ-33 before the 2026-08-25 replan inserted the two Memory-closure
     candidates ahead of it, then ORQ-35 before this replan's ORQ-34 claim
     bumped it again (2026-08-26). Deferred and reordered, not discarded —
     purpose and prerequisites unchanged.
   - **ORQ-39 — Conversational Semantic Memory: offline extracted-facts evaluation**
     (Closed Locally — **INCONCLUSIVE**, 2026-10-06): stopped during T5
     preparation because the complete T6 plan could not be certified under
     the demonstrated instrument and cost-bound contract. No registration,
     power analysis or held-out evaluation was completed. Development results
     remain exploratory; closure does not imply that all acceptance criteria
     passed or that semantic memory was shown ineffective. The final B arm
     used dense-only retrieval over out-of-window turns. PR #13 subsequently
     merged into main at `0c4e776f91f91949d9d17e3e97da6fdd9dc76397`;
     no semantic-memory runtime integration occurred. Local closure evidence:
     `.framework/orqs/ORQ-39-conversational-semantic-memory/evidence/checks/documentary-closure/`.
   - **ORQ-40 — Static conversational semantic representation: retrieval-only evaluation**
     (reserved, `ait-orq-number-ORQ-40`; **BLOCKED / RESEARCH LINE DEFERRED**,
     administrative decision 2026-10-08): no evaluation or scientific terminal
     result; zero new capabilities and no runtime-readiness claim. Unsupported
     capabilities remain disabled. See the administrative disposition below and
     `.framework/orqs/ORQ-40-static-semantic-retrieval/closure.md`.
     Historical approved planning scope (2026-10-07): a new
     independent protocol comparing lexical turn retrieval, dense retrieval
     over the same turns, and dense retrieval over deterministic query-blind
     facts derived from those turns. The primary endpoint is delivered
     evidence coverage, with paired EN/ES reporting. All arms share a
     prospectively approved 12000-character context budget and deterministic
     skip-and-continue packing, with no candidate or delivered-item count cap.
     There is no LLM extractor, dynamic lifecycle, reader, answer generation,
     API or runtime integration. At that planning snapshot, encoder selection,
     the complete instrument and implementation authorization were pending.
     The later encoder gate does not resolve the neutrality block. ORQ-39 results are not
     confirmatory evidence for this successor. Local design:
     `.framework/orqs/ORQ-40-static-semantic-retrieval/spec.md`.
2. **ORQ-41 — Production Retrieval Graduation** (**Fully Synced**, 2026-11-12;
   campaign COMPLETE, 168 requests, USD 4.00469664 settled under USD 5 cap):
   Notion Dashboard, Prompt Library, Framework Learning and Master Project
   Document were synchronized and read back. The Plan narrative below is
   historical. The campaign result is operational and makes no scientific
   retrieval-quality or general runtime-readiness claim; the remaining technical
   limitations are summarized in Appendix AG. ORQ-41 followed ORQ-40's explicit
   research-line deferral, preserved ORQ-37 debt, and evaluated only existing
   evidence-backed capabilities. Its completion permits routing work to proceed.
3. **ORQ-42 — Deterministic LLM Routing and Vertex Chat Configuration**
   (reserved on 2026-11-14 at `46a1b45`; scope revised on 2026-11-16;
   Closed Locally / Validate on 2026-11-19, merged to main in PR #16 at
   `aef1802`, after a blocked validation identified
   missing candidate eligibility (AC12) and capacity-boundary/unreachable-trigger
   tests (AC15). Their isolated remediation uses caller-trusted synthetic
   capability records and test-only capacity units; real candidate eligibility
   and trigger reachability remain unknown,
   branch `orq/ORQ-42-routing-evidence-dataset`): plan a small reversible policy,
   static by default, with at most one objective pre-generation alternative and
   independently configured Vertex text generation. Bedrock/Vertex form the first
   selection table; OpenAI stays operational outside it. Vertex reranking does
   not establish generation eligibility. The alternative requires a real signal
   from the assembled exchange and bounded quality evidence; otherwise KEEP_STATIC.
   The former offline campaign spec/R1/checkpoint are historical, not approval of
   this revision. A fresh limited authorization and valid revised Plan checkpoint
   permitted isolated T10-T11 configuration/authentication/adapter preparation.
   A subsequent next-step approval and fresh reviewed checkpoint extended only
   to T12 preparation, completed with 271 joint hermetic tests and a new bounded
   implementation review. The full-input observation seam and standalone policy
   remain dormant; default application observation is off and Settings/direct
   composition reject the new active/shadow mode. Settings still rejects Vertex
   runtime primary/fallback, with direct factory construction disabled. A fresh
   explicit T13 approval and renewed checkpoint then authorized bounded cache
   protection and best-effort routing evidence. T13 adds a private request
   Settings snapshot, revalidated cache admission, null cached usage, and
   allowlisted generation/cache-hit evidence; it completed with 319 joint tests
   and a fresh bounded implementation review. The operator then authorized
   T14 stream ownership correction; route, service, resilience and existing
   OpenAI/Bedrock adapters now have explicit cleanup ownership. The bounded
   hermetic regression passed 231 tests and fresh native review passed with
   reduced same-provider independence. Stalled cleanup may hold normal EOF and
   an already-running SDK worker may continue after cancellation. T15's bounded
   source assessment retains KEEP_STATIC: request output reservation, real
   capacity certification and trigger-specific quality evidence are absent; the
   trigger's actual reachability remains unknown. T16 reconciled documentation
   and reviewed the bounded preparation; legacy cache keys still omit routing
   policy/heuristic parameters. The subsequent bounded correction versions the
   cache fingerprint and binds policy, thresholds, configured availability and
   Bedrock region; legacy entries become cold misses. Account identity, dynamic
   health and actual fallback provenance remain outside the key, so AC17 is not
   fully established across active policies. The operator chose to retain this
   bounded correction and defer broader cache identity and fallback/availability
   semantics to a future unnumbered ORQ candidate; prioritization and scope are
   not yet decided. On 2026-11-18 AC17 was amended to the tested bounded cache
   identity and admission guarantees, preserving the prior broader criterion and
   partial review as historical evidence. The amendment does not certify account
   identity, live health or actual fallback provenance. Model selection for
   routing, comparative measurement and production activation remain outside
   the closure. T9 design on 2026-11-17 retains KEEP_STATIC pending
   certified input/output capacity and bounded quality evidence, and specifies
   independent Vertex ADC/REST configuration, conservative cache bypass and
   neutral stream-cleanup ownership. A fresh Terra review approved the corrected
   T9 design on 2026-11-17; a separate fresh Terra review approved the subsequent
   bounded T10-T11 grant before its checkpoint. T10-T11 completed as isolated
   preparation on 2026-11-17: 133 joint hermetic tests passed and a fresh
   implementation review approved only the disabled-runtime subdelivery.
   Vertex remains ineligible for `/chat`. A separately authorized post-closure
   canary on 2026-11-23 exercised direct Vertex generation and streaming once
   each with synthetic text: both returned successfully, with two incremental
   stream chunks. Output token accounting and billed cost remain unconfirmed;
   this limited observation does not establish production readiness or quality.
   The next unnumbered work candidate is optional static Vertex chat integration,
   with tenant, transaction, cache, telemetry and SSE/fallback validation. Keep
   Bedrock as the local test provider and retain KEEP_STATIC until separate routing
   evidence exists. RAG improvements remain separate technical debt. Numbered ORQ-22 in the
   original plan, then ORQ-28
   before the 2026-08-07 split, then ORQ-32 before the 2026-08-20 replan, then
   ORQ-33 before the 2026-08-25 replan's first pass, then ORQ-34 after the
   Memory-closure candidates were inserted ahead of it (2026-08-25), then
   ORQ-36 after this replan's ORQ-34 claim bumped it again (2026-08-26), then
   ORQ-38 when ORQ-36/37 were claimed by the cross-model replication and RAG in
   Production (2026-08-28), then ORQ-39 when the Conversation History Substrate
   took ORQ-38 (2026-09-01), then ORQ-40 when Conversational Semantic Memory took ORQ-39 (2026-09-22), then ORQ-41 when Static Semantic Retrieval
   reserved ORQ-40 (2026-10-06), then ORQ-42 when Production Retrieval Graduation
   was inserted as an unreserved predecessor (2026-10-08).
   Any future Agentic RAG router needs its own evidence and design; this policy
   does not establish classifier equivalence or integration at no extra cost.
4. **ORQ-43 — Offline ML routing baseline** (unreserved, conditional placeholder):
   consider a simple explainable model only if measured evidence demonstrates a
   stable residual gap beyond deterministic rules. No ML follows automatically
   from ORQ-42; defer it if static/simple routing suffices or evidence is weak.
   Numbered ORQ-23 in the original plan, then ORQ-29, then ORQ-33 before the
   2026-08-20 replan, then ORQ-34 before the 2026-08-25 replan's first pass,
   then ORQ-35 after the Memory-closure candidates were inserted ahead of it
   (2026-08-25), then ORQ-37 after this replan's ORQ-34 claim bumped it again
   (2026-08-26), then ORQ-39 on the 2026-08-28 reordering, then ORQ-40 when the
   Conversation History Substrate took ORQ-38 (2026-09-01), then ORQ-41 when Conversational Semantic Memory took ORQ-39 (2026-09-22),
   then ORQ-42 when Static Semantic Retrieval reserved ORQ-40 (2026-10-06),
   then ORQ-43 after the Production Retrieval Graduation insertion (2026-10-08).

Reusable precedent: for broad or multilingual queries, reranking alone is not
enough when the initial candidate set is poor — intent detection plus an
"overview" canonical query expansion plus path-priority reranking is the pattern
that worked. Relevant here because project documentation is bilingual.

### Production Retrieval Graduation — historical scope proposal

Historical sequence: **ORQ-40 → Production Retrieval Graduation → Deterministic LLM
Routing and Vertex Chat Configuration → Offline ML Routing Baseline (only with
demonstrated residual signal) → AI Green**. RAG improvements remain separate debt;
this routing scope excludes Katanemo/ML, OpenRouter/gateways, web search in chat,
images and AI Green work.
ORQ-41 was reserved on 2026-10-09 and completed on 2026-11-12; ORQ-42 was reserved
on 2026-11-14. Numbers 43–44 remain unreserved roadmap placeholders, not claims
of remote availability. The reservation helper determines actual next numbers.
Existing reserved ORQs keep
their identities.

ORQ-40 is the final scientific gate of the current conversational retrieval /
static semantic representation stage: A = E-BM25 turns, B = dense retrieval over
the same turns, C = dense retrieval over deterministic query-blind static facts.
A documented GO_REPRESENTATION, NO_GO_REPRESENTATION or INCONCLUSIVE terminal
disposition under its existing protocol permits closure/deferral of this research
stage and advancement to graduation. Planning blockers alone are not a scientific
terminal result. No successor semantic-memory research ORQ opens automatically.
The operator has now explicitly deferred this research line without changing
the scientific contract or assigning a terminal result. At that time graduation
was the next recommended step; ORQ-41 subsequently completed.

| ORQ-40 disposition | Entry rule for production graduation |
|---|---|
| GO_REPRESENTATION | C may be eligible only if an admissible fact source exists within the evaluated representation contract. Extraction and lifecycle remain excluded; runtime readiness is not established by this result. |
| NO_GO_REPRESENTATION | C is excluded. B may graduate only with sufficient evidence of its own; C's NO_GO does not imply B's superiority over A. |
| INCONCLUSIVE | ORQ-40 enables no new capability. Only existing/evidence-backed capabilities may be consolidated. |
| INVALID_EXPERIMENT | The experiment supplies no usable scientific evidence. Explicit operator deferral is required to close the research line; invalid evidence cannot support graduation. |
| BLOCKED / RESEARCH LINE DEFERRED (administrative) | Current disposition: no scientific terminal result and zero new capabilities. Only prior evidence-backed capabilities may be considered; unsupported capabilities remain disabled and runtime readiness must be demonstrated in graduation. |

Minimum proposed scope:

- Record the evidence-to-capability decision and its limits. Consolidate A if it
  remains the defensible option; do not promote an unsupported capability.
- Reuse the conversation-history substrate, tenant/conversation scoping, shared
  context budget, deterministic packing, provenance, telemetry and retrieval
  primitives, checking behavioral equivalence for the selected integration.
- Carry forward relevant ORQ-37 readiness debt explicitly. Its failed/unmeasured
  runtime gates remain failed/unmeasured; they are not waived or relabeled as
  passed. Set operational acceptance criteria before measuring isolation,
  context delivery, failure behavior, latency, cost, streaming and rollback.
  This is bounded integration/readiness work, not renewed scientific research.
- Keep integration feature-flagged, disabled by default and reversible. Preserve
  the existing baseline with the flag off and demonstrate rollback. DB/schema
  migrations are conditional on a demonstrated need of the evidence-supported
  capability, never a default deliverable.
- Preserve `/chat` as the only write-path, atomic persistence, provider
  abstraction, best-effort telemetry and streaming semantics, including no
  fallback after partial stream emission. Exclude automatic extraction,
  lifecycle, cross-conversation memory and new V2 scope.

A Production Retrieval Graduation deferral must be explicitly approved by the
operator and record all three: **the concrete blocker**, **unsupported
capabilities remaining disabled**, and **an explicit statement that runtime
readiness is not claimed**. Deferral is not successful graduation and does not
erase outstanding requirements. A valid deferral, like completed graduation,
permits Routing Evidence Dataset to proceed; semantic-memory research is no
longer a prerequisite. The ML baseline still requires routing evidence signal.

## Phase 3 — AI Green extension

**ORQ-44 — AI Green extension** (unreserved placeholder). Numbered ORQ-24 in the
original plan, then ORQ-30 before the 2026-08-07 evaluation split, then ORQ-34
before the 2026-08-20 replan, then ORQ-35 before the 2026-08-25 replan's first
pass, then ORQ-36 after the Memory-closure candidates were inserted ahead of
it (2026-08-25), then ORQ-38 after this replan's ORQ-34 claim bumped it again
(2026-08-26), then ORQ-40 on the 2026-08-28 reordering, then ORQ-41 when the
Conversation History Substrate took ORQ-38 (2026-09-01), then ORQ-42 when Conversational Semantic Memory took ORQ-39 (2026-09-22),
then ORQ-43 when Static Semantic Retrieval reserved ORQ-40 (2026-10-06), then
ORQ-44 after the Production Retrieval Graduation insertion (2026-10-08). Sequenced as energy
telemetry → carbon-aware routing → scheduler, and gated on ORQ-42 producing
real routing signal. Convergence
note: Adaptive RAG rests on the same principle — spend the cheapest resource
that still answers the question.

Fits as an extension, not a rewrite; each piece maps to an existing component.

- Per-request energy/CO2e telemetry extending `UsageEvent` / `ProviderResult`.
- Carbon-aware, small-first routing extending `RoutingPolicy`.
- Semantic caching extending the Redis layer.
- Green LLMOps dashboard on MLflow/Grafana.
- Horizon: a carbon-aware scheduler with batch/deferred modes.

Transversal multitenancy enables the per-tenant accounting (tokens, cost, energy,
CO2e) this phase depends on.

## Independent roadmap items (registered 2026-12-02)

- **Verify Neon connection limit against the Cloud Run scale — checked by ORQ-46 (2026-12-05).** `max_connections` 901, 4 reserved; the computed budget (about 120) is within the 80% ceiling (717). No pool change. The serving revision is capped at 1 instance; raising it needs a reviewed change.
- **Technical debt: database role least privilege (registered 2026-12-05, ORQ-46).** Review the role the application connects with and grant only what it needs, before any RAG enablement.
- **Dependency reproducibility (registered 2026-12-05, ORQ-46; resolved in ORQ-47, merged 2026-12-07).** Requirements are pinned and constrained by the lock, the image and CI install from the same files, the base image is pinned by digest and a test checks parity (`docs/testing.md`). Still not covered: artifact hashes and operating-system packages are not pinned, so builds are not byte-identical.
- **Provider data retention (registered 2026-12-05, ORQ-46; accepted deviation, `docs/lld_apendix.md` AR.6-AR.7).** Set `store` to false on OpenAI Responses requests (application change); check account-level retention settings of Bedrock, OpenAI and Google; record dated terms before enabling history for any further provider or model. Until then: personal use and non-sensitive data only.
- **Amazon Nova Micro rates verified (2026-12-02).** The AWS Bedrock price list for `us-east-1` (offer published 2026-12-01) gives USD 0.000035 per 1K input tokens and USD 0.00014 per 1K output tokens, matching the P5 record (USD 0.035 and USD 0.14 per 1M). Source: https://pricing.us-east-1.amazonaws.com/offers/v1.0/aws/AmazonBedrock/current/us-east-1/index.json
- **Conversation continuity — operational since 2026-12-05 (ORQ-46).** `chat_ops` role, `DATABASE_URL_OPS` secret and history flag are active; continuity, isolation and degradation probes passed. Limits and rollback: `docs/lld_apendix.md` AR.3. Not covered: the default model and its fallback with history.
- **RAG enablement (moved out of ORQ-46).** Pending a later ORQ with the same safeguards: corpus scope decision, operational thresholds before measuring, inherited ORQ-37 gates, explicit approval and rollback.
- **Usage-events audit endpoint is not tenant-scoped (pre-existing).** `GET /usage-events` lists events across tenants: the `usage_events` table has no tenant column, and the staging key is the only gate. Found during ORQ-44 smoke testing (2026-12-02). Decide the tenant model for audit reads before any exposure beyond staging.
- **Redis connectivity and TLS (diagnosed by ORQ-46; resolved in ORQ-47, 2026-12-07).** TLS is selected by configuration with certificate and host name validation, the managed Redis was replaced and the activation check passed before agent mode was enabled. Limits: `docs/lld_apendix.md` AS.
- **Technical debt: database connection held across the response cache read (registered 2026-12-05, ORQ-47).** Non-streaming, non-bypassed `/chat` reads the cache inside the write transaction, so a stalled Redis holds a pooled PostgreSQL connection. Measured in a local lab (30 concurrent clients, Redis name never resolving): transaction up to 5 s with the current client; with the 1 s cache bound proposed in ORQ-47 (not implemented) up to 1.1 s, and throughput still about 6% of healthy. Removing it changes the transactional flow; not resolved in ORQ-47.
- **Technical debt: service account least privilege (registered 2026-12-05, ORQ-46).** Review the accounts used by the deployed services and grant each only the permissions it needs.
- **Secure frontend deployment and end-user authentication.** Planned as ORQ-49 (2026-12-04). Deploy the frontend securely (it runs locally today, the Vercel deployment is disabled) and replace the shared staging key with end-user authentication. Registered from ORQ-44; not started.

## Agent runtime candidates (registered 2026-12-08, ORQ-47 functional acceptance)

Unnumbered and unscheduled; numbering belongs to `fw-plan`. Observations behind them: `docs/lld_apendix.md`, ORQ-47 functional acceptance.

- **Systematic model evaluation.** A fixed question set with repeated runs, before any further prompt or model decision.
- **Search retrieval quality and factual grounding.** Current-version and weather answers were wrong or unsupported, and one cited host does not resolve.
- **Tavily versus Exa evaluation.** Compare retrieval quality, cost and limits on the same question set.
- **Capability-aware model routing.** The two agent models differ in tool use, arithmetic and language consistency.
- **Deterministic calculation tools.** One agent model did not solve a simple multiplication.
- **Temporal context for conventional chat.** Only agent runs receive the current date.
- **Mathematical rendering** in the web client.
- **Comprehensive agent deadline enforcement** (accepted deviations of ORQ-47 validation). The Vertex transport timeout has a 1 ms floor above a smaller remaining time, and the model transport timer starts after worker dispatch and client construction, so it can end slightly after the request deadline; the awaited result is already bounded. Cover both providers.
- **Title generation budget accounting** (accepted deviation of ORQ-47 validation). The conversation title call of a new agent conversation is outside the per-request agent limits and the agent spend cap (ADR-022). Decide whether to count it, skip it for agent requests or specify the exclusion.
- **Authentication and tenant authorization.** The shared key and the client-asserted tenant header are accepted temporarily, for personal use only. Resolving this, including tenant scoping of `GET /usage-events`, is **mandatory before any third-party access**. Extends the secure deployment and end-user authentication item above.

## Deferred findings from ORQ-47 validation (registered 2026-12-08)

Minor, none observed in operation; they concern operator controls and their tests, not request handling. Revisit before the next activation of a new agent revision.

- **Log gate multi-line entries.** `chat_cache_error` would be missed if one entry carried the line and its traceback. Cloud Run delivered them as separate entries in every observed case, so the fix waits for the next change of the gate.
- **Redis check record after interruption.** A PASS record can remain from a run that exited non-zero. Covered by the runbook rule (exit status zero required).
- **Process cleanup in the operator controls.** The secret resolver kill covers only the direct child, and a terminal hang-up skips the log read cleanup. Both are operator-attended, short runs.
- **Test strength.** The Redis fixture of the activation checks does not wait for readiness, real-Redis quota tests are skipped in CI (run manually during validation), and some activation gate cases assert less than their description.

## Open decisions

- Energy/CO2e estimation methodology per request.
- Default model and routing escalation thresholds.
- **Cross-conversation / long-term memory** remains outside ORQ-29. It requires
  a trusted subject identity plus independent consent, authorization,
  retention, correction, revocation, export, and deletion decisions. It must
  not be inferred from tenant ownership or reuse ORQ-29's conversation scope
  silently; any future proposal needs a separately assigned ORQ and approval.
- **Moving the embedding provider off OpenAI** (raised 2026-08-07). The operator
  intends to consolidate GenAI spend on Bedrock/GCP, where credits are
  available; generation already runs on Bedrock, so embeddings are the last
  OpenAI dependency. Not scheduled in any ORQ. This is not a config change:
  ADR-006 §1 fixes `text-embedding-3-small` at 1536 dimensions as a
  corpus-level constant, another provider likely changes the dimension, and the
  pgvector column is dimension-typed — so it implies a schema migration plus
  full corpus re-ingestion, and warrants its own ORQ. Decide it with ORQ-26's
  harness rather than by intuition, mirroring how ORQ-22's frozen dataset
  justified the reranker choice before ORQ-24 acted on it. ORQ-26 deliberately
  does not add provider dispatch to the embedding factory — its harness takes an
  injected `EmbeddingPort` instead, so this decision stays unmade rather than
  half-made. Amends ADR-006 when taken. Related: the same rationale drives the
  reranker's planned AWS→GCP swap.
- **Model faithfulness to present context** (raised 2026-09-08, ORQ-37 manual
  A/B testing). Across five manual conversations exercising Gate B1's window
  and Mode B (`E-BM25`), the operator observed the provider (Bedrock)
  repeatedly ignoring or denying conversational context that was verifiably
  present in its own input — read-only-reconstructed and confirmed against the
  exact messages sent, not inferred. Distinct from every failure ORQ-37 itself
  targets: the retrieval/assembly pipeline correctly delivered the evidence in
  each case: this is the model declining or failing to use it. `§No-alcance`
  forbids ORQ-37 from touching prompt tuning, `_RAG_INSTRUCTIONS`, or retry
  policy, so this cannot be diagnosed or addressed inside it. Not scheduled in
  any ORQ; needs its own scoped investigation (prompt/instruction design,
  provider/model choice, or a faithfulness eval) before any fix is attempted.

## Decisions closed by ORQ

- **RAG in production closes as a valid experiment that did not meet its gates**
  (ORQ-37, 2026-09-13): the integration shipped and every structural criterion
  closed under independent re-validation, but the §Diseño 1 threshold campaign
  ran and **three thresholds failed on measured evidence**: Gate A's p95 with
  tracing enabled (+15.2% against +5%), Gate A's zero-tolerance golden-set
  quality (recall@5 0.4778 → 0.4472), and Gate B2's cost p95 (+16.1% against
  +10%). Gate A's tracing-disabled +2% threshold is NOT MEASURED — it needs a
  pre-instrumentation build. AC7 is unsatisfied for a different reason: it asks
  for cost and latency before and after tuning, and no tuning was executed, so
  before equals after.
  **Accepted, explicitly not waived** (operator decision): §Diseño 1's prescribed
  disposition stands — tracing stays disabled and the dashboard is not published.
  ORQ-37 remains `Blocked` under the current specification. This is a terminal
  experimental outcome for this ORQ, not an indication that implementation or
  measurement is still pending. (`Blocked` is a `halted` lifecycle state, not a
  `closed` one — the experimental outcome and the lifecycle position are separate
  facts, and describing the state as "finished" would conflate them.)
  Re-running the campaign in a quieter environment to obtain a passing number
  was considered and rejected; the measurement is network-dominated (Gate A's
  p50 moved +4.2% against its p95's +15.2%), which
  argues for a different campaign rather than a reinterpretation of this one.
  T23 is executed, reproducible from `experiments/evaluation/t23_*`, and cost
  USD 1.17 against a USD 10 ceiling. Full evidence:
  `.framework/orqs/ORQ-37-rag-in-production/{implementation,validation}.md`.

- **Embedding provider and dimension** (ORQ-21, 2026-07-29): OpenAI
  `text-embedding-3-small` at 1536 dimensions, a corpus-level constant
  independent of each tenant's chat provider. Full rationale:
  `docs/adr/006-rag-corpus-embeddings-and-rls.md` §1.
- **Reranker benchmark outcome** (ORQ-22, 2026-08-04): AWS, GCP and local Qwen
  tied on every pairwise pre-registered quality metric, so the evidence does not
  justify overturning ADR-006's AWS incumbent for the retrieval-pipeline
  follow-up. This confirms the existing direction rather than amending the ADR;
  cross-provider latency remains indicative only. Full evidence:
  `docs/reranking_benchmark.md`.
- **Production reranker region correction** (ORQ-23, 2026-08-05): the AWS
  reranker's default region moved from `ca-central-1` (ORQ-22's fastest-latency
  probe, not a quality result) to `us-west-2` (the region ORQ-22's actual tied
  quality benchmark ran against). No ADR amendment — same incumbent backend,
  corrected region evidence.
- **Reranker primary switched to GCP, AWS demoted to fallback** (ORQ-24, 2026-08-06): AWS Bedrock
  Rerank's account quota for `amazon.rerank-v1:0` measured at 2 requests/minute
  (`QuotaAppliedAtLevel: ACCOUNT`, `Adjustable: false`, confirmed in `us-west-2` and
  `ca-central-1`) — a real production ceiling, not a test-burst artifact. GCP Vertex becomes
  primary via `CascadingRerankerAdapter`; AWS stays as an automatic availability fallback.
  Amends, does not supersede, ADR-006's quality rationale for AWS (unchanged, per ORQ-22).
  Full rationale: `docs/adr/007-reranker-availability-cascade.md`.
- **ORQ-32's two-pair residual is not one phenomenon** (ORQ-33, 2026-08-26): repeated sampling
  (10x each) split the residual into run-to-run generation variability (conversation 01, 9/10
  answer) and a stable, unexplained abstention (conversation 04, 10/10 abstain). No production
  fix validated; the memory-experimentation line continues only as far as a single further
  offline, no-call diagnostic of conversation 04 against its nearest flipped controls, with an
  explicit end-of-line default if no discriminator is found — not an open-ended chain of ORQs.
  Full evidence: `validation.md` under
  `.framework/orqs/ORQ-33-memory-residual-diagnosis/`.
- **Memory-experimentation diagnostic line closed; `E-BM25` was the sole candidate carried
  forward for further evaluation**
  (ORQ-34, 2026-08-27): the offline, zero-provider-call characterization of conversation 04's
  residual against its 2 nearest flipped controls found no discriminator across all 12
  precommitted dimensions — `CLOSED — NO ACTIONABLE OFFLINE MECHANISM FOUND`. Per the
  precommitted terminal rule, this closes the diagnostic line ORQ-30 opened: no further
  diagnostic ORQ on this residual without a new, previously-justified discriminator. Replan
  resolution (2026-08-27, evidence-only): `E-BM25` is the single defensible Conversational RAG
  Memory candidate (only arm with positive out-of-window evidence, unchanged in tracked code
  since ORQ-30); no candidate-development ORQ is inserted before the confirmatory. Conversation
  04's cause remains genuinely unknown and is carried into ORQ-35 as a disclosed, accepted-risk
  exclusion note, not a solved problem. Full evidence:
  `.framework/orqs/ORQ-34-conv04-offline-characterization/validation.md`.
- **Conversational RAG Memory closes without confirmatory validation** (ORQ-35,
  2026-08-27): the confirmatory evaluation was terminated in its Plan phase,
  before any pre-registration was frozen and before any provider call, at
  `BLOCKED — NO CONFIRMATORY EVALUATION IS POSSIBLE WITH THE INHERITED
  APPARATUS`. Verified cause: `development.py`'s dataset generator is
  index-parameterized only (`_language_questions()` takes the language, not the
  conversation), so any `n` conversations are `n` renamings of one item; the
  protocol charter's premise that "conversation is the independent unit" is
  false by construction, the bootstrap measures within-item repeatability, and
  the frozen `GO` comparison passes deterministically. The frozen selector
  cannot detect this — ORQ-30's paired differences are eight `0` and eight `1`,
  so `s = 0` within either language subset and `sigma_plan` floors at its
  hardcoded minimum, producing an identical power figure for the English subset
  in which the candidate never won. `guards.py` and `determinism.py` contain
  zero references to language, so **no scope choice repairs this** — a
  Spanish-only framing was proposed, disproved, and is recorded as rejected so
  it cannot be revived as an open option. Consequences: `E-BM25` remains
  scientifically unconfirmed and no confirmatory decision authorizes it;
  ORQ-37 inherits no `GO`/`NO_GO` and may only adopt it, if at all, as its
  own engineering decision under its own production-readiness gates, never
  as confirmatory validation (see ORQ-37 above); repairing the apparatus
  would need a genuinely new dataset design with real item variation, which
  the operator declined. Zero provider calls, USD 0, no production change.
  Full record:
  `.framework/orqs/ORQ-35-memory-confirmatory-evaluation/spec.md`.
- **Bounded override of ORQ-34's no-further-diagnostics directive, for a
  cross-model replication only** (2026-08-28): ORQ-34's closure authorized no
  further diagnostic ORQ on the conversation-04 residual. The operator
  overrides that directive **once and narrowly**, to permit the cross-model
  diagnostic replication candidate above, whose `k=10` cell necessarily touches
  that residual. Scope of the override: the frozen ORQ-32 stimulus set, three
  generation models, and repeated sampling confined to `DEV_04_S00_LANGSWAP`
  and its single control `DEV_00_S00_LANGSWAP`. It does **not** reopen offline
  inspection of the residual, does not authorize broader sweeps or repeated
  sampling elsewhere, and does not restore the memory-experimentation line —
  which stays closed. Recorded here because without it the roadmap would carry
  a standing prohibition and a candidate that violates it.
- **Cross-model replication sequenced ahead of RAG in Production; Phase 2/3
  renumbered** (2026-08-28): the cross-model diagnostic replication takes
  ORQ-36 and RAG in Production takes ORQ-37, reversing the order set earlier
  the same day. Operator rationale: whether multilingual generation
  reliability is model-sensitive is an input to how production evaluation and
  observability are designed, and that input is largely wasted if it arrives
  after that surface is already built. The reversal does not upgrade the
  cross-model ORQ's authority — it stays diagnostic and descriptive, produces
  no `GO`/`NO_GO`, and must not hold ORQ-37 indefinitely: if it stalls, is
  invalidated, or closes at its Arm 0 gate, ORQ-37 proceeds on its own
  production-readiness criteria. Consequent renumbering, no scope change:
  Routing evidence dataset ORQ-37→38, Offline ML routing baseline ORQ-38→39,
  AI Green extension ORQ-39→40. Correction recorded for the record: the
  2026-08-28 claim of ORQ-37 for the cross-model candidate collided with the
  number Routing evidence dataset already held in this roadmap, and the agent
  had stated before claiming that no renumbering would be needed — that
  statement was wrong, and the cascade above was required regardless of the
  reordering. Both numbers are reserved on `origin`
  (`ait-orq-number-ORQ-36`, `ait-orq-number-ORQ-37`). **Status update
  (2026-09-01):** ORQ-36 now has a branch and folder and is closed; ORQ-37
  still has neither.
- **Cross-model replication closes without resolving the EN/ES question**
  (ORQ-36, 2026-08-28): three arms over ORQ-32's frozen 32-request stimulus,
  with structured output harmonized by removing the provider-side JSON
  mechanism in all three. Terminal state `B9 INCONCLUSIVE_INTERMEDIATE`,
  selected by the preregistered catch-all after Arm 0 reproduced the
  asymmetry (`Δ = 0.9375`), Gemini 2.5 Flash returned an opposite-sign
  `Δ = -0.3125` that clears none of the ±0.50 thresholds, and Nova Lite
  returned no usable result. Consequences: **no cross-model conclusion is
  available to any downstream ORQ**, and none may be inferred from these
  numbers. What does carry forward is operational, not causal — structured-
  output reliability under prompt-only instructions is model-sensitive, and
  successful retrieval does not imply successful or equivalent generation
  across models; ORQ-37 uses that to justify observing retrieval and
  generation as **separately** classifiable outcomes, and for nothing else.
  Also recorded: this ORQ needed three full Stage 1 dispatch attempts (a
  Vertex API-not-enabled block, a rate-limit storm, then one isolated `403`)
  before a valid arm — no generation was ever re-rolled, only whole failed
  dispatch attempts. Full evidence: `validation.md` and `comparison.md` under
  `.framework/orqs/ORQ-36-cross-model-en-es-replication/`.
- **ORQ-37's `E-BM25` work is an integration, not a conditional evaluation**
  (operator decision, 2026-09-01): `E-BM25` is to be wired into the production
  runtime behind its own feature flag so it can be evaluated under real
  conditions, with a failed production-readiness gate resolving to
  *disabled or reverted*, never to *never integrated*. The flag must define
  two comparable operational modes (A: documental RAG only; B: same pipeline
  plus `E-BM25`) differing by that single boolean and nothing else, with the
  active mode recorded per request so a future cost/quality comparison is
  reconstructible without inference. Traffic splitting, experiment
  orchestration and a full A/B platform stay out of scope. The premise is
  recorded verbatim in the ORQ-37 entry above and must reach `spec.md`
  unchanged: adoption under uncertainty, never confirmatory validation. The
  concrete metric set and its storage (extended `UsageEvent` vs. a dedicated
  table) are deliberately left open for `/fw-plan`.
- **Conversation History Substrate inserted as ORQ-37's execution prerequisite;
  Phase 2/3 relabelled** (operator decision, 2026-09-01): planning ORQ-37
  established that `E-BM25` has no production substrate — no conversation
  history is assembled in the request path at all. The operator declined to
  solve that inside an `E-BM25`-local adapter: history assembly and
  tenant-scoped history retrieval are real platform capabilities and must be
  built explicitly first. Numbering mechanism verified before assigning:
  `fw_claim_orq_number.py`'s `claim_local()` computes `max(numbers) + 1` over
  remote tags and `orq/ORQ-*` branches (l.90), so it **cannot** allocate an
  intermediate number; with `origin` currently at 37, the next claim is
  necessarily 38. The prerequisite therefore takes **ORQ-38 and executes
  before ORQ-37** — number order and execution order are deliberately
  inverted here, the first such case in this roadmap. Option rejected:
  reassigning the reserved ORQ-37 tag to the prerequisite and moving RAG in
  Production to 38, which cascades identically but would renumber ORQ-37 for
  a seventh time. Consequent relabelling of unclaimed candidates, applied in
  the same edit to avoid a third numbering collision: Routing evidence dataset
  38→39, Offline ML routing baseline 39→40, AI Green 40→41. Nothing is claimed
  by this decision; ORQ-38's tag is claimed at its `/fw-plan`.
- **Historical-order characterization split out of ORQ-38; the adapter becomes
  tenant-safe by construction** (operator decision, 2026-09-02): three
  fresh-context design-review rounds each defeated a different mechanism for
  characterizing pre-`f1e2d3c4b5a6` message order — R1, a direct
  `created_at`/`sequence` comparison, invalid because `func.now()` is
  transaction-stable so both rows of a turn share a timestamp
  (`ORQ-28/spec.md:43-50`); R2, equivalence classes over equal timestamps,
  structurally blind to the intra-turn role inversion ORQ-28 actually fixed;
  R3, an inferred legacy watermark, unsound in both directions, since the
  migration is a bare `add_column` with no backfill
  (`f1e2d3c4b5a6_add_message_sequence.py:25-33`). Rather than refine it a
  fourth time inside a substrate ORQ, the analysis leaves ORQ-38 entirely and
  becomes an unclaimed read-only successor, not a prerequisite of ORQ-37. The
  forward-only constraint stays a standing platform fact (Phase 1) and ORQ-38
  states it without acting on it. Separately, R4 established that ORQ-38's
  adapter is exactly the unguarded second caller ADR-004 §3 anticipated
  (`docs/adr/004-tenant-scoping-read-endpoints.md:36,61`), so the adapter must
  validate conversation ownership itself before reading messages; a
  query-level `tenant_id` filter is additional defence, never the only one,
  and the port is tenant-safe whether or not that filter ships.

- **ORQ-38 closed; the history substrate exists and ADR-011 records its
  architecture** (2026-09-03): the substrate ships as a provider-agnostic domain
  component that nothing calls, with ORQ-37 Block B named as its consumer.
  `ADR-011` is the single home of the architectural decision and **amends
  ADR-004 §3**: that ADR conditioned its no-filter decision on the route being
  the single call site and named the trigger that would change it, and ORQ-38's
  adapter is that second caller. Ownership validation is therefore a
  `ConversationHistoryPort` contract rather than adapter behaviour, so isolation
  does not depend on a future consumer applying an external guard; the
  query-level `tenant_id` filter is redundant defence, shipped because the
  pre-change measurement returned zero divergent rows. Two items stay open and
  are carried to ORQ-37, not to this ORQ: the missing
  `(conversation_id, sequence)` index, disclosed as debt to be measured against
  real assembly latency; and the forward-only ordering constraint recorded in
  Phase 1, which no component detects or signals.
- **RAG in production, Mode B ported behind a flag, live gate measurement
  deferred** (ORQ-37, 2026-09-08): wired `ConversationHistoryAssembler` into
  `/chat` (Gate B1, `conversation_history_enabled`, default `false`), ported
  `E-BM25`'s ranking and selection into the request path behind a second flag
  (`ebm25_enabled`, default `false`, Gate B2), and added OpenTelemetry
  tracing, server-generated request identity, and per-request RAG metrics
  (`rag_request_metrics`) — all additive, all disabled by default, none
  changing `/chat`'s write-path atomicity, the SSE contract, or
  `ProviderPort`. The premise stands unchanged: `E-BM25` is integrated for
  controlled production evaluation under uncertainty, not because it has been
  scientifically confirmed (ADR-013). **T23's gate-threshold measurement
  campaign did not run** — no seeded pgvector corpus matching ORQ-26's pinned
  manifest existed in any environment this ORQ had access to — so Gate A,
  B1 and B2's numeric thresholds (quality regression, p95, cost, provider-call
  count) are closed as **failed, not waived**, per the spec's own rule that an
  unmeasurable threshold is a failed gate. Re-attempting that measurement is a
  new, separately authorized task (seeded corpus, approved spend ceiling,
  environment, and a decision on `top_n`'s structural unmeasurability by
  ORQ-26's harness). T22 (refresh the four diagrams ORQ-38 deferred) is
  deferred again to a future RAG ORQ (`diagrams/INDEX.md`), not done here.
  Full rationale: `docs/adr/012-rag-production-observability-and-history-hardening.md`,
  `docs/adr/013-ebm25-controlled-evaluation-port.md`.
- **Conversational Semantic Memory claims ORQ-39; unclaimed placeholders relabelled** (operator decision, 2026-09-22; initial design at claim time, superseded by the closure below): ORQ-39 was scoped as an offline-only experiment comparing recent window + `E-BM25` (an experimental configuration with its flags on, not a validated baseline — see ORQ-37 and ADR-013), the same plus direct dense retrieval over turns, and the same plus extracted, conversation-scoped semantic facts, under the existing shared added-context budget. It changes no runtime, schema, endpoint or CI, and a `GO` would only authorize designing a later integration ORQ. `fw_claim_orq_number.py` allocates `max + 1`, so the claim necessarily took 39; consequent relabelling of unclaimed candidates, applied in the same edit: Routing evidence dataset 39→40, Offline ML routing baseline 40→41, AI Green 41→42. Full scope: `.framework/orqs/ORQ-39-conversational-semantic-memory/spec.md`.

- **ORQ-39 closes INCONCLUSIVE; ORQ-40 reserved for retrieval-only representation**
  (operator decisions, 2026-10-06): ORQ-39 stopped before registration and
  held-out evaluation. Its bound gate remained blocked; outstanding acceptance
  requirements are retained rather than waived. The synthetic T6 counterexample
  establishes a parser/store-admitted state exceeding the candidate bound,
  not that a provider can produce it within 1024 tokens. No negative or positive
  production conclusion follows. ORQ-40 has its own hypothesis, dataset,
  held-out and prospective registration; its design is planned, not executed.
  It removes extraction, lifecycle and generation from the experiment. The
  12000-character delivery budget is an independent prospective decision, not
  evidence inherited from ORQ-39. Unreserved roadmap placeholders shift only
  to avoid the claimed number: routing dataset 40→41, ML routing baseline
  41→42, AI Green 42→43. Their scope and ordering are unchanged; these are not
  remote reservations. Local closure and planning records remain under the
  hybrid artifact policy. At that closure, Notion synchronization was pending.
  On 2026-10-07, the Dashboard, Master Project Document, Prompt Library and
  learning entry were written and read back. ORQ-39 remains Closed Locally:
  canonical validation.md and formal closure reconciliation are still missing;
  no Fully Synced transition is claimed. At that 2026-10-07 snapshot, ORQ-40
  remained Planned / Plan; its current administrative disposition is recorded
  below.

- **Research exit → production graduation → routing** (operator decision,
  2026-10-08): ORQ-40 is the final scientific gate of the current retrieval /
  representation stage. Its terminal entry matrix and the explicit graduation
  deferral rule are recorded in the scope proposal above. Insert Production
  Retrieval Graduation as candidate ORQ-41; move unreserved routing evidence
  41→42, offline ML 42→43 and AI Green 43→44, preserving their scope and history.
  No number is reserved, no ORQ-40 artifact changes and no runtime work is
  authorized by this roadmap update.

- **ORQ-40 administrative disposition** (operator decision, 2026-10-08): the
  operator closed ORQ-40 administratively as **BLOCKED / RESEARCH LINE
  DEFERRED**. Its scientific neutrality gate remains BLOCKED; no scientific terminal state,
  evaluation, freeze or runtime-readiness claim is made. Preserve the sealed
  corpus and all prior technical artifacts (Fd=3,158; Fh=12,856). Reopening
  requires demonstrated conceptual-group independence, resolution or an
  acceptable documented bound for query/fact-template lexical alignment,
  completed human entailment and EN/ES review, and explicit operator
  reauthorization before evaluation. ORQ-40 provides zero scientifically usable
  evidence for a new capability; static facts remain disabled and reopening is
  not automatic. No research follow-up, runtime measurement or traffic splitting
  is initiated. The next proposed step is Production Retrieval Graduation,
  unreserved ORQ-41, using only prior accumulated evidence-backed retrieval
  capabilities. Unsupported capabilities remain disabled; feature flags and
  rollback are mandatory, and runtime readiness is explicitly not claimed until
  demonstrated in graduation. Carry ORQ-37 debt forward: failed or unmeasured
  gates remain failed or unmeasured. Define operational acceptance criteria
  before measuring isolation, context delivery, failure behavior, latency, cost,
  streaming and rollback. The deferral records all three required conditions:
  concrete blockers (the three evidence items above), unsupported capabilities
  remain disabled, and no runtime-readiness claim. No new ORQ-40 capability is
  enabled; system invariants remain unchanged.
- **Reuse-first roadmap and autonomous execution model** (ORQ-45, operator decision,
  2026-12-04): the reuse-first daily-use track in §Current next steps — 2026-12-04
  replaces items 2–6 of the Minimum Usable Platform track and reverses its "no MCP,
  LangGraph" line for tool calling, merging web search and native tool calling into
  ORQ-47. The agent runtime resumes the orchestrator line ADR-001 left pending,
  through a port and a reused framework (Deep Agents; changed to LangChain `create_agent`
  by the ORQ-47 T1 gate) instead of a custom runtime.
  ADR-022 is written in ORQ-47's PR; ORQ-45 changes no code and writes no ADR. The
  inherited ORQ-37 gates, ORQ-41 limitations and ORQ-44 residuals stay open. While
  the cross-provider reviewer is unavailable, ordinary gates may use a fresh
  same-provider reviewer with reduced independence recorded explicitly; a material
  gate that needs more independence is raised to the operator as a concrete
  exception, and the cross-provider reviewer is prioritized for architecture, security
  and isolation reviews once available. There is no general waiver of mandatory
  controls.
- **Agent runtime behind a framework-neutral port** (ORQ-47, closed 2026-12-08, ADR-022):
  a bounded tool-using agent on `/chat`, off by request default, with LangChain `create_agent`
  as first adapter and Tavily as only search provider. Closure is not full compliance: AC5 is
  partial (title call outside the per-request limits; 1 ms Vertex timeout floor), the last
  independent review rated it `fail`, and the operator accepted both deviations. Authentication
  of the tenant header is mandatory before any third-party access.

## Related

Planning continuation (2026-10-09): ORQ-41 was reserved at
`c75fb707f5a8f236846131f0da8f5a0c23b9d969` after PR #14 merged the ORQ-40
research-line deferral. It reached Fully Synced on 2026-11-12 after the
authorized operational campaign. The campaign does not claim scientific
retrieval quality or general runtime readiness; see Appendix AG for evidence
limits.

Purpose and boundaries: [[mission]] · Constraints and invariants: [[tech-stack]]

- **Conversation titles with Nova Micro as the Task Model (ORQ-44, closed 2026-12-02).** Deterministic titles (Stage A) and the model-generated upgrade (Stage C) are live in the Cloud Run service `llm-chat-platform`, with the approved contract only (prompt v5, strategy S1, `amazon.nova-micro-v1:0`, us-east-1, stamp `8101f847…f656`). The T7 result for prompt v4 stays not met; T7b met D2 for prompt v5 on a single validation with the limits recorded in ORQ-44. The frontend runs locally. Limits: conversation continuity is pre-existing and blocked by configuration (next RAG ORQ), and the open verifications (Neon connection limit, tenant scope of the usage audit endpoint, Redis cache errors) are roadmap items.

