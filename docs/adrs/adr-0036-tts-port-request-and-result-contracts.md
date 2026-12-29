# ADR-036: TTS port request and result contracts

Renumbered from 0035 on 2026-12-29 (duplicate number).

## Status

Accepted, 2026-12-19. Delivers roadmap item `3.1.1`, the request and result
contracts for `TTSPort`.

## Date

2026-12-19.

## Context and problem statement

ADR-011 defines speech synthesis around provider-neutral capability negotiation
and lists a broad request model, but no concrete request or result values
existed. Roadmap item `3.1.1` requires a `TTSPort` request and result contract
that is traceable to the approved Text Encoding Initiative (TEI) script
revision, hides provider parameter names, never loses paid-for audio, and lets
a caller judge whether a provider honoured a request. Providers differ in their
wire names, timing units, formatting of identifiers, and billing behaviour, and
some render paths are queued for later resumption. A contract that cannot tell
a caller what the adapter actually did, or that cannot judge an outcome after
the original request text is gone, would either leak provider vocabulary into
the domain model or silently drop requirements.

## Decision drivers

- Traceability from a stored audio artefact to the TEI turn and script revision
  that produced it (`D2`, `D7`, `D20`).
- No provider parameter names, audio bytes, or URLs in domain values (`D5`,
  `D8`, `D23`).
- Paid-for audio is never overwritten, replaced, or deleted, and a failure
  after a billed provider call keeps every evidence item captured (`D19`,
  `D22`).
- One domain policy judges every adapter's outcome against the request
  requirements, at submission and at resumption (`D9`, `D20`).
- Reuse of a stored render is decided on pinned evidence, never identifiers
  alone (`D21`).
- Staged delivery: each roadmap item owns its part of the request model
  (`D3`, `D4`).

## Options considered

- **Opaque provider passthrough.** Send provider parameter dictionaries
  through a minimal domain request. Rejected: it freezes vendor vocabulary into
  the domain, makes conformance impossible to judge, and prevents capability
  negotiation.
- **Complete request model now.** Add performance cues, pronunciation
  requirements, capability descriptor versions, and speech variation controls
  to the `3.1.1` request. Rejected: their owning types do not exist yet
  (`3.2.2`, `3.2.4`, `3.1.3`), and the developers' guide forbids speculative
  interfaces; the fingerprint rule allows each owning item to add its field
  without breaking existing digests.
- **Staged request model (chosen).** Deliver only the fields roadmap `3.1.1`
  names, and record where each other design-listed field is added.

## Decision outcome

### Values and module layout

`episodic/speech/contracts/` holds frozen, slots, keyword-only dataclasses and
`StrEnum` values, re-exported through a single facade. All collections are
tuples, every value is hashable and picklable, and no value carries audio bytes
or URLs.

- **Request side.** `SpeechRequest` carries `source`, `text`, `voice`,
  `output`, `execution_mode`, `text_normalization`, `verbatim`,
  `idempotency_key`, `attempt`, and optional `language`. `TeiTurnSource` (`D2`)
  names the episode, TEI revision (from 1 to 2,147,483,647), whole-document
  content hash, optional segment identifier, turn identifier, and optional
  speaker. `OutputPreferences` carries the requested `AudioFormat`, format
  substitution policy, and word-timing requirement. `VoiceReference` is a
  closed union of `ProviderVoiceRef`, `ManagedVoiceProfileRef`, and
  `ReferenceAudioVoiceRef` (`D5`). `LanguageHint` carries a BCP 47 language tag
  and optional accent in canonical case (`D6`).
- **Result side.** `SpeechResult` carries the echoed idempotency key and
  request fingerprint, an `AudioArtefact` holding `StoredAudio` (object key,
  prefixed content hash, size), an audio format, and duration; a required
  `SpeechFulfilment` attestation; optional `Transcript` and `WordTimings`;
  warnings; `SpeechUsage`; and `SpeechProvenance` naming the `SpeechRoute`.
  `SpeechPending` carries the text-free `SpeechSubmission`, route, provider job
  identifier, and timestamps (`D8`, `D9`, `D20`).
- **Port.** `TTSPort` has two coroutine methods: `synthesize(request)` and
  `resume(pending)`, both returning `SpeechResult | SpeechPending` (`D10`). A
  streaming implementation is an adapter concern; there is no `cancel`.
  Adapters return outcomes unchecked.
