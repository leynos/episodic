"""Characterization test for the logging port's rendered stderr format."""

import typing as typ

from episodic import logging as episodic_logging

if typ.TYPE_CHECKING:
    import pytest


def test_configured_port_renders_levels_with_current_format(
    capfd: pytest.CaptureFixture[str],
) -> None:
    """Configured logging renders each level in the pre-upgrade format."""
    import femtologging

    femtologging.reset_manager()
    try:
        episodic_logging.configure_logging("DEBUG", force=True)
        logger = episodic_logging.get_logger("episodic.format.probe")
        episodic_logging.log_debug(logger, "debug %s", 1)
        episodic_logging.log_info(logger, "info %s", 2)
        episodic_logging.log_warning(logger, "warning %s", 3)
        episodic_logging.log_error(logger, "error %s", 4)
        femtologging.reset_manager()
        captured = capfd.readouterr()
    finally:
        femtologging.reset_manager()

    assert captured.err.splitlines() == [
        "episodic.format.probe [DEBUG] debug 1",
        "episodic.format.probe [INFO] info 2",
        "episodic.format.probe [WARN] warning 3",
        "episodic.format.probe [ERROR] error 4",
    ], captured.err
