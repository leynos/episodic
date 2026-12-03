"""Verify useful worker startup diagnostics without exposing broker secrets."""

from unittest import mock

from episodic.worker import create_celery_app, load_runtime_config, runtime


def test_startup_logs_pool_settings_and_safe_broker_url() -> None:
    """Emit pool settings before building routes and record elapsed time."""
    config = load_runtime_config({
        "EPISODIC_CELERY_BROKER_URL": "amqps://user:p%40ss@host.example:5671/private?key=secret",
        "EPISODIC_CELERY_IO_CONCURRENCY": "12",
        "EPISODIC_CELERY_CPU_CONCURRENCY": "3",
    })
    with (
        mock.patch.object(runtime, "log_event", autospec=True) as emit,
        mock.patch.object(runtime, "perf_counter", side_effect=[1.0, 1.125]),
    ):
        create_celery_app(config)
    startup, timing = emit.call_args_list
    expected_config = mock.call(
        "info",
        "worker.startup",
        broker_url="amqps://host.example:5671",
        io_pool=config.io_pool,
        io_concurrency=12,
        cpu_pool=config.cpu_pool,
        cpu_concurrency=3,
    )
    assert startup == expected_config, "Startup configuration must omit broker secrets"
    assert timing == mock.call(
        "debug", "worker.routes_materialized", elapsed_ms=125.0
    ), "Expected the route-materialisation time in milliseconds"
