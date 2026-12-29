"""Vidai Mock provider fixtures for the speech contract wire slice.

The mock serves one provider on ``POST /v1/speech/render`` whose JSON response
holds base64 audio, a request identifier, a billed character count, and a
duration echoed from the ``X-Speech-Duration-Ms`` request header so a test can
ask for a zero-length render. :mod:`speech_port_contract_support` and
:mod:`test_speech_port_contract` import it to start and stop the mock.
"""

import typing as typ

if typ.TYPE_CHECKING:
    from pathlib import Path

__all__ = [
    "write_speech_provider_config",
    "write_speech_response_template",
]

_SPEECH_PROVIDER = """\
name: "speech-probe"
matcher: "^/v1/speech/render$"
priority: 10
request_mapping:
  duration_ms: "{{ headers | get(key='x-speech-duration-ms', default='1000') }}"
  characters: "{{ json.characters }}"
  request_id: "req-{{ uuid() }}"
response_template: "speech/render.json.j2"
"""

_SPEECH_TEMPLATE = """\
{
  "request_id": "{{ request_id }}",
  "audio_base64": "dmlkYWktbW9jay1zcGVlY2gtYXVkaW8=",
  "billed_characters": {{ characters }},
  "duration_ms": {% if duration_ms %}{{ duration_ms }}{% else %}1000{% endif %}
}
"""


def write_speech_provider_config(provider_dir: Path) -> None:
    """Write the speech provider that answers the probe's render route."""
    (provider_dir / "speech.yaml").write_text(_SPEECH_PROVIDER, encoding="utf-8")


def write_speech_response_template(template_dir: Path) -> None:
    """Write the speech response template echoing the requested duration."""
    (template_dir / "render.json.j2").write_text(_SPEECH_TEMPLATE, encoding="utf-8")
