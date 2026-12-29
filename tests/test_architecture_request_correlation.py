"""Hecate boundary tests for the request-correlation seam.

The fixtures in `tests/fixtures/architecture/` pin the two edges of the seam:
the seam module may import `falcon_correlate`, while no other module may; the
logging port may not import the seam module itself.
"""

import pathlib as pl
import re
import typing as typ

from architecture_hecate_config import (
    has_violation,
    run_hecate_fixture_check,
    write_fixture_config,
)

if typ.TYPE_CHECKING:
    import subprocess  # Type-only CompletedProcess reference.
    from pathlib import Path

_PRODUCTION_PACKAGE = pl.Path(__file__).resolve().parents[1] / "episodic"
_FALCON_CORRELATE_IMPORT = re.compile(
    r"^\s*(?:from|import)\s+falcon_correlate\b",
    re.MULTILINE,
)


def _fixture_module(package_name: str, module_name: str) -> str:
    """Return a fully qualified architecture fixture module name."""
    return f"tests.fixtures.architecture.{package_name}.{module_name}"


def _render_process(completed_process: subprocess.CompletedProcess[str]) -> str:
    """Return captured Hecate output in assertion form."""
    return f"stdout:\n{completed_process.stdout}\nstderr:\n{completed_process.stderr}"


def test_checker_accepts_request_correlation_seam_importing_backend(
    tmp_path: Path,
) -> None:
    """The request-correlation seam may import falcon_correlate."""
    package_name = "request_correlation_seam_imports_backend"
    config_path = write_fixture_config(tmp_path, package_name)

    completed_process = run_hecate_fixture_check(
        package_name,
        config_path,
        output_format="json",
    )

    rendered = _render_process(completed_process)
    assert completed_process.returncode == 0, rendered


def test_checker_rejects_request_correlation_backend_outside_seam(
    tmp_path: Path,
) -> None:
    """Only the request-correlation seam may import falcon_correlate."""
    package_name = "request_correlation_outside_seam"
    config_path = write_fixture_config(tmp_path, package_name)

    completed_process = run_hecate_fixture_check(
        package_name,
        config_path,
        output_format="json",
    )

    rendered = _render_process(completed_process)
    assert completed_process.returncode == 1, rendered
    expected_api_importer = _fixture_module(package_name, "api")
    assert has_violation(
        completed_process.stdout,
        rule_id="ARCH001",
        importer=expected_api_importer,
        imported="falcon_correlate",
    ), (
        f"expected ARCH001 for {expected_api_importer} importing "
        f"falcon_correlate in {rendered}"
    )


def test_checker_rejects_seam_import_from_logging_port(
    tmp_path: Path,
) -> None:
    """The logging port may not import the request-correlation seam."""
    package_name = "request_correlation_outside_seam"
    config_path = write_fixture_config(tmp_path, package_name)

    completed_process = run_hecate_fixture_check(
        package_name,
        config_path,
        output_format="json",
    )

    rendered = _render_process(completed_process)
    assert completed_process.returncode == 1, rendered
    expected_logging_importer = _fixture_module(package_name, "logging")
    seam_module = _fixture_module(package_name, "request_correlation")
    assert has_violation(
        completed_process.stdout,
        rule_id="ARCH001",
        importer=expected_logging_importer,
        imported=seam_module,
    ), (
        f"expected ARCH001 for {expected_logging_importer} importing "
        f"{seam_module} in {rendered}"
    )


def test_only_private_backend_imports_falcon_correlate() -> None:
    """Production ``falcon_correlate`` imports stay in the private adapter."""
    importers = [
        path.relative_to(_PRODUCTION_PACKAGE).as_posix()
        for path in _PRODUCTION_PACKAGE.rglob("*.py")
        if _FALCON_CORRELATE_IMPORT.search(path.read_text(encoding="utf-8"))
    ]

    assert importers == ["_request_correlation_backend.py"], (
        "only the private request-correlation backend adapter may import "
        f"falcon_correlate; found importers {importers!r}"
    )
