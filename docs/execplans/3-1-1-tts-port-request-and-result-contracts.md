# Define the `TTSPort` request and result contracts (3.1.1)

This ExecPlan (execution plan) is a living document. The sections `Constraints`,
`Tolerances`, `Risks`, `Progress`, `Surprises & discoveries`, `Decision log`,
`Outcomes & retrospective`, `Conformance basis`, and `Verification plan` must
be kept up to date as work proceeds.

Status: DRAFT (expert design review applied; awaiting user approval)

Branch: `3-1-1-tts-port-request-and-result-contracts`

Roadmap item: `3.1.1` in `docs/roadmap.md`.

## Purpose / big picture

Episodic turns source documents into scripted podcast episodes. The script is
stored as Text Encoding Initiative (TEI) P5 XML, the canonical record of what
each speaker says. Phase 3 of the roadmap turns approved scripts into audio.
Text-to-speech (TTS) is bought from external providers: Inworld, Chatterbox and
ElevenLabs v3 (both reached through FAL, a hosting service for machine learning
models), and others later. Each provider has a different request shape,
different limits, and different things it can report back.

Episodic follows hexagonal architecture: domain code defines *ports* (Python
`Protocol` interfaces written in the domain's own vocabulary), and *adapters*
implement those ports for one external system each. Roadmap item `3.1.1` asks
for the first speech port: `TTSPort`, the single-speaker renderer that speaks
one TEI speaker turn and returns one editable audio file (a *stem*). This item
defines the port, the *request* value an orchestrator hands to it, and the
*result* value an adapter hands back. It does not implement any provider
adapter (items `3.3.1` to `3.3.5`), the capability registry (`3.1.3`), voice
personas (`3.1.4`), pronunciation packs (`3.2.x`), or dialogue rendering
(`3.1.2`).

Nothing speech-related exists in code today except pricing vocabulary: the
`tts` service kind and the `input_characters` and `output_audio_milliseconds`
usage metrics in `episodic/cost/`. An engineer starting the Inworld adapter
today would have to invent the request and result shapes, and the next adapter
author would invent different ones.

After this change a developer can write:

```python
from episodic.cost.primitives import IdempotencyKey
from episodic.speech.contracts import (
    AudioCodec,
    AudioContainer,
    AudioFormat,
    FormatSubstitution,
    LanguageHint,
    OutputPreferences,
    ProviderVoiceRef,
    SpeechExecutionMode,
    SpeechRequest,
    SpeechResult,
    TeiTurnSource,
    TextNormalizationPolicy,
    TimingRequirement,
    VerbatimRequirement,
    require_conformant_outcome,
    speech_request_fingerprint,
)

request = SpeechRequest(
    source=TeiTurnSource(
        episode_id=episode_id,  # uuid.UUID of the canonical episode
        tei_revision=7,  # episodes.tei_revision
        tei_content_hash="sha256:abab...",  # hash of the whole TEI document
        segment_id=None,  # TEI has no segment element yet
        turn_id="u-12",  # xml:id of the <u> being spoken
        speaker_id="Ada",  # the turn's TEI `who` value
    ),
    text="Welcome back to the show.",
    voice=ProviderVoiceRef(provider="inworld", voice_id="Ashley"),
    language=LanguageHint(text_language="en-GB"),
    output=OutputPreferences(
        audio_format=AudioFormat(
            container=AudioContainer.WAV,
            codec=AudioCodec.PCM_S16LE,
            sample_rate_hz=48_000,
            channel_count=1,
        ),
        substitution=FormatSubstitution.FORBIDDEN,
        word_timings=TimingRequirement.REQUIRED,
    ),
    execution_mode=SpeechExecutionMode.BLOCKING,
    text_normalization=TextNormalizationPolicy.DISABLED,
    verbatim=VerbatimRequirement.VERBATIM,
    idempotency_key=IdempotencyKey("run:42:node:narration:turn:u-12"),
    attempt=0,
)
outcome = await tts.synthesize(request)  # any TTSPort
checked = require_conformant_outcome(request, outcome)  # caller-side policy
assert isinstance(checked, SpeechResult)
assert checked.request_fingerprint == speech_request_fingerprint(request)
```

The observable outcomes are:

- `episodic.speech.contracts` exists, is importable, and contains only
  standard-library and domain imports, enforced by the Hecate architecture gate
  (Hecate is the repository's import-boundary checker).
- Invalid requests and results cannot be constructed: each value object
  refuses bad input in `__post_init__` with a message naming the field.
- Every request has two deterministic SHA-256 digests. The *request
  fingerprint* covers everything, including the TEI identity, so an audio file
  can be traced to the exact script revision and turn. The *render key* covers
  only what determines the sound (text, voice, language, output, normalization,
  verbatim), so an unchanged turn can be recognized after an unrelated edit
  elsewhere in the episode.
- A pure policy function, `speech_outcome_violations`, says whether an outcome
  honours its request. An adapter must *attest* what it actually did (which
  execution mode, which normalization, whether the language hint was applied,
  whether the render path was verbatim), and the policy turns any unmet
  requirement into a named violation. A rejected result is not thrown away: the
  error carries it, so a render the provider has already billed can still be
  recorded.
- Failures are classified in the domain's vocabulary, including whether the
  provider is known to have billed the attempt, so a retry policy can avoid
  paying twice.
- A shared contract suite and a behaviour-driven feature exercise these rules
  against an in-memory fake, and a small test-only HTTP adapter exercises them
  across a real socket against Vidai Mock (a local mock inference server).

No user-facing behaviour changes: no endpoint, command, configuration key, or
database table is added. This item closes the open question in
`docs/adrs/adr-0011-tts-capability-negotiation.md` of what the concrete
`TTSPort` request and result types are, and records the answer in a new
architectural decision record (ADR).

Five decisions need the user's explicit answer before implementation: D3, D4,
D10, D15, and D16 in `Decision log`. Each states a recommended default.

## Constraints

- Hexagonal dependency rule. Every module under `episodic/speech/contracts/`
  belongs to the Hecate `domain_ports` group and may import only the standard
  library, other `domain_ports` modules, and the logging port. No `httpx`,
  `msgspec`, `tei_rapporteur`, `sqlalchemy`, `langgraph`, or `celery` imports.
- No provider parameter names in the domain model. Field, enum, warning, and
  reason names must not be a provider's wire name where that differs from the
  domain concept (`audio_url`, `cfg`, `stability`, `voiceId`, and
  `apply_text_normalization` are examples that must not appear). The opaque
  `provider` key on `ProviderVoiceRef` and on provenance is data, not
  vocabulary.
- TEI stays canonical. The request carries identifiers and hashes of TEI data
  plus the turn's text. It must not become a parallel script schema: no cast
  list, no script structure, no multi-turn content.
- No raw audio bytes and no URLs in contract values. Audio is referenced by
  object-store key, size, and hash; a reference-audio voice is referenced by
  object-store key, hash, and consent record identifier.
- Script text is private. Fields holding script or transcript text are
  excluded from `repr`, never interpolated into exception messages, and never
  placed in the fingerprint payload (which carries a hash and a length).
- Every contract value is a
  `@dc.dataclass(frozen=True, slots=True, kw_only=True)` or an `enum.StrEnum`,
  hashable, and picklable. Collections inside values are tuples.
- No file under `episodic/` or `tests/` may exceed 400 lines (`AGENTS.md`,
  enforced by Pylint `max-module-lines`).
- Ruff limits apply: at most four positional arguments, complexity at most
  eight.
- Existing modules are not changed, with these exceptions: `pyproject.toml`
  (one Hecate prefix, Ruff per-file ignores, Skylos rules if needed),
  `ambrleaks.toml` (only for deterministic test identifiers the snapshot leak
  scanner reports), and the documentation files named in `EP-M4`.
  `episodic/llm/`, `episodic/cost/`, and `episodic/canonical/` are read, not
  edited.
- No new runtime or development dependency, no database migration, and no
  change to the checkpoint allowlist in
  `tests/test_checkpoint_payload_boundaries.py`: nothing persists a speech
  value in this item.
- The project is pre-1.0 (`version = "0.1.0"`) and the package is new, so no
  compatibility layer, alias, or deprecated entry point is written.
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
`docs/` except `docs/execplans/`. Generated Syrupy snapshot files (Syrupy is
the pytest snapshot plug-in) under `tests/__snapshots__/` are excluded from
line counts but count as files.

- Files: more than 40 non-ExecPlan files changed.
- Code: more than 3,800 net lines in total, or more than 1,500 net lines under
  `episodic/`.
- Configuration: more than 60 net lines.
- Documentation: more than 750 net lines.
- Interface: any change to an existing public symbol outside
  `episodic.speech`, or a `TTSPort` method beyond `synthesize` and `resume`.
- Dependencies: any new dependency.
- Architecture: any need to import a non-domain module from the contracts
  package, to return bytes or a URL from the port, or to put a provider
  parameter name in the model.
- Dead-code gate: more than six Skylos exception entries for speech symbols.
  The planning probe needed two.
- Iterations: a gate still failing after three fix attempts.
- Ambiguity: any "needs user decision" item still open when its milestone
  starts.

Budget evidence. Roadmap item `2.6.1` (commit `84ddb9c2`) is the closest
precedent, a port plus domain model with an in-memory adapter. Its plan set 18
files and 1,400 net lines including tests; it landed 20 files and 2,383 net
code lines (858 production, 1,525 test) plus 141 documentation lines, a breach
of about 1.7 times that was recorded, not escalated. `2.5.1` (`d0bdabe3`) set
2,500 net lines and landed 2,015 production and 5,808 test lines. `2.2.7`
(`35b1abae`) estimated 46 files and landed 110. No plan in this set raised its
limits during execution; they were simply exceeded. The pattern is that tests
run at two to three times production size and file counts are underestimated.
This item is estimated at 1,150 production lines in ten small modules with
NumPy docstrings, 2,000 test lines, 30 configuration lines, and 550
documentation lines, in about 33 files. The limits are those estimates plus a
quarter to a third. A breach means the contract has grown beyond the roadmap
bullet and must be cut or split, not that the limit should move.

## Risks

- Risk: a provider bills a render that the caller then rejects or loses, and
  the retry pays again. Severity: high. Likelihood: high once adapters exist.
  Mitigation: designed into the contract now. A contract violation carries the
  rejected result with its usage and artefact (D9); a failure carries a
  `billing_state` and optional usage (D13); adapters return results unchecked
  and the caller applies the policy; the idempotency key is constant across
  attempts and `attempt` is explicit (D7); the object key is derived per
  attempt, so a retry never overwrites an earlier artefact (D8).
- Risk: a queued job's handle is lost or expires before it is resumed.
  Severity: medium. Likelihood: medium. Mitigation: `SpeechPending` carries
  `submitted_at` and `expires_at`, and `job_expired` is a distinct failure
  reason. Persisting the handle and releasing the budget reservation belong to
  the audio-run items (`3.5.1`, `3.5.2`).
- Risk: real provider timings violate tidy invariants (an end a millisecond
  past the duration, overlapping words, empty tokens) and strict construction
  turns billed renders into crashes. Severity: high. Likelihood: high.
  Mitigation: construction checks only types and signs; ordering and range are
  judged by the conformance policy with a stated tolerance, so the result
  survives to be recorded (D8).
- Risk: script text leaks through logs, snapshots, or error messages.
  Severity: medium. Likelihood: medium. Mitigation: the privacy constraint
  above, a redaction test for every text-bearing value, and a fingerprint
  payload that is safe to log.
- Risk: the Skylos dead-code gate treats a contract package with no production
  caller as dead. Severity: high. Likelihood: low after probing. Mitigation: a
  facade that re-exports every public symbol through `__all__` kept everything
  live in the planning probe except private helpers reached only from
  `__post_init__` (see `Artefacts and notes`). Contingency: the "Retaining
  deferred implementation" policy in `docs/developers-guide.md`.
- Risk: the contract is too narrow for a first provider, or too wide and parks
  speculative vocabulary. Severity: medium. Likelihood: medium. Mitigation:
  provider facts in `Context and orientation` were checked field by field; a
  test maps every request field to the rule that judges it; enum members
  without a rule, a scenario, or a named design source were cut in review (D17).
- Risk: near-identical frozen dataclasses trip the duplication gate (the
  `nose` clone detector, every family adjudicated). Severity: low. Likelihood:
  medium. Mitigation: shared validation lives in one module; the probe package
  passed. Prefer extraction, then `make duplication-allow` with a reason.
- Risk: Vidai Mock 0.3.1 cannot serve what the probe adapter needs.
  Severity: low. Likelihood: low. Mitigation: a planning probe confirmed a
  custom provider on a non-chat `POST` path, header and body echo into a JSON
  body, `X-Mock-Status`, and `X-Vidai-Chaos-Malformed`. Custom response headers
  and `GET` are not supported, so the request identifier travels in the body;
  header extraction is therefore left to `3.3.1`.
- Risk: local gates are slow or flaky on the shared host.
  Severity: low. Likelihood: high. Mitigation: set `UV_PYTHON=3.14`; treat
  pytest timeouts above 180 seconds as contention and re-run the suite alone.
- Risk: the next free ADR number changes before implementation.
  Severity: low. Likelihood: medium. Mitigation: take the next free number at
  `EP-M4`; `0034` is free at the base revision.

## Progress

- [x] (2026-11-25) Reconnaissance by a five-agent read-only team and provider
  research through Firecrawl.
- [x] (2026-11-25 to 2026-12-11) Planning probes: Vidai Mock custom speech
  provider, Skylos liveness, duplication gate.
- [x] (2026-12-11) First draft written (commit `536b5bb7`).
- [x] (2026-12-11) Expert design review by three two-person panels applied;
  see `Revision note`.
- [ ] Plan approved by the user, including D3, D4, D10, D15, and D16.
- [ ] `EP-M1` request-side contracts, digests, and gate wiring.
- [ ] `EP-M2` result-side contracts, failures, port, and conformance policy.
- [ ] `EP-M3` shared contract suite, behavioural scenarios, and the Vidai Mock
  wire slice.
- [ ] `EP-M4` documentation, ADR, roadmap tick, and delivery closure.

## Surprises & discoveries

- Observation: no provider examined accepts a client idempotency key for
  synthesis, and FAL retries queued requests itself up to ten times. Evidence:
  provider documentation survey (2026-11-25). Impact: `synthesize` cannot be
  made idempotent by the provider. The contract echoes the key and leaves
  deduplication to the caller's render registry (D7).
- Observation: word timings can be missing from a successful response
  (Inworld returns HTTP 200 without timestamps when alignment fails). Impact:
  required timings must be judged on the result (D9).
- Observation: timing units and text-offset units differ by provider, and
  ElevenLabs returns timings against both original and normalized text. Impact:
  timings are integer milliseconds, carry no text offsets, and state which text
  they tokenize (D8).
- Observation: the TEI produced today has no segment element; turn `xml:id`
  values are per-draft counters (`u-1`, `u-2`); `who` is a display name;
  `CanonicalEpisode.tei_content_hash` is optional; and only the latest TEI
  revision is stored (`episode_tei_history`, roadmap `2.8.1`, is not built).
  Evidence: `episodic/generation/launcher_support.py` (`SequentialDraftIds`),
  `episodic/canonical/domain_episodes.py`,
  `docs/adrs/adr-0018-explicit-versioning-and-history-strategy.md`. Impact: D2,
  and the split between the two digests (D7).
- Observation: Skylos counts a re-export through a package facade as a use but
  does not follow `__post_init__` on classes production code never
  instantiates. Evidence: probe transcript in `Artefacts and notes`. Impact:
  D11.
- Observation: `PricingEngine.price` raises `UnknownPricedMetricError` for any
  usage metric the rate card does not price. Evidence:
  `episodic/cost/engine.py`. Impact: a result must separate what is billable
  from what was merely observed (D8).
- Observation: `canonical_json_bytes` raises `UnicodeEncodeError` on a lone
  surrogate, and Hypothesis `st.text()` does not generate surrogates by
  default. Evidence: expert review, reproduced by hand. Impact: text must be
  validated as UTF-8 encodable, and the property test must generate surrogates
  deliberately.

## Decision log

- D1. Decision: create `episodic/speech/` with the contracts in a subpackage,
  `episodic/speech/contracts/`. Rationale: the design document's vocabulary is
  "speech synthesis contracts", and `DialogueSpeechPort` (`3.1.2`), the
  capability registry (`3.1.3`), and the adapters (`3.3.x`) will share
  `episodic/speech/`. A subpackage lets one Hecate prefix cover every contract
  module without shadowing the adapter prefixes later items add beside it.
  Rejected: `episodic/tts/`, which misnames the dialogue port. Date/Author:
  2026-12-11, planning agent; subpackage adopted from review.
- D2. Decision: the TEI-derived identity is `TeiTurnSource` with `episode_id`
  (`uuid.UUID`), `tei_revision` (positive `int`), `tei_content_hash` (`sha256:`
  plus 64 lower-case hexadecimal digits), `segment_id` (`str | None`), `turn_id`
  (`str`), and `speaker_id` (`str | None`). Rationale: these are the
  identifiers the repository can supply today. `segment_id` is optional because
  no TEI segment element exists yet; `speaker_id` is optional because a
  speakerless turn is emitted as `<p>`. The roadmap's "text revision
  identifiers" are the revision number and content hash together. Where an
  episode row has no stored hash, the caller computes
  `episodic.canonical.hashing.sha256_text(tei_xml)`. Rejected: positional
  locators such as `/TEI/text/body/u[3]`, which shift on edit. Date/Author:
  2026-12-11, planning agent.
- D3. Decision (needs user decision): the request contains only what roadmap
  `3.1.1` lists. Performance cues (`3.2.4`), pronunciation requirements and the
  pack hash (`3.2.2`), and the capability descriptor version in the result
  (`3.1.3`) are added by their owning items. Rationale: accepted ADR-011 and
  the design document list these in the request, so this is a staging of
  ADR-011, and it needs acceptance. Their types do not exist yet, and the
  developers' guide forbids parking speculative interfaces; the roadmap gives
  each a later owner that "Requires 3.1.1". The fingerprint rule in D7 makes
  each addition non-breaking. Option (b): add opaque placeholder fields now,
  which freezes nothing useful. Recommended: (a), stage them. `EP-M4` records
  the staging as an amendment to ADR-011. Date/Author: 2026-12-11, planning
  agent; awaiting user.
- D4. Decision (needs user decision): speech variation controls (stability,
  expressiveness, randomness, guidance, speed, seed) are not in the `3.1.1`
  request, and the roadmap gains one sub-bullet under `3.1.4` assigning them
  there, because the design stores "default speech controls" on the voice
  persona. Rationale: the design and ADR-011 list the controls, but no roadmap
  item owns them. Options: (a) recommended, assign to `3.1.4`; (b) add a
  `SpeechControls` value now, about 120 more production lines with no consumer
  to prove the vocabulary; (c) add a new roadmap item. In every case control
  values must be integers, because the canonical JSON encoder used for digests
  does not admit floats. Date/Author: 2026-12-11, planning agent; awaiting user.
- D5. Decision: voice references are a closed union of three frozen values:
  `ProviderVoiceRef(provider, voice_id)`, `ManagedVoiceProfileRef(profile_id)`,
  and `ReferenceAudioVoiceRef(object_key, content_hash, consent_record_id)`.
  Rationale: these are the three kinds the design names. A provider voice binds
  the request to one provider, so the selector in `3.1.3` may only route it to
  adapters for that provider; persona-driven flows use
  `ManagedVoiceProfileRef`, whose `profile_id` is the voice persona identifier
  that `3.1.4` defines and that adapters resolve. A reference-audio voice
  cannot be constructed without a consent record identifier; the contract
  proves the identifier is present, not that consent is valid or unrevoked,
  which `3.1.4` owns. The clip is named by object-store key and hash, never by
  URL: FAL-hosted files are public by default, so upload and URL minting are
  adapter concerns for `3.3.3`. Date/Author: 2026-12-11, planning agent.
- D6. Decision: `LanguageHint` carries `text_language` and optional `accent`,
  each a language tag of the form `language[-Script][-REGION]` from BCP 47 (RFC
  5646), stored in canonical case. `language=None` on the request means "let
  the provider detect"; the literal `auto` is rejected. Rationale: Inworld,
  Google, and Azure take BCP 47 tags; ElevenLabs takes the primary subtag only,
  so adapters can narrow. Variants, extensions, and private-use subtags have no
  consumer and were cut in review. A hint is a preference: an adapter that does
  not apply it must say so (D9). Date/Author: 2026-12-11, planning agent.
- D7. Decision: a request carries `idempotency_key`
  (`episodic.cost.primitives.IdempotencyKey`, 1 to 255 printable ASCII
  characters without spaces) and `attempt` (non-negative `int`). The key names
  the logical call and is the same for every attempt. Two digests are defined.
  `speech_request_fingerprint` is `sha256:` plus the SHA-256 of
  `canonical_json_bytes` over the full payload. `speech_render_key` is the same
  over the render subset: text, voice, language, output, normalization, and
  verbatim. Neither covers the key or the attempt. The text enters as its
  SHA-256 and its length in Unicode code points. A field whose value is `None`
  is omitted from the payload. `SPEECH_CONTRACT_VERSION` changes only when the
  meaning of an existing field changes. Rationale: the design requires one
  workflow-scoped key for the provider call, metering, and the cost ledger, and
  the ledger records a retry attempt separately. Provenance and reuse are
  different questions: the fingerprint changes whenever anything in the episode
  changes (it includes the whole-document hash), while the render key lets
  partial regeneration recognize an unchanged turn. The identity of a reusable
  render is `(render_key, provenance.provider, provenance.model)`, because the
  request is built before a provider is selected. Omitting `None` means the
  optional fields that `3.2.2`, `3.2.4`, and `3.1.4` add later leave every
  existing digest unchanged. The key rules follow the Internet Engineering Task
  Force `Idempotency-Key` header draft. `synthesize` is not idempotent: the key
  is echoed, not enforced. Deduplication belongs to the render registry of the
  audio-run items (`3.5.1`, `3.5.2`). Date/Author: 2026-12-11, planning agent;
  two digests adopted from review.
- D8. Decision: `SpeechResult` carries `idempotency_key`,
  `request_fingerprint`, `artefact`, `fulfilment`, optional `transcript`,
  optional `timings`, `warnings`, `usage`, and `provenance`. Details: durations
  are integer milliseconds; `WordTiming` is `(text, start_ms, end_ms)` with no
  text offsets; `WordTimings` states its `basis` (`request_text` or
  `normalized_text`); `SpeechUsage` separates `billable` from `observed`
  metrics, each a sorted tuple of `(name, value)` pairs; `content_hash` is
  always the prefixed `sha256:` form; the object key is
  `speech_artefact_object_key(request_fingerprint, attempt)`, optionally under
  an adapter-configured prefix. Rationale: integer milliseconds match the
  `output_audio_milliseconds` pricing metric. `billable` holds exactly what the
  provider charges for, in the provider's own units, under names the rate card
  prices, so recording cost never raises `UnknownPricedMetricError`; `observed`
  holds Episodic's own measurements (`input_characters` as code points of the
  request text, `output_audio_milliseconds` as the artefact duration) for
  reconciliation. A per-attempt key means provider-side or caller-side retries
  never overwrite an artefact a checkpoint already references. Adapters store
  bytes through `ObjectStorePort` (without `precomputed_sha256`, so the store
  computes the hash) and return a reference. Text offsets were cut because
  providers disagree on units and no consumer exists. Rejected: reusing
  `episodic.llm.ports.ProviderCallUsage`, which couples speech to the LLM
  package and carries placeholder fields; `types.MappingProxyType` for metrics,
  which makes the value unhashable and unpicklable. Date/Author: 2026-12-11,
  planning agent; revised after review.
- D9. Decision: conformance is a pure domain policy in `conformance.py`,
  applied by the caller, never inside an adapter. Adapters return results
  unchecked. The result's `fulfilment` value is the adapter's mandatory
  attestation of what it did; the policy compares it, and the rest of the
  result, with the request. `SpeechContractViolationError` carries the
  violations and the rejected outcome. Rationale: ADR-011 says adapters must
  not silently drop requested behaviour. Making the attestation a required,
  default-free value means an adapter cannot stay silent, and deriving
  violations from structured fields avoids a second, duplicate channel of
  warning codes that could disagree with them. Caller-side checking keeps one
  definition for every adapter and keeps a rejected but billed result available
  for the cost ledger. The policy can only judge what a result states: an
  adapter that attests falsely is a defect the adapter's own contract scenarios
  (`3.3.6`) must catch. Date/Author: 2026-12-11, planning agent; revised after
  review.
- D10. Decision (needs user decision): `TTSPort` has two coroutine methods.
  `synthesize(request)` returns `SpeechResult | SpeechPending`.
  `resume(pending)` takes only the handle and returns the same union.
  `blocking` and `streaming` must return a result from `synthesize`; `queued`
  and `webhook_resumed` may return a handle. A webhook is a wake-up signal
  only: its payload is never trusted, and the worker it wakes calls `resume`.
  Streaming is a transport choice inside the adapter (bytes stream into the
  object store); the port never yields audio chunks. There is no `cancel`.
  Rationale: the roadmap requires execution mode in the request, and a
  webhook-resumed job cannot be one awaited call that a worker holds open.
  `resume` takes only the handle because the resuming process may not be able
  to rebuild a byte-identical request (script text is not checkpointed, and
  only the latest TEI revision is stored); the caller checks conformance
  against the request it recorded when it submitted. Option (b): ship
  `synthesize` only and let `3.3.3`, the first queue-based adapter, design the
  handle. That is smaller, but leaves two of the four roadmap modes
  inexpressible and forces a port change later. Recommended: (a). Cancellation
  is left to `3.3.3` because no provider cancel semantics have been verified.
  Date/Author: 2026-12-11, planning agent; awaiting user.
- D11. Decision: `episodic/speech/contracts/__init__.py` is a facade that
  re-exports every public symbol through `__all__`; the single prefix
  `episodic.speech.contracts` is added to the Hecate `domain_ports` group;
  `episodic/speech/__init__.py` holds only a docstring. Private validators that
  Skylos still reports get typed entry-point rules with no expiry, whose reason
  states that `__post_init__` is an implicit call boundary Skylos does not
  follow. Rationale: the prefix covers the facade, so the facade is itself
  checked (unlike `episodic/llm/__init__.py`, which is ungrouped) and later
  domain code may import it. `pyproject.toml` already carries the same kind of
  rule for `episodic.cost.pricing_snapshot._require_schema_version`.
  Date/Author: 2026-12-11, planning agent; revised after review.
- D12. Decision: speech dataclasses use `kw_only=True`, which no existing port
  module does. Rationale: the request has eleven fields; positional
  construction would be unreadable. Recorded in the developers' guide as the
  convention for wide contract values. Date/Author: 2026-12-11, planning agent.
- D13. Decision: failures follow the repository's convention of branching on
  exception type. `SpeechError` is the base. `SpeechSynthesisError` carries a
  `SpeechFailure` value (`category`, `reason`, `billing_state`, `attempt`,
  optional `provider_request_id`, `retry_after_seconds`, `usage`, and
  `artefact`) and has two subclasses, `SpeechTransientError` and
  `SpeechPermanentError`. `SpeechContractViolationError` derives from
  `SpeechError` directly. Rationale: callers of `LLMPort` branch on
  `LLMTransientProviderError` versus `LLMProviderResponseError`, so the
  transient and permanent split is a type, and no `is_retryable` flag can
  contradict it. "Transient" means a later attempt may succeed; whether
  retrying is *safe* is answered by `billing_state` (`not_billed`, `billed`,
  `unknown`): with no provider idempotency, retrying after `unknown` risks a
  second charge and must be a deliberate policy choice. `usage` and `artefact`
  make a failure after billing recordable. Categories delivered now are
  `transport`, `provider`, `capability`, and `post_render`; the design's
  `pronunciation_resolution` arrives with `3.2.2`, and its `validation` class
  is the `ValueError` raised at construction. Reasons are `rate_limited`,
  `unavailable`, `timeout`, `authentication`, `quota_exhausted`,
  `content_rejected`, `malformed_response`, `job_expired`, and `unsupported`,
  so a fallback selector can tell a 401 from a 503 from a moderation refusal.
  Date/Author: 2026-12-11, planning agent; redesigned after review.
- D14. Decision: the transcript comparison rule is not defined here. The
  result records `TranscriptVerification` (`not_checked`, `matched`, `drifted`)
  as the adapter attests it, and the policy requires `matched` when the request
  asks for `verbatim_verified`. Rationale: roadmap `3.3.1` owns "verify
  transcripts when the render path is not guaranteed to be verbatim", and the
  comparison needs real provider transcripts to calibrate. Date/Author:
  2026-12-11, planning agent.
- D15. Decision (needs user decision): voice previews (`3.6.1`) speak free
  text that is not derived from TEI. This item keeps `source: TeiTurnSource`
  mandatory; the payload's `source` mapping already carries
  `"kind": "tei_turn"`, so `3.6.1` can widen the field to a union with an ad
  hoc source without changing existing digests. Rationale: the roadmap item
  requires TEI-derived identifiers. Option (b): define the ad hoc source now,
  which adds a variant with no consumer. Recommended: (a). Date/Author:
  2026-12-11, planning agent; awaiting user.
- D16. Decision (needs user decision): behavioural scenarios run against the
  in-memory fake. Vidai Mock is used for one bounded *wire slice*: a test-only
  `ProbeSpeechAdapter` of at most 120 lines and three scenarios (success, HTTP
  429, malformed body). Rationale: the task brief says to use Vidai Mock for
  behavioural testing of inference services, but this item ships no inference
  client, and `docs/developers-guide.md` notes that structural conformance
  tests do not need an inference server. The honest claim for the wire slice is
  narrow: it shows the contract can be populated from an HTTP response and that
  failures map onto the failure vocabulary. It tests test code, so it cannot
  detect a production defect that the fake-backed scenarios miss; its lasting
  value is the reusable Vidai Mock speech fixture and shared scenarios that
  `3.3.1` and `3.3.6` inherit. Option (b): drop the wire slice and leave all
  HTTP evidence to `3.3.1`, saving about 350 test lines. Recommended: (a), on
  the strength of the brief. Date/Author: 2026-12-11, planning agent; awaiting
  user.
- D17. Decision: vocabulary without a rule, a scenario, or a named design
  source is not shipped. Cut in review: a sample-rate allowlist (now a range),
  the `flac`, `ogg`, and `opus` formats, BCP 47 variants, a transcript-source
  enum, text offsets on timings, the `pronunciation_resolution` and
  `validation` failure categories, and the warning codes that duplicated
  structured fields. Rationale: the developers' guide forbids parked
  interfaces, and each cut item can be added by the adapter that first needs
  it. Date/Author: 2026-12-11, planning agent, from review.
- D18. Decision: no model checking or formal proof; see
  `Formal verification decision`. Date/Author: 2026-12-11, planning agent.

## Outcomes & retrospective

Not started. At completion, record the measured sizes against `Tolerances`, the
number of Skylos entries needed, any contract change forced by the scenarios,
and the conclusion that `docs/users-guide.md` needed no change.

## Context and orientation

Base revision inspected: `origin/main` at `bfa9cca4` (2026-12-11).

### Where things are

- `episodic/llm/ports.py` is the model for an outbound provider port:
  `LLMPort` is a `@typ.runtime_checkable` `typ.Protocol` with a coroutine
  method whose stub body is `raise NotImplementedError`; values are frozen,
  slotted dataclasses; enums are `enum.StrEnum`; errors derive from `LLMError`,
  with `LLMTransientProviderError` and `LLMProviderResponseError` as the retry
  split.
- `episodic/cost/primitives.py` defines `IdempotencyKey = typ.NewType(...)`
  with no validator. `episodic/cost/ports.py` defines `UsageSource` (`provider`,
  `estimated`, `rollup`). `episodic/cost/pricing_snapshot.py` binds the metric
  names `input_characters`, `output_audio_milliseconds`, and `requests` to
  units, and requires other names to match `^[a-z][a-z0-9_]{0,63}$`.
  `episodic/cost/recorder.py` (`ProviderCallRecord`) needs an operation name
  and a `retry_attempt` for each recorded call.
- `episodic/canonical/object_store.py` defines `ObjectStorePort`,
  `StoredObject(key, size, sha256)` (bare hexadecimal digest), and
  `validate_object_key`.
  `episodic/canonical/storage/filesystem_object_store.py` is the adapter used
  in tests; its `put` replaces an existing object.
- `episodic/canonical/hashing.py` defines `sha256_text`, returning
  `sha256:<64 hex>`. `episodic/json_canonicalization.py` defines
  `canonical_json_bytes`, which accepts strings, integers, `None`, lists, and
  string-keyed mappings, sorts keys, and emits compact UTF-8.
- `pyproject.toml` holds the Hecate groups (find `name = "domain_ports"`),
  Ruff per-file ignores (find `tests/generation_run_contract_scenarios.py`),
  and Skylos rules (find `tool.skylos.dead_code.entrypoints`).
- `tests/test_architecture_enforcement.py` runs Hecate and guards prefix
  shadowing. `tests/test_port_contracts.py` shows the port-conformance test
  style. `tests/generation_run_contract_scenarios.py` with
  `tests/test_generation_checkpoint_port_contract.py` is the precedent for
  scenario functions shared by several implementations.
- `tests/steps/vidaimock_harness.py` starts Vidai Mock
  (`start_vidaimock_process(context, config_dir, label=...)`) with `--isolated`
  and a per-test `--config-dir` holding `providers/*.yaml` and
  `templates/<name>/*.j2`. A missing binary skips locally and fails in CI.
  `tests/steps/pricing_snapshots_vidaimock.py` shows a provider and template
  written from Python.
- Behaviour-driven tests live in `tests/features/*.feature` with steps in
  `tests/steps/test_*_steps.py`, bound with `@scenario(...)`. Synchronous steps
  run coroutines through the `_function_scoped_runner` fixture
  (`tests/conftest.py`). Async unit tests need `@pytest.mark.asyncio`.
- Snapshots are written to `tests/__snapshots__/<module>.ambr`. The
  `ambrleaks` gate scans them for secret-like strings against the allowlist in
  `ambrleaks.toml`, which lists digests individually, so new digest vectors
  need entries.

### Provider facts the contract was checked against

Gathered from public provider documentation on 2026-11-25. These are design
inputs, not behaviour this item implements.

- Voices: Inworld and ElevenLabs take a provider voice identifier (a name such
  as `Ashley`, which may contain upper-case letters and spaces); Chatterbox via
  FAL takes a reference audio clip.
- Language: BCP 47 at Inworld, Google, and Azure; ISO 639-1 at ElevenLabs;
  none at Chatterbox. ElevenLabs ignores an unsupported language silently.
- Normalization: Inworld and ElevenLabs offer automatic, on, and off;
  Chatterbox offers no control.
- Output: headerless PCM and WAV-wrapped PCM both occur, so container and
  codec are separate fields. Lossy output is commonly MP3.
- Timings: word-level at Inworld, character-level at ElevenLabs (against both
  original and normalized text), none at Chatterbox. Units are float seconds,
  integer milliseconds, or 100-nanosecond ticks.
- Request identifiers arrive in response headers at Inworld, FAL, and
  ElevenLabs; Google returns none, so the identifier is optional.
- Usage: Inworld reports processed characters (UTF-16 units), FAL reports
  billable units, ElevenLabs reports a character cost, Google reports nothing.
- Execution: synchronous, streamed, queued with polling, and queued with a
  webhook all occur. FAL queue results expire about an hour after completion.
- Limits: 2,000 to 5,000 characters for synchronous calls and up to 200,000
  for asynchronous ones. Provider limits belong to capability descriptors
  (`3.1.3`); the domain sets only a hard ceiling.
- Prior art: the Vercel AI SDK `generateSpeech` result carries audio,
  `warnings`, provider metadata, and response records, and has no timing field;
  LiveKit Agents and Pipecat expose capability flags and audio frames. None
  carries source identity, an idempotency key, or a billing state.

### Signposted documentation

- `docs/episodic-podcast-generation-system-design.md`: "Audio Synthesis
  Pipeline", "Speech synthesis contracts", "Speech synthesis observability",
  "Initial speech adapters", "Audio Generation Error Recovery", and the cost
  ledger's reserve, commit, and release flow.
- `docs/adrs/adr-0011-tts-capability-negotiation.md`,
  `docs/adrs/adr-0013-speech-synthesis-adapters.md`,
  `docs/adrs/adr-0012-pronunciation-repository.md`.
- `docs/adrs/adr-0014-hexagonal-architecture-enforcement.md` and the Hecate
  section of `docs/developers-guide.md`.
- `docs/adrs/adr-0015-upload-and-idempotency-ports.md`,
  `docs/adrs/adr-0028-content-addressed-pricing-snapshots.md`, and
  `docs/adrs/adr-0032-cost-accounting-ports-and-pricing-engine.md`.
- `docs/langgraph-and-celery-in-hexagonal-architecture.md`,
  `docs/agentic-systems-with-langgraph-and-celery.md`, and
  `docs/cost-management-in-langgraph-agentic-systems.md`: why values must be
  checkpoint-friendly, why usage is captured per attempt, and why one
  idempotency key spans call and billing.
- `docs/tei-rapporteur-users-guide.md`: how utterances, `xml:id`, and `who`
  appear in TEI.
- `docs/developers-guide.md`: "Retaining deferred implementation", the Skylos
  rules, and the Vidai Mock harness notes. `docs/documentation-style-guide.md`:
  ADR structure.
- `docs/complexity-antipatterns-and-refactoring-strategies.md`: when a
  validator or the policy approaches the complexity limit.
- `docs/async-sqlalchemy-with-pg-and-falcon.md`,
  `docs/testing-async-falcon-endpoints.md`,
  `docs/testing-sqlalchemy-with-pytest-and-py-pglite.md`, and
  `docs/femtologging-users-guide.md` were reviewed and do not apply: this item
  adds no endpoint, no persistence, and no log statement.

### Signposted skills

- `hexagonal-architecture`: port ownership and the dependency rule.
- `python-router`, then `python-data-shapes` (frozen dataclasses, closed
  unions), `python-types-and-apis` (`Protocol`, `NewType`, type aliases),
  `python-errors-and-logging` (exception design), `python-testing` (fixtures,
  shared scenarios, snapshots), and `hypothesis` (property tests).
- `vidai-mock`: provider YAML, templates, and chaos headers.
- `skylos`: dead-code triage if the gate reports a speech symbol.
- `codegraph-mcp`: structural navigation of callers and imports.
- `execplans`: keeping this document current.

## Conformance basis

Upstream artefacts, all at `bfa9cca4`: `docs/roadmap.md` item `3.1.1` and the
`3.1` to `3.6` items that depend on it;
`docs/episodic-podcast-generation-system-design.md`, "Speech synthesis
contracts"; ADR-011 and ADR-013 (accepted); ADR-014; `AGENTS.md`; and
`docs/developers-guide.md`. No Terms of Reference document exists for this
project.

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
- `REQ-billing`: one idempotency key covers the provider call, metering, and
  the ledger, and usage is captured per attempt (design document, cost
  management guide).
- `REQ-hex`: domain and policy logic are separate from port and adapter
  implementations (ADR-014, task brief).

Gaps:

- `GAP-no-package`: no speech package, port, or value exists.
- `GAP-doc-drift`: the roadmap, ADR-011, and the design document list
  different request and result fields.
- `GAP-controls-owner`: speech variation controls have no owning roadmap item.

Trace:

```plaintext
REQ-identity        -> D2       -> EP-M1 -> tests/test_speech_source.py
REQ-request-fields  -> D5-D7    -> EP-M1 -> tests/test_speech_request.py
REQ-trace           -> D7       -> EP-M1 -> tests/test_speech_digest_properties.py
REQ-result-fields   -> D8       -> EP-M2 -> tests/test_speech_results.py
REQ-billing         -> D7, D13  -> EP-M2 -> tests/test_speech_failures.py
REQ-no-silent-drop  -> D9       -> EP-M2 -> tests/test_speech_conformance.py
REQ-hex             -> D11      -> EP-M1 -> make check-architecture
REQ-neutral         -> D5, D16  -> EP-M3 -> tests/features/speech_port_contract.feature
GAP-no-package      -> EP-M1, EP-M2
GAP-doc-drift       -> D3       -> EP-M4 -> new ADR, ADR-011 amendment
GAP-controls-owner  -> D4       -> EP-M4 -> roadmap sub-bullet (if approved)
```

## Verification plan

### Abstract model

A *request* `q` is a tuple of validated values. `payload(q)` is a mapping of
strings, integers, lists, and mappings built from every field except the key
and the attempt. `fp(q)` and `rk(q)` are `sha256:` plus the SHA-256 of the
canonical JSON bytes of `payload(q)` and of its render subset. An *outcome* is
a result `r` or a pending handle `p`. `violations(q, o)` is a tuple of
violation codes in the order of the enum. Malformed values never reach these
functions, because construction raises `ValueError` or `TypeError`.

### Invariants and lemmas

- `INV-construct`: every value object either satisfies its field rules (listed
  in `Interfaces and dependencies`) or cannot be constructed.
- `INV-immutable`: every value is frozen, hashable, equal to a pickle round
  trip of itself, and holds no mutable collection.
- `INV-private-text`: the `repr` of any value, and the message of any
  exception raised by this package, never contains script or transcript text.
- `INV-digest-stable`: `fp(q)` and `rk(q)` do not depend on the idempotency
  key or the attempt.
- `INV-digest-sensitive`: changing any other request field changes `fp(q)`;
  changing any render field changes `rk(q)`; changing only `source` or
  `execution_mode` leaves `rk(q)` unchanged.
- `INV-payload-injective`: `payload` is injective on requests modulo key,
  attempt, and the substitution of the text by its hash and length.
- `INV-payload-safe`: `payload(q)` contains only `str`, `int`, lists, and
  string-keyed mappings, never `None`, `bool`, or `float`, and never the text.
- `INV-language`: canonicalizing a language tag is idempotent and
  case-insensitive, and accepts exactly the `language[-Script][-REGION]` form.
- `INV-rule-coverage`: every field of `SpeechRequest` is classified as
  identity, requirement, preference, or bookkeeping, and every requirement and
  preference has a rule in the policy.
- `INV-conformance-observable`: `violations(q, o)` is empty if and only if
  none of the predicates in the violation table holds for `(q, o)`.
- `L-requirement-not-waivable`: adding warnings to a result never removes a
  violation.
- `L-rejected-result-kept`: `require_conformant_outcome` either returns its
  outcome argument unchanged or raises an error whose `outcome` is that same
  object.
- `L-port-shape`: the fake and the probe adapter are accepted as `TTSPort`
  and their `synthesize` and `resume` are coroutine functions.
- `OBL-attestation` (an adapter obligation, not provable by the policy): an
  adapter's `fulfilment` and transcript verification state what the adapter
  actually did. Discharged per adapter by its contract scenarios; here, for the
  fake and the probe adapter only.

### Axioms (trusted, not verified here)

- `AXIOM-sha256`: `hashlib.sha256` is collision-resistant for practical
  purposes. Boundary: `digests.py`.
- `AXIOM-canonical-json`: `canonical_json_bytes` is deterministic and
  injective for the value kinds in `INV-payload-safe` (sorted keys, compact
  separators, UTF-8). Its determinism is covered by its own tests; its
  injectivity for these kinds follows from JSON's unambiguous grammar and is
  additionally exercised by `INV-digest-sensitive`. Boundary: `digests.py`.
- `AXIOM-vidaimock`: Vidai Mock 0.3.1 serves a custom provider on a `POST`
  path, renders request fields into a JSON body, and honours `X-Mock-Status` and
  `X-Vidai-Chaos-Malformed`. Verified against the real binary by the planning
  probe and by every wire-slice scenario. Boundary:
  `tests/steps/speech_vidaimock.py`.
- `AXIOM-object-store`: `FilesystemObjectStore.put` returns the size and
  SHA-256 of the bytes it stored (`tests/test_filesystem_object_store.py`).
  Boundary: the probe adapter.

### Methods per obligation

Every command below is run as `uv run pytest <artefact> -q`. Each artefact
fails with `ImportError` before its production module exists (the red step) and
the obligation is discharged when it passes with the non-vacuity evidence
stated.

- Obligation: `INV-construct`.
  Method: parameterized tables, one per value, with one accepting and one
  rejecting input per field rule. Rationale: the rules are a finite list of
  independent boundaries. Artefacts: `tests/test_speech_source.py`,
  `tests/test_speech_language.py`, `tests/test_speech_voices.py`,
  `tests/test_speech_audio.py`, `tests/test_speech_request.py`,
  `tests/test_speech_results.py`, `tests/test_speech_usage.py`,
  `tests/test_speech_failures.py`. Non-vacuity: every rejecting row asserts the
  field name in the message; every table has a fully valid witness; named rows
  cover the cases review found (`voice_id="Ashley"`,
  `speaker_id="Ada Lovelace"`, a lone surrogate in `text`, `provider_job_id`
  containing `://`).
- Obligation: `INV-immutable`, `INV-private-text`.
  Method: one parameterized test over a registry of a valid instance of every
  public value type, asserting frozen assignment fails, `hash` works, pickle
  round-trips, and `repr` omits a sentinel string placed in every text field;
  plus a test that every validator's error for a text field omits the sentinel.
  Artefact: `tests/test_speech_value_semantics.py`. Non-vacuity: a companion
  assertion compares the registry with the classes exported by `__all__`, so a
  new value type without an instance fails; the sentinel is asserted present in
  the instance's fields.
- Obligation: `INV-digest-stable`, `INV-digest-sensitive`.
  Method: a parameterized test over `dataclasses.fields(SpeechRequest)`: for
  each field, `dataclasses.replace` with a different valid value, then assert
  the expected effect on each digest from a test-side table (`both`, `fp only`,
  `neither`). Plus Hypothesis properties over generated requests. Rationale:
  the per-field test is a permanent negative control that also catches a field
  added later and forgotten in the projection. Artefacts:
  `tests/test_speech_digest_fields.py`,
  `tests/test_speech_digest_properties.py`. Non-vacuity: the test fails if a
  request field is missing from the table.
- Obligation: `INV-payload-injective`, `INV-payload-safe`.
  Method: Hypothesis property with an independent oracle: a decoder written in
  the test module, `request_from_payload`, rebuilds a request from a payload
  (given the text separately) without calling production projection code, and
  the round trip must equal the original modulo key and attempt. A recursive
  walk asserts the permitted types and that the generated text does not occur
  in the canonical bytes. Artefacts: `tests/test_speech_digest_properties.py`,
  `tests/speech_strategies.py`. Non-vacuity: the strategy labels voice kind,
  execution mode, and presence of each optional field with `hypothesis.event`;
  a companion test uses `hypothesis.find` to show each voice kind and mode is
  reachable. The text strategy draws from all of Unicode except surrogates for
  valid requests, and a separate test draws surrogates deliberately and asserts
  rejection.
- Obligation: digest wire format.
  Method: Syrupy snapshot of payloads and digests for the three voice kinds and
  four modes, plus the literal vector in `Artefacts and notes` asserted as a
  constant; a second snapshot pins every enum's member values. Artefacts:
  `tests/test_speech_digest_vectors.py`, `tests/test_speech_enum_values.py`.
  Non-vacuity: the literal vector was computed independently during planning.
- Obligation: `INV-language`.
  Method: Hypothesis property over tags built constructively from subtag
  strategies with random casing, plus a table of named acceptances (`en`,
  `en-GB`, `zh-Hant-TW`, `es-419`, `yue`) and rejections (`auto`, `en_GB`,
  `english-language`, the empty string, `x-private`, `sl-rozaj`). Artefacts:
  `tests/test_speech_language.py`, `tests/test_speech_language_properties.py`.
  Non-vacuity: no filtering is used; events label which subtags are present.
- Obligation: `INV-rule-coverage`.
  Method: a test-side table maps every `SpeechRequest` field name to its class
  and, for requirements and preferences, to the violation or deviation codes
  that judge it; the test asserts the table's keys equal the dataclass fields
  and that every named code exists and is triggered by a row of the conformance
  truth table. Artefact: `tests/test_speech_rule_coverage.py`. Rationale: this
  is the independent check that no requested behaviour lacks a rule, the gap
  review found in the first draft.
- Obligation: `INV-conformance-observable`, `L-requirement-not-waivable`,
  `L-rejected-result-kept`. Method: a truth table with, per violation code, a
  conformant witness and the single change that triggers exactly that code;
  plus a Hypothesis metamorphic property (a property about how the output
  changes when the input is changed in a known way): build an honest result for
  a generated request with a test-side builder, assert no violations, apply one
  mutation from a test-side mutation table, assert exactly the expected code,
  then append arbitrary warnings and assert the code remains. Artefacts:
  `tests/test_speech_conformance.py`,
  `tests/test_speech_conformance_properties.py`. Non-vacuity: a test asserts
  the mutation table covers every member of `SpeechContractViolation`; events
  label the mutation. Residual gap: the table and the policy share an author,
  which `INV-rule-coverage` mitigates from the request side.
- Obligation: `L-port-shape`, `OBL-attestation` for the two test adapters.
  Method: pytest examples and the shared contract scenarios. Artefact:
  `tests/test_speech_port_contract.py`. Non-vacuity: a deliberately dishonest
  fake configuration (attests `disabled` normalization while the request asked
  `enabled`) must be rejected by the policy in a named scenario.
  `runtime_checkable` checks attribute presence only, so the test also asserts
  `inspect.iscoroutinefunction` for both methods.
- Obligation: `REQ-hex`.
  Method: the Hecate gate, `make check-architecture`, after adding the prefix;
  and a named assertion in `tests/test_speech_value_semantics.py` that
  `episodic.speech.contracts.__all__` equals the public names of its
  submodules. Non-vacuity: before the prefix is added, a temporary
  `import httpx` in a contracts module passes Hecate; after, it fails. Perform
  once in `EP-M1`, record the transcript, and remove the import.

Hypothesis settings follow the repository's per-test convention
(`@settings(max_examples=100)`); no profile is registered and no example
database is committed.

### Formal verification decision

No bounded model checking, state-machine model checking, or formal proof is
planned. The contract has no concurrency, no arithmetic beyond comparisons, and
one two-state transition (pending to result) whose rule is a finite table. The
strongest obligations are injectivity of a projection and a biconditional over
a finite rule set; an independent-decoder round trip, a per-field sensitivity
test, and a truth table with a metamorphic property discharge them with oracles
that do not share code with the implementation. CrossHair, which `make test`
runs for marked contracts, would add path coverage for validators that are
straight-line guards already enumerated by tables. The residual gap is sampled,
not exhaustive, coverage of the request space, and the shared authorship noted
above.

### Behavioural features

Adopted, in `tests/features/speech_port_contract.feature`, with steps in
`tests/steps/test_speech_port_contract_steps.py`. Runner:
`uv run pytest tests/steps/test_speech_port_contract_steps.py -q`. The first
group runs against the in-memory fake and can fail for a defect in
`episodic/speech/contracts/`; the wire slice (D16) runs against Vidai Mock.

```gherkin
Feature: TTSPort request and result contracts
  A speech adapter renders one TEI speaker turn and returns a traceable,
  provider-neutral outcome, and the caller's policy refuses any outcome that
  drops a requirement.

  Background:
    Given an approved speaker turn "u-12" from revision 7 of an episode

  Scenario: A conformant render is traceable to its script revision
    Given a speech adapter that honours every request
    When the turn is rendered in blocking mode with a provider voice
    Then the outcome conforms to the request
    And the result echoes the request fingerprint and idempotency key
    And the artefact key is derived from the fingerprint and the attempt

  Scenario: An unrelated script edit changes the fingerprint but not the render key
    When the same turn text is requested from revision 8 of the episode
    Then the request fingerprint differs from the revision 7 request
    And the render key equals the revision 7 render key

  Scenario: Missing required word timings are refused and the result is kept
    Given a speech adapter that returns no word timings
    When the turn is rendered requiring word timings
    Then the outcome is refused for missing word timings
    And the refusal carries the rejected result with its usage and artefact

  Scenario: Preferred word timings may be absent
    Given a speech adapter that returns no word timings
    When the turn is rendered preferring word timings
    Then the outcome conforms to the request
    And the missing timings are reported as a deviation

  Scenario: Provider-side normalization is refused when the request disabled it
    Given a speech adapter that always normalizes text
    When the turn is rendered with text normalization disabled
    Then the outcome is refused for text normalization not honoured

  Scenario: An unapplied language hint is reported, not hidden
    Given a speech adapter that ignores language hints
    When the turn is rendered with the language hint "en-GB"
    Then the outcome conforms to the request
    And the unapplied language hint is reported as a deviation

  Scenario: A substituted format is refused when substitution is forbidden
    Given a speech adapter that returns MP3 audio
    When the turn is rendered requiring WAV audio with substitution forbidden
    Then the outcome is refused for format substitution

  Scenario: A verified-verbatim request needs a matched transcript
    Given a speech adapter that returns an unchecked transcript
    When the turn is rendered requiring verified verbatim speech
    Then the outcome is refused for a missing verified transcript

  Scenario: A pending handle is refused for a blocking request
    Given a speech adapter that queues every request
    When the turn is rendered in blocking mode with a provider voice
    Then the outcome is refused because a pending handle was not permitted

  Scenario: A queued render is resumed from its handle alone
    Given a speech adapter that queues every request
    When the turn is rendered in queued mode
    Then the adapter returns a pending handle with the request fingerprint
    When the pending render is resumed from the handle
    Then the outcome conforms to the request

  Scenario: An expired queued job fails as permanent and expired
    Given a speech adapter whose queued job has expired
    When the pending render is resumed from the handle
    Then the render fails permanently with the reason job expired

  Scenario: A dishonest attestation is caught where the result contradicts it
    Given a speech adapter that attests disabled normalization for a request that enabled it
    When the turn is rendered with text normalization enabled
    Then the outcome is refused for text normalization not honoured

  Scenario: The contract can be populated across HTTP
    Given a Vidai Mock speech provider is running
    And a probe speech adapter that stores audio in a temporary object store
    When the turn is rendered in blocking mode with a provider voice
    Then the stored audio matches the artefact's size and content hash
    And the result carries the provider request identifier and billable usage
    And the outcome conforms to the request

  Scenario: A rate-limited provider is a transient, unbilled failure
    Given a Vidai Mock speech provider is running
    And the provider rejects the next request with status 429
    When the turn is rendered in blocking mode with a provider voice
    Then the render fails transiently with the reason rate limited
    And the failure states that the attempt was not billed

  Scenario: A malformed success body is a failure with unknown billing
    Given a Vidai Mock speech provider is running
    And the provider returns a malformed body
    When the turn is rendered in blocking mode with a provider voice
    Then the render fails with the reason malformed response
    And the failure states that billing is unknown
```

## Plan of work

All code steps follow Red-Green-Refactor: write the smallest failing test, run
it and see it fail for the stated reason, write the least production code that
passes, then tidy and re-run. Use `@pytest.mark.xfail(strict=True, reason=...)`
for a red test only inside a working step; no `xfail` marker is committed at a
milestone boundary. The exact field rules, enum values, payload shape, and
violation table are in `Interfaces and dependencies`; they are the
specification for these steps.

### `EP-M1` request-side contracts, digests, and gate wiring

Requirements: `REQ-identity`, `REQ-request-fields`, `REQ-trace`, `REQ-hex`.
Decisions: D1, D2, D5, D6, D7, D11, D12.

1. Create `episodic/speech/__init__.py` (docstring only) and
   `episodic/speech/contracts/__init__.py` (facade, initially empty). Add
   `"episodic.speech.contracts"` to the Hecate `domain_ports` prefixes in
   `pyproject.toml`, keeping the list sorted, after performing the Hecate
   negative control described under `REQ-hex`.
2. `_validation.py`: the private validators named in the field rules. Each is
   tested through the first value that uses it.
3. `source.py`: `TeiTurnSource`.
4. `language.py`: `LanguageHint` and `canonical_language_tag`. Compile the
   pattern `[A-Za-z]{2,3}(-[A-Za-z]{4})?(-([A-Za-z]{2}|[0-9]{3}))?` with
   `re.ASCII` and use `fullmatch`; reject `auto` explicitly.
5. `voices.py`: the three references and the `VoiceReference` alias.
6. `audio.py`: `AudioContainer`, `AudioCodec`, `AudioFormat`, and the table
   of valid pairs.
7. `requests.py`: the request-side enums, `OutputPreferences`, and
   `SpeechRequest`.
8. `digests.py`: `SPEECH_CONTRACT_VERSION`, `speech_request_payload`,
   `speech_request_fingerprint`, `speech_render_key`, and
   `speech_artefact_object_key`.
9. Re-export everything from the facade with a sorted `__all__`.
10. Run `make lint`. For each private validator Skylos still reports, add one
    typed entry-point rule (D11). Record the count.

Focused command:

```bash
uv run pytest tests/test_speech_source.py tests/test_speech_language.py \
  tests/test_speech_language_properties.py tests/test_speech_voices.py \
  tests/test_speech_audio.py tests/test_speech_request.py \
  tests/test_speech_digest_fields.py tests/test_speech_digest_properties.py \
  tests/test_speech_digest_vectors.py -q
# red: ImportError for each module before it exists; green: all passed
```

### `EP-M2` result-side contracts, failures, port, and conformance policy

Requirements: `REQ-result-fields`, `REQ-no-silent-drop`, `REQ-billing`.
Decisions: D8, D9, D10, D13, D14.

1. `usage.py`: `SpeechUsage` and `SpeechProvenance`.
2. `results.py`: `AudioArtefact`, `Transcript`, `TranscriptVerification`,
   `TimingBasis`, `WordTiming`, `WordTimings`, `SpeechWarningCode`,
   `SpeechWarning`, `SpeechFulfilment`, `SpeechResult`, `SpeechPending`, and the
   `SpeechOutcome` alias. If the file passes 330 lines, move the timing and
   transcript values to `timings.py` before continuing.
3. `failures.py`: the failure enums, `SpeechFailure`, and the exception
   classes.
4. `ports.py`: `TTSPort`, with NumPy-style docstrings stating the adapter
   obligations listed in `Interfaces and dependencies`.
5. `conformance.py`: `SpeechContractViolation`, `SpeechDeviation`,
   `speech_outcome_violations`, `speech_result_deviations`, and
   `require_conformant_outcome`. Implement as a tuple of small check functions,
   one per rule, applied in enum order.
6. Extend the facade. Add `tests/test_speech_value_semantics.py`,
   `tests/test_speech_enum_values.py`, and
   `tests/test_speech_rule_coverage.py`. Re-run `make lint` and add Skylos
   rules only as in `EP-M1` step 10.

Focused command:

```bash
uv run pytest tests/test_speech_results.py tests/test_speech_usage.py \
  tests/test_speech_failures.py tests/test_speech_conformance.py \
  tests/test_speech_conformance_properties.py \
  tests/test_speech_rule_coverage.py tests/test_speech_value_semantics.py \
  tests/test_speech_enum_values.py -q
```

### `EP-M3` contract suite, behavioural scenarios, and the wire slice

Requirements: `REQ-neutral`, `REQ-trace`, `REQ-no-silent-drop`. Decision: D16.

1. `tests/speech_support.py`: request builders, an honest-result builder, and
   `InMemorySpeechAdapter`, a fake `TTSPort` configured by a small frozen
   behaviour value (honest, no timings, always normalizes, ignores language,
   returns MP3, unchecked transcript, queues, expired job, dishonest
   attestation). It records the requests it received.
2. `tests/speech_port_contract_scenarios.py`: unprefixed scenario functions
   taking a `TTSPort` factory: a blocking render conforms; a queued render
   resumes from the handle alone; two attempts of one logical call share a key
   and fingerprint and produce different artefact keys. Add the file's `assert`
   per-file ignore to `pyproject.toml` beside the generation-run scenario
   modules. `tests/test_speech_port_contract.py` runs them against the fake and
   checks `L-port-shape`.
3. `tests/features/speech_port_contract.feature` and its steps, fake-backed
   scenarios first.
4. If D16 option (a) stands: `tests/steps/speech_vidaimock.py` writes one
   provider on `POST /v1/speech/render` whose JSON response holds base64 audio,
   a request identifier, a billed character count, and a duration; and
   `tests/steps/speech_probe_adapter.py` holds `ProbeSpeechAdapter` (at most
   120 lines, `httpx.AsyncClient` plus `FilesystemObjectStore`). The adapter
   returns results unchecked; the steps apply the policy. Its failure mapping
   is: HTTP 429 to transient, `provider`, `rate_limited`, `not_billed`; an
   undecodable HTTP 200 body to permanent, `provider`, `malformed_response`,
   `unknown`. Run the blocking contract scenario against it as well.
5. `tests/test_speech_wire_snapshot.py` (with the wire slice only): a Syrupy
   snapshot of the probe adapter's outbound JSON beside the domain payload for
   one request, showing that provider-shaped names appear only at the adapter
   edge.
6. Run `make lint`. Add to `ambrleaks.toml` only the deterministic digests
   and identifiers the scanner reports, reusing identifiers already allowlisted
   there where possible.

### `EP-M4` documentation, ADR, roadmap tick, and delivery closure

Gaps: `GAP-doc-drift`, `GAP-controls-owner`. Decisions: D3, D4.

1. New ADR at the next free number (`0034` at the base revision),
   `docs/adrs/adr-NNNN-tts-port-request-and-result-contracts.md`, with Status,
   Date, Context and problem statement, Decision drivers, Options considered,
   Decision outcome, and Consequences. It records D2, D5 to D10, and D13; the
   staged ownership from D3 and D4; the digest rules; and the named consumers
   (`3.1.3`, `3.3.1`, `3.5.1`) that the facade's symbols await.
2. ADR-011: add an `Amended by ADR-NNNN (date)` banner and an `## Amendments`
   section stating that the request and result field lists are delivered in
   stages, without rewriting the original decision.
3. `docs/episodic-podcast-generation-system-design.md`, "Speech synthesis
   contracts": reference the new ADR, name the concrete types, state the
   attestation and caller-side conformance rule, the two digests, the
   two-method port, and which listed request fields arrive with which roadmap
   item.
4. `docs/developers-guide.md`: new section "Speech synthesis contracts"
   covering the package layout; how to build a request; the adapter
   obligations; the digest and `SPEECH_CONTRACT_VERSION` rules; the
   keyword-only convention (D12); the privacy rule for text; how billing state
   should drive retry decisions; the shared contract scenarios and how a new
   adapter joins them; and the Vidai Mock speech fixture.
5. `docs/repository-layout.md`: add `episodic/speech/`. `docs/contents.md`:
   add the ADR.
6. `docs/users-guide.md`: no change, because no user-visible behaviour
   changes. Record that in `Outcomes & retrospective`.
7. `docs/roadmap.md`: mark `3.1.1` done (`- [x]`). If D4 option (a) was
   approved, add the controls sub-bullet under `3.1.4`.
8. Reconcile stale claims found by
   `grep -rn "TTSPort" docs --include=*.md | grep -v execplans`.
9. Run every gate, record sizes, update this plan, and set Status to
   `COMPLETE`.

## Milestones and plateaus

- `EP-M1`. Outcome: request values and digests exist, are gated, and are
  tested. Requirements: `REQ-identity`, `REQ-request-fields`, `REQ-trace`,
  `REQ-hex`. Evidence: the `EP-M1` focused command and the four code gates
  pass. Conformance check: only `pyproject.toml` changed outside the new
  package and tests; Hecate covers the package; Skylos entries within
  tolerance; no provider parameter name in the model; no text in the payload.
  Recovery: revert the milestone's commits. Remaining gaps: results, port,
  policy, behaviour, documentation. Compatibility decision: none.
- `EP-M2`. Outcome: the full contract and the conformance policy exist.
  Requirements: `REQ-result-fields`, `REQ-no-silent-drop`, `REQ-billing`.
  Evidence: the `EP-M2` focused command and the four code gates pass.
  Conformance check: the port has exactly two methods; no bytes or URLs in any
  value; every request field is classified; every violation code has a
  truth-table row. Recovery: revert the milestone's commits. Remaining gaps:
  scenario evidence, documentation. Compatibility decision: none.
- `EP-M3`. Outcome: the rules are demonstrated as behaviour, and (D16) across
  HTTP. Requirements: `REQ-neutral`, `REQ-trace`. Evidence: every scenario
  passes; contract scenarios pass for each implementation. Conformance check:
  test adapters live only under `tests/`; any contract change they forced is in
  `Decision log` and in the `EP-M1` or `EP-M2` tests. Recovery: revert the
  milestone's commits. Remaining gaps: documentation. Compatibility decision:
  none.
- `EP-M4`. Outcome: documentation, ADRs, and roadmap agree with the code.
  Gaps closed: `GAP-doc-drift`, `GAP-controls-owner`. Evidence:
  `make markdownlint` and `make nixie` pass; the stale-claim search is
  reconciled. Recovery: revert the documentation commits. Compatibility
  decision: none.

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
2. Every scenario in `tests/features/speech_port_contract.feature` passes,
   the wire-slice scenarios against a live Vidai Mock process.
3. `python -c "import episodic.speech.contracts as s; print(len(s.__all__))"`
   succeeds, and the literal digest vector in `Artefacts and notes` is
   reproduced by `tests/test_speech_digest_vectors.py`.
4. `make check-architecture` passes with the contracts prefix in
   `domain_ports`, and the recorded negative control shows a forbidden import
   being rejected.
5. Sizes are within `Tolerances` and recorded in `Outcomes & retrospective`.
6. `docs/roadmap.md` shows `3.1.1` as done.

## Idempotence and recovery

Every step is additive and committed separately, so `git revert` restores the
previous plateau. No migration, no data, and no external service is touched.
Vidai Mock processes are started on ephemeral loopback ports by the harness and
terminated by fixture teardown. Gates do not modify tracked files except
`make fmt` and `make spelling`; if `make spelling` regenerates `typos.toml` for
unrelated reasons, commit that separately.

## Artefacts and notes

Literal digest vector, computed independently during planning with
`json.dumps(sort_keys=True, separators=(",", ":"), ensure_ascii=False)` and
SHA-256. The request is the one in `Purpose / big picture`, with
`episode_id = 018f3a1c-7b2e-7c4d-9a51-3f2b6c1d0e9a` and `tei_content_hash`
equal to `sha256:` followed by `ab` thirty-two times. Full payload:

```json
{
  "contract_version": 1,
  "execution_mode": "blocking",
  "language": {"text_language": "en-GB"},
  "output": {
    "channel_count": 1, "codec": "pcm_s16le", "container": "wav",
    "sample_rate_hz": 48000, "substitution": "forbidden",
    "word_timings": "required"
  },
  "source": {
    "episode_id": "018f3a1c-7b2e-7c4d-9a51-3f2b6c1d0e9a", "kind": "tei_turn",
    "speaker_id": "Ada",
    "tei_content_hash": "sha256:abab...abab", "tei_revision": 7,
    "turn_id": "u-12"
  },
  "text": {
    "characters": 25,
    "sha256": "sha256:81763b132cc752cc82e6cb5cef8eb8a5a8a5528f91e84ae2cb85e8be232ce4ff"
  },
  "text_normalization": "disabled",
  "verbatim": "verbatim",
  "voice": {"kind": "provider_voice", "provider": "inworld", "voice_id": "Ashley"}
}
```

```plaintext
request fingerprint
  sha256:d15f9f53231b80bc4971a5b8f9653475bfdb6aa0efbdcba088941bf9150faa12
render key (contract_version, language, output, text, text_normalization,
verbatim, voice)
  sha256:6e5eb8d6a42f7f419bc767e9523576f6ee569e3138a53cff04fca7f56f19f229
```

`segment_id` is `None` and therefore absent. If the implementation produces
different digests for this request, the projection differs from this
specification and one of them must be corrected deliberately.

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

Skylos planning probe (skylos 4.33.2) on a scratch package with two value
modules, a port, and a conformance module:

```plaintext
No facade:
  unused function: speech_result_violations, require_conformant_result,
  their private helpers, _require_token, _normalize_tag,
  SpeechRequest.fingerprint
Facade re-exporting every public name through __all__:
  unused function: _require_token      (called only from __post_init__)
  unused function: _normalize_tag      (called only from __post_init__)
Entry-point rule on a class: the class was accepted; its methods and the
  helpers they call were still reported.
```

The duplication gate passed on the same scratch package. The scratch files were
deleted and are not part of this branch.

## Interfaces and dependencies

Everything below is exported from `episodic.speech.contracts`. All dataclasses
are frozen, slotted, and keyword-only. "Label" means a string of 1 to 255
characters with no control characters and no leading or trailing white space.
"Token" means a label with no white space at all. "Identifier" means a match for
`^[a-z][a-z0-9_]{0,63}$`. "Digest" means `sha256:` plus 64 lower-case
hexadecimal digits. Integer fields reject `bool`.

### Request side

```python
class TeiTurnSource:  # source.py
    episode_id: uuid.UUID
    tei_revision: int  # >= 1
    tei_content_hash: str  # digest
    segment_id: str | None  # token, no leading '#'
    turn_id: str  # token, no leading '#'
    speaker_id: str | None  # label (TEI `who` is a display name)


class LanguageHint:  # language.py
    text_language: str  # canonical language tag
    accent: str | None = None  # canonical language tag


class ProviderVoiceRef:  # voices.py
    provider: str  # identifier
    voice_id: str  # label


class ManagedVoiceProfileRef:
    profile_id: str  # token


class ReferenceAudioVoiceRef:
    object_key: str  # validate_object_key
    content_hash: str  # digest
    consent_record_id: str  # token


type VoiceReference = ProviderVoiceRef | ManagedVoiceProfileRef | ReferenceAudioVoiceRef


class AudioContainer(enum.StrEnum):
    WAV = "wav"
    MP3 = "mp3"
    RAW = "raw"


class AudioCodec(enum.StrEnum):
    PCM_S16LE = "pcm_s16le"
    MP3 = "mp3"


class AudioFormat:  # audio.py
    container: AudioContainer  # pairs: wav+pcm_s16le, raw+pcm_s16le,
    codec: AudioCodec  #        mp3+mp3
    sample_rate_hz: int  # 8_000..192_000
    channel_count: int  # 1 or 2
    bit_rate_bps: int | None = None  # mp3 only; 8_000..512_000


class SpeechExecutionMode(enum.StrEnum):
    BLOCKING = "blocking"
    QUEUED = "queued"
    STREAMING = "streaming"
    WEBHOOK_RESUMED = "webhook_resumed"


class TextNormalizationPolicy(enum.StrEnum):
    AUTOMATIC = "automatic"
    ENABLED = "enabled"
    DISABLED = "disabled"


class VerbatimRequirement(enum.StrEnum):
    BEST_EFFORT = "best_effort"
    VERBATIM = "verbatim"
    VERBATIM_VERIFIED = "verbatim_verified"


class FormatSubstitution(enum.StrEnum):
    ALLOWED = "allowed"
    FORBIDDEN = "forbidden"


class TimingRequirement(enum.StrEnum):
    NONE = "none"
    PREFERRED = "preferred"
    REQUIRED = "required"


class OutputPreferences:  # requests.py
    audio_format: AudioFormat
    substitution: FormatSubstitution
    word_timings: TimingRequirement


class SpeechRequest:
    source: TeiTurnSource
    text: str = dc.field(repr=False)  # has a non-space character; encodes as
    # UTF-8; <= 100_000 code points; passed
    # through with no Unicode normalization
    voice: VoiceReference
    output: OutputPreferences
    execution_mode: SpeechExecutionMode
    text_normalization: TextNormalizationPolicy
    verbatim: VerbatimRequirement
    idempotency_key: IdempotencyKey  # 1..255 printable ASCII, no space
    attempt: int  # >= 0
    language: LanguageHint | None = None
```

Only `language` has a default: every policy is stated at the call site.

```python
SPEECH_CONTRACT_VERSION: typ.Final = 1  # digests.py


def speech_request_payload(request: SpeechRequest) -> dict[str, object]: ...
def speech_request_fingerprint(request: SpeechRequest) -> str: ...
def speech_render_key(request: SpeechRequest) -> str: ...
def speech_artefact_object_key(request_fingerprint: str, attempt: int) -> str:
    """Return 'speech/renders/<64 hex>/attempt-<n>'."""
```

The payload shape is the example in `Artefacts and notes`: top-level keys
`contract_version`, `source`, `text`, `voice`, `output`, `execution_mode`,
`text_normalization`, `verbatim`, and, when present, `language`. Voice kinds are
`provider_voice`, `managed_voice_profile`, and `reference_audio`.
`bit_rate_bps`, `segment_id`, `speaker_id`, and `accent` are omitted when
`None`.

### Result side

```python
class SpeechUsage:  # usage.py
    billable: tuple[tuple[str, int], ...]  # identifier names, values >= 0,
    observed: tuple[tuple[str, int], ...]  # sorted by name, names unique
    source: UsageSource  # provider or estimated; not rollup
    is_complete: bool


class SpeechProvenance:
    adapter: str  # identifier
    provider: str  # identifier
    model: str  # label
    operation: str  # identifier; the priced operation
    attempt: int
    provider_request_id: str | None  # token
    submitted_at: dt.datetime  # timezone-aware
    completed_at: dt.datetime  # timezone-aware, >= submitted_at


class AudioArtefact:  # results.py
    object_key: str  # validate_object_key
    content_hash: str  # digest
    size_bytes: int  # >= 1
    audio_format: AudioFormat
    duration_ms: int  # >= 1


class TranscriptVerification(enum.StrEnum):
    NOT_CHECKED = "not_checked"
    MATCHED = "matched"
    DRIFTED = "drifted"


class Transcript:
    text: str = dc.field(repr=False)
    verification: TranscriptVerification


class TimingBasis(enum.StrEnum):
    REQUEST_TEXT = "request_text"
    NORMALIZED_TEXT = "normalized_text"


class WordTiming:
    text: str = dc.field(repr=False)  # may be empty
    start_ms: int  # >= 0
    end_ms: int  # >= 0


class WordTimings:
    basis: TimingBasis
    words: tuple[WordTiming, ...]  # 1..50_000 entries


class SpeechWarningCode(enum.StrEnum):
    ACCENT_NOT_APPLIED = "accent_not_applied"
    TIMINGS_ADJUSTED = "timings_adjusted"
    PROVIDER_ROUTE_SUBSTITUTED = "provider_route_substituted"


class SpeechWarning:
    code: SpeechWarningCode
    detail: str  # label, <= 500 characters


class SpeechFulfilment:  # the adapter's attestation; no defaults
    execution_mode: SpeechExecutionMode
    text_normalization: TextNormalizationPolicy  # automatic = provider chose
    is_language_hint_applied: bool
    is_verbatim_path: bool


class SpeechResult:
    idempotency_key: IdempotencyKey
    request_fingerprint: str  # digest
    artefact: AudioArtefact
    fulfilment: SpeechFulfilment
    transcript: Transcript | None
    timings: WordTimings | None
    warnings: tuple[SpeechWarning, ...]
    usage: SpeechUsage
    provenance: SpeechProvenance


class SpeechPending:
    idempotency_key: IdempotencyKey
    request_fingerprint: str
    attempt: int
    adapter: str
    provider: str
    provider_job_id: str  # token, must not contain "://"
    submitted_at: dt.datetime
    expires_at: dt.datetime | None


type SpeechOutcome = SpeechResult | SpeechPending
```

`SpeechResult.__post_init__` also rejects one internal contradiction:
`fulfilment.text_normalization` is `disabled` while `timings.basis` is
`normalized_text`. Warnings exist only for facts no structured field states.
`provider_route_substituted` covers a provider silently serving the request
from a different endpoint or region, which FAL and Google document.

### Failures and port

```python
class SpeechFailureCategory(enum.StrEnum):  # failures.py
    TRANSPORT = "transport"
    PROVIDER = "provider"
    CAPABILITY = "capability"
    POST_RENDER = "post_render"


class SpeechFailureReason(enum.StrEnum):
    RATE_LIMITED = "rate_limited"
    UNAVAILABLE = "unavailable"
    TIMEOUT = "timeout"
    AUTHENTICATION = "authentication"
    QUOTA_EXHAUSTED = "quota_exhausted"
    CONTENT_REJECTED = "content_rejected"
    MALFORMED_RESPONSE = "malformed_response"
    JOB_EXPIRED = "job_expired"
    UNSUPPORTED = "unsupported"


class SpeechBillingState(enum.StrEnum):
    NOT_BILLED = "not_billed"
    BILLED = "billed"
    UNKNOWN = "unknown"


class SpeechFailure:
    category: SpeechFailureCategory
    reason: SpeechFailureReason
    billing_state: SpeechBillingState
    attempt: int
    provider_request_id: str | None = None
    retry_after_seconds: int | None = None  # >= 0
    usage: SpeechUsage | None = None
    artefact: AudioArtefact | None = None


class SpeechError(Exception): ...


class SpeechSynthesisError(SpeechError):
    failure: SpeechFailure  # __init__(message, *, failure)


class SpeechTransientError(SpeechSynthesisError): ...


class SpeechPermanentError(SpeechSynthesisError): ...


class SpeechContractViolationError(SpeechError):
    violations: tuple[SpeechContractViolation, ...]
    outcome: SpeechOutcome


@typ.runtime_checkable  # ports.py
class TTSPort(typ.Protocol):
    async def synthesize(self, request: SpeechRequest) -> SpeechOutcome: ...
    async def resume(self, pending: SpeechPending) -> SpeechOutcome: ...
```

Adapter obligations, stated in the `TTSPort` docstrings: return outcomes
unchecked and attest `fulfilment` truthfully; echo the key, the fingerprint,
and the attempt; store audio under `speech_artefact_object_key`, letting the
store compute the hash; raise only `SpeechSynthesisError` subclasses for
provider and transport failures, wrapping any `ValueError` from building a
result as a permanent `post_render` failure with billing state `billed` or
`unknown`; never retry internally after a billing state other than
`not_billed`; delete a stored artefact it does not reference from a result or a
failure; never put request text in a warning, a message, or a log.

### Conformance policy

```python
def speech_outcome_violations(  # conformance.py
    request: SpeechRequest, outcome: SpeechOutcome
) -> tuple[SpeechContractViolation, ...]: ...
def speech_result_deviations(
    request: SpeechRequest, result: SpeechResult
) -> tuple[SpeechDeviation, ...]: ...
def require_conformant_outcome(
    request: SpeechRequest, outcome: SpeechOutcome
) -> SpeechOutcome: ...
```

Request fields are classified as follows. Identity: `source`, `text`, `voice`
(judged through the fingerprint echo). Requirement: `text_normalization` when
not `automatic`, `verbatim` when not `best_effort`, `output.word_timings` when
`required`, `output` when substitution is `forbidden`, and `execution_mode` as
far as the outcome's shape. Preference: `language`, `output.word_timings` when
`preferred`, `output` when substitution is `allowed`, and `execution_mode` as
far as the mode actually used. Bookkeeping: `idempotency_key`, `attempt`
(judged by echo).

Violations (`SpeechContractViolation`), each with its predicate. The first
three apply to both outcome kinds, the fourth to a pending handle, and the rest
to a result:

- `idempotency_key_mismatch`: the outcome's key differs from the request's.
- `request_fingerprint_mismatch`: the outcome's fingerprint differs from
  `speech_request_fingerprint(request)`.
- `attempt_mismatch`: the outcome's attempt (a result's
  `provenance.attempt`) differs from the request's.
