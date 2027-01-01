"""Failure and evidence assertions for the speech port scenarios.

The helpers check synthesis error types, billing states, provider evidence,
stored audio, pending handles, and managed-profile render keys.
"""

import typing as typ

from episodic.cost.ports import UsageSource
from episodic.speech.contracts import (
    SpeechBillingState,
    SpeechFailureCategory,
    SpeechFailureReason,
    SpeechSynthesisError,
)
from tests import speech_port_contract_scenarios as scenarios
from tests import speech_support as support
from tests.steps.speech_port_contract_assertions import _stored_matches

_CHECK = "speech contract assertion failed"
if typ.TYPE_CHECKING:
    from tests.steps.speech_port_contract_support import SpeechContractContext


def assert_failure(
    ctx: SpeechContractContext,
    error_type: type[SpeechSynthesisError],
    *,
    category: SpeechFailureCategory | None = None,
    reason: SpeechFailureReason | None = None,
) -> None:
    """Assert the last render raised *error_type* with the classification.

    Parameters
    ----------
    ctx : SpeechContractContext
        Shared scenario state.
    error_type : type[SpeechSynthesisError]
        Expected synthesis error type.
    category : SpeechFailureCategory | None
        Expected failure category.
    reason : SpeechFailureReason | None
        Expected failure reason.
    """
    assert isinstance(ctx.error, error_type), _CHECK
    failure = ctx.error.failure
    if category is not None:
        assert failure.category is category, _CHECK
    if reason is not None:
        assert failure.reason is reason, _CHECK


def assert_billing(ctx: SpeechContractContext, state: SpeechBillingState) -> None:
    """Assert the failure records *state* as its billing state.

    Parameters
    ----------
    ctx : SpeechContractContext
        Shared scenario state.
    state : SpeechBillingState
        Expected billing state.
    """
    assert isinstance(ctx.error, SpeechSynthesisError), _CHECK
    assert ctx.error.failure.billing_state is state, _CHECK


def assert_failure_evidence(ctx: SpeechContractContext) -> None:
    """Assert the failure carries route, provider identifier, and usage.

    Parameters
    ----------
    ctx : SpeechContractContext
        Shared scenario state.
    """
    assert isinstance(ctx.error, SpeechSynthesisError), _CHECK
    failure = ctx.error.failure
    assert failure.route == support.make_route(), _CHECK
    assert failure.provider_request_id is not None, _CHECK
    assert failure.usage is not None, _CHECK
    assert failure.usage.source is UsageSource.PROVIDER, _CHECK
    assert failure.usage.is_complete, _CHECK
    assert failure.usage.billable, _CHECK


def assert_failure_stored_audio(ctx: SpeechContractContext) -> None:
    """Assert the failure names stored audio that still matches its hash.

    Parameters
    ----------
    ctx : SpeechContractContext
        Shared scenario state.
    """
    assert isinstance(ctx.error, SpeechSynthesisError), _CHECK
    stored = ctx.error.failure.stored_audio
    assert stored is not None, _CHECK
    assert _stored_matches(ctx, stored), _CHECK


def assert_failure_pending(ctx: SpeechContractContext) -> None:
    """Assert the failure carries a pending handle for the same submission.

    Parameters
    ----------
    ctx : SpeechContractContext
        Shared scenario state.
    """
    assert isinstance(ctx.error, SpeechSynthesisError), _CHECK
    pending = ctx.error.failure.pending
    assert pending is not None, _CHECK
    assert ctx.submission is not None, _CHECK
    assert ctx.resumed_from is not None, _CHECK
    assert pending.submission == ctx.submission, _CHECK
    assert pending.submission == ctx.resumed_from.submission, _CHECK


def assert_provider_calls(ctx: SpeechContractContext, count: int) -> None:
    """Assert the adapter made exactly *count* provider render calls.

    Parameters
    ----------
    ctx : SpeechContractContext
        Shared scenario state.
    count : int
        Expected provider render call count.
    """
    adapter = ctx.probe_adapter if ctx.wire_mode else ctx.adapter
    assert adapter is not None, _CHECK
    assert scenarios.provider_calls(adapter) == count, _CHECK


def assert_failure_no_provider_evidence(ctx: SpeechContractContext) -> None:
    """Assert the failure carries no provider identifier or usage.

    Parameters
    ----------
    ctx : SpeechContractContext
        Shared scenario state.
    """
    assert isinstance(ctx.error, SpeechSynthesisError), _CHECK
    failure = ctx.error.failure
    assert failure.provider_request_id is None, _CHECK
    assert failure.usage is None, _CHECK


def assert_managed_keys_differ(ctx: SpeechContractContext) -> None:
    """Assert managed voice-profile revisions change the render key.

    Parameters
    ----------
    ctx : SpeechContractContext
        Shared scenario state.
    """
    first, second = ctx.managed_keys
    assert first != second, _CHECK


def assert_result_stored_audio(ctx: SpeechContractContext) -> None:
    """Assert the result's stored audio matches its size and content hash.

    Parameters
    ----------
    ctx : SpeechContractContext
        Shared scenario state.
    """
    assert ctx.result is not None, _CHECK
    assert _stored_matches(ctx, ctx.result.artefact.stored), _CHECK


def assert_result_provider_evidence(ctx: SpeechContractContext) -> None:
    """Assert the result carries a provider request identifier and usage.

    Parameters
    ----------
    ctx : SpeechContractContext
        Shared scenario state.
    """
    assert ctx.result is not None, _CHECK
    assert ctx.result.provenance.provider_request_id is not None, _CHECK
    assert ctx.result.usage.source is UsageSource.PROVIDER, _CHECK
    assert ctx.result.usage.is_complete, _CHECK
    assert ctx.result.usage.billable, _CHECK
