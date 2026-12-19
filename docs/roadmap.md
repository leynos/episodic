# Development roadmap

This roadmap sequences the work to deliver the episodic podcast generation
platform. Each phase represents a deployable increment that aligns with the
system design. Phases are strategic milestones explaining why the work matters;
steps are workstreams describing what will be built; tasks are execution units
specifying how each piece gets done.

## 1. Canonical content foundation

This phase lands the Text Encoding Initiative (TEI) oriented domain model,
multi-source ingestion stack, and reusable reference-document system. Success
is observable when canonical TEI documents persist with full provenance after
ingesting heterogeneous sources, and series profiles, episode templates, and
reference documents are retrievable via the public Application Programming
Interface (API) with optimistic locking and change history. See the following
design sections for context:

- [Episodic Podcast System Design](episodic-podcast-generation-system-design.md)
- [Component Responsibilities](episodic-podcast-generation-system-design.md#component-responsibilities)
- [Data Model and Storage](episodic-podcast-generation-system-design.md#data-model-and-storage)

### 1.1. Relational schema and persistence layer

Design and implement the database schema and data access patterns. Completion
enables persistent storage of all canonical entities.

- [x] 1.1.1. Design the relational schema covering core entities.
  - Define TEI headers, canonical episodes, and approval states.
  - Define ingestion jobs and source documents.
  - Define series profiles and episode templates.
  - See
    [Canonical content schema decisions](episodic-podcast-generation-system-design.md#canonical-content-schema-decisions).
- [x] 1.1.2. Introduce migration tooling with Alembic.
  - Configure Alembic for version-controlled schema migrations.
  - Wire migration checks into CI to block divergent schemas.
- [x] 1.1.3. Implement the repository and unit-of-work layers.
  - Define repository interfaces for each aggregate root.
  - Implement Postgres-backed repositories with SQLAlchemy.
  - Add integration tests validating transactional boundaries.
  - See
    [Repository and unit-of-work implementation](episodic-podcast-generation-system-design.md#repository-and-unit-of-work-implementation).

### 1.2. Multi-source ingestion service

Build the ingestion pipeline that normalizes heterogeneous inputs into
canonical TEI. Completion enables content acquisition from diverse sources.

- [x] 1.2.1. Build the multi-source ingestion service.
  - Accept Really Simple Syndication (RSS) feeds, briefs, transcripts, press
    releases, and research notes.
  - Apply document classifiers and quality scores.
  - See
    [Multi-source Ingestion Service](episodic-podcast-generation-system-design.md#multi-source-ingestion-service).
- [x] 1.2.2. Implement source weighting heuristics and conflict resolution.
  - Define priority rules when sources conflict.
  - Normalize inputs into TEI fragments and merge into canonical episodes.
- [x] 1.2.3. Capture provenance metadata automatically in TEI headers.
  - Record source priorities, ingestion timestamps, and reviewer identities.
  - Validate with integration and Behaviour-Driven Development (BDD) tests.
  - See
    [Multi-source ingestion service implementation](episodic-podcast-generation-system-design.md#multi-source-ingestion-service-implementation).

### 1.3. Reusable reference documents

Define and implement the reference-document model for reusable content across
series and episodes. Completion enables shared style guides, character
profiles, and research briefs.

- [x] 1.3.1. Define the reusable reference-document model.
  - Define `ReferenceDocument`, `ReferenceDocumentRevision`, and
    `ReferenceBinding` entities.
  - Define repository contracts independent of ingestion-job scope.
  - Include series-aligned host and guest profile documents.
  - See
    [Reusable reference-document model](episodic-podcast-generation-system-design.md#reusable-reference-document-model).
- [x] 1.3.2. Publish approved Entity-Relationship (ER) diagram and glossary.
  - Document all three entities with field definitions.
  - Obtain stakeholder approval for model definitions.
  - See
    [Reference-document glossary](episodic-podcast-generation-system-design.md#reference-document-glossary).
- [x] 1.3.3. Document repository and API contract acceptance criteria.
  - Define repository method signatures and behaviours.
  - Define API endpoint contracts for reference operations.
  - See
    [Reusable reference repository contract acceptance criteria](episodic-podcast-generation-system-design.md#reusable-reference-repository-contract-acceptance-criteria).
- [x] 1.3.4. Implement Representational State Transfer (REST) endpoints for
  reusable reference documents. Requires 1.3.1.
  - Implement create, get, list, and update for `ReferenceDocument`.
  - Implement revision and binding workflows.
  - Implement optimistic locking and change history retrieval.
  - Implement series-aligned host and guest profile access.
  - See
    [Reusable reference REST API specification](episodic-podcast-generation-system-design.md#reusable-reference-rest-api-specification).

### 1.4. Series profiles, episode templates, and binding resolution

Define configuration entities and implement binding resolution for reusable
content. Completion enables downstream generators to retrieve structured briefs.

- [x] 1.4.1. Define series profile and episode template models.
  - Define fields for tone descriptors, segment ordering, and audio
    preferences.
  - Define change history and versioning semantics.
  - See
    [Series Profile and Template Service](episodic-podcast-generation-system-design.md#series-profile-and-template-service).
- [x] 1.4.2. Implement REST endpoints for series profiles and episode
  templates.
  - Implement create, get, list, and update operations.
  - Implement change history retrieval.
  - Publish REST API specification.
  - See
    [Profile/template REST API specification](episodic-podcast-generation-system-design.md#profiletemplate-rest-api-specification).
- [x] 1.4.3. Implement reference-binding resolution. Requires 1.3.1.
  - Enable ingestion runs, profiles, and templates to reuse pinned revisions.
  - Preserve provenance snapshots in ingestion records.
  - Support `effective_from_episode_id` for revisions applying from specific
    episodes onwards.
  - Scope: repository and API behaviour only.
  - Completed 2026-03-28: Architectural Decision Record (ADR) 001,
    the resolver service, brief/API integration, ingestion provenance
    snapshotting, behavioural coverage, and documentation alignment
    are all in place.

### 1.5. Service scaffolding and hexagonal boundaries

Scaffold the application services with consistent architecture patterns.
Completion enables feature development within enforced boundaries.

- [x] 1.5.1. Scaffold Falcon 4.2.x HTTP services running on Granian.
  - Configure baseline routing and health check endpoints.
  - Wire dependency injection hooks for port adapters.
  - [x] Integrate the Granian runtime for Falcon deployment.
  - Implement the typed `ApiDependencies` composition seam and the
    `/health/live` plus `/health/ready` operator contract.
  - See
    [Architectural Summary](episodic-podcast-generation-system-design.md#architectural-summary).
- [x] 1.5.2. Scaffold Celery workers with RabbitMQ integration.
  - Define queue bindings and routing keys for task dispatch.
  - Configure concurrency pools for I/O-bound and CPU-bound workloads.
  - See
    [Architectural Summary](episodic-podcast-generation-system-design.md#architectural-summary).
- [x] 1.5.3. Define hexagonal architecture boundaries and port contracts.
  - Document domain, port, and adapter responsibilities.
  - Define allowed dependency directions between layers.
  - See
    [Hexagonal architecture enforcement](episodic-podcast-generation-system-design.md#hexagonal-architecture-enforcement).
- [x] 1.5.4. Implement architectural enforcement checks for hexagonal
  boundaries.
  - Added `make check-architecture` and wired the Hecate-backed gate into
    `make lint`.
  - Added architecture tests and BDD fixtures for dependency-direction checks.
  - Added port contract tests for the current concrete adapters.
  - CI exposes architecture enforcement as a named gate.

## 2. Intelligent content generation and quality assurance (QA)

This phase orchestrates Large Language Model (LLM) based draft generation,
enrichment, and multi-layer review. It automates compliance checks against
brand and regulatory guidance, instruments cost accounting, and exposes
generation runs via the API. Success is observable when generated scripts
achieve defined quality thresholds, pass brand guideline checks, and cost
ledgers report per-episode spend with budget breach alerts. See
[Content Generation Orchestrator](episodic-podcast-generation-system-design.md#content-generation-orchestrator)
and
[Quality Assurance Stack](episodic-podcast-generation-system-design.md#quality-assurance-stack)
for design context.

### 2.1. LLM adapter and guardrails

Implement the inference boundary with retry semantics, token budgeting, and
content guardrails. Completion enables controlled LLM invocation from
orchestration code.

- [x] 2.1.1. Implement the `LLMPort` adapter with retry and token budgeting.
  - Define retry policy for transient provider failures.
  - Enforce token budgets pre-flight and post-call.
  - Return provider-agnostic usage metadata.
  - See
    [Content Generation Orchestrator](episodic-podcast-generation-system-design.md#content-generation-orchestrator).
- [x] 2.1.2. Implement guardrail prompts aligned to content templates.
  - Derive guardrail text from series profile and episode template inputs.
  - Include guardrails in outbound LLM requests.
  - Validate guardrail placement with behavioural tests.

### 2.2. QA evaluators and script checks

Implement internal quality evaluators that score generated scripts before
editorial approval. The initial implementation keeps Pedante, Bromide,
Chiltern, Anthem, and Caesura inside LangGraph as structured Large Language
Model (LLM) calls that return typed findings and normalized usage metrics per
invocation; Chrono is a non-LLM runtime estimator. Later iterations may replace
individual evaluators with more cost-effective or service-oriented approaches
without changing the orchestration contract.

- [x] 2.2.1. Implement Pedante for factuality and accuracy checks.
  - Return structured findings for unsupported claims and likely inaccuracies.
  - Return normalized usage metrics for LangGraph cost accounting.
- [ ] 2.2.2. Implement Bromide to detect overused tropes, cliches, and
  snowclones.
  - Identify formulaic phrasing and repeated narrative patterns in draft
    scripts.
  - Return structured findings with suggested rewrites.
- [ ] 2.2.3. Implement Chiltern to flag pronunciation gaps.
  - Detect frequently mispronounced words and terminology lacking attached
    pronunciation guidance.
  - Cover domain-specific and internal terminology as well as public names.
- [ ] 2.2.4. Implement Anthem for brand-guideline evaluation.
  - Lint textual output for vocabulary and forbidden topics.
  - Validate tone against brand tone descriptors.
  - Record pass/fail outcomes linked to the canonical episode.
- [ ] 2.2.5. Implement Caesura to detect false endings in scripts.
  - Flag cases where the episode appears to wrap up but continues for another
    four minutes or more.
  - Return structured findings identifying the suspected false-ending boundary.
- [x] 2.2.6. Implement Chrono for runtime estimation.
  - Estimate anticipated runtime for written dialogue using an initial naive
    local heuristic.
  - Record estimator metadata so later implementations remain comparable.
- [x] 2.2.7. Persist QA artefacts linked to canonical episodes.
  - Store evaluator findings, runtime estimates, rubric scores, and compliance
    results.
  - Enable retrieval via API and CLI filtered by evaluator and compliance
    status.

### 2.3. Content enrichment and TEI body generation

Enrich canonical TEI bodies with structured metadata sourced from templates.
Completion enables rich episode content with chapter markers and guest details.

- [x] 2.3.1. Generate show notes from template expansions.
  - Extract key topics and timestamps from generated content.
  - Format as structured metadata within TEI body.
- [x] 2.3.2. Generate chapter markers aligned to script segments.
  - Define chapter boundaries based on segment transitions.
  - Include timing metadata for podcast player compatibility.
- [x] 2.3.3. Generate guest bios from reference document bindings.
  - Retrieve guest profile reference documents.
  - Format biographical summaries within TEI body.
- [ ] 2.3.4. Generate sponsor reads from template-defined placements.
  - Retrieve sponsor content from template configuration.
  - Insert at defined segment positions.

### 2.4. LangGraph orchestration and cost accounting

Implement resumable orchestration with idempotency, queue routing, and cost
metering. Completion enables reliable, auditable generation workflows.

- [x] 2.4.1. Implement structured-output planning and tool-calling execution.
  - Define model tiering for cost control.
  - Implement tool-calling patterns for enrichment steps.
  - Added issue `#72` property-based coverage for orchestration DTOs, planner
    format errors, model-tier boundaries, and LangGraph invariants.
- [x] 2.4.2. Add LangGraph suspend-and-resume orchestration. Requires 2.1.1.
  - Implement checkpoint persistence for resumable workflows.
  - Define idempotency keys for each workflow step.
  - See
    [LangGraph Integration Principles](episodic-podcast-generation-system-design.md#langgraph-integration-principles).
- [x] 2.4.3. Configure Celery queue routing for workload isolation.
  - Route I/O-bound tasks to high-concurrency pools.
  - Route CPU-bound tasks to prefork pools.
- [x] 2.4.4. Instrument cost accounting with per-call usage metering.
  - Record token counts and model identifiers per LLM call.
  - Attribute evaluator-node usage to underlying provider calls inside
    LangGraph.
  - Pin provider pricing snapshots used to price each call, with room for
    future SLA4OAI based helper-service pricing snapshots.
  - Aggregate run totals with hierarchical ledger entries.
  - See
    [Cost accounting and budget enforcement](episodic-podcast-generation-system-design.md#cost-accounting-and-budget-enforcement).
- [x] 2.4.5. Extend architecture enforcement to orchestration code.
  - Validate LangGraph nodes depend on ports only.
  - Validate Celery tasks depend on ports only.
  - Audit checkpoint payload boundaries.
  - Added Hecate groups for LangGraph nodes, orchestration task modules, and
    checkpoint payload DTOs.
  - Added BDD, snapshot, structural, property, and Vidai Mock-backed graph
    coverage for the enforced boundaries.

### 2.5. Pricing catalogue and budget enforcement

Implement price snapshots, discovery, metering, and budget reservation for
LangGraph nodes. Completion enables current internal metering and preserves the
future path to standalone evaluator services with explicit pricing contracts.

- [x] 2.5.1. Add immutable pricing snapshots for provider and helper pricing
  inputs.
  - Persist model pricing inputs used for LLM and Text-to-Speech (TTS)
    billing.
  - Preserve room for future helper-service pricing documents.
  - Version snapshots so historical run costs remain reproducible.
- [x] 2.5.2. Add `PricingCataloguePort` for pricing-source discovery.
  - Load pinned provider rate cards for internal LangGraph billing.
  - Support OpenAPI `info.x-sla` discovery and SLA4OAI plan ingestion for
    standalone evaluator services.
  - Persist pricing snapshots for historical reference.
- [ ] 2.5.3. Add `PricingEngine` with concurrency-safe metering.
  - Implement `MeteringPort` for usage recording.
  - Price individual calls deterministically with quota and overage handling.
  - Record the rounding rule and expose exact cost, since the truncating
    policy inherited from 2.5.1 records small calls as zero.
- [ ] 2.5.4. Extend `CostLedgerPort` storage for evaluator-node and provider
  calls.
  - Record workflow node names, operation identifiers, and usage metrics.
  - Record pricing snapshot identifiers and model metadata.
  - Store the rounding rule per ledger row, so a cost stays reproducible when
    the engine's policy changes.
- [ ] 2.5.5. Extend `BudgetPort` APIs for reservation workflow.
  - Reserve estimated spend for generation and evaluator calls before
    invocation.
  - Commit actual spend on success.
  - Release reservation on failure or timeout.
  - Key reservations by idempotency key.

### 2.6. Generation runs and checkpoints

Define the generation-run domain model and implement API endpoints. Completion
enables real-time visibility into generation progress.

- [x] 2.6.1. Define `GenerationRunPort` and implement domain model.
  Requires 2.4.2.
  - Define `GenerationRun`, `GenerationEvent`, and `Checkpoint` entities.
  - Use frozen dataclasses with UUIDv7 identifiers.
  - Implement append-only event log with monotonic sequence numbers.
  - Define checkpoint lifecycle (created, responded).
  - See [Generation runs](episodic-tui-api-design.md#generation-runs).
- [x] 2.6.2. Implement repository contracts and Alembic migrations.
  - Define repository interfaces for generation-run aggregates.
  - Add integration tests validating event ordering.
  - Completed 2026-10-21. Run and event persistence landed earlier under item
    4.3.2; this slice adds durable review-checkpoint storage, the SQL adapter
    behind `GenerationRunPort`, and a gated lease-reclamation primitive. See
    [ADR 024](adrs/adr-0024-review-checkpoint-persistence.md).
- [x] 2.6.3. Implement REST endpoints for generation runs. Requires 2.6.1.
  - Implement `/v1/episodes/{episode_id}/generation-runs` (POST, GET).
  - Implement `/v1/generation-runs/{run_id}` (GET).
  - Implement `/v1/generation-runs/{run_id}/events` (GET) with pagination.
  - Implement `/v1/generation-runs/{run_id}/checkpoint` (POST) for checkpoint
    submission.
  - Enforce idempotency-key support for run creation.
  - Validate hexagonal boundary tests passing.
  - See [Generation runs](episodic-tui-api-design.md#generation-runs).
  - Completed 2026-11-29. Episode collection and regeneration reuse the pinned
    source bundle; checkpoint responses and their events commit atomically. The
    focused PostgreSQL 17 concurrency evidence is opt-in via
    `EPISODIC_TEST_POSTGRES_DSN`; the broader concurrency tier remains item
    2.6.7. See [ADR 033](adrs/adr-0033-generation-run-rest-completion.md).
- [x] 2.6.4. Renumber the three ADR 015 documents and index the ADR set.
  - `adr-0032-cost-accounting-ports-and-pricing-engine.md`,
    `adr-0031-generation-run-port-split.md`, and
    `adr-0015-upload-and-idempotency-ports.md` now carry distinct numbers and
    all appear in `docs/contents.md`.
  - Renumbering is docs-only and touches no runtime behaviour.
- [x] 2.6.5. Schedule generation-run lease reclamation and stuck-run detection.
  - `GenerationRunPort.fail_expired_leases` now runs behind the scheduled
    `episodic-run-recovery sweep` CronJob, with at-most-once reclamation,
    stuck-run detection, operational alerting, and a recorded owner.
  - Completed 2026-12-20. See
    [ADR 040](adrs/adr-0040-generation-run-execution-deadline-and-recovery-sweep.md)
    and
    [ADR 036](adrs/adr-0036-operational-alerting-port-and-provisional-sentry-adapter.md).
- [ ] 2.6.6. Add `Checkpoint.expires_at` so an expired review checkpoint can be
  discovered.
  - `time_out_checkpoint` requires the caller to already know which checkpoint
    expired, and neither the entity nor its table carries a deadline.
  - A checkpoint on a reclaimed run is otherwise left in `created` forever.
- [ ] 2.6.7. Add an opt-in concurrency test tier against a real PostgreSQL.
  - Gaplessness and prefix stability under genuinely concurrent writers cannot
    be shown under `py-pglite`, which serves one backend and blocks a second
    session rather than racing it.
  - Covers `FOR UPDATE SKIP LOCKED`, which is likewise unobservable there, and
    the single-writer equivalence limit of the in-memory adapter.
  - Adopt the recovery concurrency module
    (`tests/canonical_storage/test_generation_run_recovery_concurrency.py`)
    into the tier, including its locked-candidate skip and worker/sweep race
    cases.
  - Covers the pricing revision advisory-lock race between two API processes:
    two processes reading the same old latest revision can otherwise insert
    equal content with different `retrieved_at` values and therefore different
    content hashes. OB-11 records this cross-process race as a residual gap
    from `2.5.2`.
  - Use the existing but unused `slow` marker, excluded from `make test`.
  - Note in the port docstring that adapters may impose length limits: `node`
    is `String(160)` and `responded_by` is `String(240)` in SQL while the
    domain validates non-blank only.
- [ ] 2.6.8. Establish event-log retention and repair episode deletion.
  - Event payloads are unbounded and there is no retention path, so one run
    logging full LLM node payloads could be tens of megabytes on its own.
  - `generation_runs.episode_id` cascades from `episodes`, but
    `generation_events.generation_run_id` has no `ondelete`, so deleting an
    episode with any event raises a foreign-key violation.
- [ ] 2.6.9. Replace `count_events` with the O(log N) max-sequence computation.
  - Sequences are gapless and append-only with no delete path, so
    `count_events(run, after_seq=s)` is exactly `max(0, max_seq(run) - s)`.
  - The current `COUNT(*)` walks a 10,000-event log at roughly 5 million
    index-tuple reads per 20-event page.
- [ ] 2.6.10. Retire the unreachable `StaleEventSequence`.
  - Declared, never raised, never imported, and unreachable given that the
    adapter owns sequence allocation under ADR-0031.
  - Deleting it touches a frozen module, so it is deferred rather than dropped.

### 2.7. Script projection and editing

Implement structured script projection for editing without direct TEI
manipulation. Completion enables user-friendly script review and patching.

- [ ] 2.7.1. Define `ScriptProjectionPort` and projection schema.
  - Translate canonical TEI into segment-and-speaker-turn JSON structure.
  - Define versioning for optimistic locking.
- [ ] 2.7.2. Implement script projection read endpoint.
  - Implement `/v1/episodes/{episode_id}/script` (GET).
  - Return versioned projection with segment and turn structure.
  - See
    [Script projection and editing](episodic-tui-api-design.md#script-projection-and-editing).
- [ ] 2.7.3. Implement script projection patch endpoint. Requires 2.7.2.
  - Implement `/v1/episodes/{episode_id}/script` (PATCH).
  - Apply domain patches with `expected_version` enforcement.
  - Validate round-trip projection-to-TEI fidelity.

### 2.8. Episode TEI revision history

Retain and expose every persisted episode TEI revision. The current
`tei_revision` counter detects concurrent writers but keeps only the latest
document, so superseded drafts and pre-edit documents are unrecoverable.
Completion answers whether refinement iterations, script edits, and editorial
recovery can rely on retrievable prior revisions. See
[ADR 018](adrs/adr-0018-explicit-versioning-and-history-strategy.md) and
[ADR 019](adrs/adr-0019-episode-tei-revision-history.md).

- [ ] 2.8.1. Persist an `episode_tei_history` row for every TEI write.
  - Requires 4.3.2.
  - Add the `episode_tei_history` table mirroring the profile/template
    history shape: `(episode_id, tei_revision)` uniqueness, full document
    with optional zstd compression, content hash, quality mode, QA status,
    writing run identifier, actor, and timestamp.
  - Write the history row in the same unit of work as the optimistic
    episode update, including the revision-1 row at episode creation.
  - Translate uniqueness violations into the existing revision-conflict
    error family.
  - Success: every successful TEI write yields exactly one immutable
    history row, and a lost compare-and-set race yields none.
- [ ] 2.8.2. Expose revision history retrieval endpoints. Requires 2.8.1.
  - Implement `/v1/episodes/{episode_id}/tei/history` (GET) returning
    paginated revision metadata, mirroring the profile/template history
    endpoints.
  - Extend the episode TEI download to accept a `revision` query parameter
    returning the stored document for that revision, defaulting to the
    current revision.
  - Document restore-as-forward-write: resubmitting a historical document
    through the existing update path with the current `expected_revision`.
  - Success: a client can list revisions, download any retained revision as
    TEI P5, and restore a prior revision without mutating history rows.

## 3. Audio synthesis and delivery

This phase produces production-ready audio with narration, music, and
compliance-checked levels, and provides reliable preview and delivery
workflows. Success is observable when end-to-end renders produce master files
with embedded chapter markers, quality automation rejects mixes violating
loudness thresholds, and audio runs are accessible via REST endpoints with
signed download URLs. The phase keeps canonical TEI P5 as the source of truth
for script, speaker turns, pronunciation guidance, and render provenance; TTS
requests are projections of TEI-backed data rather than a parallel script
schema. See
[Audio Synthesis Pipeline](episodic-podcast-generation-system-design.md#audio-synthesis-pipeline)
for design context.

### 3.1. Speech capability contracts

Define the provider-neutral speech boundary before binding to any one TTS
engine. Completion answers whether the audio graph can express the behaviours
needed by Inworld, Chatterbox, ElevenLabs v3, and future engines without
leaking provider parameter names into the domain model.

- [ ] 3.1.1. Define the `TTSPort` request and result contracts.
  - Represent TEI-derived episode, segment, speaker-turn, and text revision
    identifiers.
  - Include voice references, language hints, output preferences, execution
    mode, text normalization, verbatim requirements, and idempotency keys.
  - Return provider-agnostic audio artefacts, transcripts, timings, warnings,
    usage metadata, and provider request identifiers.
  - See
    [Speech synthesis contracts](episodic-podcast-generation-system-design.md#speech-synthesis-contracts).
- [ ] 3.1.2. Define the `DialogueSpeechPort` contract for multi-speaker
  conversation rendering. Requires 3.1.1.
  - Accept ordered TEI speaker turns and voice assignments.
  - Return combined dialogue artefacts with turn-level alignment when
    available.
  - Mark results that are less editable than per-segment stems.
  - See
    [Speech synthesis contracts](episodic-podcast-generation-system-design.md#speech-synthesis-contracts).
- [ ] 3.1.3. Implement the TTS capability registry and selector. Requires
  3.1.1.
  - Store provider, model, maximum text length, execution modes, voice
    reference kinds, cue kinds, controls, output formats, timing support,
    pronunciation strategies, and dialogue support.
  - Reject incompatible requests before synthesis instead of silently dropping
    requirements.
  - Select fallback providers when required capabilities are available
    elsewhere.
  - See
    [Speech synthesis contracts](episodic-podcast-generation-system-design.md#speech-synthesis-contracts)
    and
    [ADR 011](adrs/adr-0011-tts-capability-negotiation.md).
- [ ] 3.1.4. Implement configurable voice persona support. Requires 3.1.1.
  - Define voice persona configuration for provider voice IDs, managed voice
    profiles, and consented reference-audio clips.
  - Map personas to provider-specific identifiers only inside adapters.
  - Support per-speaker voice assignment and voice-preview reuse.
  - See
    [Speech synthesis contracts](episodic-podcast-generation-system-design.md#speech-synthesis-contracts).

### 3.2. Pronunciation repository and speech markup

Build the pronunciation system as a reusable repository connected to TEI
annotations, QA findings, and audio feedback. Completion answers whether
mispronunciation fixes can be captured once, audited, and rendered through
multiple providers with different pronunciation surfaces.

- [ ] 3.2.1. Define `PronunciationRepositoryPort` and pronunciation entry
  models.
  - Scope entries to organizations, series, episodes, speakers, and segments.
  - Record surface forms, match policy, locale, accent, lifecycle state,
    provenance, reviewer identity, and TEI revision hashes.
  - Support IPA, spelling substitution, acronym expansion, textual notes, and
    provider dictionary references as separate realizations.
  - See
    [Pronunciation repository](episodic-podcast-generation-system-design.md#pronunciation-repository)
    and
    [ADR 012](adrs/adr-0012-pronunciation-repository.md).
- [ ] 3.2.2. Implement pronunciation-pack resolution. Requires 3.2.1.
  - Merge entries from broad scopes into segment-level packs with deterministic
    override rules.
  - Attach pack hashes to speech render requests for reproducibility.
  - Expose unsupported strategy diagnostics when a selected provider cannot
    honour required guidance.
- [ ] 3.2.3. Connect Chiltern findings and audio feedback to pronunciation
  proposals. Requires 3.2.1.
  - Let Chiltern identify missing guidance using the repository.
  - Let audio feedback create proposed entries for mispronounced terms.
  - Trigger partial regeneration for affected TEI speaker turns after approval.
- [ ] 3.2.4. Define provider-neutral performance cues in TEI-backed speech
  markup. Requires 3.1.1.
  - Represent pauses, breaths, laughs, whispers, affect, pacing, and emphasis
    without storing provider-specific tags as canonical text.
  - Compile cues at the adapter edge according to capability descriptors.
  - See
    [Speech synthesis contracts](episodic-podcast-generation-system-design.md#speech-synthesis-contracts).

### 3.3. Initial TTS provider adapters

Implement concrete adapters that prove the speech contracts support different
vendor shapes. Completion answers whether the system can mix direct segment
TTS, reference-audio voice cloning, and dialogue rendering whilst preserving
TEI-backed traceability.

- [ ] 3.3.1. Implement the Inworld TTS adapter. Requires 3.1.3 and 3.2.2.
  - Support approved segment rendering through `TTSPort`.
  - Map IPA guidance, pause controls, steering cues, streaming output, output
    formats, and timestamps where supported.
  - Define retry policy for transient provider failures.
  - Verify transcripts when the render path is not guaranteed to be verbatim.
  - See
    [Initial speech adapters](episodic-podcast-generation-system-design.md#initial-speech-adapters)
    and
    [ADR 013](adrs/adr-0013-speech-synthesis-adapters.md).
- [ ] 3.3.2. Implement the Inworld realtime dialogue adapter. Requires 3.1.2
  and 3.3.1.
  - Open session-scoped render contexts for ordered host turns.
  - Capture streamed audio, transcripts, provider events, and session metadata.
  - Require explicit opt-in because session-based rendering can be less
    verbatim than direct TTS.
- [ ] 3.3.3. Implement the Chatterbox via FAL adapter. Requires 3.1.3 and
  3.2.2.
  - Map reference-audio voice personas to FAL `audio_url` inputs.
  - Compile supported non-verbal cues into Chatterbox text tags.
  - Map expressiveness, randomness, guidance, and seed controls.
  - Reject provider voice IDs, word timings, and native pronunciation
    dictionaries unless a later capability descriptor proves support.
- [ ] 3.3.4. Implement the ElevenLabs v3 via FAL TTS adapter. Requires 3.1.3
  and 3.2.2.
  - Map provider voice IDs, stability, language code, timestamps, and text
    normalization.
  - Compile supported bracket-style performance cues at the adapter edge.
  - Return provider request IDs and word timing metadata when requested.
- [ ] 3.3.5. Implement the ElevenLabs v3 via FAL dialogue adapter. Requires
  3.1.2 and 3.2.2.
  - Map TEI speaker turns to dialogue blocks with per-turn voice IDs.
  - Apply provider pronunciation dictionary locators when approved entries
    have matching references.
  - Mark combined dialogue output as less editable unless turn-level alignment
    is returned.
- [ ] 3.3.6. Add adapter contract scenarios across capability combinations.
  Requires 3.3.1-3.3.5.
  - Cover direct TTS, dialogue rendering, reference-audio voices,
    provider-managed voices, pronunciation strategies, timing requirements,
    streaming, queue execution, and unsupported-feature failures.
  - Success: every adapter either fulfils requested capabilities or returns a
    stable unsupported-capability diagnostic.

### 3.4. Mixing engine and loudness compliance

Build the audio mixing engine with stem management and loudness normalization.
Completion enables broadcast-quality audio production.

- [ ] 3.4.1. Integrate background music and sound effect stem management.
  - Define asset catalogue schema for music beds and effects.
  - Implement bed selection based on template configuration.
  - Schedule mixes relative to script beats and segment transitions.
- [ ] 3.4.2. Build the mixing engine for narration and stem combination.
  - Implement ducking for voice-over-music transitions.
  - Implement fades and scene transitions.
  - Support stem isolation for post-production flexibility.
- [ ] 3.4.3. Enforce loudness normalization to broadcast standards.
  - Target -16 Loudness Units Full Scale (LUFS) ±1 Loudness Unit (LU)
    integrated loudness per European Broadcasting Union (EBU) R128.
  - Implement peak limiting across stereo channels.
  - Reject mixes violating thresholds with actionable diagnostics.

### 3.5. Audio runs, previews, and feedback

Define the audio-run domain model and implement run lifecycle endpoints.
Completion enables audio workflow tracking and iterative refinement.

- [ ] 3.5.1. Define `AudioRunPort` and implement domain model.
  Requires 3.1.1, 3.4.2.
  - Define `AudioRun`, `PreviewAsset`, `StemAsset`, and `AudioFeedback`
    entities.
  - Use frozen dataclasses with UUIDv7 identifiers.
  - Link preview assets to audio runs with signed storage Uniform Resource
    Identifiers (URIs).
  - Classify stem assets by type (narration, music, sound effects (SFX),
    ambience).
  - Define feedback actions (approve, reject, regenerate segment).
  - See
    [Audio runs, previews, stems, and feedback](episodic-tui-api-design.md#audio-runs-previews-stems-and-feedback).
- [ ] 3.5.2. Implement repository contracts and Alembic migrations.
  - Define repository interfaces for audio-run aggregates.
  - Add integration tests validating asset linking.
- [ ] 3.5.3. Implement REST endpoints for audio runs. Requires 3.5.1.
  - Implement `/v1/episodes/{episode_id}/audio-runs` (POST, GET).
  - Implement `/v1/audio-runs/{audio_run_id}` (GET).
  - Implement `/v1/audio-runs/{audio_run_id}/previews` (GET) with signed URLs.
  - Implement `/v1/audio-runs/{audio_run_id}/feedback` (POST) for segment-level
    actions.
  - Implement `/v1/episodes/{episode_id}/stems` (GET, POST) with multipart or
    upload-reference attachment.
  - Enforce idempotency-key support for run creation.
  - Validate hexagonal boundary tests passing.
- [ ] 3.5.4. Generate shareable previews via `PreviewPublisherPort`.
  - Store preview artefacts in object storage.
  - Generate signed URLs with configurable expiry.

### 3.6. Voice preview and export jobs

Implement standalone voice preview synthesis and export job workflows.
Completion enables persona testing and deliverable packaging.

- [ ] 3.6.1. Define `VoicePreviewPort` and implement synthesis endpoints.
  Requires 3.1.1, 3.1.4, 3.3.1, 3.3.3, and 3.3.4.
  - Implement `/v1/voice-previews` (POST) accepting text and voice
    configuration.
  - Implement `/v1/voice-previews/{preview_id}` (GET) returning status and
    signed audio URL.
  - Ensure synthesis does not modify episode state.
  - Enforce idempotency-key support.
  - See [Voice previews](episodic-tui-api-design.md#voice-previews).
- [ ] 3.6.2. Define `ExportJobPort` and implement export endpoints.
  Requires 3.4.2, 3.4.3.
  - Implement `/v1/episodes/{episode_id}/exports` (POST, GET).
  - Implement `/v1/exports/{export_id}` (GET) returning status and download
    URLs.
  - Support export types: master audio, stems bundle, TEI bundle, combined
    stems-plus-TEI bundle.
  - Include manifest hash for integrity verification.
  - Store export artefacts in object storage with signed URLs.
  - See [Export jobs](episodic-tui-api-design.md#export-jobs).
- [ ] 3.6.3. Publish final masters to Content Delivery Network (CDN)
  endpoints.
  - Configure CDN distribution for audio assets.
  - Support optional RSS feed publication.

## 4. Client and interface experience

This phase delivers API-first access backed by approval workflows and client
tooling, enables editorial collaboration and notifications, and provides
real-time event streaming for agentic workflows. Success is observable when
editorial teams complete end-to-end approvals via API, Command-Line Interface
(CLI), and web console, audit trails capture every transition, and WebSocket
streaming delivers real-time events with backpressure control. See
[episodic-tui-api-design.md](episodic-tui-api-design.md) for TUI API design
context.

### 4.1. REST API surfaces and version prefix

Finalize REST API surfaces with consistent contracts and version routing.
Completion enables stable API consumption by clients.

- [x] 4.1.1. Introduce `/v1` as the target API prefix.
  - Route TUI-facing and vertical-slice endpoints under `/v1`.
  - Treat existing unversioned routes as pre-v0.1.0 implementation details
    that do not require compatibility preservation.
  - Document version routing in the developers' guide.
  - See
    [Proposed REST endpoints](episodic-tui-api-design.md#proposed-rest-endpoints).
- [x] 4.1.2. Finalize REST surfaces for previous phase artefacts.
  - Implement pagination, filtering, and role enforcement.
  - Ensure consistent error contracts across all endpoints.
  - See [Error contract](episodic-tui-api-design.md#error-contract).
- [x] 4.1.3. Integrate request correlation across HTTP, tasks, and outbound
  provider calls. Requires 1.5.1 and 1.5.2.
  - Add `falcon-correlate` as an application dependency, pinned to the
    published `0.2.0` release from PyPI.
  - Wire `CorrelationIDMiddlewareASGI` into the Falcon composition root before
    authorization middleware so denial, error, and resource logs share the same
    request identifier.
  - Expose runtime configuration for the correlation header name, trusted proxy
    or ingress source ranges, incoming-ID validation, and response-header
    echoing.
  - Configure Celery correlation propagation in the worker composition root so
    published tasks and worker-side logs inherit the active request
    correlation ID.
  - Wrap owned `httpx.AsyncClient` instances, including the OpenAI-compatible
    LLM adapter client, with `falcon-correlate` transport support so provider
    calls receive the active correlation header.
  - Add Falcon ASGI, Celery eager-mode, and outbound `httpx.MockTransport`
    tests proving generated IDs are visible on `req.context`, response
    headers, task context, and provider request headers.
  - Document the operator-facing header contract and local debugging workflow
    in the users' guide and developers' guide.

#### Qualify cursor reads

- [ ] 4.1.4. Qualify cursor reads for episode generation runs and ingestion
      jobs.
  - Requires [2.6.3](#26-generation-runs-and-checkpoints) and acceptance of
    the three decisions below.
  - Pass the ADR 037 trial with a clean lock, asyncpg 0.31.0, migrated PGlite
    and disposable PostgreSQL. Verify scalar mapping without autoflush. Enforce
    adapter-only imports with a test and `make check-architecture`. Use pytest
    and a controlled clock for signing, tampering, rotation, expiry at the
    exact deadline, unsupported versions and mismatched context. Reject null
    keys and preserve microsecond differences through codec round trips.
  - Verify typed async reads on PGlite for both orders, ties, deleted anchors,
    empty sets and limits 1, 20 and 100. Use Hypothesis to generate fixed
    datasets, scopes, filters and page sizes. Compare concatenated forward
    pages and backward pages in reversed page order to an independently
    filtered and tuple-sorted Python list. Require termination, exact identity
    sequence and correct links at every edge including exact multiples.
  - Follow the [API](episodic-tui-api-design.md#proposed-cursor-mode),
    [storage design](
      episodic-podcast-generation-system-design.md#proposed-keyset-reads),
    [ADR 037](adrs/adr-0037-async-keyset-adapter.md),
    [ADR 038](adrs/adr-0038-cursor-contract.md) and
    [ADR 039](adrs/adr-0039-cursor-rollout.md).

#### Pilot run history

- [ ] 4.1.5. Pilot cursors on `GET /v1/episodes/{episode_id}/generation-runs`.
  - Requires [4.1.4](#qualify-cursor-reads) and
    [2.6.3](#26-generation-runs-and-checkpoints).
  - Deliver run indexes, scoped reads and Falcon handling. Pass pytest-bdd
    HTTP walks in both directions, including another actor, another episode,
    revoked access, status changes, changed page sizes, malformed tokens, mixed
    modes and limits 0 and 101. Assert no foreign items or counts escape.
    Snapshot offset and cursor envelopes, errors and empty edges with Syrupy
    using deterministic test tokens. Preserve event replay and idempotency
    tests. Pass the database checks below before release.
  - Before releasing run history, update the users' and developers'
    guides and publish a version-specific migration guide. Run the examples
    against the release candidate and test offset restart on rollback.
  - Follow the [API](episodic-tui-api-design.md#proposed-cursor-mode),
    [storage design](
      episodic-podcast-generation-system-design.md#proposed-keyset-reads),
    [ADR 037](adrs/adr-0037-async-keyset-adapter.md),
    [ADR 038](adrs/adr-0038-cursor-contract.md) and
    [ADR 039](adrs/adr-0039-cursor-rollout.md).

#### Extend job paging

- [ ] 4.1.6. Extend cursor mode to `GET /v1/ingestion-jobs`.
  - Requires a verified [4.1.5](#pilot-run-history).
  - Deliver owner indexes and repeat the pilot matrix and database checks
    for every series and intake-state filter combination. Exercise cross-owner,
    cross-route and changed-filter tokens, including omitted versus specified
    filters. Verify unchanged source lists and offset totals end to end.
  - Before releasing ingestion jobs, update the users' and developers'
    guides and publish a version-specific migration guide. Run the examples
    against the release candidate and test offset restart on rollback.
  - Follow the [API](episodic-tui-api-design.md#proposed-cursor-mode),
    [storage design](
      episodic-podcast-generation-system-design.md#proposed-keyset-reads),
    [ADR 037](adrs/adr-0037-async-keyset-adapter.md),
    [ADR 038](adrs/adr-0038-cursor-contract.md) and
    [ADR 039](adrs/adr-0039-cursor-rollout.md).

#### Release verification

- [ ] 4.1.7. Verify rollout for episode run history and owner ingestion jobs.
  - Requires [4.1.5](#pilot-run-history) and [4.1.6](#extend-job-paging).
  - Check both releases for passing guide examples and rollback evidence.
    Rehearse the two-route client flow and verify old clients still read totals.
  - Record latency histograms and request counts by route template, mode,
    direction and finite outcome only. Test logs, traces and proxy access
    records for zero raw query strings, tokens, decoded positions, resource IDs,
    credentials or identity labels.
  - Follow the [API](episodic-tui-api-design.md#proposed-cursor-mode),
    [storage design](
      episodic-podcast-generation-system-design.md#proposed-keyset-reads),
    [ADR 037](adrs/adr-0037-async-keyset-adapter.md),
    [ADR 038](adrs/adr-0038-cursor-contract.md) and
    [ADR 039](adrs/adr-0039-cursor-rollout.md).

#### Database checks for each cursor route

Use independent real PostgreSQL sessions to commit inserts on either side,
anchor deletions, loss of access, removal of all matches on one side and filter
transitions between requests and between page and probe. Assert the documented
visibility rules and within-page agreement. PGlite covers persistence and
migration round trips only. On 100,000 matching rows plus unrelated owners,
capture `EXPLAIN (ANALYZE, BUFFERS)` for first, middle and final seeks in both
directions for every filter shape against equivalent offset queries. Require
scoped seek index conditions and ordered index scans without explicit sort,
offset or count, at most two paging statements and fewer deep-page buffers than
offset at 90,000. Record write cost and median and 95th percentile latency over
30 repetitions.

### 4.2. Episode and approval workflow endpoints

Implement episode lifecycle endpoints and the editorial approval state machine.
Completion enables structured approval workflows with audit trails.

- [ ] 4.2.1. Implement editorial approval state machine. Requires 1.1.1.
  - Define configurable approval stages.
  - Implement Service Level Agreement (SLA) timers for stage transitions.
  - Enable audit logging for all state changes.
- [ ] 4.2.2. Implement episode REST endpoints. Requires 4.2.1.
  - Implement `/v1/episodes` (POST, GET) with lifecycle filtering.
  - Implement `/v1/episodes/{episode_id}` (GET, PATCH).
  - Implement `/v1/episodes/{episode_id}/tei` (GET, PUT) with versioned
    envelope and optimistic locking.
  - Implement `/v1/episodes/{episode_id}/approval-events` (GET, POST) with
    audit preservation.
  - See [Episodes and TEI](episodic-tui-api-design.md#episodes-and-tei).
- [ ] 4.2.3. Integrate notification channels for approval events.
  - Support email, Slack, and webhook notifications.
  - Trigger on approvals, rejections, and automated compliance alerts.

### 4.3. Source-to-script REST vertical slice

This step answers whether an integration client can drive the narrowest useful
source-to-script workflow through JSON/REST: submit show source material,
provide presenter context, trigger draft generation without QA, and retrieve
the resulting TEI-P5 XML. It validates the `/v1` resource contract before the
full approval, QA, audio, and export surfaces land. See
[ADR 009](adrs/adr-0009-source-to-script-rest-vertical-slice.md), the [system
design source-to-script vertical slice], and the [TUI API source-to-script
vertical slice].

[system design source-to-script vertical slice]: episodic-podcast-generation-system-design.md#source-to-script-vertical-slice
[TUI API source-to-script vertical slice]: episodic-tui-api-design.md#source-to-script-vertical-slice

- [x] 4.3.1. Implement source and presenter-profile intake for script
  generation.
  - Requires 1.3.4, 1.4.3, and 4.1.1.
  - Implemented `POST /v1/uploads` with idempotency keys, content-type
    allowlists, size limits, content hashes, upload metadata, and filesystem
    object-store runtime wiring. The resumable `POST /v1/uploads/init` flow is
    deferred until an object-store adapter can use pre-signed upload URLs.
  - Implemented `/v1/ingestion-jobs` and
    `/v1/ingestion-jobs/{job_id}/sources` with pollable job status and source
    attachment by `upload_id` or `source_uri`.
  - Uses reusable reference documents with `kind=host_profile` and
    `kind=guest_profile` as the presenter-profile contract.
  - Success: a client can upload a research paper, attach it to an ingestion
    job, create or bind presenter profile revisions, and observe JSON status
    until the source context is ready for generation.
- [x] 4.3.2. Implement no-QA generation runs and TEI-P5 retrieval.
  - Requires 2.1.1, 2.4.2, and 4.3.1.
  - Implement `/v1/ingestion-jobs/{ingestion_job_id}/generation-runs` creation
    for a ready ingestion job with `quality_mode=draft_without_qa`,
    `skip_qa_rationale`, actor metadata, and `Idempotency-Key` enforcement.
  - Implement `/v1/generation-runs/{run_id}` and
    `/v1/generation-runs/{run_id}/events` as JSON polling surfaces for the
    draft generation lifecycle.
  - Persist the generated script into the canonical episode TEI with QA marked
    as skipped for the run, and the resulting TEI revision.
  - Implement `GET /v1/episodes/{episode_id}/tei` as both a JSON metadata
    envelope and an `Accept: application/tei+xml` file download for draft TEI
    output without requiring approval endpoints.
  - Success: a client can trigger draft generation from uploaded source and
    presenter context, poll completion over REST, and download a TEI-P5 XML
    file without using the QA, audio, or export-job pipelines.

### 4.4. Iterative generation and duration-based refinement

This step answers whether a single generation run can complete a generation,
quality gate, and refinement cycle end-to-end: the run should trigger Chrono on
the generated draft, then route short or long drafts back into the same agent
loop for targeted redraft. This prepares the implementation for QA-gated
generation workflows beyond the initial draft-only slice. Implementations must
define single-writer ownership for run state, ordered event publication, and
shutdown-safe cancellation before adding new loop transitions. Concurrency
model: one graph runner owns mutation for a run, repository writes are guarded
by sequence numbers and idempotency keys, and cancellation, shutdown,
duplicate-event handling, and resume replay must be deterministic.
Property-testing guidance: use Hypothesis to exercise routing, duration-class,
and iteration-cap invariants across generated run states.

- [x] 4.4.1. Add QA-gated mode branching and Graph route plumbing.
  - Requires 2.1.1, 2.2.6, 2.4.2, and 4.3.2.
  - Extend run creation and run state validation for `quality_mode=qa_gated`.
  - Preserve `draft_without_qa` as a direct route to draft persistence.
  - Route `qa_gated` runs into the full evaluation branch in the
    [Content Generation Graph](episodic-podcast-generation-system-design.md#content-generation-graph).
  - Add Hypothesis property-based tests proving quality-mode routing reaches
    distinct terminal states without ambiguous branch ownership.
  - Success: `draft_without_qa` and `qa_gated` requests reach deterministic,
    distinct graph branches with clear terminal states.
  - Done (2026-11-22): every run executes through a compiled content-generation
    graph; `qa_gated` is accepted only where evaluators are configured, and it
    either persists a QA-passed draft or fails with `qa.escalation_required`
    without writing TEI. ADR 0029 records the decisions, including its
    addendum on claim-token authority and bounded shutdown.

- [ ] 4.4.2. Invoke Chrono in-loop and emit duration-based QA findings.
  - Requires 2.2.6 and 4.4.1.
  - After each generation attempt, run generated TEI through Chrono and record
    `estimated_seconds`, estimator identity, and policy check outcome.
  - Compare against minimum/maximum duration thresholds from configuration.
  - Emit a signed QA finding artefact and generation event for short/long-draft
    outcomes that can drive a refinement turn.
  - Add Hypothesis property-based tests for short, in-range, and long Chrono
    duration outcomes across generated TEI segment shapes.
  - See
    [Quality assurance stack](episodic-podcast-generation-system-design.md#quality-assurance-stack),
    [ADR 006](adrs/adr-0006-chrono-spoken-text-semantics.md), and
    [LangGraph Integration Principles](episodic-podcast-generation-system-design.md#langgraph-integration-principles).

- [ ] 4.4.3. Trigger targeted redraft from duration outcomes.
  - Requires 4.4.2 and 2.4.2.
  - Build refinement prompts from Chrono failure summaries and prior run
    context.
  - Route failed duration checks back to the Generate node with an explicit
    iteration reason and cap-adjusted retry count.
  - Enforce `max_iterations` from generation configuration and route exhausted
    runs to Escalate.
  - Add Hypothesis transition tests proving pass, redraft, cancel, and Escalate
    outcomes terminate within the configured `max_iterations` cap.
  - Define state sequencing and cancellation behaviour for mid-iteration
    shutdowns before the next Generate node is scheduled.
  - See
    [Content Generation Graph](episodic-podcast-generation-system-design.md#content-generation-graph)
    and
    [Configuration and tunables](episodic-podcast-generation-system-design.md#configuration-and-tunables).
  - Success: failed duration checks cause fresh generation attempts rather than
    blind approval, while iteration caps prevent loops.

- [ ] 4.4.4. Persist iterative quality context and resume points.
  - Requires 2.6.1, 2.5.5, and 4.4.3.
  - Extend iteration metadata to include generation hash, prior draft summary,
    QA outcome snapshot, and refinement instructions.
  - Persist per-iteration event details so run history explains why redrafts
    were triggered.
  - Persist escalation checkpoints for human-in-the-loop recovery when the
    iteration cap is reached.
  - Store sequence numbers and idempotency keys so duplicate node completions,
    duplicate event delivery, and resume replay do not double-write state.
  - Add concrete interleaving tests for cancellation mid-iteration, worker
    shutdown after Chrono before redraft, duplicate message delivery, duplicate
    event delivery, and checkpoint resume.
  - See
    [Generation runs](episodic-tui-api-design.md#generation-runs),
    [Cost accounting and budget enforcement](episodic-podcast-generation-system-design.md#cost-accounting-and-budget-enforcement),
    and
    [State persistence and checkpointing](episodic-podcast-generation-system-design.md#state-persistence-and-checkpointing).

### 4.5. WebSocket event streaming

Implement real-time event streaming for generation runs. Completion enables
live workflow observation and checkpoint intervention.

- [ ] 4.5.1. Define `RunEventBusPort` and implement WebSocket streaming for
  generation runs. Requires 2.6.1.
  - Implement `/ws/runs/{run_id}` via Falcon-Pachinko.
  - Use `msgspec` tagged-union message dispatch.
  - Implement room-based broadcast keyed by `run_id`.
  - Handle `client.hello`, `run.subscribe`, `run.ack`, and `checkpoint.submit`
    client messages.
  - Send `server.welcome`, `run.event`, `run.checkpoint`, `run.complete`, and
    `server.error` server messages.
  - Enforce authentication timeout.
  - Publish AsyncAPI specification.
  - Note: Scope covers generation runs only; audio runs use REST polling.
  - See
    [WebSocket API for real-time generation events](episodic-tui-api-design.md#websocket-api-for-real-time-generation-events).
- [ ] 4.5.2. Implement WebSocket backpressure and reconnection. Requires 4.5.1.
  - Implement acknowledgement-gated outbound buffering with bounded ring
    buffer.
  - Implement event compaction under acknowledgement lag.
  - Implement sequence-based replay on reconnection.
  - Send backpressure close code (4000) when client falls behind.
  - Provide REST fallback via `resume_unavailable` error.
  - See [Backpressure](episodic-tui-api-design.md#backpressure).

### 4.6. CLI and web console

Extend command-line tooling and ship the initial web console. Completion
enables operator and editorial self-service.

- [ ] 4.6.1. Extend CLI client for approval workflows.
  - Support approval actions (submit, approve, reject).
  - Support diff viewing between episode versions.
  - Support audio preview downloads.
- [ ] 4.6.2. Ship initial web console for editorial workflows.
  - Implement series profile and template management views.
  - Implement approval queue dashboard.
  - Implement real-time generation progress view.

### 4.7. API documentation and specifications

Publish OpenAPI and AsyncAPI specifications for all API surfaces. Completion
enables client SDK generation and contract validation.

- [x] 4.7.1. Publish TUI API design document.
  - Document REST endpoint specifications.
  - Document WebSocket message schemas.
  - Document authentication, error, and pagination conventions.
  - See [episodic-tui-api-design.md](episodic-tui-api-design.md).
- [ ] 4.7.2. Generate OpenAPI specification from endpoint definitions.
  - Validate specification against implemented endpoints.
  - Publish specification for client SDK generation.
- [ ] 4.7.3. Generate AsyncAPI specification from WebSocket schemas.
  - Validate specification against implemented message handlers.
  - Complete contract review with TUI repository maintainers.

## 5. Security, compliance, and operations

This phase hardens the platform, automates ongoing operations, and implements
budget enforcement with cost visibility. Success is observable when the
security posture is reviewed quarterly with no critical findings, automated
dashboards report green for deployments and latency Service Level Objectives
(SLOs), and cost dashboards report per-organization spend with budget breach
alerts. See [infrastructure-design.md](infrastructure-design.md) for
operational infrastructure context.

### 5.1. Role-Based Access Control (RBAC), tenancy isolation, and secrets rotation

Implement fine-grained access control, tenant boundaries, and credential
lifecycle management. Completion enables secure multi-tenant operation.

- [ ] 5.1.1. Implement fine-grained RBAC across all services.
  - Define role hierarchy and permission boundaries.
  - Implement RBAC middleware for API endpoints.
  - Add integration tests for permission enforcement.
- [ ] 5.1.2. Implement tenancy isolation for multi-organization support.
  - Define tenant boundaries at data and service levels.
  - Implement tenant context propagation.
  - Validate cross-tenant access prevention.
- [ ] 5.1.3. Implement automated secrets rotation.
  - Define rotation schedule for service credentials.
  - Implement zero-downtime credential rollover.
  - Document emergency rotation procedures.

### 5.2. Runtime security and policy enforcement

Add security scanning, dependency auditing, and policy-as-code controls.
Completion enables proactive vulnerability management.

- [ ] 5.2.1. Add runtime security scanning for container images.
  - Integrate image scanning into CI/CD pipelines.
  - Define vulnerability severity thresholds for deployment gates.
- [ ] 5.2.2. Add dependency auditing with automated alerts.
  - Monitor dependencies for known vulnerabilities.
  - Configure alerting for critical and high severity findings.
- [ ] 5.2.3. Implement policy-as-code enforcement in CI/CD.
  - Define infrastructure and security policies as code.
  - Gate deployments on policy compliance.

### 5.3. Disaster recovery and backup verification

Implement GitOps-driven recovery drills and backup validation. Completion
enables confident incident response.

- [ ] 5.3.1. Roll out GitOps-driven disaster recovery drills.
  - Define drill scenarios and success criteria.
  - Schedule regular drill execution.
  - Document lessons learned and improvement actions.
- [ ] 5.3.2. Implement automated backup verification.
  - Define verification schedule and success criteria.
  - Implement automated restore testing.
  - Alert on verification failures.
- [ ] 5.3.3. Publish incident runbooks.
  - Document common failure scenarios and resolution steps.
  - Define escalation paths and communication templates.

### 5.4. Observability, SLIs, and compliance automation

Expand monitoring with synthetic probes and customer-facing SLIs; automate
compliance evidence collection. Completion enables operational excellence and
audit readiness.

- [ ] 5.4.1. Expand observability with synthetic monitoring.
  - Define synthetic probes for critical user journeys.
  - Configure alerting on probe failures.
- [ ] 5.4.2. Define and instrument customer-facing SLIs and SLAs.
  - Define Service Level Indicators (SLIs) for availability and latency.
  - Implement SLI instrumentation in services.
  - Configure SLO (Service Level Objective) breach alerting.
- [ ] 5.4.3. Certify compliance checkpoints.
  - Conduct SOC 2 Type II readiness assessment.
  - Conduct General Data Protection Regulation (GDPR) Data Protection Impact
    Assessment (DPIA).
  - Document compliance status and remediation plans.
- [ ] 5.4.4. Integrate automated compliance evidence collection.
  - Define evidence collection requirements per framework.
  - Implement automated evidence gathering.
  - Configure evidence retention and access controls.

### 5.5. Budget enforcement and cost dashboards

Implement budget controls and cost visibility for operators. Completion enables
cost management and financial accountability.

- [ ] 5.5.1. Implement budget enforcement services.
  - Define per-user and per-organization budget caps.
  - Implement budget enforcement in request path.
  - Configure alerting on budget threshold approach.
- [ ] 5.5.2. Deliver cost dashboards for operators.
  - Display token usage by model and service.
  - Display per-task and per-episode spend.
  - Display budget breach trends and alerts.
  - Enable drill-down from organization to individual runs.

## 6. Platform foundations

This phase establishes the foundational infrastructure, deployment automation,
and architectural patterns that underpin the platform. Success is observable
when services deploy reliably across environments via GitOps, hexagonal
boundaries enforce clean architecture, and observability instruments all layers
with logging, metrics, and distributed tracing. See
[infrastructure-design.md](infrastructure-design.md) and
[Architectural Summary](episodic-podcast-generation-system-design.md#architectural-summary)
for design context.

### 6.1. Infrastructure provisioning

Provision the compute, storage, and messaging infrastructure that underpins the
platform. Completion enables service deployments and data persistence.

- [ ] 6.1.1. Bootstrap the Kubernetes control plane on DigitalOcean Kubernetes
  Service (DOKS).
  - Configure node pools for sandbox, staging, and production.
  - Enable cluster autoscaling with defined min/max bounds.
  - See [Architecture overview](infrastructure-design.md#architecture-overview).
- [ ] 6.1.2. Deploy CloudNativePG Postgres cluster with high-availability
  configuration.
  - Configure synchronous replication and automated failover.
  - Define backup schedule and retention policy.
- [ ] 6.1.3. Deploy Valkey cache (Redis-compatible) via the Valkey operator.
  - Configure memory limits and eviction policy.
  - Enable persistence for session and rate-limit data.
- [ ] 6.1.4. Deploy RabbitMQ operator with queue definitions for background
  tasks.
  - Define exchanges and routing keys for Celery workers.
  - Configure message durability and dead-letter handling.
- [ ] 6.1.5. Provision object storage buckets for audio assets and binary
  artefacts.
  - Configure lifecycle policies for temporary uploads.
  - Enable versioning for canonical audio masters.
- [ ] 6.1.6. Deploy Traefik ingress controller and cert-manager with Let's
  Encrypt issuers.
  - Configure TLS termination and automatic certificate renewal.
  - Define ingress routes for HTTP and WebSocket traffic.

### 6.2. GitOps and secrets management

Establish declarative deployment pipelines and secure credential handling.
Completion enables repeatable, auditable deployments across environments.

- [ ] 6.2.1. Create the GitOps repository via the bootstrap script.
  - Generate repository structure with FluxCD sources.
  - Define deployment templates for core services.
  - See
    [GitOps repository model](infrastructure-design.md#gitops-repository-model).
- [ ] 6.2.2. Configure FluxCD with Kustomization overlays for environment
  promotion.
  - Define sandbox → staging → production promotion gates.
  - Configure image automation for tagged releases.
- [ ] 6.2.3. Configure secret management using SOPS (Secrets OPerationS) and
  age encryption.
  - Define key distribution and rotation procedures.
  - Document emergency access and recovery steps.
  - See [Secrets and identity](infrastructure-design.md#secrets-and-identity).

### 6.3. Observability and documentation

Instrument monitoring, logging, and tracing; publish operational documentation.
Completion enables incident response and onboarding.

- [ ] 6.3.1. Instrument clusterwide logging with Loki.
  - Configure log aggregation from all service pods.
  - Define log retention and archival policies.
  - See [Observability](infrastructure-design.md#observability).
- [ ] 6.3.2. Instrument clusterwide metrics with Prometheus.
  - Configure service discovery for metric scraping.
  - Define alert rules for resource exhaustion and error rates.
  - Add the independent recovery alerts from ADR 036: CronJob last-success
    time, failed Jobs, a suspended CronJob, log-based alerts on failed alert
    receipts, API restarts and out-of-memory kills, execution-timeout counters,
    provider adapter timeout outcomes, and PostgreSQL availability.
- [ ] 6.3.3. Instrument distributed tracing with Tempo.
  - Configure trace propagation across HTTP and message boundaries.
  - Define trace sampling rate and retention policy.
- [ ] 6.3.4. Define alert routing rules for on-call responders.
  - Configure escalation paths and notification channels.
  - Document alert triage procedures.
  - Carry the independent route and provider alerts from ADR 036: provider
    health, quota exhaustion, deactivated or muted monitors, changed alert
    rules, route acknowledgement drills, and provider-ingest egress drift.
- [ ] 6.3.5. Document access controls and networking policies.
  - Define network policy rules for pod-to-pod communication.
  - Document role-based access control (RBAC) for cluster operators.
- [ ] 6.3.6. Document disaster recovery expectations and restore procedures.
  - Define Recovery Point Objective (RPO) and Recovery Time Objective (RTO)
    targets.
  - Document backup verification and restore runbook.
- [ ] 6.3.7. Publish the infrastructure design document.
  - Cover DOKS, GitOps, secrets, and observability baselines.
  - Obtain stakeholder approval for infrastructure baseline.
  - See [infrastructure-design.md](infrastructure-design.md).