- **Failures.** `SpeechSynthesisError` carries a `SpeechFailure` and has
  transient and permanent subclasses; `SpeechContractViolationError` carries
  the rejected outcome and its violations (`D13`). `SpeechFailure` carries
  category, reason, billing state, echoed key, fingerprint, attempt, route, and
  optional provider request identifier, retry delay, usage, `StoredAudio`, and
  `SpeechPending` (`D22`).

### Digests and artefact ownership

Both digests are functions of the text-free `SpeechSubmission` (`D7`, `D20`),
which replaces script text with its SHA-256 hash and code-point count. The
request fingerprint covers every submission field except the idempotency key
and attempt, including the whole-document TEI hash, so any script edit changes
it. The render key covers only the fields that determine the sound: text,
voice, language, output, normalization, and verbatim. `SPEECH_CONTRACT_VERSION`
changes only when the meaning of an existing field changes, and optional `None`
fields are omitted from the payload so staged additions leave existing digests
stable.

Stored audio has one owner, the logical call (`D19`).
`speech_artefact_object_key(submission)` returns
`speech/renders/<owner>/<fingerprint>/attempt-<n>`, where the owner is the
SHA-256 of the idempotency key's ASCII bytes, the fingerprint omits its
`sha256:` prefix, and the attempt is unpadded decimal. Two audio runs over an
unchanged script share a fingerprint but not an idempotency key, so they never
share an artefact key. An `(idempotency key, attempt)` pair names at most one
provider call; a retry writes a new attempt beside the earlier one. Nothing in
the contract, the fake adapter, or the HTTP probe deletes stored audio, and
they write only the key derived from the request's submission; actually
preventing a repeated `(idempotency key, attempt)` pair from replacing an
existing object depends on the caller obligation and on the create-only write
that roadmap item `3.5.1` must supply, because `ObjectStorePort.put` replaces
an existing key and the filesystem adapter performs that replacement.

### Attestation and caller-side conformance

