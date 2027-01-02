"""Property tests for RFC 3986 reference resolution invariants (OB-7)."""

import string

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from episodic.cost.sla4oai_reference import (
    Sla4OaiReferenceError,
    resolve_sla_uri,
)

_SAFE_CHARACTERS = string.ascii_letters + string.digits + "-._~"
_SEGMENT = st.text(
    alphabet=_SAFE_CHARACTERS,
    min_size=1,
    max_size=8,
).filter(lambda part: part not in {".", ".."})
_BASE_DIRECTORY = st.lists(_SEGMENT, max_size=3).map(
    lambda parts: "/" + "".join(f"{part}/" for part in parts)
)
_RELATIVE_PATH = st.lists(_SEGMENT, min_size=1, max_size=4).map("/".join)


@settings(max_examples=150)
@given(directory=_BASE_DIRECTORY, reference=_RELATIVE_PATH)
def test_relative_reference_resolves_against_retrieval_directory(
    directory: str,
    reference: str,
) -> None:
    """A relative reference resolves under the retrieval URI's directory."""
    base = f"https://api.example{directory}openapi.json"
    expected = f"https://api.example{directory}{reference}"

    assert resolve_sla_uri(base, reference) == expected, (
        "relative references must keep the base origin and directory"
    )


@settings(max_examples=150)
@given(
    directory=_BASE_DIRECTORY,
    reference=_RELATIVE_PATH,
)
def test_resolved_reference_never_contains_unsafe_uri_text(
    directory: str,
    reference: str,
) -> None:
    """Resolved URIs reject the unsafe text enforced by the shared policy."""
    base = f"https://api.example{directory}openapi.json"
    resolved = resolve_sla_uri(base, reference)

    assert not any(character.isspace() for character in resolved), (
        "resolved URIs must not contain whitespace"
    )
    assert "\\" not in resolved, "resolved URIs must not contain backslashes"
    assert resolved.startswith("https://api.example/"), (
        "resolved URIs must remain absolute under the retrieval origin"
    )


@settings(max_examples=100)
@given(
    directory=_BASE_DIRECTORY,
    unsafe=st.sampled_from([" plans.yaml", "plans\\evil.yaml", "plans\n.yaml"]),
)
def test_unsafe_reference_text_is_refused(directory: str, unsafe: str) -> None:
    """Whitespace, control characters, and backslashes are typed refusals."""
    base = f"https://api.example{directory}openapi.json"

    with pytest.raises(Sla4OaiReferenceError):
        resolve_sla_uri(base, unsafe)
