"""Protect the binding and brief decomposition boundaries.

The first test walks ``episodic`` and ``tests`` with ``ast`` and fails when a
module outside the owning package imports a private ``_binding_`` or ``_brief_``
module, except the direct unit tests listed in ``PRIVATE_UNIT_TESTS``. Those
exceptions may use only fixtures that cannot reach the database, directly or
through another fixture. Each private module is capped at 150 lines, so the
decomposition does not grow back into large files.
"""

import ast
import importlib.util
import itertools
import typing as typ
from pathlib import Path

import pytest

if typ.TYPE_CHECKING:
    import collections.abc as cabc

ROOT = Path(__file__).resolve().parents[1]
PRIVATE_PREFIXES = (
    "episodic.canonical.reference_documents._binding_",
    "episodic.canonical.profile_templates._brief_",
)
PRIVATE_UNIT_TESTS = {
    "tests/test_binding_validation.py",
    "tests/test_brief_loaders.py",
    "tests/test_brief_ownership.py",
    "tests/test_brief_reference_documents.py",
    "tests/test_brief_serializers.py",
}
UNIT_TEST_FIXTURES = frozenset({"snapshot"})


def _imported_names(node: ast.AST, package: str) -> cabc.Iterable[str]:
    """Resolve the static import targets, including from-imported submodules."""
    match node:
        case ast.Import(names=aliases):
            yield from (alias.name for alias in aliases)
        case ast.ImportFrom(module=module, level=level, names=aliases):
            parent = importlib.util.resolve_name("." * level + (module or ""), package)
            yield parent
            yield from (f"{parent}.{alias.name}" for alias in aliases)


def test_binding_and_brief_callers_use_public_modules() -> None:
    """Keep private imports within the owning package and its direct unit tests."""
    violations = []
    paths = sorted((
        *ROOT.joinpath("episodic").rglob("*.py"),
        *ROOT.joinpath("tests").rglob("*.py"),
    ))
    for path in paths:
        relative = path.relative_to(ROOT)
        if relative.as_posix() in PRIVATE_UNIT_TESTS:
            continue
        package = ".".join(relative.parent.parts)
        syntax = ast.parse(path.read_bytes(), filename=str(relative))
        private_prefixes = tuple(
            prefix
            for prefix in PRIVATE_PREFIXES
            if not (package + ".").startswith(prefix.rpartition(".")[0] + ".")
        )
        violations.extend(
            f"{relative} imports {name}"
            for node in ast.walk(syntax)
            for name in _imported_names(node, package)
            if name.startswith(private_prefixes)
        )

    assert not violations, "Use the binding and brief public modules:\n" + "\n".join(
        violations
    )


def _marker_strings(node: ast.AST, marker: str) -> cabc.Iterator[str]:
    """Yield the names passed as strings to a ``pytest.mark`` call."""
    match node:
        case ast.Call(func=ast.Attribute(attr=attr), args=arguments) if attr == marker:
            # Only the first ``parametrize`` argument holds names.
            named = arguments[:1] if marker == "parametrize" else arguments
            for constant in itertools.chain.from_iterable(map(ast.walk, named)):
                if isinstance(constant, ast.Constant):
                    yield from str(constant.value).replace(",", " ").split()


def _parameter_names(decorator: ast.expr) -> cabc.Iterator[str]:
    """Yield the names to which ``parametrize`` gives plain values."""
    # ``indirect`` turns names back into fixture requests. Exempt none of a call's
    # names if it might use that option, so an unclear case fails the check.
    match decorator:
        case ast.Call(args=[_, _], keywords=keywords) if {
            keyword.arg for keyword in keywords
        } <= {"ids", "scope"}:
            yield from _marker_strings(decorator, "parametrize")


def _requested_fixtures(source: str) -> set[str]:
    """Return the fixtures that a module's tests and fixtures ask for by name."""
    requested: set[str] = set()
    for node in ast.walk(ast.parse(source)):
        requested.update(_marker_strings(node, "usefixtures"))
        if not isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            continue
        decorators = "".join(map(ast.unparse, node.decorator_list))
        if node.name.startswith("test_") or "fixture" in decorators:
            arguments = {
                argument.arg for argument in (*node.args.args, *node.args.kwonlyargs)
            }
            parameters = {
                name
                for decorator in node.decorator_list
                for name in _parameter_names(decorator)
            }
            requested |= arguments - parameters - {"self"}
    return requested


def test_private_unit_tests_use_only_permitted_fixtures() -> None:
    """Integration tests must go through the public modules, without exceptions."""
    violations = {
        relative: sorted(unexpected)
        for relative in sorted(PRIVATE_UNIT_TESTS)
        if (
            unexpected := _requested_fixtures(
                ROOT.joinpath(relative).read_text(encoding="utf-8")
            )
            - UNIT_TEST_FIXTURES
        )
    }

    assert not violations, (
        "Test these through the public modules, or permit a fixture that cannot "
        f"reach the database: {violations}"
    )


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        ("def test_x(canonical_api_client): ...", {"canonical_api_client"}),
        ("async def test_x(self, *, session_factory): ...", {"session_factory"}),
        ("def test_x(request): ...", {"request"}),
        (
            "@pytest.mark.usefixtures('migrated_engine')\ndef test_x(): ...",
            {"migrated_engine"},
        ),
        ("@pytest.fixture\ndef client(uow): ...", {"uow"}),
        (
            "@pytest.mark.parametrize(('a', 'b'), [])\ndef test_x(a, snapshot): ...",
            {"snapshot"},
        ),
        ("@pytest.mark.parametrize('a, b', [])\ndef test_x(a, b): ...", set()),
        (
            "@pytest.mark.parametrize('uow', [1], indirect=True)\ndef test_x(uow): ...",
            {"uow"},
        ),
        (
            (
                "@pytest.mark.parametrize('a, uow', [], indirect=['uow'])\n"
                "def test_x(a, uow): ..."
            ),
            {"a", "uow"},
        ),
        ("@pytest.mark.parametrize('uow', [1], True)\ndef test_x(uow): ...", {"uow"}),
        ("def helper(session_factory): ...", set()),
    ],
)
def test_requested_fixtures_are_found(source: str, expected: set[str]) -> None:
    """Every way to request a fixture is seen; parameters and helpers are not."""
    assert _requested_fixtures(source) == expected, source


def test_binding_and_brief_submodules_fit_size_budget() -> None:
    """Limit each decomposed module to 150 lines."""
    oversized = {}
    for prefix in PRIVATE_PREFIXES:
        package, stem = prefix.rsplit(".", 1)
        for path in (ROOT.joinpath(*package.split("."))).glob(f"{stem}*.py"):
            count = len(path.read_bytes().splitlines())
            if count > 150:
                oversized[path.relative_to(ROOT).as_posix()] = count

    assert not oversized, f"Private modules over 150 lines: {oversized}"
