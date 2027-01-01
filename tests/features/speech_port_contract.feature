Feature: TTSPort request and result contracts
  A speech adapter renders one TEI speaker turn and returns a traceable,
  provider-neutral outcome, and the caller's policy refuses any outcome that
  drops a requirement. Paid-for audio is never overwritten or lost.

  Background:
    Given an approved speaker turn "u-12" from revision 7 of an episode

  Scenario: A conformant render is traceable to its script revision
    Given a speech adapter that honours every request
    When the turn is rendered in blocking mode with a provider voice
    Then the outcome conforms to the request
    And the result echoes the request fingerprint and idempotency key
    And the artefact key is derived from the idempotency key, the fingerprint and the attempt

  Scenario: Two independent runs of the same turn never share an artefact key
    Given a speech adapter that honours every request
    When the turn is rendered by audio run "run-a"
    And the identical turn is rendered by audio run "run-b"
    Then the two requests have the same fingerprint
    And the two artefact keys differ
    And the audio stored for "run-a" still matches its recorded content hash

  Scenario: A retry writes beside the earlier attempt, not over it
    Given a speech adapter that honours every request
    When the turn is rendered as attempt 0 and again as attempt 1 of one logical call
    Then both attempts share an idempotency key and a fingerprint
    And each attempt's stored audio still matches its recorded content hash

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

  Scenario: A queued render is resumed and judged from its handle alone
    Given a speech adapter that queues every request
    When the turn is rendered in queued mode
    Then the adapter returns a pending handle carrying the submission
    When the script moves on to revision 8 and the original request is discarded
    And the pending render is resumed from the handle
    Then the outcome conforms to the submission in the handle
    And the result is traceable to revision 7

  Scenario: A resumed render that breaks a requirement is refused from the handle alone
    Given a speech adapter that queues every request and returns no word timings
    When the turn is rendered in queued mode requiring word timings
    And the original request is discarded
    And the pending render is resumed from the handle
    Then the outcome is refused for missing word timings
    And the refusal carries the rejected result with its usage and artefact

  Scenario: A resumed render from a different route is refused
    Given a speech adapter that resumes a handle through a different provider
    When the turn is rendered in queued mode
    And the pending render is resumed from the handle
    Then the outcome is refused for a route that differs from the handle

  Scenario: An expired queued job fails as permanent and expired
    Given a speech adapter whose queued job has expired
    When the pending render is resumed from the handle
    Then the render fails permanently with the reason job expired

  Scenario: A dishonest attestation is caught where the result contradicts it
    Given a speech adapter that attests disabled normalization for a request that enabled it
    When the turn is rendered with text normalization enabled
    Then the outcome is refused for text normalization not honoured

  Scenario: A result that cannot be built after a billed render keeps its evidence
    Given a speech adapter whose provider reports a zero-length duration
    When the turn is rendered in blocking mode with a provider voice
    Then the render fails permanently in the post-render category
    And the failure states that the attempt was billed
    And the failure carries the route, the provider request identifier and the billable usage
    And the failure names stored audio that still exists and matches its content hash

  Scenario: A store failure after a queued render can be recovered without a second charge
    Given a speech adapter that queues every request and whose object store fails once
    When the turn is rendered in queued mode
    And the pending render is resumed from the handle
    Then the render fails transiently in the post-render category
    And the failure carries a pending handle for the same submission
    When the pending render is resumed from the handle in the failure
    Then the outcome conforms to the submission in the handle
    And the provider was called once

  Scenario: Unusable provider evidence does not mask the failure
    Given a speech adapter whose provider returns an unusable request identifier and unusable usage
    And whose provider reports a zero-length duration
    When the turn is rendered in blocking mode with a provider voice
    Then the render fails permanently in the post-render category
    And the failure carries no provider request identifier and no usage
    And the failure states that billing is unknown

  Scenario: A render that cannot be pinned is reported for the reuse policy
    Given a speech adapter whose provider reports no model revision
    When the turn is rendered in blocking mode with a provider voice
    Then the outcome conforms to the request
    And the render is reported as not pinned

  Scenario: A managed profile revision changes the render key
    When the same turn is requested with revision 2 and then revision 3 of a managed voice profile
    Then the two render keys differ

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
