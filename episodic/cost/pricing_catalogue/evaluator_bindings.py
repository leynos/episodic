"""Load and validate the evaluator pricing bindings file.

Bindings come from an optional YAML file named by
``PRICING_EVALUATOR_BINDINGS``. The file is decoded with the same strict
decoder as discovered documents, checked for exact keys, unique names, unique
subjects, canonical allowed origins, and an OpenAPI URI whose origin is among
them. Every failure is a `PricingCatalogueError` naming the file.

Examples
--------
>>> bindings = load_evaluator_bindings(pathlib.Path("evaluator-bindings.yaml"))
>>> bindings[0].name
'pedante-service'
"""

import collections.abc as cabc
import typing as typ

from episodic.cost.pricing_discovery_ports import (
    EvaluatorPricingBinding,
    SlaOperationBinding,
)
from episodic.cost.pricing_snapshot import PricedService, PricingSubject

from ._decoding import PricingDocumentDecodeError, decode_document
from ._errors import fail_catalogue_file
from ._origins import (
    OriginError,
    canonicalize_configured_origin,
    validate_fetch_uri,
)

if typ.TYPE_CHECKING:
    import pathlib

__all__ = ["load_evaluator_bindings"]

_ROOT_KEYS = frozenset({"schema_version", "evaluators"})
_EVALUATOR_KEYS = frozenset({
    "name",
    "openapi_uri",
    "allowed_origins",
    "plan",
    "subject",
    "sla_operation",
})
_SUBJECT_KEYS = frozenset({"service_kind", "provider_name", "model", "operation"})
_REQUIRED_SUBJECT_KEYS = frozenset({"provider_name", "model", "operation"})
_OPERATION_KEYS = frozenset({"path", "method"})


def _fail(path: pathlib.Path, message: str) -> typ.NoReturn:
    """Raise a catalogue error naming the bindings file."""
    fail_catalogue_file(path, message, label="Pricing evaluator bindings")


def _mapping(
    path: pathlib.Path,
    value: object,
    *,
    label: str,
) -> cabc.Mapping[str, object]:
    """Require a mapping value."""
    if not isinstance(value, cabc.Mapping):
        _fail(path, f"{label} must be a mapping.")
    return typ.cast("cabc.Mapping[str, object]", value)


# pylint: disable-next=too-many-arguments  # Each call names its own required, optional, and label keys.
def _exact_keys(  # ruff: ignore[too-many-arguments]  # Each call names its own required, optional, and label keys.
    path: pathlib.Path,
    mapping: cabc.Mapping[str, object],
    *,
    required: frozenset[str],
    optional: frozenset[str] = frozenset(),
    label: str,
) -> None:
    """Require required keys and refuse unknown keys."""
    unknown = set(mapping) - required - optional
    if unknown:
        joined = ", ".join(sorted(unknown))
        _fail(path, f"{label} has unknown fields: {joined}.")
    missing = required - set(mapping)
    if missing:
        joined = ", ".join(sorted(missing))
        _fail(path, f"{label} is missing required fields: {joined}.")


def _text(path: pathlib.Path, value: object, *, label: str) -> str:
    """Require a non-blank string."""
    if type(value) is not str or not value.strip():
        _fail(path, f"{label} must be a non-blank string.")
    return value


def _list(path: pathlib.Path, value: object, *, label: str) -> list[object]:
    """Require a list value."""
    if not isinstance(value, list):
        _fail(path, f"{label} must be a list.")
    return typ.cast("list[object]", value)


def _origins(
    path: pathlib.Path,
    value: object,
    *,
    label: str,
) -> frozenset[str]:
    """Canonicalize a non-empty list of configured origins."""
    items = _list(path, value, label=label)
    canonical: set[str] = set()
    for item in items:
        text = _text(path, item, label=f"{label} entry")
        try:
            canonical.add(canonicalize_configured_origin(text))
        except OriginError as exc:
            _fail(path, f"{label} entry {text!r} is invalid: {exc}.")
    if not canonical:
        _fail(path, f"{label} must list at least one origin.")
    return frozenset(canonical)