- `pending_not_permitted`: the outcome is pending and the mode is `blocking`
  or `streaming`.
- `artefact_key_mismatch`: the artefact key does not end with
  `speech_artefact_object_key(fingerprint, attempt)`.
- `format_substitution_forbidden`: substitution is `forbidden` and the
  artefact's format differs from the requested format. Formats are equal when
  every field is equal, except that a requested `bit_rate_bps` of `None`
  matches any value.
- `text_normalization_not_honoured`: the request says `enabled` or `disabled`
  and `fulfilment.text_normalization` differs.
- `word_timings_missing`: word timings are `required` and `timings` is
  `None`.
- `word_timings_out_of_range`: `timings` is present and any word has
  `end_ms < start_ms`, starts before the previous word's start, or ends more
  than 50 milliseconds after `artefact.duration_ms`.
- `verbatim_not_assured`: `verbatim` is not `best_effort`, the render path is
  not verbatim, and no transcript is `matched`.
- `verified_transcript_missing`: `verbatim` is `verbatim_verified` and the
  transcript is absent or `not_checked`.
- `transcript_drifted`: `verbatim` is not `best_effort` and the transcript is
  `drifted`.

Deviations (`SpeechDeviation`) are derived, never attested twice:
`language_hint_not_applied`, `output_format_substituted`,
`word_timings_unavailable`, `timings_refer_to_normalized_text`,
`execution_mode_substituted`, and `usage_estimated`.

