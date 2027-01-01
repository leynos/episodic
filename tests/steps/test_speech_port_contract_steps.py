"""Behavioural tests for TTSPort request and result contracts.

The module loads ``tests/features/speech_port_contract.feature`` through
pytest-bdd and supplies the scenario fixtures and ``Given`` steps that drive
:mod:`speech_port_contract_support`, :mod:`speech_port_contract_render`,
:mod:`speech_port_contract_when_steps`,
and :mod:`speech_port_contract_then_steps`.
"""

import typing as typ

import pytest
from pytest_bdd import given, parsers, scenarios

from episodic.speech.contracts import SpeechContractViolation, SpeechExecutionMode
from tests.steps import speech_port_contract_assertions as assertions
from tests.steps import speech_port_contract_failure_assertions as failures
from tests.steps import speech_port_contract_render as render
from tests.steps import speech_port_contract_support as contract

if typ.TYPE_CHECKING:
    import asyncio
    import collections.abc as cabc
    import pathlib

pytest_plugins = [
    "tests.steps.speech_port_contract_when_steps",
    "tests.steps.speech_port_contract_then_steps",
    "tests.steps.speech_port_contract_failure_then_steps",
]

scenarios("../features/speech_port_contract.feature")


@pytest.fixture
def state(
    tmp_path: pathlib.Path, _function_scoped_runner: asyncio.Runner
) -> cabc.Iterator[contract.SpeechContractContext]:
    """Provide shared scenario state and stop any child process afterward.

    Parameters
    ----------
    tmp_path : pathlib.Path
        Temporary directory for the test.
    _function_scoped_runner : asyncio.Runner
        Function-scoped asyncio runner fixture.

    Yields
    ------
    contract.SpeechContractContext
        Scenario state for the current test.
    """
    state = contract.SpeechContractContext(tmp_path, _function_scoped_runner)
    yield state
    contract.tear_down(state)


@given(
    parsers.parse(
        'an approved speaker turn "{turn_id}" from revision {revision:d} of an episode'
    )
)
def approved_turn(
    state: contract.SpeechContractContext, turn_id: str, revision: int
) -> None:
    """Set the TEI turn source for the scenario.

    Parameters
    ----------
    state : contract.SpeechContractContext
        Shared scenario state.
    turn_id : str
        TEI turn identifier.
    revision : int
        Expected source revision.
    """
    contract.set_approved_turn(state, turn_id, revision)


@given("a speech adapter that honours every request")
def honest_adapter(state: contract.SpeechContractContext) -> None:
    """Configure a fake adapter with no dishonest behaviour.

    Parameters
    ----------
    state : contract.SpeechContractContext
        Shared scenario state.
    """
    contract.use_behaviour(state)


@given("a speech adapter that returns no word timings")
def no_timings(state: contract.SpeechContractContext) -> None:
    """Configure a fake adapter that omits word timings.

    Parameters
    ----------
    state : contract.SpeechContractContext
        Shared scenario state.
    """
    contract.use_behaviour(state, returns_no_timings=True)


@given("a speech adapter that always normalizes text")
def always_normalizes(state: contract.SpeechContractContext) -> None:
    """Configure a fake adapter that always normalizes text.

    Parameters
    ----------
    state : contract.SpeechContractContext
        Shared scenario state.
    """
    contract.use_behaviour(state, always_normalizes=True)


@given("a speech adapter that ignores language hints")
def ignores_language(state: contract.SpeechContractContext) -> None:
    """Configure a fake adapter that ignores language hints.

    Parameters
    ----------
    state : contract.SpeechContractContext
        Shared scenario state.
    """
    contract.use_behaviour(state, ignores_language=True)


@given("a speech adapter that returns MP3 audio")
def returns_mp3(state: contract.SpeechContractContext) -> None:
    """Configure a fake adapter that returns MP3 audio.

    Parameters
    ----------
    state : contract.SpeechContractContext
        Shared scenario state.
    """
    contract.use_behaviour(state, outputs_mp3=True)


@given("a speech adapter that returns an unchecked transcript")
def unchecked_transcript(state: contract.SpeechContractContext) -> None:
    """Configure a fake adapter that returns an unchecked transcript.

    Parameters
    ----------
    state : contract.SpeechContractContext
        Shared scenario state.
    """
    contract.use_behaviour(state, attests_unchecked_transcript=True)


@given("a speech adapter that queues every request")
def queues_every_request(state: contract.SpeechContractContext) -> None:
    """Configure a fake adapter that always returns pending handles.

    Parameters
    ----------
    state : contract.SpeechContractContext
        Shared scenario state.
    """
    contract.use_behaviour(state, queues=True)


@given("a speech adapter that queues every request and returns no word timings")
def queues_without_timings(state: contract.SpeechContractContext) -> None:
    """Configure a queued fake adapter that omits word timings.

    Parameters
    ----------
    state : contract.SpeechContractContext
        Shared scenario state.
    """
    contract.use_behaviour(state, queues=True, returns_no_timings=True)


