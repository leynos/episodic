# Episodic Podcast Generation System Design

Status: living design

Primary audience: developers, operators, and reviewers of the Episodic
architecture

Accepted decision records:

- [ADR 001: Reference binding resolution algorithm](adrs/adr-0001-reference-binding-resolution-algorithm.md)
- [ADR 002: HTTP service composition root](adrs/adr-0002-http-service-composition-root.md)
- [ADR 003: Celery worker scaffold](adrs/adr-0003-celery-worker-scaffold.md)
- [ADR 004: Show-notes TEI representation](adrs/adr-0004-show-notes-tei-representation.md)
- [ADR 005: Structured planning and tool execution for generation orchestration](adrs/adr-0005-structured-planning-and-tool-execution.md)
- [ADR 007: Durable generation checkpoints](adrs/adr-0007-durable-generation-checkpoints.md)
- [ADR 008: Chapter-marker TEI representation](adrs/adr-0008-chapter-marker-tei-representation.md)
- [ADR 009: Source-to-script REST vertical slice](adrs/adr-0009-source-to-script-rest-vertical-slice.md)
- [ADR 010: Guest-bios TEI representation](adrs/adr-0010-guest-bios-tei-representation.md)
- [ADR 011: Text-to-Speech capability negotiation](adrs/adr-0011-tts-capability-negotiation.md)
- [ADR 012: Pronunciation repository](adrs/adr-0012-pronunciation-repository.md)
- [ADR 013: Speech synthesis adapters](adrs/adr-0013-speech-synthesis-adapters.md)
- [ADR 014: Hexagonal architecture enforcement](adrs/adr-0014-hexagonal-architecture-enforcement.md)
- [ADR 015: Upload and idempotency ports](adrs/adr-0015-upload-and-idempotency-ports.md)
- [ADR 022: Orchestration architecture enforcement](adrs/adr-0022-orchestration-architecture-enforcement.md)
- [ADR 018: Explicit repository-written versioning and history strategy](adrs/adr-0018-explicit-versioning-and-history-strategy.md)
- [ADR 019: Retrievable episode TEI revision history](adrs/adr-0019-episode-tei-revision-history.md)
- [ADR 028: Content-addressed pricing snapshots](adrs/adr-0028-content-addressed-pricing-snapshots.md)
- [ADR 025: Central logging port](adrs/adr-0025-central-logging-port.md)
- [ADR 026: QA artefact persistence contract](adrs/adr-0026-qa-artefact-persistence-contract.md)
- [ADR 027: CLI client boundary](adrs/adr-0027-cli-client-boundary.md)
- [ADR-033: Generation-run REST completion](adrs/adr-0033-generation-run-rest-completion.md)

## Overview

The episodic podcast generation platform automates the production of scripted,
branded audio shows. It ingests heterogeneous source documents, synthesizes
canonical Text Encoding Initiative (TEI) content, applies layered quality
assurance, and renders broadcast quality audio with background music before
exposing approvals and delivery channels.

## Goals

- Maintain a canonical, auditable TEI corpus for each series and episode.
- Enable configurable generation that respects show templates and brand tone.
- Provide multi-stage human-in-the-loop approvals with clear accountability.
- Deliver mastered audio assets together with previews and machine-readable
  metadata.
- Operate on cloud-native infrastructure with automation, observability, and
  compliance controls.

## Non-Goals

- Building a generic content management system outside the podcast domain.
- Supporting real-time streaming or live recording use cases.
- Implementing on-premises deployments beyond documented infrastructure
  blueprints.

## Personas and Actors

- **Editorial producers** curate source material, trigger generation, and
  approve episodes.
- **Compliance reviewers** verify brand and regulatory adherence.
- **Audio engineers** tune voice configurations, music beds, and stem mixes.
- **Developers and operators** maintain services, pipelines, and infrastructure.
- **Integration clients** consume the API, command-line interface (CLI), or web
  console to orchestrate workflows programmatically.

## Architectural Summary

The system follows a hexagonal architecture: domain services expose ports, and
adapters integrate external capabilities such as LLMs, TTS vendors, and
storage. HTTP services are delivered with Falcon 4.2.x running on Granian, and
background tasks are handled by Celery with RabbitMQ as the durable broker and
Valkey (Redis-compatible) as the result backend. Services communicate through
asynchronous messaging and synchronous HTTP or gRPC calls. Persistent state
lives in Postgres with Alembic migrations. Object storage holds binary assets.
GitOps drives deployments into Kubernetes across sandbox, staging, and
production environments.

LangGraph provides the control plane for orchestration state, routing
decisions, and resumable checkpoints, whilst Celery workers form the data plane
for blocking or compute-heavy execution. Routing keys map I/O-bound tasks to
the high-concurrency `gevent` worker profile and CPU-bound tasks to the
`prefork` profile, keeping long-running work from blocking orchestration
throughput. [ADR 003](adrs/adr-0003-celery-worker-scaffold.md) records the
worker-pool selection.

The Content Generation Orchestrator and Audio Synthesis Pipeline employ
LangGraph as the agentic orchestration framework. The implemented 4.4.1 slice
routes a run once on its quality mode and reaches persistence or escalation.
Iterative refinement cycles, so that QA feedback drives regeneration rather
than merely gating content, are planned for roadmap item 4.4.3; editorial
approval checkpoints and approval routing are planned for roadmap item 4.2.1,
with persisted pause and resume in 4.4.4. Persistence and checkpointing remain
the design's mechanism for resumable workflows that survive service restarts
and long editorial review periods.

For the canonical-content API specifically, the Falcon adapter is assembled in
three steps: `episodic/api/app.py` creates the app and installs middleware,
`episodic/api/routes.py` binds resources to paths, and
`episodic/api/runtime.py` is the runtime composition root that reads
environment configuration, constructs the SQLAlchemy-backed unit-of-work
factory, and injects infrastructural readiness probes through a typed
dependency object. It creates the production `StructuredLogMetrics` and
`StructuredLogTracer` sinks once, then supplies those same collaborators to
`UnitOfWorkRuntime`, `OpenAICompatibleLLMRuntime`, and the generation launcher.
The frozen runtime bundles keep adapter collaborators grouped at their
composition boundary.

The worker data plane now follows the same pattern.
`episodic/worker/topology.py` defines the canonical RabbitMQ exchange, queue,
and routing-key taxonomy, validates explicit task-to-workload route maps, and
emits Celery route metadata with queue, exchange, exchange type, and routing
key. `episodic/worker/tasks.py` holds typed representative task seams, and
`episodic/worker/runtime.py` acts as the Celery composition root that reads
environment configuration and constructs the worker application. ADR-003
records the accepted queue topology, pool split, and test-scope decision.

### Hexagonal architecture enforcement

Hexagonal architecture is treated as an enforced boundary rather than a
convention. The system adopts explicit guardrails so that domain logic remains
framework-agnostic and adapters remain replaceable.

Boundary rules:

- **Domain** modules contain business logic and port contracts, without direct
  dependencies on transport, storage, or vendor SDKs.
- **Ports** define typed interfaces and domain error models; adapters implement
  ports rather than leaking infrastructure concerns into the domain.
- **Inbound adapters** (Falcon HTTP, CLI, scheduler entrypoints) depend on the
  domain and ports, but never on outbound adapter implementations.
- **Outbound adapters** (database, object storage, message broker, LLM/TTS
  vendors) depend on the domain and ports, but never on inbound adapters.
- **Orchestration code**: General orchestration modules may depend on domain
  services and ports, provider-neutral orchestration DTOs, and the specialized
  node and checkpoint groups. LangGraph node modules have a narrower boundary:
  they may depend only on ports and provider-neutral checkpoint DTOs outside
  their own group. Celery task modules may additionally depend on application
  services. Direct adapter access is rejected by orchestration-specific Hecate
  groups.
- **Cross-adapter imports** are forbidden; interactions happen through ports or
  well-defined message schemas.
- **Checkpoint payloads** hold orchestration metadata and JSON-shaped
  provider-neutral DTOs; canonical domain state is persisted through
  repositories rather than state blobs. Hecate grouping and structural tests
  audit this boundary.

For screen readers: The following class diagram shows the module categories
used by the Hecate architecture checker, the allowed dependency directions
between them, and the conceptual forbidden adapter and composition-root
dependencies that the checker reports as diagnostics.

```mermaid
classDiagram
  class DomainModule {
    +str name
    +list imports
  }

  class PortModule {
    +str name
    +list imports
  }

  class ApplicationServiceModule {
    +str name
    +list imports
  }

  class InboundAdapterModule {
    +str name
    +list imports
  }

  class OutboundAdapterModule {
    +str name
    +list imports
  }

  class CompositionRootModule {
    +str name
    +list imports
  }

  class ArchitectureChecker {
    +hecate_check(config)
    +classify_module(module_path)
    +validate_dependency(importer_kind, imported_kind)
    +emit_diagnostic(rule_id, importer, imported, reason)
  }

  %% Allowed dependency directions
  DomainModule --> PortModule : may depend on
  ApplicationServiceModule --> DomainModule : may depend on
  ApplicationServiceModule --> PortModule : may depend on
  InboundAdapterModule --> DomainModule : may depend on
  InboundAdapterModule --> ApplicationServiceModule : may depend on
  InboundAdapterModule --> PortModule : may depend on
  CompositionRootModule --> InboundAdapterModule : wires
  CompositionRootModule --> OutboundAdapterModule : wires
  CompositionRootModule --> DomainModule : may depend on
  CompositionRootModule --> ApplicationServiceModule : may depend on
  CompositionRootModule --> PortModule : may depend on

  %% Forbidden directions (conceptual, enforced by checker)
  ArchitectureChecker --> DomainModule : forbid imports from
  ArchitectureChecker --> InboundAdapterModule : forbid imports from
  ArchitectureChecker --> OutboundAdapterModule : forbid imports from
  ArchitectureChecker --> CompositionRootModule : forbid imports from

  ArchitectureChecker ..> DomainModule : classifies
  ArchitectureChecker ..> PortModule : classifies
  ArchitectureChecker ..> ApplicationServiceModule : classifies
  ArchitectureChecker ..> InboundAdapterModule : classifies
  ArchitectureChecker ..> OutboundAdapterModule : classifies
  ArchitectureChecker ..> CompositionRootModule : classifies
```

_Figure 1: Hexagonal architecture module categories, allowed dependency
directions, and checker-enforced forbidden dependency concepts._

Enforcement mechanisms:

- `make check-architecture` runs `hecate check` against `[tool.hecate]` in
  `pyproject.toml`, and `make lint` includes that gate before Ruff.
- Architecture tests validate the allowed dependency graph and port contract
  adherence as part of `make test`.
- The current Hecate policy covers canonical domain and port modules,
  application services, Falcon and worker adapter seams, SQLAlchemy and LLM
  outbound adapters, explicit composition roots, LangGraph node modules, Celery
  task modules, and orchestration checkpoint payload modules.
- Contract tests exercise port behaviour against adapter implementations, so
  adapters are verified without coupling to infrastructure in the domain.
- Roadmap item `2.4.5` delivered LangGraph-node-specific imports, Celery task
  policies, and checkpoint payload boundary enforcement. ADR-022 records the
  orchestration-specific decisions.
- Code review checklists enforce idempotency keys, single-responsibility task
  scope, and checkpoint payload audits for orchestration changes.

#### Proposed cursor ports

