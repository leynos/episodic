"""Snapshot the provider wire payload beside the domain request payload."""

import json
import typing as typ

from episodic.speech.contracts import (
    speech_request_payload,
    speech_submission,
)
from tests import speech_support as support
from tests.steps.speech_probe_support import probe_outbound_payload

if typ.TYPE_CHECKING:
    from syrupy.assertion import SnapshotAssertion


def test_wire_payloads_stay_separate_from_domain_names(
    snapshot: SnapshotAssertion,
) -> None:
    """Provider-shaped names appear at the adapter edge, not in domain payload."""
    request = support.make_request()
    domain_payload = speech_request_payload(speech_submission(request))
    provider_payload = probe_outbound_payload(request)

    assert provider_payload["input_text"] == support.REQUEST_TEXT, (
        "Provider-shaped names appear at the adapter edge, not in domain payload"
    )
    assert support.REQUEST_TEXT not in json.dumps(
        domain_payload,
        sort_keys=True,
    ), "Provider-shaped names appear at the adapter edge, not in domain payload"
    assert "input_text" not in domain_payload, (
        "Provider-shaped names appear at the adapter edge, not in domain payload"
    )
    assert "model" not in domain_payload, (
        "Provider-shaped names appear at the adapter edge, not in domain payload"
    )
    assert "normalize" not in domain_payload, (
        "Provider-shaped names appear at the adapter edge, not in domain payload"
    )
    assert snapshot == {
        "domain_payload": domain_payload,
        "provider_payload": provider_payload,
    }, "Provider-shaped names appear at the adapter edge, not in domain payload"