@given("a speech adapter that resumes a handle through a different provider")
def resumes_elsewhere(state: contract.SpeechContractContext) -> None:
    """Configure a fake adapter that resumes through another route.

    Parameters
    ----------
    state : contract.SpeechContractContext
        Shared scenario state.
    """
    contract.use_behaviour(state, resume_via_other_route=True)


def test_resume_pending_judges_synthesized_queued_handle(
    tmp_path: pathlib.Path,
    _function_scoped_runner: asyncio.Runner,  # ruff: ignore[pytest-fixture-parameter-without-value]  # Supplies the runner.
) -> None:
    """A rejected queued handle is never resumed.

    Parameters
    ----------
    tmp_path : pathlib.Path
        Temporary directory for the test.
    _function_scoped_runner : asyncio.Runner
        Function-scoped asyncio runner fixture.
    """
    state = contract.SpeechContractContext(tmp_path, _function_scoped_runner)
    contract.use_behaviour(state, mismatched_pending=True)
    render.render_turn(state, execution_mode=SpeechExecutionMode.QUEUED)
    for _ in range(2):
        render.resume_pending(state)
        assertions.assert_refused(state, SpeechContractViolation.SUBMISSION_MISMATCH)
    failures.assert_provider_calls(state, 1)


@given("a speech adapter whose queued job has expired")
def expired_job(state: contract.SpeechContractContext) -> None:
    """Configure a fake adapter whose queued job has expired.

    Parameters
    ----------
    state : contract.SpeechContractContext
        Shared scenario state.
    """
    contract.use_behaviour(state, job_expired=True)


@given(
    "a speech adapter that attests disabled normalization for a request that enabled it"
)
def dishonest_attestation(state: contract.SpeechContractContext) -> None:
    """Configure a fake adapter that lies about disabling normalization.

    Parameters
    ----------
    state : contract.SpeechContractContext
        Shared scenario state.
    """
    contract.use_behaviour(state, dishonest_attestation=True)


@given("a speech adapter whose provider reports a zero-length duration")
def zero_duration(state: contract.SpeechContractContext) -> None:
    """Configure a fake adapter whose provider reports zero duration.

    Parameters
    ----------
    state : contract.SpeechContractContext
        Shared scenario state.
    """
    contract.use_behaviour(state, reports_zero_duration=True)


@given("a speech adapter that queues every request and whose object store fails once")
def queued_store_failure(state: contract.SpeechContractContext) -> None:
    """Configure a queued fake adapter whose store fails once.

    Parameters
    ----------
    state : contract.SpeechContractContext
        Shared scenario state.
    """
    contract.use_behaviour(state, queues=True, store_fails_once=True)


@given(
    "a speech adapter whose provider returns an unusable request identifier and "
    "unusable usage"
)
def unusable_evidence(state: contract.SpeechContractContext) -> None:
    """Configure a fake adapter with unusable provider evidence.

    Parameters
    ----------
    state : contract.SpeechContractContext
        Shared scenario state.
    """
    contract.use_behaviour(state, unusable_provider_evidence=True)


@given("whose provider reports a zero-length duration")
def also_zero_duration(state: contract.SpeechContractContext) -> None:
    """Add a zero-length duration to the configured fake adapter.

    Parameters
    ----------
    state : contract.SpeechContractContext
        Shared scenario state.
    """
    contract.update_behaviour(state, reports_zero_duration=True)


@given("a speech adapter whose provider reports no model revision")
def no_model_revision(state: contract.SpeechContractContext) -> None:
    """Configure a fake adapter that reports no model revision.

    Parameters
    ----------
    state : contract.SpeechContractContext
        Shared scenario state.
    """
    contract.use_behaviour(state, reports_no_model_revision=True)


@given("a Vidai Mock speech provider is running")
def vidaimock_running(state: contract.SpeechContractContext) -> None:
    """Start an isolated Vidai Mock provider with the speech fixture.

    Parameters
    ----------
    state : contract.SpeechContractContext
        Shared scenario state.
    """
    contract.start_wire(state)


@given("a probe speech adapter that stores audio in a temporary object store")
def probe_adapter_ready(state: contract.SpeechContractContext) -> None:
    """Create the HTTP probe adapter over a temporary object store.

    Parameters
    ----------
    state : contract.SpeechContractContext
        Shared scenario state.
    """
    contract.configure_probe(state)


@given("the provider rejects the next request with status 429")
def provider_rate_limits(state: contract.SpeechContractContext) -> None:
    """Make the next provider request return HTTP 429.

    Parameters
    ----------
    state : contract.SpeechContractContext
        Shared scenario state.
    """
    contract.add_probe_header(state, "X-Mock-Status", "429")


@given("the provider returns a malformed body")
def provider_malformed(state: contract.SpeechContractContext) -> None:
    """Make the next provider response body malformed.

    Parameters
    ----------
    state : contract.SpeechContractContext
        Shared scenario state.
    """
    contract.add_probe_header(state, "X-Vidai-Chaos-Malformed", "100")
