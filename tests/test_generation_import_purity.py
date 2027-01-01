"""Import-purity guard for the generation application package.

PostgreSQL mechanics belong behind a domain port in ``episodic.canonical``
and its storage adapter. The generation package must stay free of SQLAlchemy
and synchronous driver imports so application code cannot open sessions or
issue raw SQL directly.
"""

import ast
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
_GENERATION_ROOT = REPO_ROOT / "episodic" / "generation"
_FORBIDDEN_ROOTS = frozenset({"sqlalchemy", "asyncpg", "psycopg", "py_pglite"})
_FORBIDDEN_NAMES = frozenset({"AsyncSession", "async_sessionmaker"})


def _generation_modules() -> list[Path]:
    """Return every Python module in the generation package."""
    return sorted(_GENERATION_ROOT.rglob("*.py"))


def _imported_roots(tree: ast.AST) -> set[str]:
    """Return the top-level names of every import in *tree*."""
    roots: set[str] = set()
    for node in ast.walk(tree):
        match node:
            case ast.Import():
                roots.update(
                    alias.name.split(".", maxsplit=1)[0] for alias in node.names
                )
            case ast.ImportFrom(module=module) if module is not None:
                roots.add(module.split(".", maxsplit=1)[0])
    return roots


@pytest.mark.parametrize(
    "module_path",
    _generation_modules(),
    ids=lambda path: path.relative_to(REPO_ROOT).as_posix(),
)
def test_generation_does_not_import_storage_drivers(module_path: Path) -> None:
    """No generation module imports SQLAlchemy or a database driver."""
    source = module_path.read_text(encoding="utf-8")
    tree = ast.parse(source, filename=str(module_path))

    forbidden = _imported_roots(tree) & _FORBIDDEN_ROOTS
    assert not forbidden, (
        f"{module_path.relative_to(REPO_ROOT)} imports forbidden driver modules: "
        f"{sorted(forbidden)}"
    )


@pytest.mark.parametrize(
    "module_path",
    _generation_modules(),
    ids=lambda path: path.relative_to(REPO_ROOT).as_posix(),
)
def test_generation_does_not_name_driver_session_types(module_path: Path) -> None:
    """No generation module mentions SQLAlchemy session type names."""
    source = module_path.read_text(encoding="utf-8")
    named = sorted(name for name in _FORBIDDEN_NAMES if name in source)
    assert not named, (
        f"{module_path.relative_to(REPO_ROOT)} references SQLAlchemy session "
        f"types: {named}"
    )