The adapter must attest in `SpeechFulfilment` what it did: execution mode,
normalization actually applied, whether the language hint was applied, and
whether the render path is verbatim. The caller applies
`require_conformant_outcome(submission, outcome, resumed_from=...)` at
submission and at resumption. The policy compares a result or handle with the
submission, never with the request (on resumption it also compares the
outcome's route with the supplied `resumed_from` handle), returns violations in
enum order, and never raises on constructed values; a violation raises
`SpeechContractViolationError` that keeps the rejected outcome for the cost
ledger. `speech_result_deviations` reports conformant differences a reuse and
cost policy must consider, including `render_not_pinned`.

### Reuse rule

A stored result may stand in for a new submission only when the render keys are
equal; the stored route's provider and model, and its `model_revision` where
one is reported, equal those the selector would use now; and a result deviating
as `render_not_pinned` is younger than a freshness bound the audio run policy
sets, measured from `provenance.completed_at` (`D21`). Managed voice profiles
carry an immutable `profile_revision` from 1 to 2,147,483,647, and reference
audio is pinned by content hash, so a changed profile or clip changes the
render key.

### Failure and billing rules

Once a provider has accepted a call, every exit other than a returned outcome
or task cancellation is a `SpeechSynthesisError` whose `SpeechFailure` carries
the evidence captured so far, raised with `raise ... from` (`D22`). Adapters
capture the provider request identifier and usage first (building each item
independently and dropping an unusable one), store bytes second, and build
contract values last. A post-render failure is never `not_billed`, and a
`not_billed` failure carries no usage, stored audio, or handle. Billing is
`billed` when usage was reported or the success is documented as charged, and
`unknown` otherwise. Transient versus permanent is a type; whether retrying is
safe is decided by `billing_state`. Retrying after `unknown` or `billed`
without provider idempotency is a deliberate policy choice.

### String rules and provider-text helpers

Every string must encode as UTF-8, so no lone surrogate can reach canonical
JSON, pickling, or persistence. Labels and tokens reject control and
line/paragraph separator categories; script text allows tab, line feed, and
carriage return. Lengths are Unicode code points, and strings are never
Unicode-normalized because the fingerprint records what was approved. The
speech object-key rule is narrower than the canonical store rule. Adapters
repair provider-supplied text with `repair_provider_text` and validate provider
identifiers with `usable_provider_token` before building values (`D24`). Every
field accepts only exact standard scalar types (`str`, `int`, `bool`, `tuple`,
`uuid.UUID`) and exact contract value or enum instances; subclasses and hidden
subclass state inside a UUID or timezone are rejected so local or hidden type
state cannot make a value unpicklable (`D27`, `D29`). Timestamp fields accept
only exact `datetime.datetime` values whose `tzinfo` is an exact
`datetime.timezone` with exact offset and name state; custom or local timezone
classes, all `zoneinfo.ZoneInfo` objects (including cached and `no_cache`
instances, because `ZoneInfo.clear_cache()` can make reconstructed timestamps
compare unequal across a DST fold), and datetime subclasses are rejected so
every accepted value stays picklable and keeps deep-copy and reduction equality
independent of process-global caches (`D26`, `D29`, `D30`). Timestamp-bearing
values encode the DST `fold` bit in their pickle state, preserving the accepted
instant across protocols 0 to 5 (`D28`).

These rules are domain value semantics, not a persistence format. A contract
value is required to satisfy `INV-immutable`: equal to a deep copy and a
pickle-reduction reconstruction with the same hash, for every accepted input.
The rejected `ZoneInfo` and subclass inputs are outside that accepted domain
because their equality or reconstruction depends on process-global or
non-importable state. `TTSPort` adapters convert provider or IANA-zone
timestamps to fixed offsets at the boundary; no persistence format is defined
by this item.

### Staged ownership

The following design-listed request fields are delivered by their owning
roadmap items, not by `3.1.1` (`D3`):

- performance cues: `3.2.4`;
- pronunciation requirements and the pronunciation pack hash: `3.2.2`;
- capability descriptor version in the result: `3.1.3`;
- speech variation controls (stability, expressiveness, randomness, guidance,
  speed, seed): `3.1.4` (recorded as a sub-bullet in `docs/roadmap.md`);
- immutable, numbered managed voice-profile revisions: `3.1.4` (recorded as a
  sub-bullet in `docs/roadmap.md`).

`3.6.1` (voice previews) will widen `source` beyond `TeiTurnSource` because
previews speak free text; the payload already tags the source kind.

### Rule to add to `3.5.1`

Roadmap item `3.5.1` (the render registry) must provide a create-only object
write, or an equivalent guard, before it relies on the artefact-key rule at
scale; `ObjectStorePort` currently offers replace-on-put only, so key
uniqueness holds by construction and not by a store-side check.

### Named consumers awaiting facade symbols

The facade's public symbols await these concrete consumers:

- `3.1.3`: the capability registry and selector consume `SpeechRoute`,
  `VoiceReference`, `SpeechRequest`, `SpeechOutcome`, and the violations.
- `3.3.1`: the Inworld adapter implements `TTSPort` and uses
  `repair_provider_text` and `usable_provider_token`; the adapter returns
  outcomes unchecked and its caller applies `require_conformant_outcome`.
- `3.5.1`: the render registry consumes `speech_render_key`,
  `speech_artefact_object_key`, `speech_result_deviations`, and
  `SpeechSubmission`.

Until those consumers land, the facade symbols are exercised directly by
`tests/test_speech_*.py` and the shared contract scenarios.

## Consequences

### Positive

- Providers can be added or compared without changing the domain request or
  result model.
- A resuming worker can judge a render without the original text, using
  `SpeechPending.submission`.
- Retried attempts write beside earlier paid audio, and post-render failures
  keep billable evidence for the cost ledger; store-side non-overwrite awaits
  the create-only guard required from roadmap item `3.5.1`.
- The caller-side policy is one total, pure function shared by every adapter.

### Negative

- Every adapter must build failures and evidence in the prescribed order and
  supply an honest attestation; the shared contract scenarios and the Vidai
  Mock wire fixture exist to keep adapters aligned.
- The request model is intentionally smaller than ADR-011's full list until
  the owning roadmap items land.
- `ObjectStorePort` has no create-only write, so uniqueness of the artefact
  key rests on the key rule until `3.5.1`.

## References

- [ADR-011: Text-to-speech capability negotiation](adr-0011-tts-capability-negotiation.md)
- [ADR-013: Speech synthesis adapters](adr-0013-speech-synthesis-adapters.md)
- [Speech synthesis contracts](../episodic-podcast-generation-system-design.md#speech-synthesis-contracts)
- [Developers' guide](../developers-guide.md#speech-synthesis-contracts)
- Roadmap item `3.1.1` in [docs/roadmap.md](../roadmap.md)
- ExecPlan: `docs/execplans/3-1-1-tts-port-request-and-result-contracts.md`
