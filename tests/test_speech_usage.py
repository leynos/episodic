"""Validation tests for speech usage, routing, and provenance values.

The tests check usage metric pairing, route identifiers, provenance ordering,
and timestamp validation. :mod:`speech_result_support` supplies the valid
witnesses.
"""

import dataclasses as dc
import datetime as dt

import pytest

from episodic.cost.ports import UsageSource
from episodic.speech.contracts import (
    SpeechProvenance,
    SpeechRoute,
    SpeechUsage,
)
from tests import speech_result_support as result_support

_NAIVE = dt.datetime(2026, 6, 24, 8, 30)  # ruff: ignore[call-datetime-without-tzinfo]  # Deliberately naive to test rejection.


def test_usage_accepts_provider_and_estimated_sources() -> None:
    """Usage accepts provider and estimated sources with sorted metrics."""
    provider = result_support.make_usage()
    estimated = dc.replace(provider, source=UsageSource.ESTIMATED)

    assert provider.billable == (("input_characters", 25),), (
        "Usage accepts provider and estimated sources with sorted metrics."
    )
    assert estimated.source is UsageSource.ESTIMATED, (
        "Usage accepts provider and estimated sources with sorted metrics."
    )


@pytest.mark.parametrize(
    ("changes", "field"),
    [
        ({"billable": [("input_characters", 25)]}, "billable"),
        ({"billable": (("input_characters", 25, 1),)}, "billable"),
        ({"billable": (("InputCharacters", 25),)}, "billable"),
        ({"billable": (("input_characters", -1),)}, "billable"),
        ({"billable": (("input_characters", True),)}, "billable"),
        (
            {
                "billable": (
                    ("output_audio_milliseconds", 1),
                    ("input_characters", 2),
                )
            },
            "billable",
        ),
        (
            {
                "billable": (
                    ("input_characters", 1),
                    ("input_characters", 2),
                )
            },
            "billable",
        ),
        ({"observed": [("output_audio_milliseconds", 1)]}, "observed"),
        ({"observed": (("output_audio_milliseconds", -1),)}, "observed"),
        ({"source": UsageSource.ROLLUP}, "source"),
        ({"source": "provider"}, "source"),
        ({"is_complete": 1}, "is_complete"),
    ],
)
def test_usage_rejects_invalid_fields(changes: dict[str, object], field: str) -> None:
    """Invalid usage fields are refused with the field named."""
    with pytest.raises((TypeError, ValueError), match=field):
        dc.replace(result_support.make_usage(), **changes)


@pytest.mark.parametrize(
    ("changes", "field"),
    [
        ({"adapter": "Probe"}, "adapter"),
        ({"provider": "in world"}, "provider"),
        ({"model": " model"}, "model"),
        ({"model": ""}, "model"),
        ({"operation": "render\n"}, "operation"),
        ({"operation": 3}, "operation"),
    ],
)
def test_route_rejects_invalid_fields(changes: dict[str, object], field: str) -> None:
    """Invalid route fields are refused with the field named."""
    with pytest.raises((TypeError, ValueError), match=field):
        dc.replace(result_support.make_route(), **changes)


def test_route_accepts_label_model() -> None:
    """A model label may contain internal whitespace and punctuation."""
    route = SpeechRoute(
        adapter="probe",
        provider="fal",
        model="ElevenLabs v3 (turbo)",
        operation="speech_render",
    )

    assert route.model == "ElevenLabs v3 (turbo)", (
        "A model label may contain internal whitespace and punctuation."
    )


def test_provenance_accepts_completion_with_earlier_wall_clock() -> None:
    """Provenance compares absolute instants rather than wall-clock readings."""
    submitted = dt.datetime(
        2020, 11, 1, 1, 50, tzinfo=dt.timezone(dt.timedelta(hours=-7)), fold=0
    )
    completed = dt.datetime(
        2020, 11, 1, 1, 10, tzinfo=dt.timezone(dt.timedelta(hours=-8)), fold=1
    )

    provenance = dc.replace(
        result_support.make_provenance(),
        submitted_at=submitted,
        completed_at=completed,
    )

    assert provenance.completed_at == completed, (
        "Provenance compares absolute instants rather than wall-clock readings."
    )
    equal = dc.replace(
        result_support.make_provenance(),
        submitted_at=completed,
        completed_at=completed,
    )
    assert equal.completed_at == completed, (
        "Provenance compares absolute instants rather than wall-clock readings."
    )


def test_provenance_accepts_optional_fields_and_different_zones() -> None:
    """Provenance accepts absent optionals and aware instants in other zones."""
    zone = dt.timezone(dt.timedelta(hours=2))
    provenance = SpeechProvenance(
        route=result_support.make_route(),
        model_revision=None,
        attempt=0,
        provider_request_id=None,
        submitted_at=result_support.SUBMITTED_AT.astimezone(zone),
        completed_at=result_support.COMPLETED_AT,
    )

    assert provenance.model_revision is None, (
        "Provenance accepts absent optionals and aware instants in other zones."
    )
    assert provenance.completed_at == result_support.COMPLETED_AT, (
        "Provenance accepts absent optionals and aware instants in other zones."
    )


@pytest.mark.parametrize(
    ("changes", "field"),
    [
        ({"route": object()}, "route"),
        ({"model_revision": "model rev"}, "model_revision"),
        ({"model_revision": ""}, "model_revision"),
        ({"attempt": 10_000}, "attempt"),
        ({"attempt": True}, "attempt"),
        ({"provider_request_id": "req 1"}, "provider_request_id"),
        ({"submitted_at": _NAIVE}, "submitted_at"),
        ({"completed_at": _NAIVE}, "completed_at"),
        (
            {
                "submitted_at": result_support.COMPLETED_AT,
                "completed_at": result_support.SUBMITTED_AT,
            },
            "completed_at",
        ),
    ],
)
def test_provenance_rejects_invalid_fields(
    changes: dict[str, object],
    field: str,
) -> None:
    """Invalid provenance fields are refused with the field named."""
    with pytest.raises((TypeError, ValueError), match=field):
        dc.replace(result_support.make_provenance(), **changes)


def test_usage_rejects_bool_metric_value() -> None:
    """A boolean is not accepted as a non-negative metric value."""
    with pytest.raises((TypeError, ValueError), match="billable"):
        SpeechUsage(
            billable=(("input_characters", True),),
            observed=(),
            source=UsageSource.PROVIDER,
            is_complete=True,
        )