Follow the [API contract](episodic-tui-api-design.md#proposed-cursor-mode) and
[ADR 038](adrs/adr-0038-cursor-contract.md). Falcon parses query fields,
extracts the authenticated identity and serializes domain items, tokens and
validation failures. The application repeats authorization on every read,
including episode access through actor-owned runs regardless of status. Derive
scope from the current identity. Never accept scope from the cursor.

The domain owns immutable `PageBoundary` (instant and UUID), `PageRequest`
(limit, direction and optional boundary), and `Page[T]` (ordered items and
optional next and previous boundaries). Add explicit async seek operations to
the existing run and job read ports. Each takes mandatory actor and episode or
mandatory owner, typed collection filters and a page request, and returns a
domain page. Keep existing offset operations independent.

The application builds canonical context and asks a cursor codec port to verify
a token against it or issue a token for a direction and boundary. The codec
adapter owns key access, signing, time checks and typed failure mapping.
Neither Falcon nor the core interprets database bookmarks. Apply authorization
predicates again in storage even for a verified token.

#### Orchestration guardrails

The following rules are normative for LangGraph nodes and Celery tasks:

- General orchestration code may depend on application services, domain ports,
  and provider-neutral orchestration DTOs; adapters are accessed exclusively
  through port interfaces.
- LangGraph node modules are classified separately from graph builders. Nodes
  may depend on their own group, domain ports, and checkpoint DTOs, but not on
  application services. Other orchestration modules may assemble domain
  services.
- Celery task modules depend only on their own group, application services, and
  domain ports, including `WorkloadClass`; worker runtime modules remain
  composition roots for concrete wiring.
- Checkpoint payload DTO modules may depend only on their own group and domain
  ports. Hecate's first-match ordering keeps them provider-neutral.
- Celery tasks are single-responsibility and idempotent, with idempotency keys
  persisted per task or workflow step.
- Checkpoint payloads store orchestration metadata only; canonical domain data
  is persisted through repositories and tables.
- Long-running tasks that gate routing use the suspend-and-resume pattern;
  fire-and-forget tasks are reserved for side effects.

## Component Responsibilities

### Canonical Content Platform

- Defines TEI-based domain entities for episodes, series profiles, and
  templates.
- Hosts the Postgres schema, repositories, and unit-of-work abstractions.
- Generates storage-backed canonical identifiers as UUIDv7 values to preserve
  chronological ordering semantics and improve index insertion locality.
- Generates TEI header provenance automatically, including ingested sources,
  weighting decisions, and reviewer metadata.

### Multi-source Ingestion Service

- Accepts Really Simple Syndication (RSS) feeds, briefs, transcripts, press
  releases, and research notes.
- Applies document classifiers, quality scores, and weighting heuristics to
  establish priority when sources conflict.
- Normalizes inputs into TEI fragments, merging them into canonical episodes
  while recording provenance and retaining source attachments.
- Exposes ingestion job status via API endpoints and emits events for downstream
  processing.

### Series Profile and Template Service

- Stores show-level configuration: tone descriptors, recurring segments, and
  sponsor requirements.
- Manages episode templates describing segment ordering, timing, and audio bed
  preferences.
- Maintains reusable reference materials (for example, style guides, character
  profiles, and research briefs) as versioned documents that can be bound to
  series and templates.
- Treats host and guest profiles as series-aligned reference documents: hosts
  can be absent from specific episodes, guests can recur across episodes, and
  applicability is controlled by binding rules instead of episode ownership.
- Provides change history and optimistic locking so editorial teams can iterate
  safely.
- Supplies templated prompts and metadata to generation and audio pipelines.
- Persists explicit `guardrails` on series profiles and episode templates so
  generation adapters can derive stable system prompts from canonical state.

### Content Generation Orchestrator

- Coordinates `LLMPort` adapters with retry discipline, token budgeting, and
  guardrails per template.
- Uses canonical prompt composition to derive both the user prompt scaffold and
  the system guardrail prompt before invoking provider adapters.
- Accepts an explicit generation quality mode so the first source-to-script
  REST slice can request `draft_without_qa` output without pretending the full
  QA path has run.
- Employs LangGraph StateGraphs to manage generation state. The 4.4.1 slice
  forks once on the run's quality mode and terminates in persistence or
  escalation; iterative refinement cycles driven by QA feedback are planned for
  roadmap item 4.4.3.
- Implements the 4.4.1 conditional edges: a passing aggregate persists the
  draft, and a failing or inconclusive verdict escalates it. Routing on
  Pedante, Bromide, Chiltern, Anthem and Caesura findings plus Chrono runtime
  estimates — drafts over threshold proceeding to approval, those under
  threshold re-entering generation with targeted remediation prompts — is
  planned: evaluator binding in 4.4.2, refinement and iteration caps in 4.4.3,
  and approval routing in 4.2.1.
- Sequential evaluation is the implemented policy. Parallel branches for
  multi-evaluator QA, allowing factuality, trope detection, pronunciation
  checks, brand compliance, false-ending detection and runtime estimation to
  execute concurrently before aggregating results, are planned for roadmap item
  4.4.2.
- Produces structured drafts, show notes, chapter markers, and sponsorship copy.
- Treats show-notes generation as a composable enrichment service behind
  `LLMPort`: `episodic/generation/show_notes.py` accepts a TEI script, asks the
  configured provider for structured note entries, and enriches the canonical
  TEI body with `<div type="notes"><list><item>...</item></list></div>` output.
  This TEI representation is defined in
  [ADR 004: Show-notes TEI representation](adrs/adr-0004-show-notes-tei-representation.md).
- Treats chapter-marker generation as the matching segment-aligned enrichment
  service: `episodic/generation/chapter_markers.py` accepts a TEI script plus
  segment-transition metadata, asks the configured provider for structured
  chapter entries, validates ordered integer-only ISO 8601-style starts against
  supplied segment transitions, and enriches the canonical TEI body with
  `<div type="chapters"><list><item n="...">...</item></list></div>` output.
  This TEI representation is defined in
  [ADR 008: Chapter-marker TEI representation](adrs/adr-0008-chapter-marker-tei-representation.md).
- Treats guest-biography generation as the corresponding reference-document
  enrichment service. `episodic/generation/guest_bios.py` resolves pinned
  `guest_profile` reference-document bindings for the series, template, and
  episode context, projects those revisions into grounded prompt sources, and
  enriches the canonical TEI body with
  `<div type="guest-bios"><list><item corresp="...">...</item></list></div>`.
  The `@corresp` value points back to the consumed reference-document revision.
  This TEI representation is defined in
  [ADR 010: Guest-bios TEI representation](adrs/adr-0010-guest-bios-tei-representation.md).
- Persists generation runs alongside prompts, responses, iteration counts,
  quality mode, QA status, skip rationale, and cost telemetry.
- Records per-task roll-ups and per-call cost line items via `CostLedgerPort`,
  pinning provider pricing snapshots and evaluator-node metadata to support
  auditability and dispute resolution.
- Enforces per-episode budgets through `BudgetPort` using reservation semantics
  (reserve → commit → release) around billable calls.
- Exposes human-in-the-loop checkpoints where editors can intervene, approve, or
  redirect the generation graph mid-cycle.
- Delivers roadmap item `2.6.3`: authenticated, paginated generation-run
  status and event history through the REST API, episode-scoped regeneration
  from a pinned source bundle, and checkpoint responses recorded as durable
  review events in the same transaction as their event. The route and
  transaction contract is in
  [ADR-033](adrs/adr-0033-generation-run-rest-completion.md).
- Provides checkpointing for resumable workflows, enabling long-running
  editorial review periods without state loss.
- Surfaces retryable failure modes and exposes override hooks for human edits.

### Quality Assurance Stack

- Pedante evaluates factual accuracy and claim support, returning structured
  findings with severity levels and remediation guidance.
- Pedante consumes the canonical TEI P5 script plus cited source packets. If
  prompt construction uses JSON, that JSON is a projection of the same
  TEI-backed content model rather than a competing canonical schema; see
  [ADR 0030: Pedante evaluator contract](adrs/adr-0030-pedante-evaluator-contract.md).
- Bromide detects overused tropes, cliches, and snowclones in draft scripts.
- Chiltern flags frequently mispronounced words or terminology that do not yet
  have pronunciation guidance attached, including domain-specific and internal
  vocabulary.
- Anthem enforces vocabulary, tone, and forbidden topic rules as the brand
  guideline checker.
- Caesura detects false endings where a script appears to wrap up but continues
  for another four minutes or more.
- Chrono estimates spoken runtime for written dialogue. The initial
  implementation delegates TEI P5 parsing and spoken-text extraction to
  `tei-rapporteur`, then applies a deterministic local heuristic that counts
  simple word tokens and estimates duration at 150 words per minute with the
  result rounded up to whole seconds. The result records the estimator name,
  estimator version, input character count, spoken word count, and
  words-per-minute setting so later estimators can be compared against the
  first baseline. Operational metrics are emitted at the estimator boundary,
  and latency measurement uses an injected monotonic clock rather than direct
  wall-clock reads in the deterministic estimation helper.
- Pedante, Bromide, Chiltern, Anthem, and Caesura initially execute as
  internal LangGraph evaluator nodes backed by structured `LLMPort` calls
  rather than separate network services.
- Pedante's first stable contract is claim-centric: each finding records a
  claim identifier, claim kind, cited source identifiers, support level,
  severity, and remediation guidance, while normalized `LLMUsage` metadata is
  preserved for cost accounting.
- Evaluator schemas are versioned alongside prompts and orchestration code, and
  cost accounting relies on normalized `LLMPort` usage plus pinned provider
  pricing snapshots rather than evaluator-specific OpenAPI contracts.
- The service-oriented path remains intentional: evaluators may later expose
  OpenAPI descriptions with `info.x-sla` links to SLA4OAI (Service Level
  Agreements for OpenAPI) pricing documents when scale or cost management
  warrants externalization.
- QA evaluators operate as LangGraph nodes. The implemented 4.4.1 graph
  evaluates them sequentially, one at a time under the configured timeout;
  parallel evaluation within the generation StateGraph is planned for a later
  iteration.
- The implemented routing is deliberately narrow: a passing aggregate persists
  the draft, and a failing or inconclusive verdict escalates the run. That is
  distinct from a QA-gated run with no configured evaluator, which fails with
  `qa.unavailable` before any inference is spent. Approval routing and re-entry
  into generation with targeted prompts derived from QA findings are planned;
  no such edge exists yet.
- Aggregation is fail-closed: any failed evaluation fails the gate, and an
  error-tagged result is inconclusive rather than passing. Configurable
  policies such as weighted scoring or majority rules are planned.
- QA results persist alongside generation runs, providing audit trails of
  iteration history and improvement trajectories. Durable artefacts live in
  `qa_evaluations` and its `qa_findings` children, each row carrying both the
  payload-shape version and the compliance-policy version that produced it.
  Artefacts are immutable once recorded, apart from one errored-supersession
  exception that lets a failed evaluation be retried. Retrieval is filtered by
  evaluator and compliance status through the REST API and the first-party CLI.
  The contract, its alternatives, and its retention posture are recorded in
  [ADR 026: QA artefact persistence contract](adrs/adr-0026-qa-artefact-persistence-contract.md).
- Automatic gating and review task escalation remain available for workflows
  that require human intervention after repeated failures.

The diagram below summarizes the durable QA artefact records and how they
attach to a canonical episode and its generation run.

For screen readers: the following entity-relationship diagram shows QA
evaluations belonging to a canonical episode, optionally correlating with a
generation run, and containing ordered QA findings.

```mermaid
erDiagram
    CANONICAL_EPISODE ||--o{ QA_EVALUATION : has
    GENERATION_RUN o|--o{ QA_EVALUATION : correlates
    QA_EVALUATION ||--o{ QA_FINDING : contains

    CANONICAL_EPISODE {
        uuid id PK
    }
    GENERATION_RUN {
        uuid id PK
    }
    QA_EVALUATION {
        uuid id PK
        uuid episode_id FK
        uuid generation_run_id FK
        enum evaluator
        enum compliance_status
        int finding_count
        int compliance_policy_version
    }
    QA_FINDING {
        uuid id PK
        uuid evaluation_id FK
        int ordinal
        boolean is_blocking
    }
```

_Figure 6: Durable QA artefact records and their relationship to canonical
episodes and generation runs._

### Editorial Approval Service

- Implements the configurable approval state machine with stage service-level
  agreement (SLA) targets.
- Logs reviewer decisions, comments, and attachments per transition.
- Issues notifications via email, Slack, and webhooks to keep stakeholders
  informed.
- Integrates with the CLI and web console so approvals can be performed
  consistently across surfaces.

### Audio Synthesis Pipeline

- Uses `TTSPort` to request narration voiceovers with persona controls and
  resilience to latency, quota, and failure scenarios.
- Treats canonical TEI P5 as the spine for script, speaker, pronunciation,
  cue, segment, and provenance transfer into speech adapters. JSON request
  payloads are projections of TEI-backed data, not alternative canonical
  scripts.
- Uses provider-neutral speech capabilities so orchestration can select a
  render path by required behaviour, such as reference-audio voices,
  provider-managed voices, queue execution, streaming, word timings,
  pronunciation dictionaries, inline phonemes, or dialogue rendering.
- Constructs timelines combining narration, background music, and sound effect
  stems drawn from managed catalogues.
- Executes automated mixing: ducking, crossfades, EQ presets, and loudness
  normalization to -16 LUFS +/- 1 LU.
- Employs a LangGraph StateGraph for preview-feedback-regeneration cycles:
  - Initial synthesis produces low-bitrate previews for stakeholder review.
  - Human-in-the-loop checkpoints capture audio engineer feedback on pacing,
    pronunciation, music balance, or segment timing.
  - Conditional edges route approved previews to mastering or return rejected
    segments to narration regeneration with updated parameters.
- Supports partial regeneration, allowing individual segments to be re-rendered
  without reprocessing the entire episode.
- Publishes previews through `PreviewPublisherPort` and delivers masters to CDN
  storage with chapter metadata embedded.
- Checkpointing enables pause-and-resume for audio review workflows spanning
  multiple sessions.

#### Speech synthesis contracts

The speech synthesis boundary separates authorial data from provider parameters.
`TTSPort` remains the single-speaker segment renderer used for ordinary
narration and partial regeneration. `DialogueSpeechPort` is a separate optional
port for providers that render multiple speaker turns as one conversation-aware
artefact. This split preserves editability for per-segment stems whilst
allowing providers such as Inworld Realtime or ElevenLabs text-to-dialogue to
use conversational context when the series profile opts in.

Every speech request is derived from canonical TEI P5:

- TEI `<u>` or equivalent speaker-turn structures identify the episode,
  segment, turn, speaker, and approved text.
- TEI stand-off annotations and header extensions carry pronunciation entries,
  performance cues, voice persona bindings, source provenance, and reviewer
  overrides.
- Adapter request DTOs may be JSON, but they carry TEI identifiers and hashes
  so results can be traced back to the exact approved script revision.
- Returned artefacts include provider metadata, transcript or timing data when
  available, cost metering identifiers, and warnings about unsupported
  requested capabilities.

The provider-neutral `TTSPort` request model includes:

- voice reference, distinguishing provider voice IDs, managed voice profiles,
  and consented reference-audio clips;
- language and accent hints;
- execution mode, covering blocking, queued, streaming, and webhook-resumed
  jobs;
- output preferences, including container, codec, sample rate, channel count,
  and required word timings;
- text normalization policy, so provider-side expansion of dates, acronyms,
  numbers, and product names is explicit;
- performance cues for pauses, breaths, laughs, whispers, affect, pacing, and
  emphasis;
- speech variation controls, such as stability, expressiveness, randomness,
  guidance, speed, and seed;
- pronunciation requirements supplied by the pronunciation repository; and
- verbatim requirements, including transcript verification for generative or
  session-based render paths.

Each adapter exposes a capability descriptor before synthesis. The descriptor
states maximum text length, supported voice-reference kinds, execution modes,
timing support, pronunciation strategies, cue kinds, controls, output formats,
and whether dialogue rendering is supported. The Audio Synthesis StateGraph
uses this descriptor to reject impossible requests early, select a compatible
adapter, or route to a fallback provider without silently dropping important
requirements.

The speech result model is also provider-neutral. It returns an audio artefact,
duration, optional transcript, optional word timings, provider request
identifier, normalized warnings, billable usage, and the provider capability
descriptor version used for validation. Segment renderers return one artefact
per segment or speaker turn. Dialogue renderers may return a combined artefact
plus turn-level timing or alignment metadata; if a provider cannot return
turn-level alignment, the result is marked as less editable and cannot replace
per-segment stems for workflows that require surgical partial regeneration.

#### Speech synthesis observability

- Emit structured logs at adapter boundaries with TEI and script identifiers,
  provider, model, execution mode, request outcome, and pronunciation
  repository resolution details, including the matched scope chain and selected
  realization kind.
- Keep metric labels low-cardinality: adapter, provider, model, execution mode,
  outcome category, and error category only. Do not label metrics with TEI
  revision hashes, episode identifiers, speaker identifiers, or pronunciation
  terms.
- Record metrics for synthesis latency, error rates, cost per provider,
  unsupported-capability diagnostics, and pronunciation-resolution misses,
  partitioned by adapter and provider.
- Propagate traces from TEI and script identifiers through adapter and
  provider calls so renders remain correlated end to end, with spans around
  pronunciation lookup and provider dispatch.
- Classify failures as transport, provider, capability, pronunciation
  resolution, validation, or post-render so dashboards and alerts remain stable
  across vendors.
- Alert on synthesis failures and capability mismatches using aggregate
  metrics: page when the failure rate exceeds 5 percent over 15 minutes or five
  consecutive renders fail, warn when repeated unsupported-capability
  diagnostics reach three in 30 minutes, and page when an approved
  pronunciation cannot be resolved.

The following entity-relationship diagram shows how voice personas, provider
capabilities, pronunciation entries, speech render requests, and speech render
artefacts relate in the speech synthesis data model.

```mermaid
erDiagram
  VOICE_PERSONAS {
    uuid id
    string speaker_id
  }

  TTS_PROVIDER_CAPABILITIES {
    uuid id
    string provider
    string model
  }

  PRONUNCIATION_ENTRIES {
    uuid id
    string scope
    string locale
    string lifecycle_state
  }

  PRONUNCIATION_ENTRY_REALIZATIONS {
    uuid id
    uuid entry_id
    string realization_kind
  }

  SPEECH_RENDER_REQUESTS {
    uuid id
    string tei_revision_hash
    uuid voice_persona_id
    uuid capability_id
    string pronunciation_pack_hash
  }

  SPEECH_RENDER_ARTIFACTS {
    uuid id
    uuid request_id
    string artifact_kind
  }

  PRONUNCIATION_ENTRIES ||--o{ PRONUNCIATION_ENTRY_REALIZATIONS : has
  VOICE_PERSONAS ||--o{ SPEECH_RENDER_REQUESTS : selected_for
  TTS_PROVIDER_CAPABILITIES ||--o{ SPEECH_RENDER_REQUESTS : used_by
  SPEECH_RENDER_REQUESTS ||--o{ SPEECH_RENDER_ARTIFACTS : produces
```

_Caption: Speech synthesis entity relationships. Pronunciation entries have one
or more realizations; voice personas and provider capabilities are selected for
speech render requests; each speech render request produces one or more speech
render artefacts._

#### Pronunciation repository

Pronunciation guidance is a first-class domain capability rather than
adapter-local text replacement. The `PronunciationRepositoryPort` stores
versioned entries scoped to organizations, series, episodes, speakers, and
segments. Entries can be inherited from broad scopes and overridden at narrower
scopes, with provenance tracking whether the guidance came from editorial
review, Chiltern QA findings, source metadata, or adapter feedback.

A pronunciation entry records:

- written surface forms and match policy;
- locale, language, accent, and optional speaker applicability;
- one or more provider-neutral realizations, including IPA phonemes, spelling
  substitutions, acronym expansions, and textual pronunciation notes;
- provider dictionary references, such as ElevenLabs dictionary identifiers
  and versions;
- lifecycle state, covering proposed, approved, deprecated, and rejected
  guidance;
- source identifiers, reviewer identity, timestamps, and the TEI revision hash
  that motivated the entry.

The repository resolves a pronunciation pack for each synthesis request. The
pack is attached to TEI-derived speech DTOs and compiled by adapters according
to their capabilities:

- Inworld adapters can use inline International Phonetic Alphabet (IPA)
  guidance for supported English pronunciations.
- ElevenLabs text-to-dialogue via FAL can use provider dictionary locators when
  approved entries have matching provider references.
- Chatterbox via FAL can use spelling substitutions or other text-level
  guidance, and must report unsupported phoneme or dictionary requirements
  instead of ignoring them.
- Providers without native pronunciation support rely on text substitution,
  downstream audio QA, or manual regeneration feedback.

Chiltern reads from the same repository when deciding whether a term lacks
pronunciation guidance. Audio feedback that flags a mispronunciation can create
or update proposed entries, re-render affected TEI turns only, and preserve the
old render for audit until the replacement is approved.

#### Initial speech adapters

The first adapter family covers Inworld, Chatterbox via FAL, and ElevenLabs v3
via FAL. They share the provider-neutral speech ports and capability registry.

- `InworldTtsAdapter` implements `TTSPort` for approved segment rendering. It
  maps IPA guidance, pause controls, steering cues, streaming output, output
  formats, and timestamp alignment onto Inworld TTS capabilities where
  supported.
- `InworldRealtimeDialogueAdapter` implements `DialogueSpeechPort` for
  opt-in conversational rendering. It opens a session for an episode scene or
  dialogue block, renders ordered host turns, captures transcripts, verifies
  verbatim requirements, and records whether session context was used.
- `FalChatterboxTtsAdapter` implements `TTSPort` for reference-audio voices.
  It maps reference clips to `audio_url`, compiles supported non-verbal cues to
  Chatterbox text tags, maps expressiveness, randomness, guidance, and seed
  controls to the FAL request, and rejects unsupported timings or provider
  voice IDs.
- `FalElevenV3TtsAdapter` implements `TTSPort` for provider-managed voices. It
  maps voice IDs, stability, language code, timestamps, and text normalization
  onto the FAL ElevenLabs v3 TTS endpoint.
- `FalElevenV3DialogueAdapter` implements `DialogueSpeechPort` for multi-host
  dialogue rendering. It maps TEI speaker turns to dialogue blocks, applies up
  to the provider-supported pronunciation dictionary references, and marks
  combined-output artefacts as less editable unless turn-level alignment is
  available.

Provider-specific request fields remain at the adapter edge. The domain never
stores FAL, Inworld, Chatterbox, or ElevenLabs parameter names as canonical
episode data. Escape hatches for provider experiments are allowed only as
adapter-owned metadata that is excluded from TEI canon unless promoted through
an accepted design change.

### Client Experience Layer

- REST and GraphQL APIs expose domain resources with RBAC enforcement, served
  via Falcon 4.2.x on Granian.
- The canonical REST adapter exposes `/health/live` and `/health/ready` so
  deployment platforms can distinguish process liveness from infrastructure
  readiness.
- Health observations are represented in `episodic.canonical.health`, keeping
  probe status independent of the Falcon adapter. The HTTP adapter maps the
  domain health report to the stable JSON payload and status code contract.
- Nile Valley preview and GitOps deployment use the chart under
  `charts/episodic`, the non-root Docker image, and the local `k3d`
  orchestration described in `docs/local-k3d-preview-design.md`.
- CLI client provides ergonomics for ingest, generate, QA review, and approval
  commands.
- Web console surfaces dashboards, approval queues, and configuration editors.

### Observability and Operations Platform

- Collects structured logs, metrics, and traces (Grafana, Loki, Tempo, and
  OpenTelemetry).
- Defines SLIs for ingestion latency, generation success, audio throughput, and
  approval turnaround.
- Tracks LLM token usage, per-task spend, and budget breach events with alerts.
- Publishes operational findings and scheduled-sweep heartbeats through a
  provider-neutral alerting port, distinct from metrics, logs, and traces; the
  default logs findings and the provisional Sentry adapter delivers check-ins
  and active findings. Deployment requires a named operational owner and a
  recorded alert-route acknowledgement before reclamation is enabled. See
  [ADR-0036](adrs/adr-0036-operational-alerting-port-and-provisional-sentry-adapter.md).
- Automates rollbacks, blue/green deployments, and incident response runbooks.

### Security and Compliance Controls

- Enforces fine-grained RBAC, tenancy isolation, and audited secret rotations.
- Performs dependency and container scanning in CI, plus runtime policy checks.
- Tracks GDPR data processing records and supports SOC 2 evidence collection.

## Agent Graph Architecture

The platform employs LangGraph to implement agentic workflows that transcend
simple linear pipelines. This section describes the graph architecture and its
integration with the hexagonal design.

### LangGraph Integration Principles

LangGraph serves as an internal orchestration mechanism within the Content
Generation Orchestrator and Audio Synthesis Pipeline. It does not replace the
hexagonal architecture but rather provides structured control flow for
iterative, feedback-driven processes. Key principles include:

- **Ports remain the integration boundary.** LangGraph graphs invoke `LLMPort`,
  `TTSPort`, and internal evaluator or runtime-estimator ports; the graph
  itself does not expose external integration points.
- **StateGraphs encapsulate workflow state.** Each generation or synthesis run
  maintains a StateGraph instance holding draft content, evaluation scores,
  iteration counts, and routing decisions.
- **Conditional edges encode business rules.** Threshold checks, retry limits,
  and escalation policies manifest as edge conditions rather than scattered
  if-else logic.
- **Human-in-the-loop checkpoints pause execution.** Editorial approvals,
  redlines, and audio feedback are designed as interruptible graph nodes with
  persistence. Approval is planned for roadmap item 4.2.1 and persisted pause
  and resume for 4.4.4; the 4.4.1 graph has no interrupt.

#### Control and data plane separation

LangGraph StateGraphs operate as the control plane, coordinating state,
decisions, and checkpoints, whilst Celery workers form the data plane for
blocking or compute-heavy execution. Graph nodes dispatch tasks to queues with
routing keys that map I/O-bound work to high-concurrency pools and CPU-bound
work to prefork pools. This separation keeps long-running work isolated from
orchestration throughput and allows worker profiles to match workload
characteristics.

The current scaffold instantiates this split with one topic exchange,
`episodic.tasks`, and two queues: `episodic.io` for I/O-bound tasks and
`episodic.cpu` for CPU-bound tasks. Queue bindings use `episodic.io.#` and
`episodic.cpu.#`; representative diagnostic task routes use
`episodic.io.diagnostic` and `episodic.cpu.diagnostic`. Route-table
construction rejects malformed task names and non-`WorkloadClass` workload
values before Celery can fall back to the default queue. The first
implementation validates this contract through eager-mode factory and routing
tests rather than a broker-backed RabbitMQ harness; later roadmap items can
layer live dispatch coverage on top of the same topology without changing the
worker boundary.

For selected pure-Python CPU workloads, adapters may optionally use Python 3.14
interpreter pools within a worker process before escalating to broader process
fan-out. This path remains explicitly opt-in through feature flags and
task-size thresholds so small workloads avoid dispatch overhead and unsupported
runtime environments fall back to baseline inline execution. Enable it with
`EPISODIC_USE_INTERPRETER_POOL=1`, tune the activation threshold with
`EPISODIC_INTERPRETER_POOL_MIN_ITEMS`, and cap workers with
`EPISODIC_INTERPRETER_POOL_MAX_WORKERS`.

The following sequence diagram illustrates how `DefaultWeightingStrategy`
selects and uses a `CpuTaskExecutor` for batch weighting.

```mermaid
sequenceDiagram
    actor Caller
    participant DefaultWeightingStrategy
    participant CpuTaskExecutor
    participant InlineCpuTaskExecutor
    participant InterpreterPoolCpuTaskExecutor

    Caller->>DefaultWeightingStrategy: __init__(cpu_executor=None, metrics=None, min_parallel_items=None)
    DefaultWeightingStrategy->>DefaultWeightingStrategy: build_cpu_task_executor_from_environment(os.environ, metrics=metrics)
    DefaultWeightingStrategy-->>CpuTaskExecutor: selected executor instance

    Caller->>DefaultWeightingStrategy: compute_weights(sources, series_configuration)
    DefaultWeightingStrategy->>DefaultWeightingStrategy: _extract_coefficients(series_configuration)
    DefaultWeightingStrategy->>DefaultWeightingStrategy: bind coefficients with functools.partial
    DefaultWeightingStrategy->>DefaultWeightingStrategy: check len(sources) < _min_parallel_items

    alt batch size below threshold
        DefaultWeightingStrategy->>DefaultWeightingStrategy: sequential _compute_single_weight(source, coeffs)
        DefaultWeightingStrategy-->>Caller: list of WeightingResult
    else batch size meets threshold
        DefaultWeightingStrategy->>CpuTaskExecutor: async map_ordered(partial(_compute_single_weight, coeffs), sources)
        alt executor is InlineCpuTaskExecutor
            CpuTaskExecutor-->>InlineCpuTaskExecutor: delegate map_ordered
            InlineCpuTaskExecutor-->>DefaultWeightingStrategy: ordered results
        else executor is InterpreterPoolCpuTaskExecutor
            CpuTaskExecutor-->>InterpreterPoolCpuTaskExecutor: delegate map_ordered
            InterpreterPoolCpuTaskExecutor-->>DefaultWeightingStrategy: ordered results
        end
        DefaultWeightingStrategy-->>Caller: list of WeightingResult
    end
```

_Figure 2: Default weighting strategy executor-selection and dispatch sequence._

#### Execution patterns for long-running tasks

Long-running operations follow two patterns depending on whether the graph
requires the result to continue.

- **Fire-and-forget tasks:** Graph nodes enqueue a Celery task for side effects
  and return immediately, persisting a task identifier for audit but not
  waiting for the result before routing onward.
- **Suspend and resume tasks:** Graph nodes enqueue a Celery task, persist an
  interrupt checkpoint, and pause execution. Workers deliver results through
  `TaskResumePort`, which resumes the StateGraph with the task output.
  Idempotency keys are stored alongside the checkpoint so retries do not
  duplicate side effects. A reconciliation sweep identifies orphaned tasks
  where dispatch succeeded but the checkpoint write failed, triggering alerts
  and recovery workflows.

#### Orchestration ports and adapters

Orchestration code relies on ports that keep LangGraph and Celery isolated from
adapter implementations.

- `BudgetPort` checks and reserves per-user, per-episode, and per-organization
  budgets before costly steps execute.
- `CostLedgerPort` persists hierarchical cost entries (task roll-ups plus
  call-level line items) and aggregated run totals.
- `PricingCataloguePort` resolves pricing inputs for billing. It loads pinned
  provider rate cards for internal LangGraph nodes and dispatches configured
  evaluator bindings to `DiscoveringPricingCatalogue`, which serves discovered
  OpenAPI and SLA4OAI plans through the same port (ADR-0041).
- `PricingSnapshotRepository` persists and reads immutable, content-addressed
  `PricingSnapshot` values. A pinned call is priced from the stored row, so
  editing or deleting a rate card does not change a historical cost.
- `run_pricing_pins` records the pricing snapshot selected for a workflow run,
  provider, model, operation, and billing period so suspended workflows
  continue to use the same rate card after resume.
- `MeteringPort` provides atomic, concurrency-safe metric consumption counters
  used by pricing logic when quotas, allowances, or overages apply.
- `CheckpointPort` saves and restores StateGraph checkpoints.
- `TaskResumePort` accepts Celery callback payloads and resumes suspended runs.
- `LLMPort` surfaces token usage metadata for cost accounting callbacks and
  accepts provider-neutral request DTOs containing prompt text, optional system
  guardrails, provider operation shape, and token budgets. Provider adapters
  validate vendor payloads at the boundary and normalize responses into
  provider-agnostic data transfer objects (DTOs) before the orchestration layer
  consumes them.

`LLMRequest.json_response` requests a JSON object with no surrounding prose or
markdown fences. It does not carry a JSON Schema or validate the object's
application-level shape; the caller performs that validation after receiving
the response. An adapter must honour the format request or report that it is
unsupported. The OpenAI-compatible adapter keeps vendor syntax at its boundary:
it maps the flag to `response_format={"type": "json_object"}` for chat
completions and `text.format={"type": "json_object"}` for the Responses API.
`episodic.api.runtime_config` reads the `OPENAI_*` settings and
`episodic.api.runtime` builds the adapter configuration; the adapter applies
reasoning effort, service tier, token-limit parameter, and the total attempt
timeout to provider requests.

In the current worker scaffold, representative Celery tasks use injected
callable seams instead of importing concrete adapters directly. Future task
implementations should preserve this pattern by resolving storage, LLM, and
other infrastructure through ports or composition-root-owned dependencies. This
roadmap slice does not add LangGraph-to-Celery dispatch. Orchestration
continues to expose provider-neutral request, checkpoint, and resume DTOs,
whilst the worker adapter owns Celery queues, routing keys, and pool launch
profiles.

The first durable content-generation checkpoint implementation stores
`WorkflowCheckpoint` records in `workflow_checkpoints`. The graph persists the
planner result and routing metadata before the first side-effecting execution
step, returns a `SuspendedWorkflowResult`, and later accepts a
`ResumeWorkflowCommand` through `TaskResumePort` to aggregate the final
generation result. Checkpoint payloads contain orchestration state and
provider-neutral DTO fields only; canonical episode artefacts remain in their
own repositories. Durable checkpoint writes rely on the database uniqueness
constraint for idempotency and query the existing checkpoint only after a
duplicate-key conflict. The in-memory checkpoint adapter models the same
first-write-wins contract for tests with an `asyncio.Lock` and an injected
clock, but remains unbounded and process-local. Successful resume calls mark
the stored checkpoint as `resumed` through `CheckpointPort` after the action
result has been folded into the generation result.

Screen reader description: Suspend flow that persists or reuses a checkpoint
before side-effecting execution.

```mermaid
sequenceDiagram
    actor Client
    participant Orchestrator as StructuredPlanningOrchestrator
    participant LangGraph as GenerationGraph
    participant Planner as PlannerPort
    participant Checkpoints as CheckpointPort

    Client->>Orchestrator: start_generation(request)
    Orchestrator->>LangGraph: run(request, checkpoint_port)

    LangGraph->>Planner: plan(request)
    Planner-->>LangGraph: PlannerResult

    LangGraph->>Checkpoints: save_or_reuse(WorkflowCheckpoint)
    Checkpoints-->>LangGraph: WorkflowCheckpoint

    LangGraph-->>Orchestrator: SuspendedWorkflowResult
    Orchestrator-->>Client: SuspendedWorkflowResult
```

Figure: Suspend flow for a generation workflow that persists or reuses a
checkpoint before side-effecting execution.

Screen reader description: Resume path where checkpoint lookup rejects unknown
IDs, known checkpoints resume through `TaskResumePort`, and the final
generation result is built before marking the checkpoint resumed.

```mermaid
sequenceDiagram
    actor Client
    participant Orchestrator as GenerationOrchestrationLayer
    participant Checkpoints as CheckpointPort
    participant ResumePort as TaskResumePort

    Client->>Orchestrator: resume_generation(ResumeWorkflowCommand)

    Orchestrator->>Checkpoints: get(checkpoint_id)
    Checkpoints-->>Orchestrator: WorkflowCheckpoint | None

    alt checkpoint unknown
        Orchestrator-->>Client: ValueError
    else checkpoint found
        Orchestrator->>ResumePort: resume(ResumeWorkflowCommand)
        ResumePort-->>Orchestrator: ActionExecutionResult

        Orchestrator->>Orchestrator: build_generation_result(PlannerResult, ActionExecutionResult)
        Orchestrator->>Checkpoints: mark_resumed(checkpoint_id)
        Checkpoints-->>Orchestrator: WorkflowCheckpoint
        Orchestrator-->>Client: GenerationOrchestrationResult
    end
```

Figure: Resume flow for a suspended generation workflow that either rejects an
unknown checkpoint or aggregates the resumed action result.

#### Inference strategy and tool integration

Planning uses structured output to produce a task plan with explicit
dependencies, while execution uses tool calling to perform side effects. Model
tiering assigns higher-capability models to planning and cheaper models to
execution when budgets are tight. External tools integrate through outbound
ports, including optional
[Model Context Protocol (MCP)](agentic-systems-with-langgraph-and-celery.md#5-the-interface-layer-model-context-protocol-mcp)
adapters that expose tool catalogues. Skill-based tool loading narrows the
available tool set per workflow, reducing context size and guiding model choice.

Roadmap item `2.4.1` now ships the first narrow implementation of that design in
`episodic/orchestration/`. `StructuredGenerationPlanner` calls `LLMPort` once
to obtain strict JSON, parses it into a typed `ExecutionPlan`, and records the
planning model separately from the execution model selected in
`GenerationOrchestrationConfig`. `StructuredPlanningOrchestrator` then executes
the resulting actions through `ToolExecutorPort`, with `ShowNotesToolExecutor`
and `GuestBiosToolExecutor` serving as the first concrete enrichment tool
adapters. `RoutingToolExecutor` dispatches planned actions by `ActionKind` so
show notes and guest biographies can appear in the same typed plan without the
orchestrator importing either generation service directly. The matching
LangGraph wrapper remains in-process and intentionally limited to
`plan -> execute -> finish` until checkpointing, Celery resume, and cost-ledger
persistence land in later roadmap items.

### Content Generation Graph

The content generation workflow is a compiled LangGraph `StateGraph`. Roadmap
item `4.4.1` implements its first slice: a quality branch immediately after
`initialize` that either persists a no-QA draft directly or evaluates a
QA-gated candidate before persistence or escalation. ADR 0029 records the
decisions.

The implemented topology gives each branch its own nodes and terminal; only
`initialize` is shared:

1. **Initialize:** Claim and hydrate the run, then validate the requested
   quality mode. A QA-gated run on a deployment with no evaluators fails here,
   before any generation spend.
2. **Quality branch:** Route `draft_without_qa` to
   `generate_draft_without_qa`. Route `qa_gated` to `generate_qa_candidate`.
3. **Generate:** Invoke `LLMPort` to produce the branch's draft, and validate
   the result as TEI before evaluation or persistence.
4. **Evaluate (QA-gated):** Run each configured evaluator under its timeout,
   isolate errors and timeouts as inconclusive results, and aggregate with "all
   must pass".
5. **Route (QA-gated):** A pass proceeds to `persist_qa_passed_draft`. Any
   other verdict proceeds to `escalate`.
6. **Persist:** Write TEI with the run identifier, quality mode, content hash,
   and QA status (`skipped` or `passed`). No TEI is written for an escalation.
7. **Escalate:** Fail the run with `qa.escalation_required`, record the
   provider cost, and emit `qa.escalated`. The candidate draft stays in the run
   session's memory.

Later roadmap items extend the evaluation branch without changing this shape:

- `4.4.2` binds Chrono and other evaluators in-loop.
- `4.4.3` adds refinement and iteration caps, re-entering
  `generate_qa_candidate`.
- `4.4.4` replaces the failing escalate terminal with a paused run and a
  persisted escalation checkpoint.
- `4.2.1` adds the approval state machine and `Prepare for Approval`.

For screen readers: Diagram showing the implemented content generation graph.
Initialize forks into two branches. The no-QA branch runs Generate Draft
Without QA and then Persist Draft Without QA. The QA-gated branch runs Generate
QA Candidate, then Evaluate, then routes to either Persist QA-Passed Draft when
every evaluator passes, or Escalate otherwise. Every terminal ends the graph.

```mermaid
flowchart TD
    A[Initialize] --> C{Quality Mode}
    C -->|draft_without_qa| B1[Generate Draft Without QA]
    B1 --> P1[Persist Draft Without QA]
    P1 --> E1((End))
    C -->|qa_gated| B2[Generate QA Candidate]
    B2 --> Q[Evaluate]
    Q --> F{Route}
    F -->|Pass| P2[Persist QA-Passed Draft]
    P2 --> E2((End))
    F -->|Failed or inconclusive| I[Escalate]
    I --> E3((End))
```

### Generation-run claim ownership and shutdown boundary

One launcher invocation owns a run through a `RunClaim` that carries a
per-attempt proof. The proof is stored on the run as
`generation_runs.claim_token`, and a terminal write names it, so a run has one
writer whose authority the store can check.

The store, not only the launcher, enforces that ownership. Both generation-run
adapters compare the token named by `GenerationRunStatusUpdate.claim_token`
with the stored claim under their lock and refuse an absent or different proof
with `RunClaimMismatch`, so a losing or foreign writer cannot terminate a run.
A run with no stored claim has no owner to check, so an internal path may still
terminate it.

Cancellation is persisted as a terminal failure. The write is shielded so a
second cancellation cannot lose it, and it is bounded by a default 10-second
deadline during shutdown; a write that misses the deadline is abandoned and
counted, not cancelled, so it can still land. The claim path's reconciliation
after a cancelled claim commit has its own default 10-second deadline, so
shutdown cannot hang on a stalled database call, and a reconciliation that
misses it is not adopted.

Failure writes are terminal-only. The failure authority is resolved inside the
failure transaction, and the committed failure is observed in metrics and logs
only after the write commits, so a rolled-back write emits nothing.

### Source-to-script vertical slice

ADR 009 defines the first end-to-end REST slice that proves uploaded source
material can become a downloadable TEI-P5 script before the full QA, approval,
audio, and export pipelines are complete.

The slice has two delivery tasks:

1. **Source and presenter-profile intake:** clients create uploads, create or
   reuse an ingestion job, attach uploaded or URI-backed sources, and provide
   presenter context using reusable reference documents of kind `host_profile`
   and `guest_profile`.
2. **No-QA generation and TEI retrieval:** clients create a generation run with
   `quality_mode=draft_without_qa`, poll the run and event resources, and fetch
   the resulting TEI through the episode TEI resource.

All control-plane operations use JSON over REST. Source and generation
operations that can outlive a request return pollable resources with
`202 Accepted`, `Location`, and `Retry-After` where appropriate. Side-effecting
`POST` requests accept `Idempotency-Key` so clients can retry network failures
without duplicating uploads, source attachments, or generation runs.

ADR 015 records the implementation ports for the first task. Upload bytes go
through an `ObjectStorePort`, retryable `POST` requests go through an
`IdempotencyStore`, and pre-generation attachments are stored separately from
post-merge `source_documents`. The first implementation serves only
`POST /v1/uploads`; resumable upload initialization and direct byte `PUT`
routes are deferred until a concrete S3-compatible adapter lands.

ADR 017 records the implemented second task. A process-local launcher claims a
pending run, resolves series-level host and guest profiles, invokes the
single-pass draft generator, and writes validated TEI through an optimistic
episode revision update. Run status and append-only events are durable even
though scheduling is currently in-process. Each run executes under a
lease-derived deadline, and a scheduled recovery sweep reclaims expired leases
once while reporting other stuck states without changing them; see
[ADR-0040](adrs/adr-0040-generation-run-execution-deadline-and-recovery-sweep.md).
Launch offers are deduplicated by a process-local `RunOfferRegistry`; the
supported topology is one API process at a time, and the chart uses a
`Recreate` rollout so a deploy never overlaps two scheduling processes. See
[ADR-033](adrs/adr-0033-generation-run-rest-completion.md).

TEI retrieval remains attached to the episode resource rather than to export
jobs. `GET /v1/episodes/{episode_id}/tei` returns a JSON envelope by default,
including TEI XML, content hash, revision, last generation run id, quality
mode, and QA status. The same resource returns the TEI-P5 file directly when
the request uses `Accept: application/tei+xml`; this response uses the TEI
media type registered by RFC 6129 and includes
`Content-Disposition: attachment`.

Generation creation accepts `draft_without_qa` everywhere. It accepts
`qa_gated` only where the deployment configures at least one QA evaluator; the
accepted set comes from the launcher graph, so REST and execution cannot
disagree. A no-QA run records `qa_status=skipped` and the supplied rationale. A
QA-gated run records `qa_status=pending`, must not carry a rationale, and moves
to `passed` or `failed` through evaluation. An unaccepted mode returns the
unchanged `422 quality_mode_unsupported`, a gated request carrying
`skip_qa_rationale` returns `400` with constraint
`exclusive_with_quality_mode`, malformed requests return `400`, and TEI
retrieval returns `404` before generation has persisted a draft.

#### Episode TEI revision history

ADR 019 extends the optimistic `tei_revision` counter with a planned
`episode_tei_history` table. Each row stores the complete `tei_xml` document,
its optional `tei_xml_zstd` compression, content hash, quality and provenance
metadata, recording actor, and timestamp. The `episode_id` foreign key uses a
restrictive `ON DELETE RESTRICT` policy, so indefinite audit history cannot
disappear when an episode is deleted. ADR 018 records the shared versioning
strategy.

The repository updates `episodes.tei_xml` and `episodes.tei_xml_zstd` with a
compare-and-set on `tei_revision`, then inserts the new history row and commits
both operations in one transaction. A history list endpoint returns paginated
revision metadata; the TEI endpoint accepts `revision=N` to retrieve a stored
document. Restoring an earlier document is a normal update with the current
expected revision, creating a new forward revision while leaving old rows
untouched.

Accessible description: Entity-relationship diagram showing canonical episodes
retaining append-only episode TEI revision rows, including revision numbers,
compressed and uncompressed TEI, content hashes, quality status, generation
provenance, timestamps, and actors.

```mermaid
erDiagram
    episodes ||--o{ episode_tei_history : retains
    episodes {
        uuid id PK
        int tei_revision
        text tei_xml
        text tei_content_hash
    }
    episode_tei_history {
        uuid id PK
        uuid episode_id FK,UK
        int tei_revision UK
        text tei_xml
        bytea tei_xml_zstd
        text tei_content_hash
        text quality_mode
        text qa_status
        uuid last_generation_run_id
        timestamptz recorded_at
        text actor
    }
```

Accessible description: Sequence diagram showing a repository compare-and-set
TEI update, same-transaction history insert and commit for the winning writer,
and a typed revision-conflict response for a losing writer.

```mermaid
sequenceDiagram
    participant Client
    participant Repository as SqlAlchemyEpisodeRepository
    participant Database

    Client->>Repository: update_tei(episode_id, expected_revision, tei_xml)
    Repository->>Database: UPDATE episodes WHERE tei_revision = expected_revision
    alt compare-and-set succeeds
        Repository->>Database: INSERT episode_tei_history for new revision
        Repository->>Database: COMMIT
        Repository-->>Client: updated episode
    else revision conflict
        Database-->>Repository: uniqueness or stale revision error
        Repository-->>Client: EpisodeRevisionConflictError
    end
```

Accessible description: Sequence diagram showing history metadata listing,
revision-specific TEI retrieval, and restoration of a historical document as a
new forward revision through the episode update path.

```mermaid
sequenceDiagram
    participant Client
    participant API
    participant Repository as SqlAlchemyEpisodeRepository
    participant Database

    Client->>API: GET /v1/episodes/{episode_id}/tei/history
    API->>Repository: list episode TEI history
    Repository->>Database: SELECT revision metadata
    Database-->>Repository: paginated revisions
    Repository-->>API: revision metadata
    API-->>Client: revision list

    Client->>API: GET /v1/episodes/{episode_id}/tei?revision=N
    API->>Repository: retrieve revision N
    Repository->>Database: SELECT episode_tei_history
    Database-->>Repository: stored TEI document
    Repository-->>API: TEI P5 document
    API-->>Client: TEI P5 response

    Client->>API: update historical document with expected_revision
    API->>Repository: update_tei(episode_id, expected_revision, tei_xml)
    Repository-->>Client: new forward revision
```

#### Content Request Decision Tree

The decision tree below expands the routing logic that determines which
workflow to invoke, how to handle revisions, and when to require manual review
before proceeding.

```mermaid
flowchart TD
    A["Content Request"]
    B["Content Type"]
    C["Full Generation Pipeline"]
    D["Incremental Update"]
    E["QA Evaluation"]
    F["Source Documents"]
    G["Priority-Based Processing"]
    H["Direct Processing"]
    I["Change Type"]
    J["Re-analyse Quality"]
    K["Update Only"]
    L["Content Generation"]
    M["Quality Gate"]
    N["Audio Generation"]
    O["Revision Required"]
    P["Revision Type"]
    Q["LLM Revision"]
    R["User Intervention"]
    S["Editorial Review"]
    T["Complete"]
    A --> B
    B -- New Episode --> C
    B -- Edit Existing --> D
    B -- Quality Check Only --> E
    C --> F
    F -- Multiple Sources --> G
    F -- Single Source --> H
    D --> I
    I -- Content Change --> J
    I -- Metadata Change --> K
    G --> L
    H --> L
    J --> L
    L --> M
    M -- Pass --> N
    M -- Fail --> O
    O --> P
    P -- Automatic --> Q
    P -- Manual --> R
    Q --> L
    R --> S
    S --> L
    N --> T
    K --> T
    E --> T
```

#### Content Generation Sequence

The sequence below captures the common interactions between the API surface,
the generation orchestrator, QA evaluators, and downstream audio synthesis.

```mermaid
sequenceDiagram
    participant User
    participant API as "API Service"
    participant Orchestrator as "Content Generation Orchestrator"
    participant Postgres
    participant Budget as "BudgetPort"
    participant LLMPort
    participant Chrono
    participant PricingEngine
    participant CostLedger as "CostLedgerPort"
    participant TTSPort
    User ->> API : Submit generation request
    API ->> Postgres : Persist episode and source metadata
    API ->> Orchestrator : Initialize StateGraph run
    Orchestrator ->> LLMPort : Generate draft content
    LLMPort -->> Orchestrator : Draft content + usage metrics
    Orchestrator ->> Budget : Reserve estimated cost (idempotency key)
    Orchestrator ->> LLMPort : Run Pedante, Bromide, Chiltern, Anthem, and Caesura schemas
    LLMPort -->> Orchestrator : Structured findings + usage metrics
    Orchestrator ->> Chrono : Estimate runtime for pacing and ending checks
    Chrono -->> Orchestrator : Runtime estimate + estimator metadata
    Orchestrator ->> PricingEngine : Price calls from usage + pinned rate card
    PricingEngine -->> Orchestrator : Cost breakdown (minor units)
    Orchestrator ->> CostLedger : Write cost line item + task roll-up
    Orchestrator ->> Budget : Commit actual cost + release unused reservation
    Orchestrator ->> Postgres : Store iteration results
    Orchestrator -->> API : Ready for approval
    API -->> User : Request editorial review
    User ->> API : Approve content
    API ->> Orchestrator : Trigger audio synthesis
    Orchestrator ->> TTSPort : Synthesize narration
    TTSPort -->> Orchestrator : Audio stems
    Orchestrator ->> Postgres : Persist audio metadata
    Orchestrator -->> API : Publish-ready notification
```

### Audio Synthesis Graph

The audio synthesis workflow follows a similar pattern with preview-driven
feedback loops:

1. **Prepare Timeline:** Retrieve approved script, select voice personas, and
   schedule music beds.
2. **Synthesize Narration:** Invoke `TTSPort` for each segment; handle retries
   and fallback voices.
3. **Mix Stems:** Combine narration, music, and effects; apply ducking and
   normalization.
4. **Generate Preview:** Produce low-bitrate preview for stakeholder review.
5. **Await Feedback (checkpoint):** Pause for audio engineer or producer input.
6. **Route:** Conditional edge based on feedback:
   - If approved, proceed to **Master**.
   - If segment-level issues, proceed to **Partial Regeneration**.
   - If fundamental issues, proceed to **Full Regeneration**.
7. **Partial Regeneration:** Re-synthesize specific segments; return to **Mix
   Stems**.
8. **Full Regeneration:** Return to **Prepare Timeline** with updated
   parameters.
9. **Master:** Produce final audio, embed metadata, and publish.

The following diagram illustrates the audio synthesis graph:

```mermaid
flowchart TD
    A[Prepare Timeline] --> B[Synthesize Narration]
    B --> C[Mix Stems]
    C --> D[Generate Preview]
    D --> E((Await Feedback))
    E --> F{Route}
    F -->|Approved| G[Master]
    F -->|Segment issues| H[Partial Regeneration]
    F -->|Fundamental issues| I[Full Regeneration]
    H --> C
    I --> A
    G --> J[Publish]
```

The following sequence diagram details the interactions between the Audio
Synthesis StateGraph, external ports, and the audio engineer during
preview-feedback-regeneration cycles:

```mermaid
sequenceDiagram
    actor AudioEngineer
    participant AudioStateGraph
    participant TTSPort
    participant MusicRules
    participant PreviewPublisherPort
    participant CDN
    participant Postgres

    AudioStateGraph->>Postgres: Load approved script and series_profiles
    AudioStateGraph->>AudioStateGraph: Prepare timeline and voice personas

    loop Initial or regenerated synthesis
        AudioStateGraph->>TTSPort: Synthesize narration segments
        TTSPort-->>AudioStateGraph: Segment audio

        AudioStateGraph->>MusicRules: Select music beds and stings
        MusicRules-->>AudioStateGraph: Music stem selections

        AudioStateGraph->>AudioStateGraph: Mix stems and normalize loudness
        AudioStateGraph->>AudioStateGraph: Generate low bitrate preview

        AudioStateGraph->>PreviewPublisherPort: Publish preview asset
        PreviewPublisherPort->>CDN: Upload preview
        PreviewPublisherPort-->>AudioEngineer: Signed preview URL

        AudioStateGraph->>Postgres: Persist workflow_checkpoints preview checkpoint

        AudioEngineer-->>AudioStateGraph: Provide feedback by segment
        AudioStateGraph->>Postgres: Store audio_feedback and routing decision

        alt Preview approved
            AudioStateGraph->>AudioStateGraph: Master final audio and embed metadata
            AudioStateGraph->>CDN: Publish masters to distribution
            AudioStateGraph->>Postgres: Mark StateGraph run complete
        else Segment level issues
            AudioStateGraph->>AudioStateGraph: Mark segments for partial regeneration
        else Fundamental issues
            AudioStateGraph->>AudioStateGraph: Adjust timeline and parameters for full regeneration
        end
    end
```

#### Audio Generation Error Recovery

Audio synthesis requires resilient handling for voice synthesis failures and
quality regressions. The diagram below maps the primary recovery routes.

```mermaid
flowchart TD
    A["Audio Generation Request"]
    B["Voice Profile Validation"]
    C["Profile Valid?"]
    D["Profile Error Response"]
    E["TTSPort Call"]
    F["API Response"]
    G["Audio Quality Analysis"]
    H["Voice Synthesis Error"]
    I["API Error Handler"]
    J["Rate Limit Handler"]
    K["Catastrophic Failure Detection"]
    L["Failure Type"]
    M["Voice Parameter Adjustment"]
    N["Alternative Voice Selection"]
    O["Retry with Adjusted Parameters"]
    P["Voice Substitution"]
    Q["Substitution Available?"]
    R["Retry with New Voice"]
    S["Manual Voice Assignment"]
    T["User Notification"]
    U["Voice Selection Interface"]
    V["Error Classification"]
    W["Retry Logic"]
    X["Service Unavailable"]
    Y["Exponential Backoff"]
    Z["Retry Attempt"]
    AA["Alternative Service Check"]
    BB["Backup Service Available?"]
    CC["Failover to Backup"]
    DD["Service Failure Notification"]
    EE["Backup Service Call"]
    FF["Rate Limit Queue"]
    GG["Scheduled Retry"]
    HH["Quality Check"]
    II["Post-Processing Pipeline"]
    JJ["Quality Failure Analysis"]
    KK["Failure Reason"]
    LL["Artifact Removal Attempt"]
    MM["Voice Correction"]
    NN["Quality Enhancement"]
    OO["Artifact Removal Success?"]
    PP["Regeneration Required"]
    QQ["Voice Profile Correction"]
    RR["Quality Enhancement Processing"]
    SS["Enhancement Success?"]
    TT["Automatic Regeneration"]
    UU["Success Response"]
    A --> B
    B --> C
    C -- No --> D
    C -- Yes --> E
    E --> F
    F -- Success --> G
    F -- Voice Failure --> H
    F -- API Error --> I
    F -- Rate Limited --> J
    H --> K
    K --> L
    L -- Recoverable --> M
    L -- Non-Recoverable --> N
    M --> O
    O --> E
    N --> P
    P --> Q
    Q -- Yes --> R
    Q -- No --> S
    R --> E
    S --> T
    T --> U
    I --> V
    V -- Temporary --> W
    V -- Permanent --> X
    W --> Y
    Y --> Z
    Z --> E
    X --> AA
    AA --> BB
    BB -- Yes --> CC
    BB -- No --> DD
    CC --> EE
    EE --> F
    J --> FF
    FF --> GG
    GG --> E
    G --> HH
    HH -- Pass --> II
    HH -- Fail --> JJ
    JJ --> KK
    KK -- Audio Artifacts --> LL
    KK -- Wrong Voice --> MM
    KK -- Poor Quality --> NN
    LL --> OO
    OO -- Yes --> G
    OO -- No --> PP
    MM --> QQ
    QQ --> PP
    NN --> RR
    RR --> SS
    SS -- Yes --> G
    SS -- No --> PP
    PP --> TT
    TT --> E
    II --> UU
```

### State Persistence and Checkpointing

LangGraph checkpointing integrates with the platform's Postgres storage:

- **Checkpoint tables** store serialized graph state, keyed by episode ID and
  workflow type.
- **Valkey checkpointer** provides low-latency state caching when enabled,
  whilst Postgres remains the system of record for durable checkpoints.
- **Checkpoint payload boundaries** keep orchestration metadata in state blobs
  and persist canonical domain artefacts through repositories.
- **Resume semantics** allow workflows interrupted by service restarts, long
  human review periods, or failures to continue from the last checkpoint.
- **Audit integration** links checkpoint events to `approval_events` and
  generation run histories.
- **Time-to-live (TTL) policies** expire stale checkpoints after configurable
  periods to prevent unbounded storage growth. Workflows in human-review status
  receive extended TTLs to accommodate multi-day editorial review cycles. If a
  checkpoint expires before resumption, the episode status transitions to
  `expired`, operators receive an alert, and stakeholders may restart the
  workflow from the last persisted artefacts (drafts, audio stems) rather than
  from scratch.

### Cost accounting and budget enforcement

Cost accounting treats each LangGraph node and Celery task as an auditable
unit, but the initial implementation prices work from provider usage metrics
captured inside the workflow. Pedante, Bromide, Chiltern, Anthem, and Caesura
run as internal evaluator nodes backed by structured `LLMPort` calls, whilst
Chrono is a local estimator. The intent is determinism and auditability:
historical bills must remain explainable even if provider pricing changes or an
evaluator is later replaced with a cheaper implementation.

ADR-0032 records the accepted port shape, canonical usage metrics, pricing
snapshot pinning strategy, and deterministic pricing rules for this design.

#### Internal evaluator metering and deterministic pricing

- `PricingCataloguePort` abstracts where pricing inputs come from.
  `FilePricingCatalogue` reads schema-version-1 provider rate cards for
  internal evaluator and generation calls, and `DiscoveringPricingCatalogue`
  delegates every subject not owned by a binding to it while resolving bound
  evaluator subjects from an immutable view of stored revisions. `resolve`
  performs no I/O and awaits nothing, so costing never blocks on discovery.
- Evaluator nodes return typed findings plus normalized usage metadata from the
  underlying `LLMPort` call.
- Chrono records estimator name, estimator version, input character count,
  spoken word count, words-per-minute setting, and predicted spoken runtime so
  its decisions remain explainable even though it does not create an
  external-call charge in the initial design.
- Immutable `pricing_snapshots` capture the pricing inputs used to compute
  Large Language Model (LLM) and Text-to-Speech (TTS) cost for a run. Each
  snapshot is identified by the SHA-256 hash of its canonical content, so an
  edited rate card becomes a new version rather than changing an existing one.
  Rates are exact integer fractions with an explicit unit, which represents 7.5
  cents per million tokens and per-character or per-minute TTS prices without
  rounding. A snapshot may also carry a verbatim helper-service document, such
  as an SLA4OAI plan. Snapshots are pinned through `run_pricing_pins` and
  referenced from cost ledger entries, and a pinned call is priced from the
  stored row, so historical pricing stays reproducible after a card is edited
  or deleted. `CostRecorder` persists a snapshot before creating its run pin or
  recording an unpinned provider call, so those foreign keys reference an
  existing row; a call with an existing pin relies on the pin's foreign key. A
  draft's pricing and billing timestamps use the captured provider call start or
  `draft.generated` event instant, not a later terminal or sweep instant, so
  delayed reclamation does not reprice it with a newer card or billing period;
  the billing period is that instant's UTC calendar month. Its selected
  immutable snapshot is embedded in the `draft.generated` payload and pinned in
  a separate transaction immediately after that event commits, so a process
  stop between the commits and later card edits or removal do not change the
  cost and a pin failure cannot roll back the committed draft usage; the
  selected snapshot is authoritative for that draft's own provider call even
  when the run already holds a pin for the same operation and month. The
  selected snapshot and event instant become durable only when the pricing
  hand-off commits: before that, recovery may replay a provisional
  snapshot-less row against the catalogue available at recovery, so a later
  card edit can still change the price. The public event response omits the
  embedded snapshot; in-process terminal writes cost an uncommitted draft from
  the session's in-memory copy and refuse the write when a committed draft
  event cannot be decoded. Before a terminal failure write is attempted while
  the session holds that in-memory draft, a `draft.generated` event preserves
  its provider response, usage, and any pricing snapshot selected before an
  interrupted event write, so an expired-lease sweep cannot reclaim the run
  without it and, when a snapshot was selected, later card changes cannot
  reprice it; a later recovery sweep costs or counts the preserved draft, and a
  snapshot-less preserved draft resolves the catalogue at its captured instant
  as above. While that usage is only in memory, the worker holds its run row
  `FOR KEY SHARE` so the sweep's `FOR UPDATE SKIP LOCKED` skips it, and
  preservation compares the claim proof with the stored claim under the row
  lock.
- `PricingEngine` computes the cost of an individual call deterministically
  from the pricing snapshot's provider, model, operation, and exact rates, plus
  the call's usage metrics and operation. The billing period is not an input:
  it lives on run pins and ledger rows, not on the snapshot.
- When quotas and overage pricing apply, `PricingEngine` relies on a
  concurrency-safe `MeteringPort` to atomically consume per-metric usage within
  the relevant billing period. This avoids parallel tasks randomly
  misattributing which calls landed "over quota".
- If evaluators are later externalized into dedicated services, the same
  findings and usage DTOs can be retained whilst adding service-specific
  discovery or billing contracts at the adapter edge.

#### Service-oriented pricing discovery

If Pedante, Bromide, Chiltern, Anthem, Caesura, Chrono, or successor services
move behind their own network boundary, the contract is:

- `GET /openapi.json` (or `/openapi.yaml`)
- `info.x-sla: <URI to SLA document>` (relative URIs permitted)
- `GET /sla/plans.yaml` (or similar), serving an SLA4OAI plan document

The runtime implements that contract through an optional bindings file named by
`PRICING_EVALUATOR_BINDINGS`. Its schema version 1 lists evaluators with a
unique name, OpenAPI URI, canonical allowed origins, plan name, priced subject,
and OpenAPI path and method. Invalid bindings fail start-up. With no bindings
file, discovery is wired but idle; setting it in a deployment without an LLM
also fails start-up. The six settings are the bindings path, refresh interval
(3,600 seconds), discovery timeout (30 seconds), maximum staleness (86,400
seconds), maximum revisions per rolling day (6), and optional private CA
bundle. The timeout must be below the refresh interval, and maximum staleness
at least the refresh interval.

One `PricingDiscoveryRefresher` runs per API process behind an injected clock,
sleeper, and random source, with injected `PricingRefreshObserver` and
`RateCardArchiver` collaborators. `mark_staleness_alarm` in
`pricing_refresh_state.py` owns the `staleness_alerted` flag and marks it for a
stale transition in `advance_binding` and for an unalerted stale binding that
passes the configured maximum staleness between attempts when a pass completes.
The pass calls `_mark_pass_alarms` while holding its pass lock, and
`_record_pass_observation` is a write-only observer that changes no schedule;
the observer owns outcome metrics, transition logs, pass health, last-success
age, staleness alarm logs, and revision-ledger metrics; the archiver owns the
per-process archive record, deferred retries, and archive failure counting.
`RefreshRuntime` and the `DiscoveryAttempt`, `RevisionLoad`, and `as_attempt`
helpers live in `pricing_refresh_runtime.py`; its optional `observer` field
replaces the default `PricingRefreshObserver` that
`PricingDiscoveryRefresher.__init__` builds from `observation`. A serialized
pass first reloads every binding's stored revisions (merging by content hash
rather than a timestamp cursor that a late commit could fall behind) through
`_load_stored_revisions`, which refreshes the private cache only and changes no
schedule, state, observer call, or metric; an explicit apply step installs the
returned revisions, publishes cached revisions when a reload is unavailable,
reports duplicate counts through the observer (marking each key reported only
on apply, so an interrupted load retries the report), and classifies a
per-binding `PricingSnapshotIntegrityError` as permanent `ledger_integrity`
without aborting other bindings. The integrity outcome is applied only when the
binding's retry schedule is due, so intervening passes neither consume strikes
nor move its `next_attempt_at`. The pass then installs an immutable view so
stored prices serve before any network call. It then discovers each due binding
concurrently inside its own timeout, records changed candidates one at a time
under the revision ledger lock, installs the updated view, and delegates
archival and observation. A successful attempt schedules the next after the
refresh interval with ±20 percent jitter. A transient failure—timeout,
connection error, HTTP 5xx or 429, or an unavailable ledger—keeps the stored
revisions, marks the binding stale, and retries from the smaller of 15 seconds
and the refresh interval, doubling up to the refresh interval with jitter. A
permanent failure refuses a binding with no stored revision at once, because
there is no old price to keep serving. A binding with a valid revision is
refused only after three consecutive permanent outcomes, retried after 60
seconds, so a brief 404 during a redeploy does not cut billing off. Refused and
warming bindings back off from 60 seconds to 15 minutes.

Revisions follow a pure protocol: the first revision carries no
`effective_from` and so applies to earlier calls, unchanged pricing content
stores nothing, and a changed revision is dated at its fetch instant. A
candidate fetched before the latest effective instant (or before an undated
first revision's retrieval instant) is stale and is not recorded; a candidate
fetched at the same effective instant is clamped one microsecond after it. An
unpinned call resolves at the instant it was captured, so a change never
reprices earlier calls; a pinned run keeps the snapshot it pinned. A refused
binding refuses only at or after its refusal instant, so instants captured
under the old contract still resolve. A publication is visible in each process
only at its next successful refresh, at most about 1.2 times the refresh
interval later, so evaluators should announce price changes ahead of that lag.

A churn breaker stops recording when at least the configured number of
revisions for a binding (six by default) become effective in a rolling 24
hours, keeps serving the last revision, and logs an error on each blocked pass.
The count is read inside the same subject-locked transaction that records the
revision, so concurrent processes recording the same subject serialize and
cannot exceed the limit. A candidate reverting to older content increments
`pricing_revision_reverted_total` through the observer, and adjacent
same-content duplicates increment `pricing_revision_duplicates_total` once per
process when the apply step reports them. Passes emit
`pricing_discovery_pass_total{outcome}`, per-binding refresh outcomes and
categories, last-success age through `ValueMetricsPort.observe_value`,
`pricing_discovery_revisions_created_total`, and
`pricing_snapshot_archive_failures_total`. Refusal errors carry the binding and
bounded category (plus the canonical origin for allow-list refusals) but no
document URI, path, query, reference, untrusted header value, document-supplied
key or value (including currency, metric, schema-colliding, and parser pointer
keys), decoder document key, document snippet, invalid port text, invalid host
spelling or scheme text, malformed redirect `Location` or URI text, or explicit
port zero. An explicit port zero is refused rather than treated as absent.
Revision-ledger storage steps also emit bounded `pricing_revision.*` spans and
matching `.latency_ms` latency observations, and a ledger timeout during
rate-card archival stops the pass and logs the count of deferred snapshots.
Logs are written on state transitions, with stale logs including the
consecutive transient retry attempt count; a binding stale beyond the
configured limit logs an error once per stale period, including when it crosses
the limit between attempts and recovers successfully before its next stale
outcome. The staleness clock resets on restart, so operators alert on missing
heartbeats and on the cluster-wide absence of successful refreshes.

The accepted SLA4OAI subset is deliberately narrow. Only the research dialect
(0.10.0) is read; draft 1.0.0 documents are refused. Only the `requests` metric
is priced, and its single limit must have `max: 0` with a whole-minor-unit
per-request overage price. Included quotas, custom pricing, non-zero flat plan
fees, costed throughput limits, other metrics, ambiguous global or plan
pricing, and globbed paths are refused before ingestion. Glob matching is an
iterative bounded-time matcher over `*`, so document path keys cannot trigger
regex backtracking. Amount conversion reduces with `math.gcd` before the
minor-unit range check, and cost-amount parsing validates only decimal scale,
leaving the rate bound to the actual overage count. The plans document is
stored verbatim in the snapshot, and provenance metadata records the configured
OpenAPI URI, the resolved plans URI before redirects, plan, path, and method.
HTTP fetching is restricted to canonical allowed origins, uses no credentials
or proxy environment, follows at most three redirects, and caps document sizes.
Origin hosts use the same IDNA policy as HTTPX, IPv4 and IPv6 literals are
canonicalized before DNS delimiter checks, built request destinations are
checked before sending, and `httpx.InvalidURL` maps to a fixed permanent origin
refusal. Strict decoding translates decimal conversion failures and excessive
YAML nesting into bounded decode failures.

At start-up and on later passes, the refresher archives every loaded rate card
into `pricing_snapshots` even when no run prices it. Content addressing makes
this idempotent across restarts, so an unused card is stored once and a restart
adds no row. The handwritten `sla4oai_plan` rate-card form is retired: a card
naming that source kind fails with an error pointing at evaluator bindings, so
plan snapshots always carry the evaluator's own document. ADR-0041 records the
full decision set and consequences.

#### Hierarchical cost ledger entries

To support per-task cost recovery end-to-end, cost accounting records two
levels:

1. Task-level roll-ups.
2. Call-level line items for each billable provider interaction (LLM vendors
   and TTS vendors), including LLM-backed evaluator nodes such as Pedante,
   Bromide, Chiltern, Anthem, and Caesura.

`CostLedgerPort` persists hierarchical entries (or a companion table) with
fields including:

- `parent_cost_entry_id` (nullable)
- `scope`: `task | provider_call | internal_estimate | fixed_allocation`
- `provider_type`: `llm | tts | internal`
- `provider_name`
- `workflow_node` (for example, `pedante`, `bromide`, `chrono`)
- `operation`: provider operation or evaluator schema name
- `pricing_snapshot_id` + optional `plan_id`
- `usage`: JSON `{metric_name: value, ...}`
- `computed_cost_minor` + `currency`
- `pricing_model`: `payg | quota_overage | subscription_allocated`
- `idempotency_key` + `retry_attempt`
- `billing_period_key` (for example, `2026-01`), required for `fixed_allocation`
  entries and recommended for all provider-call scopes

Budget enforcement operates at multiple scopes:

- **Per-user caps:** Daily or monthly limits enforced at request intake.
- **Per-episode budgets:** Maximum spend per generation run, enforced by the
  orchestration layer before expensive steps.
- **Per-organization limits:** Service-wide caps that block further execution
  once aggregate spend reaches agreed thresholds.

For billable provider calls, budget enforcement uses a reserve → commit →
release flow:

- Before calling a billable provider, compute a conservative estimate (for
  example, from prompt size), then reserve budget using an idempotency key.
- After the provider returns, price using actual usage metrics, write the cost
  ledger entry, then commit actual spend and release any unused reservation.

Idempotency keys must cover billing as well as side effects: the same
workflow-scoped idempotency key used for outbound provider calls is reused for
metering counter consumption and cost ledger insertion, preventing
double-charging on retries.

Budget checks run before LLM calls, TTS calls, and expensive Celery tasks,
routing to a budget-exceeded node that records partial results and notifies
operators. Anomaly controls include iteration caps, `max_concurrency` limits
for parallel branches, retry budgets for unstable tools, and dead-letter queues
for tasks halted on budget overruns.

#### Subscription plan pricing

Provider pricing may still include subscription or committed-spend elements
with a billing cadence (for example, monthly). For per-task recovery, the
preferred approach is to express internal evaluator chargeback entirely through
the underlying provider usage. If subscription costs are unavoidable, the
platform needs a scheduled settlement job that amortizes fixed plan cost across
tasks as synthetic `scope=fixed_allocation` entries. Each `fixed_allocation`
entry is linked to:

- `billing_period_key` (so reconciliation is repeatable and queryable)
- `plan_id` + `pricing_snapshot_id` (so allocation is explainable and
  immutable)
- A task-level parent (`parent_cost_entry_id`) for per-task chargeback, with
  idempotency keyed by `(billing_period_key, plan_id, task_id)`

### Configuration and Tunables

Agentic workflow behaviour is configurable per series profile. The 4.4.1 slice
reads the evaluator timeout and the deployment's accepted quality modes; the
remaining tunables are planned: evaluator binding in 4.4.2, refinement and
iteration caps in 4.4.3, and persisted escalation and resume in 4.4.4:

- **Maximum iteration count:** Limits regeneration cycles before escalation
  (default: 3). Planned.
- **Evaluation thresholds:** Per-evaluator pass/fail scores (for example,
  Pedante accuracy >= 0.85). Planned.
- **Aggregation policy:** How multi-evaluator results combine (all-pass,
  weighted, majority). The implemented policy is fail-closed all-must-pass;
  configurable policies are planned.
- **Checkpoint TTL:** Duration before abandoned workflows expire.
- **Parallel evaluation toggle:** Enable or disable concurrent evaluator
  execution. Planned; the implemented graph is sequential.
- **Budget caps:** Token or cost limits per user, per episode, and per
  organization, plus the behaviour when budgets are exceeded.
- **Model tiering:** Planning and execution model assignments tied to budget
  and latency targets.
- **Concurrency limits:** Maximum parallel node execution and task fan-out per
  graph run.
- **Task routing profiles:** Queue mappings for I/O-bound versus CPU-bound
  Celery workloads.

## Data Model and Storage

- `series_profiles` captures show metadata, tone attributes, default voices,
  sponsor obligations, and persisted `guardrails` JSON used for generation
  system prompts.
- `tei_headers` stores parsed TEI header payloads, including provenance and
  human-readable titles.
- `episode_templates` stores segment layouts, prompt scaffolds, music bed
  preferences, and persisted `guardrails` JSON linked to series profiles.
- `reference_documents` stores reusable source materials independently of
  ingestion jobs, including document kind (for example, style guide,
  host_profile, and guest_profile) and ownership scope.
- `reference_document_revisions` stores immutable content versions for each
  reusable reference document, including hashes and author metadata.
- `reference_document_bindings` links pinned reference revisions to a target
  context (series profile, episode template, or ingestion run), with an optional
  `effective_from_episode_id` anchor for forward-only applicability.
- `uploads` records file upload metadata, content hashes, content type, size
  limits, storage location, and idempotency keys before uploaded material is
  attached to ingestion jobs.
- `ingestion_jobs` tracks each ingestion run, including status, timestamps, and
  targeted episodes. Source-intake readiness is tracked separately from merge
  status through `intake_state`.
- `ingestion_job_sources` records pre-generation attachments for an ingestion
  job. Each row references either an `upload` or a remote `source_uri`, but not
  both.
- `idempotency_records` stores accepted retryable operation keys, body hashes,
  opaque serialized outcomes, and expiry timestamps.
- `source_documents` records ingestion-run inputs, document types, weighting
  factors, and original files in object storage.
- `episodes` holds canonical TEI, generation status, QA verdicts, and approval
  pointers.
- `qa_evaluations` records one evaluator invocation linked to a canonical
  episode and, optionally, to the generation run whose output it assessed. It
  holds the evaluator and its version, the artefact schema version and
  compliance policy version that produced the artefact, the compliance verdict,
  a summary, an optional rubric score, an optional runtime estimate, a finding
  count, evaluator metadata, and an idempotency key.
- `qa_findings` records the ordered findings belonging to one QA evaluation,
  including severity, a stable evaluator-specific code, a summary, remediation
  guidance, subject identifiers and text, a blocking flag, citations, and
  evaluator details.
- `approval_events` maintains the approval state machine history with actor and
  timestamp.
- `generation_runs` records script generation status, quality mode, skip-QA
  rationale, actor metadata, linked episode, and the TEI revision written by
  the run.
- `generation_iterations` records each generation cycle within a StateGraph run,
  including prompts, responses, evaluator scores, routing decisions, and
  timestamps.
- `cost_ledger_entries` captures per-task roll-ups plus per-call line items for
  billable provider interactions, including pinned pricing snapshot IDs,
  workflow node metadata, usage metrics, computed cost in minor units, and
  idempotency keys.
- `pricing_snapshots` stores immutable, content-addressed pricing inputs
  (surrogate identifier, canonical content hash, service kind, subject, exact
  rates with units, retrieval timestamp, and an optional verbatim source
  document) used to price LLM, TTS, and helper-service calls.
- `metering_counters` stores per-organization metric consumption keyed by
  service, billing period, and metric name to support quota and overage pricing.
- `run_pricing_pins` stores the pricing snapshot chosen for a workflow run,
  provider, model, operation, and billing period, preventing resumed generation
  runs from drifting onto a newer provider rate card.
- `budget_limits` defines per-user, per-organization, and per-series spend
  caps, including reset cadence and enforcement policies.
- `budget_usage` aggregates spend by scope and reporting window to support
  budget checks and alerting.
- `voice_personas` records speaker voice choices, including provider voice
  identifiers, managed profile references, reference-audio artefact
  identifiers, language, accent, consent evidence, and default speech controls.
- `tts_provider_capabilities` stores adapter capability descriptors by
  provider, model, version, and retrieval timestamp so routing and historical
  renders can explain which features were available.
- `pronunciation_entries` stores provider-neutral pronunciation guidance with
  scope, locale, match policy, lifecycle state, provenance, and TEI revision
  hashes.
- `pronunciation_entry_realizations` stores IPA, spelling-substitution,
  acronym-expansion, textual-note, and provider-dictionary realizations for a
  pronunciation entry.
- `speech_render_requests` records TEI-derived synthesis requests, selected
  provider capabilities, idempotency keys, pronunciation-pack hashes, and
  requested output constraints.
- `speech_render_artifacts` records generated audio artefacts, transcripts,
  timings, provider request identifiers, warnings, and billable usage.
- `workflow_checkpoints` stores serialized LangGraph state for resumable
  workflows, keyed by episode ID, workflow type (generation or synthesis), and
  checkpoint timestamp.
- `audio_feedback` captures stakeholder comments on preview segments, linked to
  synthesis graph checkpoints and driving routing decisions.
- Alembic migrations version schema changes; migrations run in CI and during
  deployments to guarantee consistency.

### Canonical content schema decisions

The canonical content schema separates TEI headers from canonical episode
records so provenance metadata can be parsed once and reused across workflow
stages. TEI headers are stored as JSONB for structured querying and retain the
raw XML payload for audit and re-emission. Canonical episodes reference TEI
headers by identifier, store the canonical TEI XML string, and track both
workflow status and approval state. Ingestion jobs capture lifecycle status,
timestamps, and the target episode. In the current implementation,
`source_documents` are ingestion-bound records that link back to a specific
ingestion job and the canonical episode they influence. Approval events record
state transitions with actor metadata and payloads for auditability. Ingestion
workflows flush pending inserts before recording dependent rows so foreign-key
relationships remain valid within a single transaction.

Reusable references will be modelled separately from ingestion inputs. A
`reference_document` will capture stable identity and scope, each
`reference_document_revision` will store immutable content with version
metadata, and `reference_document_binding` will pin a chosen revision to a
consuming context. Host and guest profiles will be represented as
series-aligned reference documents rather than episode-bound records because
hosts may skip episodes and guests may appear across multiple episodes. When
profile guidance changes mid-series, editors will add a new revision and will
create a binding with `effective_from_episode_id`; that revision will apply
from the anchor episode onwards until superseded. Ingestion workflows will
resolve these bindings and will snapshot selected revisions into ingestion-bound
`source_documents`, preserving reproducible TEI provenance while allowing
independent document reuse across jobs.

TEI header payloads include an `episodic_provenance` extension with
`source_priorities`, `ingestion_timestamp`, `reviewer_identities`, and a
`capture_context`. This metadata is generated in the domain layer and then
persisted through repository adapters, so script-generation workflows can reuse
the same provenance contract when implemented.

The diagram below summarizes the canonical content tables and their
relationships.

For screen readers: the following entity-relationship diagram shows uploads,
ingestion jobs, source attachments, source provenance, and idempotency records.

```mermaid
erDiagram
  UPLOADS {
    uuid id
    string owner_principal_id
    string content_type
    string content_hash
    string storage_key
    string state
  }

  INGESTION_JOBS {
    uuid id
    uuid series_profile_id
    uuid target_episode_id
    string status
    string intake_state
  }

  INGESTION_JOB_SOURCES {
    uuid id
    uuid ingestion_job_id
    uuid upload_id
    string source_uri
    string attachment_kind
    string source_type
  }

  SOURCE_DOCUMENTS {
    uuid id
    uuid ingestion_job_id
    uuid episode_id
    string document_type
  }

  IDEMPOTENCY_RECORDS {
    uuid id
    string principal_id
    string operation
    string idempotency_key
    string body_hash
    string state
    bytes serialised_outcome
  }

  INGESTION_JOBS ||--o{ INGESTION_JOB_SOURCES : queues
  UPLOADS ||--o{ INGESTION_JOB_SOURCES : attaches
  INGESTION_JOBS ||--o{ SOURCE_DOCUMENTS : produces
```

_Figure 18: Source-intake tables and their relationship to post-merge
provenance._

```mermaid
erDiagram
    SERIES_PROFILES ||--o{ EPISODES : has
    SERIES_PROFILES ||--o{ INGESTION_JOBS : runs
    TEI_HEADERS ||--|| EPISODES : anchors
    INGESTION_JOBS ||--o{ SOURCE_DOCUMENTS : imports
    EPISODES ||--o{ SOURCE_DOCUMENTS : influences
    EPISODES ||--o{ APPROVAL_EVENTS : records
```

_Figure 3: Canonical content schema relationships._

The diagram below details the series profile, episode template, and immutable
revision-history tables used by the current profile-template management flows.

```mermaid
erDiagram
    SERIES_PROFILES {
        uuid id PK
        string slug
        string title
        text description
        jsonb configuration
        jsonb guardrails
        timestamptz created_at
        timestamptz updated_at
    }

    EPISODE_TEMPLATES {
        uuid id PK
        uuid series_profile_id FK
        string slug
        string title
        text description
        jsonb structure
        jsonb guardrails
        timestamptz created_at
        timestamptz updated_at
    }

    SERIES_PROFILE_HISTORY {
        uuid id PK
        uuid series_profile_id FK
        int revision
        string actor
        text note
        jsonb snapshot
        timestamptz created_at
    }

    EPISODE_TEMPLATE_HISTORY {
        uuid id PK
        uuid episode_template_id FK
        int revision
        string actor
        text note
        jsonb snapshot
        timestamptz created_at
    }

    SERIES_PROFILES ||--o{ EPISODE_TEMPLATES : has_templates
    SERIES_PROFILES ||--o{ SERIES_PROFILE_HISTORY : has_profile_history
    EPISODE_TEMPLATES ||--o{ EPISODE_TEMPLATE_HISTORY : has_template_history
```

_Figure 4: Series profile, episode template, and history-table relationships._

### Reusable reference-document model

The diagram below extends the canonical schema with reusable reference-document
tables that are now implemented in canonical ports and storage repositories.
Host and guest profiles are represented as series-aligned `REFERENCE_DOCUMENTS`
kinds, while `effective_from_episode_id` supports revision applicability from a
specific episode onwards.

```mermaid
erDiagram
    SERIES_PROFILES {
        uuid id
        string title
        string ownership_scope
    }

    EPISODES {
        uuid id
        uuid series_profile_id
        string title
    }

    EPISODE_TEMPLATES {
        uuid id
        uuid series_profile_id
        string name
    }

    REFERENCE_DOCUMENTS {
        uuid id
        uuid owner_series_profile_id
        string kind
        string lifecycle_state
        jsonb metadata
    }

    REFERENCE_DOCUMENT_REVISIONS {
        uuid id
        uuid reference_document_id
        string content_hash
        string author
        string change_note
        timestamptz created_at
    }

    REFERENCE_DOCUMENT_BINDINGS {
        uuid id
        uuid reference_document_revision_id
        uuid series_profile_id
        uuid episode_template_id
        uuid ingestion_job_id
        uuid effective_from_episode_id
        string target_kind
    }

    INGESTION_JOBS {
        uuid id
        uuid target_episode_id
        timestamptz started_at
        timestamptz completed_at
        string status
    }

    SOURCE_DOCUMENTS {
        uuid id
        uuid ingestion_job_id
        uuid reference_document_revision_id
        string document_type
        float weighting_factor
        string object_storage_key
    }

    SERIES_PROFILES ||--o{ EPISODES : has
    SERIES_PROFILES ||--o{ EPISODE_TEMPLATES : defines
    SERIES_PROFILES ||--o{ REFERENCE_DOCUMENTS : owns

    REFERENCE_DOCUMENTS ||--o{ REFERENCE_DOCUMENT_REVISIONS : versions
    REFERENCE_DOCUMENT_REVISIONS ||--o{ REFERENCE_DOCUMENT_BINDINGS : pins

    SERIES_PROFILES ||--o{ REFERENCE_DOCUMENT_BINDINGS : context
    EPISODE_TEMPLATES ||--o{ REFERENCE_DOCUMENT_BINDINGS : context
    INGESTION_JOBS ||--o{ REFERENCE_DOCUMENT_BINDINGS : context
    EPISODES ||--o{ REFERENCE_DOCUMENT_BINDINGS : effective_from

    INGESTION_JOBS ||--o{ SOURCE_DOCUMENTS : records
    REFERENCE_DOCUMENT_REVISIONS ||--o{ SOURCE_DOCUMENTS : snapshot
```

_Figure 5: Approved reusable reference material and profile schema._

### Reference-document glossary

- `ReferenceDocument`:
  Stable reusable document identity scoped to an owning series profile. The
  entity tracks document kind (`style_guide`, `host_profile`, `guest_profile`,
  or `research_brief`), lifecycle state, and metadata.
- `ReferenceDocumentRevision`:
  Immutable content snapshot for a `ReferenceDocument`. Each revision stores
  structured content, a content hash, optional author metadata, and optional
  change notes.
- `ReferenceBinding`:
  Pinned association between a `ReferenceDocumentRevision` and exactly one
  consuming target context (`series_profile`, `episode_template`, or
  `ingestion_job`). Series-profile bindings may also set
  `effective_from_episode_id` for forward-only applicability.

### Reusable reference repository contract acceptance criteria

The reusable reference repository layer is accepted when all criteria below are
met:

- Domain entities (`ReferenceDocument`, `ReferenceDocumentRevision`,
  `ReferenceBinding`) are represented as immutable canonical dataclasses.
- Port contracts expose repository operations for create/read/list over all
  three entities, independent of ingestion-job ownership.
- Storage adapters enforce target invariants:
  exactly one binding target identifier is populated and matches `target_kind`.
- Storage adapters support series-aligned host and guest profile documents.
- Integration tests cover round-trip persistence and target-specific binding
  retrieval semantics for series profile, episode template, and ingestion-job
  targets.

### Reusable reference API contract acceptance criteria

The reusable reference API contract is accepted when item 2.2.7 is implemented
and all criteria below are met:

- Public endpoints provide create/get/list/update operations for
  `ReferenceDocument`.
- Revision workflows support create/list/get for `ReferenceDocumentRevision`,
  preserving immutable revision history.
- Binding workflows support create/list/get for `ReferenceBinding` with
  optimistic-lock-safe behaviour where required by endpoint contracts.
- API responses expose binding target context, pinned revision identifiers, and
  `effective_from_episode_id` when present.
- Contract tests verify optimistic-lock conflict behaviour, history retrieval,
  and host/guest profile access for series-aligned documents.

### Repository and unit-of-work implementation

The canonical persistence layer follows the hexagonal architecture by defining
Protocol-based port interfaces in `episodic/canonical/ports.py` and
implementing them as async SQLAlchemy adapters in
`episodic/canonical/storage/`. Twelve repository protocols
(`SeriesProfileRepository`, `TeiHeaderRepository`, `EpisodeRepository`,
`IngestionJobRepository`, `SourceDocumentRepository`, `ApprovalEventRepository`,
`EpisodeTemplateRepository`, `SeriesProfileHistoryRepository`,
`EpisodeTemplateHistoryRepository`, `ReferenceDocumentRepository`,
`ReferenceDocumentRevisionRepository`, and `ReferenceBindingRepository`) define
the persistence contract, and `CanonicalUnitOfWork` aggregates them behind a
transactional boundary with `commit()`, `flush()`, and `rollback()` methods.

The `SqlAlchemyUnitOfWork` adapter creates a fresh `AsyncSession` on entry,
instantiates all repositories bound to that session, and rolls back
automatically when the context manager exits with an unhandled exception.
Repositories translate between frozen domain dataclasses and SQLAlchemy ORM
records via dedicated mapper functions in
`episodic/canonical/storage/mappers.py`, keeping the domain layer free of
persistence imports. Canonical and cost-accounting ORM records share the
declarative base in `episodic.sqlalchemy_base.Base`; feature-owned model
modules register their tables in its metadata for Alembic and schema checks.

`UnitOfWorkRuntime` groups the optional metrics sink, monotonic clock, tracer,
and generation-run storage runtime forwarded to adapters created by the unit of
work. `OpenAICompatibleLLMRuntime` groups the provider adapter's tracing,
metrics, and clock collaborators. The API composition root supplies the same
production metrics and tracer instances through both bundles, keeping storage
and provider-call observations on the shared sinks.

`SourceDocumentRepository` in current code is intentionally ingestion-scoped.
Its contract exposes `add(document)` and `list_for_job(job_id)`, and
`SourceDocument` entities include `ingestion_job_id`. This supports one-shot
ingestion provenance, but not a standalone reusable reference library.

`EpisodeTemplateRepository` is implemented with immutable
`episode_template_history` revisions for auditability and optimistic locking.
Reusable reference repositories are implemented through dedicated adapters for
`ReferenceDocument`, `ReferenceDocumentRevision`, and `ReferenceBinding`,
including target-kind enforcement and `effective_from_episode_id` applicability
rules.

#### Proposed keyset reads

Under [ADR 037](adrs/adr-0037-async-keyset-adapter.md), only the outbound
SQLAlchemy adapter imports `sqlakeyset`. Within one read unit of work, build a
single-row-per-entity select with the existing ownership, parent and optional
filter predicates before seeking on ascending `(created_at, id)`. Call
`sqlakeyset.asyncio.select_page` with typed markers on the existing async
session under `no_autoflush`. Map rows back to domain values before closing it.
Never load a broad page and discard unauthorized rows.

Use the extra row for the requested direction and a scoped existence probe
across the opposite edge for non-empty continuation pages. Do not infer a
reverse match from the incoming token. Use the same PostgreSQL repeatable read
transaction for both statements and access checks. Close it before responding.
There is no transaction spanning requests and no count query in cursor mode.

In later Alembic migrations provide B-tree indexes on `generation_runs` with
prefixes `(episode_id, actor)` and `(episode_id, actor, status)`, each ending in
`(created_at, id)`. For `ingestion_jobs`, start with `owner_principal_id`,
then each supported combination of equality columns (neither,
`series_profile_id`, `intake_state`, or both in that order), then the same seek
pair. A gap before the pair breaks ordered scans. Reuse equivalent indexes,
verify reverse scans, measure storage and write costs and test downgrades.
Match ORM metadata to migrations before enabling each route. The existing
series/state/time index alone lacks owner and ID. Stage by route under
[ADR 039](adrs/adr-0039-cursor-rollout.md).

### Authorization and adapter failure observability

The API composition root constructs an `AuthorizationObserver` from the central
logging handle and shared `MetricsPort`, then injects its
`AuthorizationObservabilityPort` into `AuthorizationMiddleware`. The middleware
owns HTTP authorization outcomes: denial decisions return `401` or `403`, while
an adapter exception returns `503 service_unavailable` in the standard error
envelope. The observer owns the bounded log labels, failure metric, and
best-effort sink fallback. Its scope is this authorization boundary; it is not
a general-purpose logging or metrics adapter.

The observer records adapter failures in `authorization_adapter_failure_total`
with one bounded `category` label. Known categories cover assertion, attribute,
index, key, operating-system, runtime, type, and value errors; other exceptions
use `unknown_error`. Known sink failures trigger a fixed warning or the marker
`Authorization warning sink failed; request details omitted.` on standard
error. The middleware contains any ordinary exception that escapes the built-in
or an injected observer and attempts the same marker, so observability failures
do not replace the canonical HTTP response. The marker contains no request data
or exception details. The stderr fallback is best-effort: an unavailable or
unwritable stream can lose the marker. Keep this handling in the authorization
boundary; shared logging helpers retain their normal exception-propagation
behaviour for other callers.

The warning log includes the fixed category, an allow-listed method, and an
allow-listed resource root. For `unknown_error`, it also includes a
12-character SHA-256 prefix of the exception type's module and qualified name;
the raw type name is not logged. The log omits exception text, traceback
details, raw paths, and credentials because adapter context can contain the raw
`Authorization` header. The metric label remains the fixed category, so the
diagnostic identifier does not increase metric cardinality.

### Profile/template REST (Representational State Transfer) API (Application Programming Interface) specification

The profile/template API (Application Programming Interface) is exposed through
Falcon ASGI (Asynchronous Server Gateway Interface) adapters in
`episodic/api/routes.py` and `episodic/api/resources/`.

- `POST /series-profiles` creates a profile and revision `1`.
- `GET /series-profiles` lists profiles with current revision values.
- `GET /series-profiles/{profile_id}` returns one profile plus revision.
- `PATCH /series-profiles/{profile_id}` updates profile data; requires
  `expected_revision` and returns `409 Conflict` on mismatch.
- `GET /series-profiles/{profile_id}/history` returns append-only revision
  history (`revision`, `actor`, `note`, `snapshot`, `created_at`).
- `GET /series-profiles/{profile_id}/brief` returns a structured brief with the
  selected series profile, associated episode template payload(s), and reusable
  reference-document payloads resolved from series/template bindings. Optional
  query parameters `template_id` and `episode_id` narrow the template context
  and apply `effective_from_episode_id` precedence for series-level reference
  bindings.
- `GET /series-profiles/{profile_id}/resolved-bindings` returns the resolved
  series/template reference-binding set for a required `episode_id` and an
  optional `template_id`, exposing the binding, document, and revision payloads
  without the rest of the structured brief.
- `POST /episode-templates` creates a template and revision `1`.
- `GET /episode-templates` lists templates, optionally filtered by
  `series_profile_id`.
- `GET /episode-templates/{template_id}` returns one template plus revision.
- `PATCH /episode-templates/{template_id}` updates template data; requires
  `expected_revision` and returns `409 Conflict` on mismatch.
- `GET /episode-templates/{template_id}/history` returns append-only revision
  history (`revision`, `actor`, `note`, `snapshot`, `created_at`).

### Reusable reference REST API specification

The reusable reference API (Application Programming Interface) is exposed
through Falcon ASGI (Asynchronous Server Gateway Interface) adapters in
`episodic/api/routes.py` and `episodic/api/resources/`.

- `POST /v1/series-profiles/{profile_id}/reference-documents` creates one
  reusable `ReferenceDocument` for the owning series profile.
- `GET /v1/series-profiles/{profile_id}/reference-documents` lists reusable
  documents for that series profile. Optional `kind` filter supports
  `style_guide`, `host_profile`, `guest_profile`, and `research_brief`.
- `GET /v1/series-profiles/{profile_id}/reference-documents/{document_id}`
  fetches one reusable reference document when ownership is series-aligned.
- `PATCH /v1/series-profiles/{profile_id}/reference-documents/{document_id}`
  updates lifecycle state and metadata with optimistic locking; requires
  `expected_lock_version` and returns `409 Conflict` on stale versions.
- `POST /v1/series-profiles/{profile_id}/reference-documents/{document_id}/revisions`
  creates one immutable `ReferenceDocumentRevision`.
- `GET /v1/series-profiles/{profile_id}/reference-documents/{document_id}/revisions`
  returns immutable change history for one document.
- `GET /v1/reference-document-revisions/{revision_id}` fetches one immutable
  revision. Optional query parameter `owner_series_profile_id` enforces
  series-scoped access for clients that need explicit owner checks.
- `POST /v1/reference-bindings` creates one `ReferenceBinding` for a target
  context (`series_profile`, `episode_template`, or `ingestion_job`).
- `GET /v1/reference-bindings` lists bindings for one target context using
  required query parameters `target_kind` and `target_id`.
- `GET /v1/reference-bindings/{binding_id}` fetches one binding by identifier.
- Ingestion workflows snapshot the resolved binding set into
  `source_documents`, linking each provenance record to the consumed
  `reference_document_revision_id`.

Pagination contract for list endpoints:

- Query parameters: `limit` and `offset`.
- Defaults: `limit=20`, `offset=0`.
- Bounds: `1 <= limit <= 100` and `offset >= 0`.
- Response envelope:
  `{ "items": […], "limit": <int>, "offset": <int>, "total": <int> }`.

Error contract:

- Error envelope:
  `{ "code": "<machine-readable>", "message": "<human>", "details": {…} }`.
- `400 Bad Request` for malformed payloads, invalid UUID/query formats, or
  invalid pagination bounds.
- `404 Not Found` for unknown entities and cross-series access paths that fail
  series-aligned ownership checks.
- `409 Conflict` for optimistic-lock mismatches and duplicate revision/binding
  writes that violate persistence constraints.

### API logging

Shared Falcon envelope construction and serialization live in
`episodic/api/error_envelopes.py`; `episodic/api/errors.py` maps domain
exceptions onto that contract.

For an unmapped domain exception, each API error mapper returns the generic
HTTP 500 error with detached diagnostic metadata attached privately to the
Falcon error. The shared Falcon error serializer emits that diagnostic through
`ApiDependencies.unmapped_error_emitter`; `create_app` binds the production
`episodic.logging.log_error` callback there when none is injected. Query
handlers and REST resource methods neither receive the logging port nor emit
logs. The serializer is the explicit error boundary for all API routes.

The diagnostic contains detached `exc_info` with a synthetic redacted exception
and no live traceback. Sanitized source-frame metadata records the filename,
function, and line without retaining frames or locals. The profile-template
mapper includes the exception type, known error code, and UUID entity ID;
unrecognized code or identifier values are redacted. The reference mapper
includes its context and exception type; the source-intake mapper includes only
the exception type. These diagnostics omit the original exception message and
chained causes because they may contain credentials. The serializer returns a
generic client message for unmapped HTTP 500 errors. Mapped 400, 404, and 409
outcomes produce no error log. REST resource modules add no per-handler logs.

Request-level correlation is implemented across the HTTP, task, and outbound
provider boundaries. `CorrelationIDMiddlewareASGI` runs before authorization in
the Falcon composition root, so every request selects one request correlation
identifier that appears on the response header, in every log record emitted
during the request as the `request_correlation_id` structured field, on
Celery-published task messages, and on outbound provider requests. The request
identifier is distinct from the domain `correlation_id` used by orchestration
events; see [ADR-035](adrs/adr-0035-request-correlation-propagation.md) for the
trusted source model, the identifier contract, and the configuration variables.

ADR 009 and `docs/episodic-tui-api-design.md` remain the source of truth for
tokens, idempotency keys, retry headers, and full role-based access control.

Integration tests run against an in-process PostgreSQL instance provided by
py-pglite, with Alembic migrations applied before each test function. The test
suite validates round-trip persistence for every repository, unit-of-work
rollback semantics (both explicit and exception-triggered), database-level
constraint enforcement (unique slugs, foreign-key integrity, weight CHECK
constraints), and empty-result paths. Behavioural tests written with pytest-bdd
exercise the same semantics from a scenario-driven perspective.

### Multi-source ingestion service implementation

The multi-source ingestion service composes a higher-level orchestrator (
`ingest_multi_source`) around the existing `ingest_sources` persistence
function. Three Protocol-based port interfaces define the pipeline extension
points:

- `SourceNormalizer` converts heterogeneous raw sources (transcripts, briefs,
  Really Simple Syndication (RSS) feeds, press releases, and research notes)
  into normalized TEI fragments with quality, freshness, and reliability scores.
- `WeightingStrategy` computes a final weight for each normalized source using
  a weighted average of the three scores, with coefficients configurable per
  series via the `SeriesProfile.configuration` dictionary. Default coefficients
  are quality=0.5, freshness=0.3, reliability=0.2. Results are clamped to [0,
  1].
- `ConflictResolver` resolves conflicts between weighted sources. The
  reference implementation selects the highest-weighted source as the canonical
  content; all other sources are recorded as rejected with weights preserved
  for audit.

The orchestrator runs the pipeline in sequence: normalize, weight, resolve,
then delegates persistence to `ingest_sources`. All submitted sources are
persisted as `SourceDocument` entities regardless of whether they were
preferred or rejected during conflict resolution. This ensures rejected content
is retained for audit as specified in the system design.

Normalization fan-out now uses metadata-aware asyncio task creation through
`episodic/asyncio_tasks.py`. Tasks are created with explicit names and optional
metadata (`operation_name`, `correlation_id`, `priority_hint`) that is
forwarded to custom loop task factories when present. This keeps business logic
independent of event-loop internals while enabling centralized diagnostics for
concurrent ingestion flows. Rejected task-creation kwargs are reported through
one structured ERROR record and one increment of the bounded
`episodic.task_validation.failures` counter, so deployments can distinguish
unsupported kwargs, unsupported metadata keys, and invalid metadata field types
without reproducing the request. The counter reaches a real sink only when the
ingestion host supplies a metrics-enabled task creator through
`build_task_creator(metrics)`; the default creator uses a no-op metrics sink,
while validation logging follows the host's logging configuration. Explicit
handler or logger filtering can suppress the ERROR record, and a creator built
from `configure_structured_observability` records the counter only at levels
that admit INFO telemetry.

The public HTTP boundary now fulfils the request-correlation contract. The
Falcon ASGI composition root installs `falcon-correlate`'s
`CorrelationIDMiddlewareASGI` before authorization, so each request either
accepts a trusted incoming correlation header or generates a new UUIDv7
identifier. The active identifier is echoed on responses, available through
`req.context.correlation_id` and the ambient context variable, copied into
Celery publish and worker contexts, inherited by launched generation runs, and
injected into owned `httpx.AsyncClient` traffic including the OpenAI-compatible
LLM adapter. Runtime configuration covers the header name, trusted ingress
source ranges, incoming-ID validation, and response-header echoing. The trusted
source range is the ingress or proxy peer range, not the end client; see
[ADR-035](adrs/adr-0035-request-correlation-propagation.md).

During persistence, `ingest_sources` enriches the TEI header payload with
provenance automatically. Source priorities are derived from final source
weights (descending, preserving source input order on equal weights), ingestion
timestamps are stored as UTC ISO-8601 strings, and reviewer identities are
taken from the request actor metadata.

Reference adapters in `episodic/canonical/adapters/` implement the three ports
with sensible defaults, suitable for testing and initial deployments.
Production adapters for specific source formats (RSS parsing, document
extraction) can replace the reference adapters without modifying the
orchestrator.

### Core Entity Model

The core entity model summarizes the primary data domains that anchor series,
episode, and asset management.

```mermaid
erDiagram
    USERS {
        id uuid PK
        email string
        username string
        profile jsonb
        created_at timestamp
        updated_at timestamp
        is_active boolean
    }
    SERIES_PROFILES {
        id uuid PK
        user_id uuid FK
        title string
        configuration jsonb
        cast_profiles jsonb
        created_at timestamp
        updated_at timestamp
    }
    EPISODES {
        id uuid PK
        series_profile_id uuid FK
        user_id uuid FK
        title string
        content jsonb
        status string
        metadata jsonb
        created_at timestamp
        updated_at timestamp
    }
    EPISODE_VERSIONS {
        episode_id uuid FK
        transaction_id integer FK
        end_transaction_id integer
        operation_type integer
        content jsonb
        created_at timestamp
    }
    AUDIO_ASSETS {
        id uuid PK
        episode_id uuid FK
        asset_type string
        file_path string
        metadata jsonb
        created_at timestamp
    }
    QUALITY_REPORTS {
    }
    CAST_PROFILES {
    }
    VOICE_PROFILES {
    }
    GENERATION_TASKS {
    }
    USERS ||--o{ SERIES_PROFILES : creates
    USERS ||--o{ EPISODES : owns
    SERIES_PROFILES ||--o{ EPISODES : contains
    EPISODES ||--o{ EPISODE_VERSIONS : versioned_by
    EPISODES ||--o{ AUDIO_ASSETS : generates
    EPISODES ||--o{ QUALITY_REPORTS : analysed_by
    SERIES_PROFILES ||--o{ CAST_PROFILES : defines
    CAST_PROFILES ||--o{ VOICE_PROFILES : uses
    EPISODES ||--o{ GENERATION_TASKS : processes
```

The following indexes support performant queries for agentic workflow tables:

- `workflow_checkpoints(episode_id, workflow_type)` enables fast checkpoint
  retrieval during graph resumption.
- `generation_iterations(episode_id, run_id)` supports iteration history queries
  and debugging of refinement cycles.
- `audio_feedback(checkpoint_id)` accelerates feedback lookup when routing
  synthesis graph decisions.

These indexes are created in Alembic migrations alongside table definitions.

The following entity-relationship diagram illustrates the agentic workflow
tables and their relationships to the core episode model:

```mermaid
erDiagram
    SERIES_PROFILES {
        uuid id
        text title
        text tone_attributes
        text default_voices
        jsonb agentic_config
    }

    EPISODES {
        uuid id
        uuid series_profile_id
        text title
        text status
        timestamp created_at
    }

    GENERATION_ITERATIONS {
        uuid id
        uuid episode_id
        uuid run_id
        int iteration_index
        jsonb prompts
        jsonb responses
        jsonb evaluator_scores
        jsonb routing_decision
        timestamp created_at
    }

    WORKFLOW_CHECKPOINTS {
        uuid id
        uuid episode_id
        text workflow_type
        uuid run_id
        timestamp checkpoint_timestamp
        jsonb state_blob
        timestamp ttl_expires_at
    }

    AUDIO_FEEDBACK {
        uuid id
        uuid episode_id
        uuid checkpoint_id
        text segment_id
        uuid author_id
        text feedback_type
        text comment
        jsonb routing_hint
        timestamp created_at
    }

    APPROVAL_EVENTS {
        uuid id
        uuid episode_id
        uuid actor_id
        text action
        jsonb payload
        timestamp created_at
    }

    SERIES_PROFILES ||--o{ EPISODES : has
    EPISODES ||--o{ GENERATION_ITERATIONS : has
    EPISODES ||--o{ WORKFLOW_CHECKPOINTS : has
    EPISODES ||--o{ AUDIO_FEEDBACK : has
    EPISODES ||--o{ APPROVAL_EVENTS : has

    WORKFLOW_CHECKPOINTS ||--o{ AUDIO_FEEDBACK : contextualises
```

## Episode State Lifecycle

Episodes progress through defined states from draft creation to publication.
The state diagram below captures the primary transitions used by the approval
and production workflows.

```mermaid
stateDiagram-v2
    Archived --> Archived
    AudioGeneration --> Failed
    AudioGeneration --> PostProcessing
    Draft --> Archived
    Draft --> InProgress
    EditorialReview --> AudioGeneration
    EditorialReview --> OnHold
    EditorialReview --> QualityReview
    Failed --> Archived
    Failed --> Draft
    InProgress --> Draft
    InProgress --> Failed
    InProgress --> QualityReview
    OnHold --> Archived
    OnHold --> EditorialReview
    PostProcessing --> AudioGeneration
    PostProcessing --> ReadyToPublish
    Published --> Archived
    Published --> Updated
    QualityReview --> EditorialReview
    QualityReview --> InProgress
    QualityReview --> Rejected
    ReadyToPublish --> Draft
    ReadyToPublish --> Published
    ReadyToPublish --> Scheduled
    Rejected --> Archived
    Rejected --> Draft
    Scheduled --> Published
    Scheduled --> ReadyToPublish
    Updated --> Published
    [*] --> Draft
```

## Core Workflows

### Multi-source Ingestion and Prioritization

1. Producer submits new sources through the API or scheduled connectors.
2. Ingestion service classifies documents, computes freshness and reliability
   scores, and applies weighting heuristics defined per series.
3. Conflicts resolve using the weighting matrix; rejected content is retained
   for audit.
4. Normalized TEI fragments merge into the canonical episode; provenance is
   logged and downstream events trigger generation.

### Episode Generation and Enrichment

1. Orchestrator initializes a LangGraph StateGraph, loading the latest series
   profile, episode template, uploaded source context, and presenter reference
   bindings to derive prompt scaffolds.
2. `LLMPort` adapters invoke selected models, respecting token budgets and retry
   policies; the graph captures generated content in state.
3. The graph checks the requested quality mode. `draft_without_qa` runs skip
   evaluator nodes, record the bypass actor and rationale, and persist draft
   TEI with QA status set to skipped.
4. For QA-gated runs, the implemented slice runs the configured evaluators one
   at a time under a per-evaluator timeout and aggregates "all must pass".
   Roadmap item `4.4.2` binds Pedante, Bromide, Chiltern, Anthem and Caesura as
   graph nodes, with Chrono supplying runtime estimates and structured
   findings; parallel execution is part of that item.
5. Conditional edges route based on aggregated evaluation scores. The
   implemented slice in `4.4.1` persists a passing draft or escalates a
   non-passing one; the routing below is planned:
   - Passing scores advance content to the approval checkpoint, owned by
     roadmap item `4.2.1` (planned).
   - Failing scores trigger refinement, owned by roadmap item `4.4.3`: the
     graph constructs targeted prompts from QA findings and re-enters
     generation (planned).
   - Repeated failures escalate to human review with accumulated context
     (planned; `4.4.1` escalates immediately on a non-passing verdict).
6. Generated artefacts persist alongside confidence scores, iteration counts,
   and content hashes.
7. Human-in-the-loop checkpoints pause the graph for editorial review; editors
   may approve, request changes, or override evaluation decisions.
8. Editors receive drafts in the console or CLI for optional redlines; approved
   content proceeds to audio synthesis.

### QA, Compliance, and Approvals

1. QA evaluation occurs as an integrated phase of the generation StateGraph
   rather than a separate downstream step.
2. Pedante, Bromide, Chiltern, Anthem, and Caesura analyse drafts within the
   graph, producing structured findings with severity levels and remediation
   suggestions. The implemented 4.4.1 slice exposes the evaluator port and
   aggregates their verdicts; binding each evaluator is roadmap item 4.4.2.
3. Anthem runs vocabulary, forbidden-topic, tone, and sponsor-requirement
   checks as a concurrent graph node, whilst Chrono contributes runtime
   estimates used by pacing-sensitive checks. Concurrent execution is planned
   for roadmap item 4.4.2; the implemented graph evaluates sequentially.
4. Aggregated results drive conditional routing: passing content proceeds to
   approval checkpoints, failing content re-enters generation with targeted
   remediation prompts. The 4.4.1 slice implements the fail-closed verdict and
   the persist-or-escalate terminals; re-entry routing is planned for roadmap
   item 4.4.3, and approval routing for roadmap item 4.2.1.
5. Repeated failures (exceeding configured iteration limits) create escalation
   tasks for human intervention, preserving the full iteration history for
   context. Iteration limits are planned for roadmap item 4.4.3; the current
   slice escalates on the first non-passing aggregate, and 4.4.4 adds the
   persisted escalation and resume point.
6. Content passing QA transitions into the approval state machine; reviewers
   complete approvals within SLA windows.
7. Every evaluation, routing decision, and approval emits audit events,
   providing full traceability of the content journey. Audit events include:
   - **Node transition events:** Each graph state transition (e.g., Generate →
     Evaluate, Route → Refine) records node name, timestamp, actor (system or
     user), and outcome.
   - **Evaluation payloads:** Pedante factuality scores, Bromide trope
     findings, Chiltern pronunciation warnings, Anthem brand results, Caesura
     false-ending findings, and Chrono runtime estimates persist as structured
     JSON alongside the event.
   - **Routing decision rationale:** The applied decision logic (e.g., "Pass:
     all evaluators >= threshold" or "Fail: Pedante 0.72 < 0.85, iteration
     2/3") accompanies each routing event for transparency.
   Audit events persist to `approval_events` and link to
   `generation_iterations` for unified query access.

### Audio Synthesis and Distribution

1. Approved scripts initialize an Audio Synthesis StateGraph, which prepares
   timelines and selects voice personas from series profile configuration.
2. `TTSPort` synthesizes narration segments with configured resilience policies;
   the graph tracks segment completion in state.
3. Music supervisor rules choose background beds and stings based on template
   cues; stems assemble into the mixing timeline.
4. The mixer combines narration and stems, runs loudness normalization, and
   produces a low-bitrate preview.
5. The graph pauses at a feedback checkpoint, publishing the preview via signed
   URLs for audio engineer and producer review.
6. Stakeholders provide feedback through the console or CLI; the graph routes
   based on feedback type:
   - Approved previews proceed to mastering.
   - Segment-level issues (pronunciation, pacing) trigger partial regeneration
     of specific segments.
   - Fundamental issues (voice selection, music bed) trigger full regeneration
     with updated parameters.
7. Mastering produces final audio with embedded chapter markers and metadata.
8. Masters replicate to CDN and RSS integrations; the graph completes and
   persists final state.

### Change Management and Migrations

1. Schema updates originate as Alembic migrations committed with code changes.
2. CI validates migrations against an ephemeral Postgres instance.
3. Deployments apply migrations through GitOps jobs with automated rollback if
   checks fail.

Schema drift detection runs in Continuous Integration (CI) via
`make check-migrations`. The check starts an ephemeral PostgreSQL instance
using py-pglite, applies all Alembic migrations to it, and then calls
`alembic.autogenerate.compare_metadata()` to compare the migrated database
state against the current Object-Relational Mapping (ORM) model metadata (
`Base.metadata`). If the comparison finds differences, the check exits non-zero
and the pull request is blocked. This approach was chosen over the
`alembic check` Command-Line Interface (CLI) because it reuses the existing
py-pglite test infrastructure, is fully testable in isolation, and gives
explicit control over false-positive filtering.

## Operational Considerations

- **Infrastructure:** DigitalOcean Kubernetes Service (DOKS) clusters span
  sandbox, staging, and production; supporting services include Postgres,
  Valkey (Redis-compatible), messaging, and object storage. OpenTofu codifies
  provisioning; see `docs/infrastructure-design.md`.
- **Deployment:** GitOps (FluxCD) manages environment parity and progressive
  delivery, with secrets encrypted via SOPS + age and synced from Vault.
- **Observability:** Metrics power SLO dashboards; tracing correlates ingestion
  to audio rendering; alerting integrates with Slack and PagerDuty.
- **Resilience:** Services use idempotent operations, retries with backoff, and
  dead-letter queues for failed messages; disaster recovery rehearsals validate
  backups and restore paths.

## Roadmap Alignment

- Phase 0 establishes the infrastructure blueprint described in Operational
  Considerations.
- Phase 1 implements the canonical content platform, ingestion service, and
  series/template storage plus reusable reference-document storage defined
  above.
- Phase 2 delivers the content generation orchestrator with LangGraph-based
  agentic workflows, suspend-and-resume execution patterns, hybrid inference,
  and cost accounting instrumentation alongside integrated QA and brand
  compliance automation.
- Phase 3 realizes the audio synthesis pipeline with preview-feedback-
  regeneration cycles, including music integration and checkpoint-enabled
  stakeholder review.
- Phase 4 activates the client experience layer and editorial approval service,
  exposing graph checkpoints through API and console interfaces.
- Phase 5 rounds out security, compliance, and operational automation in line
  with the specified controls, including budget enforcement and cost
  observability.