### Dependencies

Imports from outside the package: `episodic.cost.primitives.IdempotencyKey`,
`episodic.cost.ports.UsageSource`,
`episodic.canonical.object_store.validate_object_key`,
`episodic.canonical.hashing.sha256_text`, and
`episodic.json_canonicalization.canonical_json_bytes`, all in `domain_ports`
modules. No dependency is added or changed.

## Revision note

- 2026-12-11 (first draft, commit `536b5bb7`): written from the
  reconnaissance, provider research, and planning probes.
- 2026-12-11 (this revision): applied an expert design review by three panels
  (structure and contracts; failure modes and cost; alternatives and
  verification), two of which returned "Revise" and one "Proceed with
  conditions". Changes: split the single fingerprint into a provenance
  fingerprint and a render key, and removed raw text from the payload (D7);
  moved conformance to the caller, made the rejected result part of the error,
  and replaced attested warning codes with a mandatory `fulfilment` value and
  derived deviations (D9); changed `resume` to take only the handle and gave
  the handle expiry fields (D10); replaced the single exception with a
  transient and permanent split carrying a billing state, usage, and artefact
  (D13); split billable from observed usage and added `attempt`, `operation`,
  and timestamps (D7, D8); relaxed timing construction and moved ordering to
  the policy (D8); moved the contracts to a subpackage under one Hecate prefix
  and corrected the Skylos route (D1, D11); cut unconsumed vocabulary (D17);
  reduced the Vidai Mock work to a bounded wire slice (D16); corrected three
  validation rules that rejected the plan's own examples; added the field
  rules, violation table, and a literal digest vector; added immutability,
  privacy, per-field sensitivity, and rule-coverage obligations; corrected the
  misreported `2.6.1` budget evidence and lowered the limits; and marked D3,
  D10, D15, and D16 as needing the user's decision alongside D4. Remaining
  work: user approval, then `EP-M1`.