def _subject(
    path: pathlib.Path,
    value: object,
    *,
    label: str,
) -> PricingSubject:
    """Validate a binding subject, defaulting to helper_service."""
    mapping = _mapping(path, value, label=label)
    _exact_keys(
        path,
        mapping,
        required=_REQUIRED_SUBJECT_KEYS,
        optional=_SUBJECT_KEYS - _REQUIRED_SUBJECT_KEYS,
        label=label,
    )
    helper_service = PricedService.HELPER_SERVICE.value
    service_kind = mapping.get("service_kind", helper_service)
    if service_kind != helper_service:
        _fail(path, f"{label}.service_kind must be {helper_service!r}.")
    return PricingSubject(
        service_kind=PricedService.HELPER_SERVICE,
        provider_name=_text(
            path, mapping["provider_name"], label=f"{label}.provider_name"
        ),
        model=_text(path, mapping["model"], label=f"{label}.model"),
        operation=_text(path, mapping["operation"], label=f"{label}.operation"),
    )


def _sla_operation(
    path: pathlib.Path,
    value: object,
    *,
    label: str,
) -> SlaOperationBinding:
    """Validate the bound OpenAPI path and method."""
    mapping = _mapping(path, value, label=label)
    _exact_keys(path, mapping, required=_OPERATION_KEYS, label=label)
    operation_path = _text(path, mapping["path"], label=f"{label}.path")
    if not operation_path.startswith("/"):
        _fail(path, f"{label}.path must start with '/'.")
    method = _text(path, mapping["method"], label=f"{label}.method").lower()
    if any(character.isspace() for character in method):
        _fail(path, f"{label}.method must be a single HTTP method name.")
    if method == "all":
        _fail(path, f"{label}.method must name one HTTP method, not 'all'.")
    return SlaOperationBinding(path=operation_path, method=method)


def _evaluator(
    path: pathlib.Path,
    value: object,
    *,
    label: str,
) -> EvaluatorPricingBinding:
    """Validate one evaluator entry."""
    mapping = _mapping(path, value, label=label)
    _exact_keys(path, mapping, required=_EVALUATOR_KEYS, label=label)
    name = _text(path, mapping["name"], label=f"{label}.name")
    openapi_uri = _text(path, mapping["openapi_uri"], label=f"{label}.openapi_uri")
    origins = _origins(
        path, mapping["allowed_origins"], label=f"{label}.allowed_origins"
    )
    try:
        validate_fetch_uri(openapi_uri, allowed_origins=origins)
    except OriginError as exc:
        _fail(path, f"{label}.openapi_uri is not allowed: {exc}.")
    return EvaluatorPricingBinding(
        name=name,
        openapi_uri=openapi_uri,
        allowed_origins=origins,
        plan=_text(path, mapping["plan"], label=f"{label}.plan"),
        subject=_subject(path, mapping["subject"], label=f"{label}.subject"),
        sla_operation=_sla_operation(
            path, mapping["sla_operation"], label=f"{label}.sla_operation"
        ),
    )


def _check_unique(
    path: pathlib.Path,
    bindings: tuple[EvaluatorPricingBinding, ...],
) -> None:
    """Refuse duplicate binding names and duplicate priced subjects."""
    names: set[str] = set()
    subjects: set[PricingSubject] = set()
    for binding in bindings:
        if binding.name in names:
            _fail(path, f"duplicate evaluator binding name {binding.name!r}.")
        names.add(binding.name)
        if binding.subject in subjects:
            _fail(
                path,
                f"duplicate evaluator binding subject {binding.subject}.",
            )
        subjects.add(binding.subject)


def load_evaluator_bindings(
    path: pathlib.Path,
) -> tuple[EvaluatorPricingBinding, ...]:
    """Load and validate the evaluator pricing bindings file.

    Parameters
    ----------
    path : pathlib.Path
        YAML file containing ``schema_version: 1`` and an ``evaluators`` list.

    Returns
    -------
    tuple[EvaluatorPricingBinding, ...]
        Validated bindings in file order.

    Raises
    ------
    PricingCatalogueError
        If the file cannot be read, decoded, or validated, naming the file.
    """  # ruff: ignore[docstring-extraneous-exception]  # Raised by _fail helpers.
    try:
        raw = path.read_bytes()
    except OSError as exc:
        _fail(path, f"cannot read file: {exc}")
    try:
        data = decode_document(raw, "application/yaml")
    except PricingDocumentDecodeError as exc:
        _fail(path, f"invalid document: {exc}")
    _exact_keys(path, data, required=_ROOT_KEYS, label="document")
    schema_version = data["schema_version"]
    if type(schema_version) is not int or schema_version != 1:
        _fail(path, "schema_version must be the integer 1.")
    evaluators = _list(path, data["evaluators"], label="evaluators")
    bindings = tuple(
        _evaluator(path, entry, label=f"evaluators[{index}]")
        for index, entry in enumerate(evaluators)
    )
    _check_unique(path, bindings)
    return bindings
