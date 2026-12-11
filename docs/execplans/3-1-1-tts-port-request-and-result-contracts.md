# Define the `TTSPort` request and result contracts (3.1.1)

This ExecPlan (execution plan) is a living document. The sections `Constraints`,
`Tolerances`, `Risks`, `Progress`, `Surprises & discoveries`, `Decision log`,
`Outcomes & retrospective`, `Conformance basis`, and `Verification plan` must
be kept up to date as work proceeds.

Status: DRAFT (awaiting expert design review and user approval)

Branch: `3-1-1-tts-port-request-and-result-contracts`

Roadmap item: `3.1.1` in `docs/roadmap.md`.

## Purpose / big picture

Episodic turns source documents into scripted podcast episodes. The script is
stored as Text Encoding Initiative (TEI) P5 XML, the canonical record of what
each speaker says. Phase 3 of the roadmap turns approved scripts into audio.
Text-to-speech (TTS) is bought from external providers (Inworld, Chatterbox via
FAL, ElevenLabs v3 via FAL, and others later), and each provider has a
different request shape, different limits, and different things it can report
back.

Episodic follows hexagonal architecture: domain code defines *ports* (Python
`Protocol` interfaces written in the domain's own vocabulary), and *adapters*
implement those ports for one external system each. Roadmap item `3.1.1` asks
for the first speech port: `TTSPort`, the single-speaker renderer that speaks
one TEI speaker turn and returns one editable audio stem. This item defines the
port, the *request* value an orchestrator hands to it, and the *result* value
an adapter hands back. It does not implement any provider adapter (items
`3.3.1` to `3.3.5`), the capability registry (`3.1.3`), voice personas
(`3.1.4`), pronunciation packs (`3.2.x`), or dialogue rendering (`3.1.2`).

Nothing speech-related exists in code today except the pricing vocabulary: the
`tts` service kind and the `input_characters` and `output_audio_milliseconds`
usage metrics in `episodic/cost/`. An engineer starting the Inworld adapter
today would have to invent the request and result shapes, and the next adapter
author would invent different ones.

After this change a developer can write:

```python
from episodic.speech import (
    AudioCodec, AudioContainer, AudioFormat, FormatSubstitution,
    LanguageHint, OutputPreferences, ProviderVoiceRef, SpeechExecutionMode,
    SpeechRequest, TeiTurnSource, TextNormalizationPolicy,
    VerbatimRequirement, require_conformant_outcome,
    speech_request_fingerprint,
)

request = SpeechRequest(
    source=TeiTurnSource(
        episode_id=episode_id,          # uuid.UUID of the canonical episode
        tei_revision=7,                 # episodes.tei_revision
        tei_content_hash="sha256:9f2c...",  # hash of the whole TEI document
        segment_id=None,                # TEI has no segment element yet
        turn_id="u-12",                 # xml:id of the <u> being spoken
        speaker_id="Ada",               # the turn's TEI `who` value
    ),
    text="Welcome back to the show.",
    voice=ProviderVoiceRef(provider="inworld", voice_id="Ashley"),
    language=LanguageHint(text_language="en-GB"),
    output=OutputPreferences(
        audio_format=AudioFormat(
            container=AudioContainer.WAV, codec=AudioCodec.PCM_S16LE,
            sample_rate_hz=48_000, channel_count=1,
        ),
        substitution=FormatSubstitution.FORBIDDEN,
        requires_word_timings=True,
    ),
    execution_mode=SpeechExecutionMode.BLOCKING,
    text_normalization=TextNormalizationPolicy.DISABLED,
    verbatim=VerbatimRequirement.VERBATIM,
    idempotency_key=IdempotencyKey("run:42:node:narration:turn:u-12"),
)
outcome = await tts.synthesize(request)            # any TTSPort
result = require_conformant_outcome(request, outcome)
assert result.request_fingerprint == speech_request_fingerprint(request)
```

The observable outcomes are:

- `episodic.speech` exists, is importable, and contains only standard-library
  and domain imports, enforced by the Hecate architecture gate.
- Invalid requests and results cannot be constructed: each value object refuses
  bad input in `__post_init__` with a message naming the field.
- Every request has a deterministic *fingerprint* (a SHA-256 over a canonical
  JSON projection) that a result must echo, so an audio file can be traced to
  the exact TEI revision, turn, text, voice, and settings that produced it.
- A pure policy function, `speech_outcome_violations`, says whether a result
  honours its request. Its rule is "requirements fail, preferences warn,
  nothing is silent": an adapter that cannot return required word timings must
  fail, and an adapter that ignores a language hint must say so in a warning.
- A shared contract suite runs the same scenarios against an in-memory fake and
  against a test-only HTTP adapter talking to a real Vidai Mock process (a
  local mock inference server), proving the contract can be implemented over a
  network boundary, including failures.

No user-facing behaviour changes: no endpoint, command, configuration key, or
database table is added. This item closes the open question in
`docs/adrs/adr-0011-tts-capability-negotiation.md` of what the concrete
`TTSPort` request and result types are, and records the answer in a new ADR.

## Constraints

- Hexagonal dependency rule. Every module under `episodic/speech/` added by
  this item belongs to the Hecate `domain_ports` group and may import only the
  standard library, other `domain_ports` modules, and the logging port. No
  `httpx`, `msgspec`, `tei_rapporteur`, `sqlalchemy`, `langgraph`, or `celery`
  imports.
- No provider parameter names in the domain model. Field, enum, and warning
  names must not be a provider's wire name where that differs from the domain
  concept (`audio_url`, `cfg`, `stability`, `voiceId`, `apply_text_normalization`
  are examples of names that must not appear). The opaque `provider` key on
  `ProviderVoiceRef` and on result provenance is data, not vocabulary.
- TEI stays canonical. The request carries identifiers and hashes of TEI data
  plus the turn's text. It must not become a parallel script schema: no cast
  list, no script structure, no multi-turn content.
- No raw audio bytes and no URLs in contract values. Audio is referenced by
  object-store key, size, and hash; reference-audio voices are referenced by
  object-store key, hash, and consent record identifier.
- Every contract value is a `@dc.dataclass(frozen=True, slots=True,
  kw_only=True)` or an `enum.StrEnum`, matching `episodic/llm/ports.py` and
  `episodic/cost/ports.py` (which do not yet use `kw_only`; see D12).
- No file under `episodic/` or `tests/` may exceed 400 lines (`AGENTS.md`,
  enforced by Pylint `max-module-lines`).
- Ruff limits apply: at most four positional arguments, complexity at most
  eight. Wide values are built with keyword-only dataclasses, not long
  signatures.
- Existing modules are not changed, with these exceptions: `pyproject.toml`
  (Hecate prefixes, Ruff per-file ignores, Skylos entries if needed),
  `ambrleaks.toml` (only if the snapshot scanner requires an allowlisted
  deterministic identifier), and the documentation files named in `EP-M4`.
  In particular `episodic/llm/`, `episodic/cost/`, and
  `episodic/canonical/object_store.py` are read, not edited.
- No new runtime or development dependency.
- No database migration and no checkpoint-allowlist change
  (`tests/test_checkpoint_payload_boundaries.py`): nothing persists a speech
  value in this item.
- The project is pre-1.0 (`version = "0.1.0"`), and `episodic.speech` is new,
  so no compatibility layer, alias, or deprecated entry point is written.
- Completed ExecPlans under `docs/execplans/` are historical and must not be
  edited.
- Implementation begins only after the user approves this plan.

## Tolerances (exception triggers)

Comparison base: `origin/main` at `bfa9cca4`. Counting command, run from the
repository root, where the path list selects one category:

```bash
git diff --numstat bfa9cca4...HEAD -- <paths> \
  | awk '{a+=$1; d+=$2} END {print a-d}'
```

All limits are net lines (additions minus deletions). This ExecPlan file is
excluded from every count. Categories are whole-file: *code* is `episodic/` and
`tests/` except `tests/__snapshots__/`; *configuration* is `pyproject.toml`,
`ambrleaks.toml`, `typos.local.toml`, and `typos.toml`; *documentation* is
`docs/` except `docs/execplans/`. Generated Syrupy snapshot files under
`tests/__snapshots__/` are excluded from line counts but count as files.

- Files: more than 45 non-ExecPlan files changed.
- Code: more than 4,200 net lines in total, or more than 1,500 net lines under
  `episodic/`.
- Configuration: more than 90 net lines.
- Documentation: more than 750 net lines.
- Interface: any change to an existing public symbol outside `episodic.speech`,
  or a `TTSPort` method beyond `synthesize` and `resume`.
- Dependencies: any new dependency.
- Architecture: any need to import a non-domain module from `episodic.speech`,
  to return bytes or a URL from the port, or to put a provider parameter name
  in the model.
- Dead-code gate: more than 12 Skylos exception entries (of any kind) for
  `episodic.speech` symbols. More than that means the facade route (D11) did
  not work as probed and the structure needs rethinking.
- Iterations: a gate still failing after three fix attempts.
- Ambiguity: any of the open questions in `Decision log` (marked "needs user
  decision") still open when its milestone starts.

Budget evidence. Roadmap item `2.6.1` (commit `84ddb9c2`) is the closest
precedent, a port plus domain model with an in-memory adapter: 6 production
files and 858 net lines, 7 test files and 1,525 net lines, 141 documentation
lines. Its plan set 18 files and 1,400 net lines and avoided a breach only by
cutting scope. `2.5.1` (`d0bdabe3`) set 2,500 net lines and landed 2,015
production and 5,808 test lines; `2.2.7` (`35b1abae`) estimated 46 files and
landed 110. The pattern is that tests run at two to three times production
size and that file counts are underestimated. This item has more value types
than `2.6.1` (about eleven small modules with NumPy docstrings, estimated at
1,100 production lines) and a contract suite with a live mock server
(estimated at 2,300 test lines), so the code limit is the estimate plus roughly
a quarter, and the file limit assumes about 12 production, 22 test, and 8
documentation and configuration files.

## Risks

- Risk: the Skylos dead-code gate treats a contract package with no production
  caller as dead.
  Severity: high. Likelihood: medium. Mitigation: planning probes (see
  `Artefacts and notes`) showed that a facade `episodic/speech/__init__.py`
  that re-exports every public symbol through `__all__` keeps all classes,
  public functions, and their callees live; only private helpers reached
  solely from `__post_init__` were still flagged. `EP-M1` re-proves this on
  the first real slice and records precise entry-point rules for the shared
  validators. Contingency: the "Retaining deferred implementation" policy in
  `docs/developers-guide.md`, naming items `3.1.3` and `3.3.1` as consumers.
  The tolerance of 12 entries bounds this.
- Risk: the contract is too narrow for one of the three first providers and
  `3.3.x` has to break it.
  Severity: medium. Likelihood: medium. Mitigation: the provider facts in
  `Context and orientation` were checked against each field; the fingerprint
  carries a `contract_version`, so later items extend the request by adding
  fields and bumping the version; the project is pre-1.0.
- Risk: the contract is too wide and parks speculative interfaces.
  Severity: medium. Likelihood: medium. Mitigation: D3 limits the request to
  the roadmap bullets and names the owning item for everything deferred; every
  enum member is exercised by a test and by the conformance policy or the
  contract suite.
- Risk: near-identical frozen dataclasses trip the nose duplication gate
  (`min-size = 24`, every family adjudicated).
  Severity: low. Likelihood: medium. Mitigation: shared validation lives in one
  module; a planning probe with small look-alike classes passed. If a family is
  reported, prefer extraction, then `make duplication-allow` with a reason.
- Risk: Vidai Mock 0.3.1 cannot serve what the probe adapter needs.
  Severity: medium. Likelihood: low. Mitigation: a planning probe confirmed a
  custom provider on a non-chat `POST` path, request-header and body echo into
  a JSON body, `X-Mock-Status`, `?chaos_status=`, and
  `X-Vidai-Chaos-Malformed`. Known limits are designed around: custom response
  headers and `GET` are not supported, so the provider request identifier
  travels in the JSON body and the queued flow uses two `POST` paths.
- Risk: local gates are slow or flaky on the shared host.
  Severity: low. Likelihood: high. Mitigation: set `UV_PYTHON=3.14`; treat
  pytest timeouts above 180 seconds as contention and re-run the suite alone;
  never start a second build while one is queued for a compile slot.
- Risk: the next free ADR number changes before implementation.
  Severity: low. Likelihood: medium (PR 439 also adds an ADR). Mitigation: take
  the next free number at `EP-M4` and use it consistently; `0034` is free at
  the base revision.

## Progress

- [x] (2026-11-25) Reconnaissance by a five-agent Wyvern team and provider
  research through Firecrawl.
- [x] (2026-11-25 to 2026-12-11) Planning probes: Vidai Mock custom speech
  provider, Skylos liveness, duplication gate.
- [x] (2026-12-11) First draft written.
- [ ] Expert design review applied.
- [ ] Plan approved by the user (including the "needs user decision" items).
- [ ] `EP-M1` request-side contracts, fingerprint, and gate wiring.
- [ ] `EP-M2` result-side contracts, errors, port, and conformance policy.
- [ ] `EP-M3` shared contract suite, Vidai Mock probe adapter, and behavioural
  scenarios.
- [ ] `EP-M4` documentation, ADR, roadmap tick, and delivery closure.

## Surprises & discoveries

- Observation: no provider examined accepts a client idempotency key for
  synthesis.
  Evidence: provider documentation survey (2026-11-25); FAL queue requests are
  retried by FAL up to ten times, so execution is effectively at-least-once.
  Impact: idempotency cannot be delegated to providers. The contract carries
  the key and a fingerprint so that the calling application can deduplicate
  (D7).
- Observation: word timings can be missing from a successful provider response
  (Inworld returns HTTP 200 without timestamps when alignment fails).
  Impact: "required word timings" must be checked on the result, not assumed
  from the capability descriptor. This motivates the conformance policy (D9).
- Observation: text-offset units differ by provider (UTF-8 bytes at AWS Polly,
  characters at Azure, UTF-16 units for Inworld length limits), and ElevenLabs
  returns timings against both the original and the normalized text.
  Impact: `WordTiming` offsets are defined in Unicode code points and the
  result states which text the timings refer to (D8).
- Observation: the TEI produced today has no segment element, turn `xml:id`
  values are per-draft counters (`u-1`, `u-2`), `who` is a display name, and
  only the latest TEI revision is stored (`episode_tei_history`, roadmap
  `2.8.1`, is not built).
  Evidence: `episodic/generation/launcher_support.py` (`SequentialDraftIds`),
  `docs/adrs/adr-0008-chapter-marker-tei-representation.md`,
  `docs/adrs/adr-0018-explicit-versioning-and-history-strategy.md`.
  Impact: identifiers alone do not pin the spoken text, so the source carries
  the TEI content hash and the fingerprint covers the text itself (D2).
- Observation: Skylos counts a re-export through a package facade as a use, but
  does not follow `__post_init__` on classes that production code never
  instantiates.
  Evidence: probe transcript in `Artefacts and notes`.
  Impact: D11.
- Observation: OpenAI's `audio/speech` models are scheduled to shut down on
  2027-01-06 in favour of a realtime model.
  Impact: none on this item; it is a reminder that provider shapes are not
  stable architecture.

## Decision log

- D1. Decision: create a new top-level package `episodic/speech/` rather than
  `episodic/tts/` or modules under `episodic/canonical/`.
  Rationale: the design document's vocabulary is "speech synthesis contracts",
  and `DialogueSpeechPort` (`3.1.2`), the capability registry (`3.1.3`), and
  the adapters (`3.3.x`) will share the package, as `episodic/llm/` holds both
  `ports.py` and the OpenAI adapter. `tts` would misname the dialogue port.
  Date/Author: 2026-12-11, planning agent.
- D2. Decision: the TEI-derived identity is `TeiTurnSource` with `episode_id`
  (`uuid.UUID`), `tei_revision` (positive `int`), `tei_content_hash`
  (`sha256:` plus 64 lower-case hexadecimal digits, the format
  `episodic.canonical.hashing.sha256_text` produces), `segment_id`
  (`str | None`), `turn_id` (`str`), and `speaker_id` (`str | None`). The
  spoken text is a separate request field and is covered by the fingerprint.
  Rationale: these are exactly the identifiers the repository can supply
  today. `segment_id` is optional because no TEI segment element exists yet;
  `speaker_id` is optional because a speakerless turn is emitted as `<p>`.
  The roadmap's "text revision identifiers" are the revision number and
  content hash together. Rejected: positional locators such as
  `/TEI/text/body/u[3]`, which shift when earlier content is edited.
  Date/Author: 2026-12-11, planning agent.
- D3. Decision: the request contains only what roadmap `3.1.1` lists.
  Performance cues (owned by `3.2.4`), pronunciation requirements and the
  pack hash (`3.2.2`), and the capability descriptor version in the result
  (`3.1.3`) are added by their owning items, each as a new field plus a
  `contract_version` bump.
  Rationale: ADR-011 and the design document list these in the request, but
  their types do not exist and the developers' guide forbids parking
  speculative interfaces. The roadmap gives each a later owner that "Requires
  3.1.1". Rejected: opaque placeholder fields (`cues: tuple[object, ...]`),
  which would freeze nothing useful and weaken the fingerprint.
  Date/Author: 2026-12-11, planning agent.
- D4. Decision (needs user decision): speech variation controls (stability,
  expressiveness, randomness, guidance, speed, seed) are not in the `3.1.1`
  request, and the roadmap gains one sub-bullet under `3.1.4` assigning them
  there, because the design document stores "default speech controls" on the
  voice persona.
  Rationale: the design document and ADR-011 list the controls in the request,
  but no roadmap item owns them. Options: (a) recommended, assign to `3.1.4`
  as above; (b) add them now as a `SpeechControls` value of integer
  per-mille fields, at about 120 more production lines and with no consumer
  to prove the vocabulary; (c) add a new roadmap item. Whatever is chosen,
  control values must be integers, because the canonical JSON encoder used
  for fingerprints does not admit floats.
  Date/Author: 2026-12-11, planning agent; awaiting user.
- D5. Decision: voice references are a closed union of three frozen values:
  `ProviderVoiceRef(provider, voice_id)`, `ManagedVoiceProfileRef(profile_id)`,
  and `ReferenceAudioVoiceRef(object_key, content_hash, consent_record_id)`.
  Rationale: these are the three kinds the design names. A reference-audio
  voice cannot be constructed without a consent record identifier, which makes
  the consent requirement structural. The clip is named by object-store key
  and hash, never by URL: FAL-hosted files are public by default, so URL
  minting and upload are adapter concerns with their own review in `3.3.3`.
  Date/Author: 2026-12-11, planning agent.
- D6. Decision: `LanguageHint` carries `text_language` and optional `accent`,
  both well-formed BCP 47 language tags (RFC 5646 `langtag` grammar, without
  grandfathered or private-use-only tags), stored in canonical case. `None`
  for the whole hint means "let the provider detect"; the literal `auto` is
  rejected even though it is grammatically a reserved four-letter language.
  Rationale: Inworld, Google, and Azure take BCP 47; ElevenLabs takes ISO
  639-1, which is the primary subtag, so adapters can narrow but not widen.
  Well-formedness is checkable with the standard library; registry validity
  would need a data dependency.
  Date/Author: 2026-12-11, planning agent.
- D7. Decision: `idempotency_key` is an `episodic.cost.primitives.IdempotencyKey`
  of 1 to 255 printable ASCII characters without spaces. `speech_request_fingerprint`
  is `sha256:` plus the hex digest of `canonical_json_bytes` over the request's
  payload projection, which includes `contract_version` and excludes the
  idempotency key. Results and pending handles echo both values.
  Rationale: the design requires one workflow-scoped key for the provider
  call, metering, and the cost ledger, so the type is shared with the ledger.
  Excluding the key from the fingerprint lets a caller detect "same key,
  different request" (a programming error) and "different key, same request"
  (a reusable render). The key rules follow the IETF `Idempotency-Key` header
  draft (an opaque string, never reused with a different payload).
  Date/Author: 2026-12-11, planning agent.
- D8. Decision: the result is `SpeechResult` with `idempotency_key`,
  `request_fingerprint`, `artefact` (`AudioArtefact`: `object_key`,
  `content_hash`, `size_bytes`, `audio_format`, `duration_ms`), optional
  `transcript`, optional `word_timings` with a `timing_basis`, `warnings`,
  `usage`, and `provenance` (`adapter`, `provider`, `model`,
  `provider_request_id`). Durations and offsets are integer milliseconds;
  text offsets are Unicode code points into the basis text.
  Rationale: integer milliseconds match the `output_audio_milliseconds`
  pricing metric and keep values JSON-exact. `usage.metrics` uses the metric
  names the pricing engine already knows, so a result can be priced without
  changing `PricingEngine`. Adapters store bytes through `ObjectStorePort`
  and return a reference, which keeps results small enough to checkpoint.
  Rejected: reusing `episodic.llm.ports.ProviderCallUsage`, which would couple
  speech to the LLM package and carries placeholder fields.
  Date/Author: 2026-12-11, planning agent.
- D9. Decision: conformance is a pure domain policy in
  `episodic/speech/conformance.py`, separate from the port. The rule is
  "requirements fail, preferences warn, nothing is silent".
  Rationale: ADR-011 says adapters must not silently drop requested
  behaviour. Encoding the rule once in the domain means every adapter and the
  future audio graph share one definition, and it gives this item real,
  testable behaviour. Requirements are: identity echo, execution-mode shape,
  required word timings, verbatim requirements, and a forbidden format
  substitution. Preferences are: the language hint, the output format when
  substitution is allowed, and provider-reported usage.
  Date/Author: 2026-12-11, planning agent.
- D10. Decision: `TTSPort` has two coroutine methods. `synthesize(request)`
  returns `SpeechResult | SpeechPending`; `resume(request, pending)` returns
  the same union. `BLOCKING` and `STREAMING` must return a result from
  `synthesize`; `QUEUED` and `WEBHOOK_RESUMED` may return `SpeechPending`.
  Streaming is a transport choice inside the adapter (bytes stream into the
  object store); the port never yields audio chunks.
  Rationale: the roadmap requires execution mode in the request, and a
  webhook-resumed job cannot be expressed by one awaited call that a worker
  must hold open. `SpeechPending` holds only strings so it can be checkpointed
  by a later item without an allowlist change. Rejected: an async iterator of
  chunks on the port, which would put bytes in the domain and belongs to
  preview playback, not stem rendering.
  Date/Author: 2026-12-11, planning agent.
- D11. Decision: `episodic/speech/__init__.py` is a facade that re-exports
  every public symbol through `__all__`; submodules are listed individually in
  the Hecate `domain_ports` group; the facade itself stays ungrouped, as
  `episodic/llm/__init__.py` is. A new architecture test fails if any
  `episodic/speech/*.py` module other than `__init__.py` is missing from the
  Hecate groups.
  Rationale: listing the bare prefix `episodic.speech` in `domain_ports` would
  shadow the adapter prefixes `3.3.x` will add (the existing test
  `test_no_prefix_shadows_a_later_group` would fail), and ungrouped modules
  are never checked by Hecate, which would let a later speech module escape
  the dependency rule unnoticed.
  Date/Author: 2026-12-11, planning agent.
- D12. Decision: speech dataclasses use `kw_only=True`, which no existing port
  module does.
  Rationale: the request has ten fields; positional construction would be
  unreadable and breaks Ruff's positional-argument limit at call sites.
  Recorded in the developers' guide as the convention for wide contract
  values.
  Date/Author: 2026-12-11, planning agent.
- D13. Decision: failures are one exception type, `SpeechSynthesisError`, with
  a `category` (`SpeechFailureCategory`: `transport`, `provider`, `capability`,
  `pronunciation_resolution`, `validation`, `post_render`), `is_retryable`,
  optional `provider_request_id`, and optional `retry_after_seconds`; plus one
  subclass, `SpeechContractViolationError`, raised by the conformance policy.
  Rationale: the six categories are the stable failure classes the design
  document requires for dashboards and alerts. A category attribute keeps
  them one closed vocabulary; six empty subclasses would have no raiser in
  this item. The stable unsupported-capability diagnostic type belongs to
  `3.1.3`, which may add a subclass.
  Date/Author: 2026-12-11, planning agent.
- D14. Decision: the transcript comparison rule (how closely a transcript must
  match the request text) is not defined here. The result records a
  `TranscriptVerification` status (`not_checked`, `matched`, `drifted`), and
  the conformance policy requires `matched` when the request asks for
  `VERBATIM_VERIFIED`.
  Rationale: roadmap `3.3.1` owns "verify transcripts when the render path is
  not guaranteed to be verbatim". The comparison depends on normalization
  choices that need a real provider transcript to calibrate.
  Date/Author: 2026-12-11, planning agent.
- D15. Decision: voice previews (`3.6.1`) speak free text that is not derived
  from TEI. This item keeps `source: TeiTurnSource` mandatory; `3.6.1` will
  widen the field to a union with an ad hoc source.
  Rationale: the roadmap item requires TEI-derived identifiers, and widening a
  field type is an additive change on a pre-1.0 internal API.
  Date/Author: 2026-12-11, planning agent.
- D16. Decision: behavioural tests use Vidai Mock through a test-only
  `ProbeSpeechAdapter` under `tests/`, not a production adapter.
  Rationale: the instruction is to use Vidai Mock for behavioural testing of
  inference services, but this item ships no inference client. A small HTTP
  adapter that lives in the test tree exercises the contract across a real
  socket (serialization, provider request identifiers, error classification,
  queued resume) without creating production code that `3.3.x` would have to
  delete. The shared scenarios it runs are the seed of roadmap `3.3.6`.
  Date/Author: 2026-12-11, planning agent.
- D17. Decision: no model checking or formal proof; see
  `Formal verification decision`.
  Date/Author: 2026-12-11, planning agent.

## Outcomes & retrospective

Not started. At completion, record the measured sizes against `Tolerances`,
the number of Skylos entries needed, and any contract change forced by the
probe adapter.

## Context and orientation

Base revision inspected: `origin/main` at `bfa9cca4` (2026-12-11).

### Where things are

- `episodic/llm/ports.py` is the model for an outbound provider port:
  `LLMPort` is a `@typ.runtime_checkable` `typ.Protocol` with one coroutine
  method whose stub body is `raise NotImplementedError`; request and response
  are frozen, slotted dataclasses; enums are `enum.StrEnum`; errors derive
  from `LLMError`. `episodic/llm/__init__.py` re-exports the port surface with
  a sorted `__all__: list[str]`.
- `episodic/cost/primitives.py` defines `IdempotencyKey = typ.NewType(...)`.
  `episodic/cost/ports.py` defines `UsageSource` (`provider`, `estimated`,
  `rollup`). `episodic/cost/pricing_snapshot.py` binds the metric names
  `input_characters` (unit `character`), `output_audio_milliseconds`
  (`millisecond`), and `requests` (`request`); other metric names must match
  `^[a-z][a-z0-9_]{0,63}$`. `PricingEngine.price` rejects any usage metric the
  rate card does not price.
- `episodic/canonical/object_store.py` defines `ObjectStorePort`,
  `StoredObject(key, size, sha256)` (bare hexadecimal digest), and
  `validate_object_key`. `episodic/canonical/storage/filesystem_object_store.py`
  is the adapter the probe adapter will use in tests.
- `episodic/canonical/hashing.py` defines `sha256_text`, which returns
  `sha256:<64 hex>`. `episodic/json_canonicalization.py` defines
  `canonical_json_bytes`, which accepts strings, integers, `None`, lists, and
  string-keyed mappings.
- `pyproject.toml` holds the Hecate groups under `[[tool.hecate.groups]]`
  (find `name = "domain_ports"`), Ruff per-file ignores (find
  `tests/generation_run_contract_scenarios.py`), and Skylos rules (find
  `tool.skylos.dead_code.entrypoints`).
- `tests/test_architecture_enforcement.py` runs Hecate and guards prefix
  shadowing. `tests/test_port_contracts.py` shows the port-conformance test
  style. `tests/generation_run_contract_scenarios.py` with
  `tests/test_generation_checkpoint_port_contract.py` is the precedent for a
  scenario module shared by several implementations.
- `tests/steps/vidaimock_harness.py` starts Vidai Mock
  (`start_vidaimock_process(context, config_dir, label=...)`) with
  `--isolated` and a per-test `--config-dir` containing `providers/*.yaml`
  and `templates/<name>/*.j2`. A missing binary skips locally and fails in
  CI. `tests/steps/pricing_snapshots_vidaimock.py` shows a provider and
  template written from Python.
- Behaviour-driven tests live in `tests/features/*.feature` with steps in
  `tests/steps/test_*_steps.py`, bound with `@scenario(...)`. Synchronous
  steps run coroutines through the `_function_scoped_runner` fixture
  (`tests/conftest.py`). Async unit tests need `@pytest.mark.asyncio`.
- Syrupy snapshots are written to `tests/__snapshots__/<module>.ambr`, and the
  `ambrleaks` gate scans them against `ambrleaks.toml`.

### Provider facts the contract was checked against

Gathered from public provider documentation on 2026-11-25. These are design
inputs, not behaviour this item implements.

- Voices: Inworld and ElevenLabs take a provider voice identifier; Chatterbox
  via FAL takes a reference audio clip; all three kinds appear in D5.
- Language: BCP 47 at Inworld, Google, and Azure; ISO 639-1 at ElevenLabs;
  none at Chatterbox. ElevenLabs ignores an unsupported language silently, so
  an ignored hint must surface as a warning.
- Normalization: Inworld and ElevenLabs offer automatic, on, and off;
  Chatterbox offers none. Three policy values cover these.
- Output: providers differ in how they name formats (separate encoding and
  rate fields, or one combined token). Headerless PCM and WAV-wrapped PCM both
  occur, so container and codec are separate fields.
- Timings: word-level at Inworld, character-level at ElevenLabs (in two
  alignments), none at Chatterbox. Units are float seconds, integer
  milliseconds, or 100-nanosecond ticks depending on provider.
- Request identifiers arrive in response headers (`x-request-id`,
  `x-fal-request-id`, `request-id`).
- Usage: Inworld reports processed characters, FAL reports billable units,
  ElevenLabs reports a character cost. Google reports nothing, so usage may be
  estimated.
- Execution: synchronous, streamed, queued with polling, and queued with a
  webhook all occur. FAL queue results expire about an hour after completion.
- Prior art: the Vercel AI SDK `generateSpeech` result carries audio,
  `warnings` (tagged unsupported-setting records), provider metadata, and
  response records, and has no timing field; LiveKit Agents and Pipecat expose
  capability flags and per-chunk frames. None carries source identity or an
  idempotency key, which are the parts specific to Episodic.

### Signposted documentation

- `docs/episodic-podcast-generation-system-design.md`, sections "Audio
  Synthesis Pipeline", "Speech synthesis contracts", "Speech synthesis
  observability", and "Initial speech adapters".
- `docs/adrs/adr-0011-tts-capability-negotiation.md`,
  `docs/adrs/adr-0013-speech-synthesis-adapters.md`,
  `docs/adrs/adr-0012-pronunciation-repository.md`.
- `docs/adrs/adr-0014-hexagonal-architecture-enforcement.md` and the Hecate
  section of `docs/developers-guide.md`.
- `docs/adrs/adr-0015-upload-and-idempotency-ports.md` (object store and
  idempotency), `docs/adrs/adr-0028-content-addressed-pricing-snapshots.md` and
  `docs/adrs/adr-0032-cost-accounting-ports-and-pricing-engine.md` (usage
  metrics).
- `docs/langgraph-and-celery-in-hexagonal-architecture.md`,
  `docs/agentic-systems-with-langgraph-and-celery.md`, and
  `docs/cost-management-in-langgraph-agentic-systems.md` for why values must
  be checkpoint-friendly and why one idempotency key spans call and billing.
- `docs/tei-rapporteur-users-guide.md` for how utterances, `xml:id`, and
  `who` appear in TEI.
- `docs/developers-guide.md`, sections "Retaining deferred implementation"
  and the Vidai Mock harness notes; `docs/documentation-style-guide.md` for
  ADR structure.
- `docs/complexity-antipatterns-and-refactoring-strategies.md` when a
  validator or the conformance function approaches the complexity limit.
- `docs/async-sqlalchemy-with-pg-and-falcon.md`,
  `docs/testing-async-falcon-endpoints.md`,
  `docs/testing-sqlalchemy-with-pytest-and-py-pglite.md`, and
  `docs/femtologging-users-guide.md` were reviewed and do not apply: this item
  adds no endpoint, no persistence, and no log statement.

### Signposted skills

- `hexagonal-architecture`: port ownership and the dependency rule.
- `python-router`, then `python-data-shapes` (frozen dataclasses and closed
  unions), `python-types-and-apis` (`Protocol`, `NewType`, type aliases),
  `python-errors-and-logging` (exception design), `python-testing` (fixtures
  and shared scenarios), and `hypothesis` (property tests).
- `vidai-mock`: provider YAML, templates, and chaos headers.
- `skylos`: dead-code triage if the gate reports a speech symbol.
- `codegraph-mcp`: structural navigation of callers and imports.
- `execplans`: keeping this document current.

## Conformance basis

Upstream artefacts, all at `bfa9cca4`:

- `docs/roadmap.md`, item `3.1.1` and the `3.1` to `3.6` items that depend on
  it.
- `docs/episodic-podcast-generation-system-design.md`, "Speech synthesis
  contracts".
- ADR-011 (accepted), ADR-013 (accepted), ADR-014 (hexagonal enforcement).
- `AGENTS.md` and `docs/developers-guide.md`.

No Terms of Reference document exists for this project.

Requirements:

- `REQ-identity`: a request represents TEI-derived episode, segment,
  speaker-turn, and text revision identifiers (roadmap `3.1.1`).
- `REQ-request-fields`: a request includes a voice reference, language hints,
  output preferences, execution mode, text normalization, verbatim
  requirements, and an idempotency key (roadmap `3.1.1`).
- `REQ-result-fields`: a result returns a provider-agnostic audio artefact,
  transcript, timings, warnings, usage metadata, and a provider request
  identifier (roadmap `3.1.1`); the design adds duration.
- `REQ-neutral`: no provider parameter name leaks into the domain model
  (roadmap `3.1`, ADR-011).
- `REQ-no-silent-drop`: adapters must not silently drop requested behaviour
  (ADR-011).
- `REQ-trace`: results can be traced to the exact approved script revision
  (design document).
- `REQ-hex`: domain and policy logic are separate from port and adapter
  implementations (ADR-014, task brief).

Gaps:

- `GAP-no-package`: no speech package, port, or value exists.
- `GAP-doc-drift`: the roadmap, ADR-011, and the design document list
  different request and result fields (cues, controls, pronunciation,
  capability descriptor version, duration).
- `GAP-controls-owner`: speech variation controls have no owning roadmap item.

Trace:

```plaintext
REQ-identity        -> D2      -> EP-M1 -> tests/test_speech_source.py
REQ-request-fields  -> D5-D7   -> EP-M1 -> tests/test_speech_request*.py
REQ-trace           -> D7      -> EP-M1 -> tests/test_speech_fingerprint_properties.py
REQ-result-fields   -> D8      -> EP-M2 -> tests/test_speech_results*.py
REQ-no-silent-drop  -> D9      -> EP-M2 -> tests/test_speech_conformance*.py
REQ-hex             -> D11     -> EP-M1 -> tests/test_speech_architecture.py
REQ-neutral         -> D5, D16 -> EP-M3 -> tests/features/speech_port_contract.feature
GAP-no-package      -> EP-M1, EP-M2
GAP-doc-drift       -> D3      -> EP-M4 -> new ADR, design document section
GAP-controls-owner  -> D4      -> EP-M4 -> roadmap sub-bullet (if approved)
```

## Verification plan

### Abstract model

A *request* `q` is a tuple of validated values. `payload(q)` is a JSON-safe
mapping of every field except the idempotency key, plus `contract_version`.
`fp(q)` is `sha256:` plus the SHA-256 of the canonical JSON bytes of
`payload(q)`. An *outcome* is a result `r` or a pending handle `p`.
`violations(q, o)` is a tuple of violation codes in a fixed order. A result is
*conformant* when `violations` is empty. Malformed values never reach these
functions, because construction raises `ValueError` or `TypeError`.

### Invariants and lemmas

- `INV-construct`: every value object either satisfies its documented field
  rules or cannot be constructed (`REQ-identity`, `REQ-request-fields`,
  `REQ-result-fields`).
- `INV-fp-stable`: `fp(q)` depends only on `payload(q)`; two requests that
  differ only in idempotency key have equal fingerprints (`REQ-trace`).
- `INV-fp-injective`: `payload` is injective on requests modulo idempotency
  key, so two requests with different source, text, voice, language, output,
  mode, normalization, or verbatim values have different payloads
  (`REQ-trace`).
- `INV-json-safe`: `payload(q)` contains only `str`, `int`, `None`, lists, and
  string-keyed mappings, so `canonical_json_bytes` is defined for it.
- `INV-language`: canonicalizing a language tag is idempotent and
  case-insensitive, and every accepted tag matches the RFC 5646 `langtag`
  grammar.
- `INV-timings`: in any constructed result, word timings are ordered by start,
  each has `0 <= start_ms <= end_ms <= duration_ms`, and offsets, when
  present, satisfy `0 <= char_start < char_end`.
- `INV-usage`: usage metric names match the pricing identifier pattern and
  values are non-negative, non-boolean integers.
- `INV-conformance`: `violations(q, o)` is empty if and only if `o` echoes the
  key and fingerprint of `q`, has the outcome shape the execution mode
  permits, meets every requirement of `q`, and reports every deviation from a
  preference of `q` as a warning (`REQ-no-silent-drop`).
- `L-requirement-not-waivable`: adding warnings to a result never removes a
  requirement violation.
- `L-port-shape`: any object accepted as a `TTSPort` exposes coroutine
  `synthesize` and `resume` methods.

### Axioms (trusted, not verified here)

- `AXIOM-sha256`: `hashlib.sha256` is collision-resistant for practical
  purposes. Boundary: `episodic/speech/fingerprint.py`.
- `AXIOM-canonical-json`: `episodic.json_canonicalization.canonical_json_bytes`
  is deterministic for the value kinds in `INV-json-safe` (its own tests
  establish this). Boundary: `episodic/speech/fingerprint.py`.
- `AXIOM-vidaimock`: Vidai Mock 0.3.1 serves a custom provider on a `POST`
  path, renders request headers and JSON fields into the body, and honours
  `X-Mock-Status`, `?chaos_status=`, and `X-Vidai-Chaos-Malformed`. Verified
  against the real binary by the planning probe and again by every
  behavioural scenario. Boundary: `tests/steps/speech_vidaimock.py`.
- `AXIOM-object-store`: `FilesystemObjectStore.put` returns the size and
  SHA-256 of the bytes it stored (covered by
  `tests/test_filesystem_object_store.py`). Boundary: the probe adapter.

### Methods per obligation

- Obligation: `INV-construct`.
  Method: parameterized pytest tables, one per value object, listing each
  field rule with one accepting and one rejecting input.
  Rationale: the rules are a finite list of independent boundaries.
  Artefacts: `tests/test_speech_source.py`, `tests/test_speech_voices.py`,
  `tests/test_speech_audio.py`, `tests/test_speech_request.py`,
  `tests/test_speech_results.py`, `tests/test_speech_usage.py`.
  Evidence: each file fails with `ImportError` before its module exists and
  passes after. Non-vacuity: every rejecting row asserts the field name in the
  message, so a validator that rejects for the wrong reason fails; each table
  includes a fully valid witness.
- Obligation: `INV-fp-stable`, `INV-fp-injective`, `INV-json-safe`.
  Method: Hypothesis property tests over a request strategy in
  `tests/speech_strategies.py`, plus Syrupy vectors.
  Oracle: an independent decoder written in the test module,
  `request_from_payload`, which rebuilds a request from a payload without
  calling production projection code. The round trip
  `request_from_payload(payload(q)) == q` (modulo the key) proves injectivity;
  a recursive type walk proves JSON safety; drawing two keys proves stability.
  Artefacts: `tests/test_speech_fingerprint_properties.py`,
  `tests/test_speech_fingerprint_vectors.py` with
  `tests/__snapshots__/test_speech_fingerprint_vectors.ambr`.
  Evidence: `uv run pytest tests/test_speech_fingerprint_properties.py -q`.
  Non-vacuity: the strategy uses `hypothesis.event` to label the voice kind,
  execution mode, and whether `segment_id`, `speaker_id`, `language`, and
  `accent` are present, and a companion test asserts with
  `hypothesis.find` that each of the three voice kinds and four modes is
  reachable. Negative control, performed once in `EP-M1` and recorded in
  `Artefacts and notes`: remove `text_normalization` from the payload
  projection, observe the round-trip property fail, restore it. The snapshot
  vectors pin the exact wire form so an accidental projection change is
  visible in review.
- Obligation: `INV-language`.
  Method: Hypothesis property over tags built from subtag strategies (language,
  optional script, optional region, optional variants), with random casing,
  plus a parameterized table of named tags (`en`, `en-GB`, `zh-Hant-TW`,
  `sl-rozaj-biske`, `es-419`) and rejections (`auto`, `en_GB`, `english`
  followed by a nine-letter subtag, empty, `x-private`).
  Artefacts: `tests/test_speech_language.py`,
  `tests/test_speech_language_properties.py`.
  Non-vacuity: the strategy builds tags constructively, so no filtering is
  needed; `event` labels which optional subtags are present; the rejection
  table is the negative control.
- Obligation: `INV-timings`, `INV-usage`.
  Method: Hypothesis properties that build valid timing sequences
  constructively from sorted offsets and then apply one named mutation
  (swap two entries, push an end past the duration, invert a span, make a
  metric negative, use a boolean), asserting acceptance before and rejection
  after.
  Artefacts: `tests/test_speech_result_properties.py`.
  Non-vacuity: `event` labels the mutation; an assertion requires sequences of
  length zero, one, and more than one to occur.
- Obligation: `INV-conformance`, `L-requirement-not-waivable`.
  Method: a parameterized truth table (one row per violation code, each with a
  conformant witness and the single change that triggers it) plus a Hypothesis
  metamorphic property. The property takes a generated request, builds an
  *honest* result with a test-side builder that satisfies every requirement,
  asserts no violations, applies one mutation drawn from a test-side table
  mapping each mutation to its expected code, asserts exactly that code, then
  adds arbitrary warnings and asserts a requirement violation remains.
  Oracle: the mutation-to-code table is written in the test from D9, not
  derived from the policy.
  Artefacts: `tests/test_speech_conformance.py`,
  `tests/test_speech_conformance_properties.py`.
  Non-vacuity: a companion test asserts the mutation table covers every
  member of `SpeechContractViolation`; `event` labels the mutation.
- Obligation: `L-port-shape`.
  Method: pytest examples in the `tests/test_port_contracts.py` style for the
  in-memory fake and the probe adapter.
  Artefact: `tests/test_speech_port_contract.py`.
- Obligation: `REQ-hex`.
  Method: the existing Hecate gate plus a new test asserting that every
  module file under `episodic/speech/` except `__init__.py` is covered by a
  prefix in the Hecate `domain_ports` group.
  Artefact: `tests/test_speech_architecture.py`.
  Non-vacuity: the test is written first and fails while the prefixes are
  absent; it asserts the module list is non-empty.

Hypothesis settings follow the repository's per-test convention
(`@settings(max_examples=100)`); no profile is registered. Hypothesis example
databases are not committed.

### Formal verification decision

No bounded model checking, state-machine model checking, or formal proof is
planned. The contract has no concurrency, no arithmetic beyond comparisons,
and one two-state transition (pending to result) whose rule is a finite table.
The strongest obligations are injectivity of a projection and a biconditional
over a finite rule set; an independent-decoder round trip and a truth table
with a metamorphic property discharge these with oracles that do not share
code with the implementation. CrossHair, which `make test` already runs for
marked contracts, would add path coverage for the validators but they are
straight-line guards already enumerated by tables. The residual gap is the
usual one for property tests: sampled, not exhaustive, coverage of the request
space.

### Behavioural features

Adopted, in `tests/features/speech_port_contract.feature`, with steps in
`tests/steps/test_speech_port_contract_steps.py`. Runner:
`uv run pytest tests/steps/test_speech_port_contract_steps.py -q`. Linked to
`REQ-result-fields`, `REQ-no-silent-drop`, `REQ-trace`, `REQ-neutral`, and
`EP-M3`.

```gherkin
Feature: TTSPort request and result contracts
  A speech adapter renders one TEI speaker turn and returns a traceable,
  provider-neutral result, or fails in a classified way.

  Background:
    Given a Vidai Mock speech provider is running
    And a probe speech adapter that stores audio in a temporary object store
    And an approved speaker turn "u-12" from revision 7 of an episode

  Scenario: A blocking render returns a traceable audio artefact
    When the turn is rendered in blocking mode with a provider voice
    Then the result echoes the request fingerprint and idempotency key
    And the stored audio matches the artefact's size and content hash
    And the result reports input characters and audio milliseconds as usage
    And the result carries the provider request identifier
    And the result conforms to the request

  Scenario: Requested word timings are returned in order
    When the turn is rendered requiring word timings
    Then every word timing lies within the artefact duration
    And the result conforms to the request

  Scenario: Missing required word timings fail instead of being dropped
    Given the provider returns no timing information
    When the turn is rendered requiring word timings
    Then the render fails with a post-render contract violation
    And the violation names the missing word timings

  Scenario: An ignored language hint is reported as a warning
    Given the provider ignores language hints
    When the turn is rendered with the language hint "en-GB"
    Then the result carries a language-hint-ignored warning
    And the result conforms to the request

  Scenario: A substituted output format is refused when substitution is forbidden
    Given the provider returns MP3 audio
    When the turn is rendered requiring WAV audio with substitution forbidden
    Then the render fails with a post-render contract violation

  Scenario: A queued render is resumed from a pending handle
    When the turn is rendered in queued mode
    Then the adapter returns a pending handle with the request fingerprint
    When the pending render is resumed
    Then the result conforms to the request

  Scenario: A rate-limited provider is classified as retryable
    Given the provider rejects the next request with status 429
    When the turn is rendered in blocking mode with a provider voice
    Then the render fails in the provider category and is retryable

  Scenario: A malformed provider response is classified as not retryable
    Given the provider returns a malformed body
    When the turn is rendered in blocking mode with a provider voice
    Then the render fails in the provider category and is not retryable

  Scenario: An unsupported voice kind is refused before any provider call
    When the turn is rendered with a reference-audio voice
    Then the render fails in the capability category
    And the provider received no request
```

## Plan of work

All code steps follow Red-Green-Refactor: write the smallest failing test, run
it and see it fail for the stated reason, write the least production code that
passes, then tidy and re-run. Where a test file is committed before its module
exists, mark it `@pytest.mark.xfail(strict=True, reason=...)` only within the
working tree; no `xfail` marker is committed at a milestone boundary.

### `EP-M1` request-side contracts, fingerprint, and gate wiring

Requirements: `REQ-identity`, `REQ-request-fields`, `REQ-trace`, `REQ-hex`.
Decisions: D1, D2, D5, D6, D7, D11, D12.

1. Add `tests/test_speech_architecture.py` (red: no modules, and later, no
   prefixes). Create `episodic/speech/__init__.py` with a module docstring.
2. `episodic/speech/_validation.py`: private validators shared by every value
   module: non-blank bounded token, opaque identifier
   (`^[a-z][a-z0-9_]{0,63}$`), `sha256:` digest, positive integer, strict
   integer (rejecting `bool`). Tests arrive with the first value that uses
   each.
3. `episodic/speech/source.py`: `TeiTurnSource` (D2). TEI identifiers are
   1 to 255 characters, with no whitespace and no leading `#`.
4. `episodic/speech/language.py`: `LanguageHint` and the tag canonicalizer
   (D6). Build the pattern from named subtag parts and compile with
   `re.ASCII`; canonical case is lower-case language, title-case script,
   upper-case region, lower-case everything else.
5. `episodic/speech/voices.py`: the three voice references and the
   `VoiceReference` type alias (D5). `ReferenceAudioVoiceRef.object_key` is
   checked with `episodic.canonical.object_store.validate_object_key`.
6. `episodic/speech/audio.py`: `AudioContainer` (`wav`, `mp3`, `ogg`, `flac`,
   `raw`), `AudioCodec` (`pcm_s16le`, `mp3`, `opus`, `flac`), and
   `AudioFormat(container, codec, sample_rate_hz, channel_count,
   bit_rate_bps)`. A module-level table lists the valid container and codec
   pairs; `bit_rate_bps` is allowed only for lossy codecs; `channel_count` is
   1 or 2; `sample_rate_hz` is one of 8000, 16000, 22050, 24000, 32000, 44100,
   48000.
7. `episodic/speech/requests.py`: `SpeechExecutionMode` (`blocking`, `queued`,
   `streaming`, `webhook_resumed`), `TextNormalizationPolicy` (`automatic`,
   `enabled`, `disabled`), `VerbatimRequirement` (`best_effort`, `verbatim`,
   `verbatim_verified`), `FormatSubstitution` (`allowed`, `forbidden`),
   `OutputPreferences(audio_format, substitution, requires_word_timings)`, and
   `SpeechRequest`. `text` must contain a non-whitespace character and is
   excluded from `repr` so that script text does not reach logs by accident.
   No field has a default except `language=None`: every policy is stated at
   the call site.
8. `episodic/speech/fingerprint.py`: `SPEECH_CONTRACT_VERSION = 1`,
   `speech_request_payload(request)`, and
   `speech_request_fingerprint(request)` (D7). Each value contributes a nested
   mapping with a `kind` discriminator for the voice union; `episode_id` is
   rendered as its canonical string.
9. Re-export everything from the facade. Add the eight module prefixes to the
   Hecate `domain_ports` group in `pyproject.toml`, keeping the list sorted.
10. Run `make lint`. For each private validator Skylos still reports, add one
    typed entry-point rule (`type = "function"`, fully qualified name) whose
    reason states that the helper is called from `__post_init__` of contract
    values that production code first instantiates in roadmap `3.3.1`, names
    the test that exercises it, and says the rule is deleted when `3.3.1`
    lands. Perform and record the fingerprint negative control.

Focused commands and expected results:

```bash
uv run pytest tests/test_speech_architecture.py tests/test_speech_source.py \
  tests/test_speech_language.py tests/test_speech_language_properties.py \
  tests/test_speech_voices.py tests/test_speech_audio.py \
  tests/test_speech_request.py tests/test_speech_fingerprint_properties.py \
  tests/test_speech_fingerprint_vectors.py -q
# red: ImportError for each module before it exists
# green: all passed
```

### `EP-M2` result-side contracts, errors, port, and conformance policy

Requirements: `REQ-result-fields`, `REQ-no-silent-drop`. Decisions: D8, D9,
D10, D13, D14.

1. `episodic/speech/results.py`: `AudioArtefact`, `TranscriptSource`
   (`provider`, `recognized`), `TranscriptVerification`, `Transcript(text,
   source, verification)`, `TimingBasis` (`request_text`, `normalized_text`),
   `WordTiming(text, start_ms, end_ms, char_start, char_end)`,
   `SpeechWarningCode`, `SpeechWarning(code, detail)`, `SpeechUsage(metrics,
   source, is_complete)`, `SpeechProvenance`, `SpeechResult`, and
   `SpeechPending(idempotency_key, request_fingerprint, adapter, provider,
   provider_job_id)`. `SpeechUsage.metrics` is copied into a
   `types.MappingProxyType`. If the file approaches 350 lines, move the usage
   and provenance values to `episodic/speech/usage.py` before continuing.
   Warning codes: `language_hint_ignored`, `output_format_substituted`,
   `timings_refer_to_normalized_text`, `usage_estimated`,
   `provider_route_substituted`. `detail` is at most 500 characters and must
   not contain request text (documented; adapters own compliance).
2. `episodic/speech/errors.py`: `SpeechFailureCategory`,
   `SpeechContractViolation` (the violation codes), `SpeechSynthesisError`,
   and `SpeechContractViolationError` (D13).
3. `episodic/speech/ports.py`: `TTSPort` (D10), with NumPy-style docstrings
   that state the idempotency, no-silent-drop, storage, and error obligations
   an adapter accepts.
4. `episodic/speech/conformance.py`: `speech_outcome_violations(request,
   outcome)` and `require_conformant_outcome(request, outcome)`, which returns
   the `SpeechResult` or `SpeechPending` unchanged or raises
   `SpeechContractViolationError`. Implement as a tuple of small check
   functions applied in a fixed order, so the complexity limit holds and each
   rule is one function. Violation codes: `idempotency_key_mismatch`,
   `request_fingerprint_mismatch`, `pending_not_permitted`,
   `word_timings_missing`, `verified_transcript_missing`,
   `transcript_drifted`, `format_substitution_forbidden`,
   `format_substitution_unreported`, `estimated_usage_unreported`,
   `normalized_timing_basis_unreported`.
5. Extend the facade, the Hecate prefixes, and, if reported, the Skylos rules.

Focused commands:

```bash
uv run pytest tests/test_speech_results.py tests/test_speech_usage.py \
  tests/test_speech_result_properties.py tests/test_speech_errors.py \
  tests/test_speech_conformance.py \
  tests/test_speech_conformance_properties.py -q
```

### `EP-M3` shared contract suite, Vidai Mock probe adapter, and scenarios

Requirements: `REQ-neutral`, `REQ-trace`, `REQ-no-silent-drop`. Decision: D16.

1. `tests/speech_support.py`: request and honest-result builders, and
   `InMemorySpeechAdapter`, a scriptable fake `TTSPort`.
2. `tests/speech_port_contract_scenarios.py`: unprefixed scenario functions
   taking a `TTSPort` factory (blocking render conforms; queued render resumes;
   repeated key yields the same fingerprint and artefact hash; unsupported
   voice kind fails in the capability category). Add its `assert` per-file
   ignore to `pyproject.toml` beside the generation-run scenario modules.
3. `tests/test_speech_port_contract.py`: runs the scenarios against the fake
   and checks `L-port-shape`.
4. `tests/steps/speech_vidaimock.py`: writes the provider YAML and templates.
   Paths: `POST /v1/speech/render` and `POST /v1/speech/jobs/result`. The
   response is JSON with base64 audio, a request identifier, a character
   count, a duration, and optional word timings. Scenario variants (no
   timings, MP3 audio, ignored language) are selected by a field the probe
   adapter sets in the request body from its test configuration, so one
   provider file serves every scenario; failures use `X-Mock-Status` and
   `X-Vidai-Chaos-Malformed`.
5. `tests/steps/speech_probe_adapter.py`: `ProbeSpeechAdapter`, about 150
   lines, using `httpx.AsyncClient` and `FilesystemObjectStore`. It maps the
   request to the mock's wire shape, stores decoded audio, builds the result,
   calls `require_conformant_outcome`, and classifies failures (HTTP 429 and
   5xx as retryable `provider`; undecodable body as non-retryable `provider`;
   connection errors as retryable `transport`; non-provider voice kinds as
   `capability` before any call).
6. `tests/features/speech_port_contract.feature` and
   `tests/steps/test_speech_port_contract_steps.py`, as specified above. The
   contract scenarios from step 2 also run against the probe adapter.
7. `tests/test_speech_payload_snapshots.py`: Syrupy snapshots of the request
   payload for the three voice kinds and four execution modes, and of the
   probe adapter's outbound JSON for one request, demonstrating that the
   provider-shaped body is produced only at the adapter edge. Run
   `make lint`; if `ambrleaks` flags a deterministic identifier, add it to
   `ambrleaks.toml`.

### `EP-M4` documentation, ADR, roadmap tick, and delivery closure

Gaps: `GAP-doc-drift`, `GAP-controls-owner`. Decisions: D3, D4.

1. New ADR at the next free number (`0034` at the base revision),
   `docs/adrs/adr-NNNN-tts-port-request-and-result-contracts.md`, with Status,
   Date, Context and problem statement, Decision drivers, Options considered,
   Decision outcome, and Consequences. It records D2 to D10 and D13, the
   staged ownership of cues, pronunciation, controls, and the capability
   descriptor version, and the fingerprint versioning rule.
2. ADR-011: add an `Amended by ADR-NNNN (date)` banner and an `## Amendments`
   section stating that the request and result field lists are delivered in
   stages, without rewriting the original decision.
3. `docs/episodic-podcast-generation-system-design.md`, "Speech synthesis
   contracts": reference the new ADR, name the concrete types, state the
   conformance rule and the two-method port, and mark which listed request
   fields arrive with which roadmap item.
4. `docs/developers-guide.md`: new section "Speech synthesis contracts"
   covering the package layout, how to build a request, the adapter
   obligations, the fingerprint and `contract_version` rule, the keyword-only
   dataclass convention (D12), the shared contract scenarios and how a new
   adapter joins them, and the Vidai Mock speech provider fixture.
5. `docs/repository-layout.md`: add `episodic/speech/`. `docs/contents.md`:
   add the ADR and this ExecPlan.
6. `docs/users-guide.md`: no change, because no user-visible behaviour
   changes. Record that conclusion in `Outcomes & retrospective`.
7. `docs/roadmap.md`: mark `3.1.1` done (`- [x]`). If D4 option (a) was
   approved, add the controls sub-bullet under `3.1.4`.
8. Search for stale claims and reconcile:
   `grep -rn "TTSPort" docs --include=*.md | grep -v execplans`.
9. Run every gate, record sizes, update this plan, and set Status to
   `COMPLETE`.

## Milestones and plateaus

- `EP-M1`. Outcome: request values and fingerprints exist, are gated, and are
  tested; nothing depends on absent result types. Requirements:
  `REQ-identity`, `REQ-request-fields`, `REQ-trace`, `REQ-hex`. Evidence: the
  `EP-M1` focused command and all four code gates pass. Conformance check: no
  module outside `episodic/speech/` changed except `pyproject.toml`; Hecate
  lists every new module; Skylos entries within tolerance; no provider
  parameter name in the model. Recovery: revert the milestone's commits.
  Remaining gaps: results, port, policy, behaviour, documentation.
  Compatibility decision: none.
- `EP-M2`. Outcome: the full contract and the conformance policy exist.
  Requirements: `REQ-result-fields`, `REQ-no-silent-drop`. Evidence: the
  `EP-M2` focused command and all four code gates pass. Conformance check:
  port has exactly two methods; no bytes or URLs in any value; violation
  codes each have a test row. Recovery: revert the milestone's commits.
  Remaining gaps: cross-boundary evidence, documentation. Compatibility
  decision: none.
- `EP-M3`. Outcome: the contract is shown to be implementable over HTTP,
  including failures. Requirements: `REQ-neutral`, `REQ-trace`. Evidence: the
  nine scenarios pass against a live Vidai Mock; contract scenarios pass for
  both implementations. Conformance check: the probe adapter lives only under
  `tests/`; any contract change it forced is recorded in `Decision log` and
  reflected in `EP-M1` or `EP-M2` tests. Recovery: revert the milestone's
  commits. Remaining gaps: documentation. Compatibility decision: none.
- `EP-M4`. Outcome: documentation, ADR, and roadmap agree with the code.
  Gaps closed: `GAP-doc-drift`, `GAP-controls-owner`. Evidence: `make
  markdownlint` and `make nixie` pass; the stale-claim search is reconciled.
  Recovery: revert the documentation commits. Compatibility decision: none.

## Concrete steps

Run from the repository root:

```bash
git branch --show-current
# 3-1-1-tts-port-request-and-result-contracts
BR=$(git branch --show-current)
export UV_PYTHON=3.14
make fmt 2>&1 | tee /tmp/fmt-episodic-$BR.out
make check-fmt 2>&1 | tee /tmp/check-fmt-episodic-$BR.out
make typecheck 2>&1 | tee /tmp/typecheck-episodic-$BR.out
make lint 2>&1 | tee /tmp/lint-episodic-$BR.out
make test 2>&1 | tee /tmp/test-episodic-$BR.out
make markdownlint 2>&1 | tee /tmp/markdownlint-episodic-$BR.out
make nixie 2>&1 | tee /tmp/nixie-episodic-$BR.out
```

Run the gates one after another, never in parallel, at the end of every
milestone, and commit after each passing step. `UV_PYTHON=3.14` stops `make`
from rebuilding `.venv` on a newer interpreter that lacks wheels. `make test`
needs `vidaimock` 0.2.8 or later on `PATH` (CI pins 0.3.1); check with
`vidaimock --version`. The first build compiles Rust extensions and may wait
for a shared compile slot; a waiting build is not hung.

## Validation and acceptance

The item is accepted when:

1. `make check-fmt`, `make typecheck`, `make lint`, and `make test` pass on
   the final commit, and `make markdownlint` and `make nixie` pass.
2. The nine scenarios in `tests/features/speech_port_contract.feature` pass
   against a live Vidai Mock process.
3. `python -c "import episodic.speech as s; print(sorted(s.__all__))"` lists
   the port, the request and result values, the fingerprint functions, and
   the conformance functions.
4. `uv run hecate check` passes and `tests/test_speech_architecture.py`
   confirms every speech module is in `domain_ports`.
5. The recorded negative control shows the fingerprint property failing when
   a field is dropped from the projection.
6. Sizes are within `Tolerances` and recorded in `Outcomes & retrospective`.
7. `docs/roadmap.md` shows `3.1.1` as done.

## Idempotence and recovery

Every step is additive and committed separately, so `git revert` restores the
previous plateau. No migration, no data, and no external service is touched.
Vidai Mock processes are started on ephemeral loopback ports by the harness
and terminated by fixture teardown; a leaked process can be found with
`pgrep -af vidaimock` and belongs to this checkout only if its `--config-dir`
is under this run's pytest temporary directory. Gates do not modify tracked
files except `make fmt` and `make spelling`; if `make spelling` regenerates
`typos.toml` for unrelated reasons, commit that separately.

## Artefacts and notes

Vidai Mock planning probe (0.3.1, `--isolated`, custom provider with matcher
`^/v1/speech/synthesize$`, a status expression, and an error template):

```plaintext
POST with Idempotency-Key: abc
  -> 200 {"audio_base64":"UklGRg==","request_id":"req-abc","chars":8, ...}
POST with X-Mock-Status: 429        -> 429 {"error":{"status":429,...}}
POST ?chaos_status=503              -> 503 {"error":{"status":503,...}}
POST with X-Vidai-Chaos-Malformed   -> 200 "This is not valid JSON { missing_brace"
```

Custom response headers, `GET`, and raw binary bodies were not honoured.

Skylos planning probe (skylos 4.33.2), on a scratch `episodic/speech/` package
with two value modules, a port, and a conformance module:

```plaintext
No facade:
  unused function: speech_result_violations, require_conformant_result,
  their private helpers, _require_token, _normalize_tag,
  SpeechRequest.fingerprint
Facade re-exporting every public name through __all__:
  unused function: _require_token      (called only from __post_init__)
  unused function: _normalize_tag      (called only from __post_init__)
Entry-point rule on a class: the class was accepted, its methods and the
  helpers they call were still reported.
```

The duplication gate passed on the same scratch package. The scratch files
were deleted and are not part of this branch.

## Interfaces and dependencies

Public surface of `episodic.speech` at the end of `EP-M2` (field lists
abridged to names; all dataclasses are frozen, slotted, and keyword-only):

```python
# source.py
class TeiTurnSource:
    episode_id: uuid.UUID
    tei_revision: int
    tei_content_hash: str
    segment_id: str | None
    turn_id: str
    speaker_id: str | None

# language.py
class LanguageHint:
    text_language: str
    accent: str | None = None

# voices.py
class ProviderVoiceRef: provider: str; voice_id: str
class ManagedVoiceProfileRef: profile_id: str
class ReferenceAudioVoiceRef: object_key: str; content_hash: str; consent_record_id: str
type VoiceReference = ProviderVoiceRef | ManagedVoiceProfileRef | ReferenceAudioVoiceRef

# requests.py
class SpeechRequest:
    source: TeiTurnSource
    text: str
    voice: VoiceReference
    output: OutputPreferences
    execution_mode: SpeechExecutionMode
    text_normalization: TextNormalizationPolicy
    verbatim: VerbatimRequirement
    idempotency_key: IdempotencyKey
    language: LanguageHint | None = None

# fingerprint.py
SPEECH_CONTRACT_VERSION: typ.Final = 1
def speech_request_payload(request: SpeechRequest) -> dict[str, object]: ...
def speech_request_fingerprint(request: SpeechRequest) -> str: ...

# results.py
class SpeechResult:
    idempotency_key: IdempotencyKey
    request_fingerprint: str
    artefact: AudioArtefact
    transcript: Transcript | None
    word_timings: tuple[WordTiming, ...] | None
    timing_basis: TimingBasis | None
    warnings: tuple[SpeechWarning, ...]
    usage: SpeechUsage
    provenance: SpeechProvenance

type SpeechOutcome = SpeechResult | SpeechPending

# ports.py
@typ.runtime_checkable
class TTSPort(typ.Protocol):
    async def synthesize(self, request: SpeechRequest) -> SpeechOutcome: ...
    async def resume(
        self, request: SpeechRequest, pending: SpeechPending
    ) -> SpeechOutcome: ...

# conformance.py
def speech_outcome_violations(
    request: SpeechRequest, outcome: SpeechOutcome
) -> tuple[SpeechContractViolation, ...]: ...
def require_conformant_outcome(
    request: SpeechRequest, outcome: SpeechOutcome
) -> SpeechOutcome: ...
```

Imports from outside the package: `episodic.cost.primitives.IdempotencyKey`,
`episodic.cost.ports.UsageSource`,
`episodic.canonical.object_store.validate_object_key`, and
`episodic.json_canonicalization.canonical_json_bytes`, all of which are
`domain_ports` modules. No dependency is added or changed.

## Revision note

- 2026-12-11 (first draft): written from the reconnaissance, provider
  research, and planning probes. Awaiting expert design review and user
  approval; no implementation has started.
