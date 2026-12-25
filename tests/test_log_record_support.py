"""Tests for the log collectors that other test modules rely on."""

import types

import femtologging

from episodic.logging import get_logger, log_error, log_info
from tests.log_record_support import (
    collect_log_records,
    collect_module_log_records,
    wait_for_message,
)


def test_module_collector_survives_a_manager_reset() -> None:
    """Records reach the collector although the module's own handle is stale."""
    module = types.ModuleType("tests.log_record_support_probe")
    stale = get_logger(module.__name__)
    vars(module)["logger"] = stale
    femtologging.reset_manager()

    with collect_module_log_records(module) as collector:
        log_error(vars(module)["logger"], "probe %s", "delivered")
        assert wait_for_message(collector, "probe delivered"), collector.messages

    assert vars(module)["logger"] is stale, "the original handle must be restored"


def test_collector_receives_info_from_a_quieter_logger() -> None:
    """An earlier test's logging level cannot hide what this one logs."""
    name = "tests.log_record_support_quiet_probe"
    handle = get_logger(name)
    backend = femtologging.get_logger(name)
    backend.set_level("WARNING")
    configured = backend.level

    with collect_log_records(name) as collector:
        log_info(handle, "quiet probe")
        assert wait_for_message(collector, "quiet probe"), collector.messages

    assert backend.level == configured, "the configured level must be restored"
