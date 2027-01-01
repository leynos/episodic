"""Translate canonical generation data at the launcher service boundary.

The public support types—``CostRecorderFactory``, ``SequentialDraftIds``,
``ClaimedRun``, ``Failure``, ``PersistedTei``, and
``ProviderCallRecordRequest``—keep launcher orchestration independent of
storage and provider representations. The helper services load source text
from canonical :class:`~episodic.canonical.domain.SourceDocument` records or
the object-store port, project resolved host and guest reference-document
bindings, and build the immutable request consumed by ``DraftScriptGenerator``.

The event-payload and provider-record helpers map ``DraftScriptResult`` usage,
provider metadata, and content hashes into generation events and the
``CostRecorderPort`` contract. ``classify_failure`` preserves stable terminal
categories for the API and metrics. These helpers accept the canonical unit
of work and outbound ports supplied by the launcher; they do not open,
commit, or dispose persistence sessions themselves.

Source loading and limits live in :mod:`episodic.generation.launcher_support_sources`,
presenter-profile projection lives in
:mod:`episodic.generation.launcher_support_presenters`, and event/cost/failure
mapping lives in :mod:`episodic.generation.launcher_support_events`. This
module re-exports their public names to preserve the original import path.
"""

import asyncio
import collections.abc as cabc
import dataclasses as dc
import typing as typ
import uuid

from episodic.canonical.episode_errors import EpisodeNotFoundError
from episodic.canonical.generation_routing import (
    GenerationTerminal,
    terminal_outcome,
)
from episodic.generation.draft_script import (
    DraftPresenterProfile,
    DraftScriptRequest,
    DraftScriptResult,
    DraftScriptSource,
)
from episodic.generation.launcher_support_events import (
    NO_DRAFT,
    DraftFailure,
    Failure,
    ProviderCallRecordRequest,
    classify_failure,
    draft_generated_payload,
    provider_call_record,
)
from episodic.generation.launcher_support_presenters import (
    project_presenter_profiles,
)
from episodic.generation.launcher_support_sources import (
    BoundedSourceLoader,
    GenerationSourceLimitError,
    GenerationSourceLimits,
    GenerationSourceLoader,
    SourceDocumentLoader,
    SourceLoadContext,
    SourceLoadRuntime,
    source_from_document,
)
from episodic.logging import get_logger, log_info
from episodic.runtime_providers import Clock

if typ.TYPE_CHECKING:
    import datetime as dt

    from episodic.canonical.domain import CanonicalEpisode, GenerationRun
    from episodic.canonical.execution_deadline import ExecutionDeadline
    from episodic.canonical.unit_of_work_protocols import CanonicalUnitOfWork
    from episodic.cost.pricing_snapshot import PricingSnapshot
    from episodic.cost.recorder import CostRecorderPort

type DraftIdFactoryFactory = cabc.Callable[[], cabc.Callable[[str], str]]

_launcher_logger = get_logger(__name__)

__all__ = [
    "NO_DRAFT",
    "BillableDraft",
    "BoundedSourceLoader",
    "ClaimToken",
    "ClaimedRun",
    "ClaimedRunResult",
    "Clock",
    "CostRecorderFactory",
    "DraftFailure",
    "DraftIdFactoryFactory",
    "Failure",
    "FailureWrite",
    "FailureWriteResult",
    "GenerationSourceLimitError",
    "GenerationSourceLimits",
    "GenerationSourceLoader",
    "PersistedTei",
    "ProofFactory",
    "ProviderCallRecordRequest",
    "RunClaim",
    "SequentialDraftIds",
    "SourceDocumentLoader",
    "SourceLoadContext",
    "SourceLoadRuntime",
    "classify_failure",
    "draft_generated_payload",
    "draft_request",
    "log_launcher_failure",
    "project_presenter_profiles",
    "provider_call_record",
    "require_episode",
    "source_from_document",
]


class CostRecorderFactory(typ.Protocol):
    """Factory that binds a cost recorder to a unit of work."""

    def __call__(self, uow: CanonicalUnitOfWork) -> CostRecorderPort | None:
        """Return a recorder for the active unit of work, or disable recording."""


class SequentialDraftIds:
    """Deterministic per-run TEI id factory."""

    def __init__(self) -> None:
        """Start every prefix counter at zero."""
        self._counts: dict[str, int] = {}

    def __call__(self, prefix: str) -> str:
        """Return the next identifier for a prefix."""
        next_value = self._counts.get(prefix, 0) + 1
        self._counts[prefix] = next_value
        return f"{prefix}-{next_value}"


@dc.dataclass(frozen=True, slots=True)
class ClaimToken:
    """Proof that one invocation won a run's pending-to-running claim.

    ``proof`` is the per-attempt value stored as the run's ``claim_token``; the
    store compares it on every terminal write, so a token is also the writer's
    key to terminate the run. ``run_id`` names the run it belongs to.
    """

    run_id: uuid.UUID
    proof: uuid.UUID | None = None


@dc.dataclass(frozen=True, slots=True)
class ClaimedRun:
    """Generation input loaded after claiming one run.

    ``token`` is the authority this invocation won with; terminal writes name
    it so the store can confirm the writer owns the run.
    """

    run: GenerationRun
    episode: CanonicalEpisode
    sources: tuple[DraftScriptSource, ...]
    presenter_profiles: tuple[DraftPresenterProfile, ...]
    token: ClaimToken


@dc.dataclass(frozen=True, slots=True)
class ClaimedRunResult:
    """One won claim reported as data: the run and its authority token."""

    run: GenerationRun
    token: ClaimToken


#: Source of a per-attempt claim proof. Injecting it lets a test supply a
#: deterministic proof instead of relying on ambient randomness.
type ProofFactory = cabc.Callable[[], uuid.UUID]


