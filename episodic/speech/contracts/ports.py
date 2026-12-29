"""Outbound speech synthesis port.

``TTSPort`` is the single-speaker renderer port. The adapter renders one TEI
speaker turn into one stored audio file and returns a result or a pending
handle. It returns outcomes unchecked; the caller applies the conformance
policy from :mod:`episodic.speech.contracts.conformance`.
"""

import typing as typ

if typ.TYPE_CHECKING:
    from episodic.speech.contracts.requests import SpeechRequest
    from episodic.speech.contracts.results import SpeechOutcome, SpeechPending


@typ.runtime_checkable
class TTSPort(typ.Protocol):
    """Single-speaker speech synthesis port.

    Adapter obligations
    -------------------
    - Return outcomes unchecked and attest ``fulfilment`` truthfully.
    - Echo the key, fingerprint, and attempt, and put
      ``speech_submission(request)`` in a pending handle unchanged.
    - Store audio under exactly ``speech_artefact_object_key(submission)``,
      letting the object store compute the hash. Never write to another
      speech key and never delete stored audio.
    - Resolve a managed voice profile at exactly its ``profile_revision`` or
      fail permanently as ``capability`` / ``unsupported``.
    - Report ``model_revision`` whenever the provider states one.
    - Build contract timestamps from exact fixed-offset ``datetime.timezone``
      values; convert a provider or IANA-zone timestamp to a fixed offset at
      this boundary before constructing a pending handle or result.
    - After the provider accepts a call, capture the request identifier and
      usage first, store bytes second, and build values last. From then on,
      every exit except a returned outcome or task cancellation is a
      ``SpeechSynthesisError`` in category ``post_render`` raised with
      ``raise ... from``, carrying each evidence item captured so far. Build
      evidence items individually and drop one that cannot be built.
    - After a provider success response, billing is ``billed`` when usage was
      reported or success is documented as charged, and ``unknown`` otherwise;
      never ``not_billed``.
    - When the provider still holds a finished render, attach it as
      ``pending`` so :meth:`resume` can fetch it without a second charge.
    - Never retry internally after a billing state other than ``not_billed``.
    - On :meth:`resume`, use the route in the handle; with no script text,
      attest transcript verification by hashing or report ``not_checked``.
    - Repair provider-supplied text with ``repair_provider_text`` and add the
      ``provider_text_repaired`` warning when it changes anything.
    - Never put request text in a warning, a message, or a log.

    Caller obligations
    ------------------
    - Scope each idempotency key to one logical call of one run or preview and
      never issue the same ``(key, attempt)`` pair for a second provider call.
    - Compute and persist ``speech_submission(request)`` before calling
      :meth:`synthesize`; persist a pending handle as returned.
    - Apply ``require_conformant_outcome`` to every outcome, passing
      ``resumed_from`` for a resumed one.
    - Record cost from a result, from a rejected outcome, and from any failure
      whose billing state is not ``not_billed``, estimating usage from
      ``submission.text_characters`` when the failure carries none.
    """

    async def synthesize(self, request: SpeechRequest) -> SpeechOutcome:
        """Render one validated speech request.

        Parameters
        ----------
        request : SpeechRequest
            Validated request naming the turn, text, voice, and preferences.

        Returns
        -------
        SpeechOutcome
            A completed result, or a pending handle when the selected mode
            permits a queued or webhook-resumed render.
        """
        raise NotImplementedError

    async def resume(self, pending: SpeechPending) -> SpeechOutcome:
        """Resume a provider-held render from its handle alone.

        Parameters
        ----------
        pending : SpeechPending
            Handle returned by :meth:`synthesize`, carrying the submission and
            route needed to fetch the render without a second charge.

        Returns
        -------
        SpeechOutcome
            The completed result or another pending handle.
        """
        raise NotImplementedError
