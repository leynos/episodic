"""Tests for the log collectors that other test modules rely on."""

import types

import femtologging

from episodic.logging import get_logger, log_error
from tests.log_record_support import collect_module_log_records, wait_for_message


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