@dc.dataclass(slots=True)
class RunClaim:
    """The claim token one launcher invocation holds for the run it drives.

    ``proof`` is a unique per-attempt value stored with the claim, so a lost
    commit acknowledgement is reconciled against an exact attempt rather than
    a timestamp another attempt could share. ``proof_factory`` supplies it, so
    a caller can make the proof deterministic.
    """

    token: ClaimToken | None = None
    proof: uuid.UUID | None = None
    proof_factory: ProofFactory = uuid.uuid4
    #: Set once this invocation's cancellation write has run, so the
    #: scheduler does not repeat it without the invocation's draft.
    cancellation_recorded: bool = False
    #: Set when a failure write retained this invocation's draft and left
    #: the run for retention, so later writes must not terminalize it.
    usage_retained: bool = False

    @property
    def has_recorded_outcome(self) -> bool:
        """Whether a cancellation or retained draft already settled this claim."""
        return self.cancellation_recorded or self.usage_retained

    def __post_init__(self) -> None:
        """Generate the proof from the factory when none was supplied."""
        if self.proof is None:
            self.proof = self.proof_factory()

    def adopt(self, token: ClaimToken) -> None:
        """Record the authority this invocation won.

        The scheduling task is the only caller: it is the one owner of the
        claim, so a component reports the token it adopted and the scheduler
        decides whether to keep it. Every other path reads the proof instead,
        which the store compares, so a lost adoption can never grant authority
        this attempt did not win.
        """
        self.token = token


@dc.dataclass(frozen=True, slots=True)
class FailureWrite:
    """One authorized failure write: the run, its failure, and any draft."""

    run_id: uuid.UUID
    failure: Failure
    draft: DraftScriptResult | None


@dc.dataclass(frozen=True, slots=True)
class FailureWriteResult:
    """Outcome of a failure write attempt.

    Attributes
    ----------
    written : bool
        Whether the terminal failure transaction committed.
    token : ClaimToken | None
        Authority token the committed write used, when written.
    usage_retained : bool
        Whether the invocation's draft is still retained for retry, so a later
        write must not terminalize the run without that usage.
    """

    written: bool
    token: ClaimToken | None = None
    usage_retained: bool = False


@dc.dataclass(frozen=True, slots=True)
class BillableDraft:
    """A draft whose provider call must be costed on any terminal path.

    A session records the draft the moment the provider returns, before its
    ``draft.generated`` event write can be interrupted. When that write
    commits, ``captured_at`` is replaced by the event instant; otherwise it
    holds the provisional session clock reading used to price the draft. A
    snapshot selected before the write was interrupted travels with it so
    preserved usage keeps the same immutable price.

    Attributes
    ----------
    result : DraftScriptResult
        Draft returned by the provider.
    captured_at : datetime.datetime | None
        Committed event instant, or a provisional clock reading when the
        event never committed.
    pricing_snapshot : PricingSnapshot | None
        Pricing snapshot selected before the event write was interrupted,
        when resolution succeeded.
    """

    result: DraftScriptResult
    captured_at: dt.datetime | None = None
    pricing_snapshot: PricingSnapshot | None = None


@dc.dataclass(frozen=True, slots=True)
class PersistedTei:
    """TEI persistence details needed by success event recording."""

    revision: int
    content_hash: str | None


async def require_episode(
    uow: CanonicalUnitOfWork,
    episode_id: uuid.UUID,
) -> CanonicalEpisode:
    """Return an episode or raise the episode-not-found error."""
    episode = await uow.episodes.get(episode_id)
    if episode is None:
        raise EpisodeNotFoundError(episode_id)
    return episode


def log_launcher_failure(
    message: str,
    run_id: uuid.UUID,
    error: Exception,
) -> None:
    """Log one launcher failure event with its run and error type.

    Parameters
    ----------
    message : str
        Event name template naming the failed launcher operation.
    run_id : uuid.UUID
        Run whose operation failed.
    error : Exception
        Failure whose type is logged; the message is not echoed.
    """
    log_info(
        _launcher_logger,
        "%s run_id=%s error_type=%s",
        message,
        run_id,
        type(error).__name__,
    )


def draft_request(
    *,
    claimed: ClaimedRun,
    clock: Clock,
    id_factory_factory: DraftIdFactoryFactory,
    deadline: ExecutionDeadline | None = None,
) -> DraftScriptRequest:
    """Build a draft-generation request from claimed run data."""
    return DraftScriptRequest(
        episode_id=claimed.run.episode_id,
        series_profile_id=claimed.episode.series_profile_id,
        title=claimed.episode.title,
        sources=claimed.sources,
        presenter_profiles=claimed.presenter_profiles,
        clock=clock,
        id_factory=id_factory_factory(),
        deadline=deadline,
    )


async def drain_tasks(tasks: cabc.Iterable[asyncio.Task[None]]) -> None:
    """Await every scheduled background task, ignoring its outcome.

    Parameters
    ----------
    tasks : collections.abc.Iterable[asyncio.Task[None]]
        Background tasks to await; each task's exception is suppressed.
    """
    pending = tuple(tasks)
    if pending:
        await asyncio.gather(*pending, return_exceptions=True)


def terminal_outcome_name(terminal: GenerationTerminal) -> str:
    """Name the span outcome a terminal records.

    Parameters
    ----------
    terminal : GenerationTerminal
        Terminal value the content-generation graph returned.

    Returns
    -------
    str
        ``escalated`` when the terminal records an error category, otherwise
        ``completed``.
    """
    outcome = terminal_outcome(terminal)
    return "escalated" if outcome.error_category is not None else "completed"
