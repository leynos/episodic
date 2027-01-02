"""Binding-file validation for evaluator pricing discovery."""

import typing as typ

import pytest

from episodic.cost.discovering_catalogue import DiscoveringPricingCatalogue
from episodic.cost.pricing_catalogue import FilePricingCatalogue
from episodic.cost.pricing_catalogue._errors import PricingCatalogueError
from episodic.cost.pricing_catalogue.evaluator_bindings import (
    load_evaluator_bindings,
)
from episodic.cost.pricing_discovery_ports import PricingBindingConflictError
from tests.documented_examples import load_users_guide_examples

if typ.TYPE_CHECKING:
    import pathlib

_BINDING = """\
schema_version: 1
evaluators:
  - name: pedante-service
    openapi_uri: https://api.example/openapi.json
    allowed_origins:
      - https://API.Example:443
    plan: metered
    subject:
      provider_name: pedante-service
      model: default
      operation: evaluate
    sla_operation:
      path: /evaluations
      method: POST
"""


def _write(tmp_path: pathlib.Path, text: str = _BINDING) -> pathlib.Path:
    """Write a bindings file into the temporary directory."""
    path = tmp_path / "bindings.yaml"
    path.write_text(text, encoding="utf-8")
    return path


def test_valid_bindings_file_is_canonicalized_and_loaded(
    tmp_path: pathlib.Path,
) -> None:
    """Origins canonicalize, method lower-cases, and subject defaults to helper."""
    bindings = load_evaluator_bindings(_write(tmp_path))

    assert len(bindings) == 1, "one evaluator must load"
    binding = bindings[0]
    assert binding.allowed_origins == frozenset({"https://api.example:443"}), (
        "allowed origins must be canonicalized"
    )
    assert binding.subject.service_kind == "helper_service", (
        "binding subjects default to helper_service"
    )
    assert binding.sla_operation.path == "/evaluations", "path must load"
    assert binding.sla_operation.method == "post", "method must normalize lower-case"


def test_loopback_http_origin_is_allowed(tmp_path: pathlib.Path) -> None:
    """A loopback http binding loads when its origin lists that http origin."""
    text = _BINDING.replace(
        "https://api.example/openapi.json",
        "http://127.0.0.1:8080/openapi.json",
    ).replace("https://API.Example:443", "http://127.0.0.1:8080")

    bindings = load_evaluator_bindings(_write(tmp_path, text))

    assert bindings[0].allowed_origins == frozenset({"http://127.0.0.1:8080"}), (
        "loopback origins keep their explicit port"
    )


@pytest.mark.parametrize(
    ("text", "fragment"),
    [
        (
            _BINDING + "unknown: true\n",
            "unknown fields",
        ),
        (
            _BINDING.replace("plan: metered", "plan: metered\n    extra: 1"),
            "unknown fields",
        ),
        (
            _BINDING.replace("schema_version: 1", "schema_version: 2"),
            "schema_version",
        ),
        (
            _BINDING.replace("name: pedante-service", "name: ''"),
            "non-blank",
        ),
        (
            _BINDING.replace(
                "https://API.Example:443",
                "https://other.example",
            ),
            "not allowed",
        ),
        (
            _BINDING.replace(
                "https://api.example/openapi.json",
                "https://user:secret@api.example/openapi.json",
            ),
            "not allowed",
        ),
        (
            _BINDING.replace(
                "https://API.Example:443",
                "https://api.example.:443",
            ),
            "trailing dot",
        ),
        (
            _BINDING.replace(
                "provider_name: pedante-service",
                "provider_name: pedante-service\n      service_kind: llm",
            ),
            "service_kind",
        ),
        (
            _BINDING.replace("method: POST", "method: all"),
            "not 'all'",
        ),
        (
            _BINDING.replace("path: /evaluations", "path: evaluations"),
            "must start with '/'",
        ),
    ],
)
def test_invalid_bindings_fail_naming_the_file(
    tmp_path: pathlib.Path,
    text: str,
    fragment: str,
) -> None:
    """Invalid schema, origins, subjects, and methods fail naming the file."""
    path = _write(tmp_path, text)

    with pytest.raises(PricingCatalogueError) as exc_info:
        load_evaluator_bindings(path)

    assert str(path) in str(exc_info.value), "the error must name the file"
    assert fragment in str(exc_info.value), f"error must mention {fragment!r}"


def test_duplicate_names_and_subjects_are_refused(tmp_path: pathlib.Path) -> None:
    """Two evaluators may not share a name or a subject."""
    duplicate_name = _BINDING + _BINDING.split("evaluators:\n", 1)[1]
    with pytest.raises(PricingCatalogueError, match="duplicate"):
        load_evaluator_bindings(_write(tmp_path, duplicate_name))

    second = _BINDING.split("evaluators:\n", 1)[1].replace(
        "pedante-service",
        "chrono-service",
        1,
    )
    path = tmp_path / "dup-subject.yaml"
    path.write_text(_BINDING + second, encoding="utf-8")
    with pytest.raises(
        PricingCatalogueError, match="duplicate evaluator binding subject"
    ):
        load_evaluator_bindings(path)


def test_binding_subject_conflicting_with_rate_card_is_refused(
    tmp_path: pathlib.Path,
) -> None:
    """A rate card and binding claiming one subject fail catalogue construction."""
    cards = tmp_path / "cards"
    cards.mkdir()
    (cards / "pedante.yaml").write_text(
        "\n".join((
            "schema_version: 1",
            "service_kind: helper_service",
            "provider_name: pedante-service",
            "model: default",
            "operation: evaluate",
            "source_kind: provider_rate_card",
            "currency: USD",
            "rates:",
            "  requests: {amount_minor: 1, per_units: 1, unit: request}",
            'retrieved_at: "2026-06-01T00:00:00Z"',
            "",
        )),
        encoding="utf-8",
    )
    bindings = load_evaluator_bindings(_write(tmp_path))

    with pytest.raises(
        PricingBindingConflictError, match="already priced by a rate card"
    ):
        DiscoveringPricingCatalogue(FilePricingCatalogue(cards), bindings)


def test_users_guide_bindings_example_loads(tmp_path: pathlib.Path) -> None:
    """The published bindings example parses as one complete evaluator binding."""
    example = load_users_guide_examples()["users-guide-pricing-bindings"]

    bindings = load_evaluator_bindings(_write(tmp_path, example))

    assert len(bindings) == 1, "the documented example must define one evaluator"
    binding = bindings[0]
    assert binding.name == "pedante", "the documented binding name must load"
    assert binding.allowed_origins == frozenset({
        "https://pedante.internal.example:443"
    }), "the documented allowed origin must canonicalize with its default port"
    assert binding.plan == "metered", "the documented plan name must load"
    assert binding.subject.operation == "evaluate", (
        "the documented subject operation must load"
    )
    assert binding.sla_operation.path == "/evaluations", (
        "the documented operation path must load"
    )
    assert binding.sla_operation.method == "post", (
        "the documented operation method must load"
    )
