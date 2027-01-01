"""Regression coverage for forwarding launch options to the Vidai Mock child."""

from pathlib import Path  # ruff: ignore[typing-only-standard-library-import] - pytest resolves test annotations at collection.

import pytest  # ruff: ignore[typing-only-third-party-import] - fixture annotation is evaluated by pytest.

from tests.steps.vidaimock_harness import (
    start_vidaimock_process,
    terminate_process_gracefully,
)
from tests.steps.vidaimock_harness_support import (
    _argv_value,
    _child_server_source,
    _FakeContext,
    _write_child,
)


def test_a_latency_setting_reaches_the_child(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Forward an artificial response delay to the child's latency flag."""
    child = _write_child(tmp_path, _child_server_source())
    config_dir = tmp_path / "config"
    config_dir.mkdir()
    context = _FakeContext()
    monkeypatch.setattr("shutil.which", lambda _name: child)

    try:
        start_vidaimock_process(
            context,
            config_dir,
            label="the latency-forwarding regression test",
            latency_ms=1500,
        )
        assert context.process is not None, "the harness must record the child"
        assert _argv_value(context.process, "--latency") == "1500", (
            f"argv: {context.process.args!r}"
        )
    finally:
        if context.process is not None:
            terminate_process_gracefully(context.process, context.stderr_file)
