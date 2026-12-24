"""Protect the binding and brief decomposition boundaries.

The first test walks ``episodic`` and ``tests`` with ``ast`` and fails when a
module outside the owning package imports a private ``_binding_`` or ``_brief_``
module, except the direct unit tests listed in ``PRIVATE_UNIT_TESTS``. The second
keeps those exceptions to unit tests by rejecting any that use the database. The
third caps each private module at 150 lines, so the decomposition does not grow
back into large files.
"""

import ast
import importlib.util
import typing as typ
from pathlib import Path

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
DATABASE_FIXTURE_PREFIXES = (
    "binding_snapshot_",
    "binding_test_",
    "session_factory",
    "uow_with_",
)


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


def test_private_unit_tests_do_not_use_the_database() -> None:
    """Integration tests must go through the public modules, without exceptions."""
    violations = [
        f"{relative}::{node.name} uses {argument.arg}"
        for relative in sorted(PRIVATE_UNIT_TESTS)
        for node in ast.walk(ast.parse(ROOT.joinpath(relative).read_bytes()))
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef)
        for argument in node.args.args
        if argument.arg.startswith(DATABASE_FIXTURE_PREFIXES)
    ]

    assert not violations, "Test these through the public modules:\n" + "\n".join(
        violations
    )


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
