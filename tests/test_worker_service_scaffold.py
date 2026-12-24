"""Tests for the Celery worker scaffold.

Covers the queue topology, launch profiles, and runtime configuration in
``episodic.worker``, plus the Celery app. The retired ``eventlet`` pool must
be rejected. Fakes come from ``tests.conftest``.
"""

import typing as typ

import pytest

import episodic.concurrent_interpreters as ci
from tests.conftest import FakeCpuDiagnostic, FakeIoDiagnostic, cpu_task_inner_fan_out

if typ.TYPE_CHECKING:
    from kombu import Queue


def test_worker_topology_defines_io_and_cpu_queues() -> None:
    """Expose the canonical queue, exchange, and routing-key taxonomy."""
    from episodic.worker import DEFAULT_WORKER_TOPOLOGY, WorkloadClass

    assert DEFAULT_WORKER_TOPOLOGY.exchange_name == "episodic.tasks", "must match"
    assert DEFAULT_WORKER_TOPOLOGY.exchange_type == "topic", "must match"
    assert DEFAULT_WORKER_TOPOLOGY.default_workload is WorkloadClass.IO_BOUND, (
        "must match"
    )

    io_queue = DEFAULT_WORKER_TOPOLOGY.queue_for(WorkloadClass.IO_BOUND)
    cpu_queue = DEFAULT_WORKER_TOPOLOGY.queue_for(WorkloadClass.CPU_BOUND)

    assert io_queue.name == "episodic.io", "must match"
    assert io_queue.routing_key == "episodic.io.#", "must match"
    assert cpu_queue.name == "episodic.cpu", "must match"
    assert cpu_queue.routing_key == "episodic.cpu.#", "must match"


def test_worker_topology_rejects_duplicate_queue_names() -> None:
    """Reject queue topologies that reuse the same queue identifier."""
    from episodic.worker import WorkerTopology, WorkloadClass
    from episodic.worker.topology import WorkerQueueSpec

    with pytest.raises(
        ValueError,
        match=r"WorkerTopology\.queues must contain unique queue names\.",
    ):
        WorkerTopology(
            exchange_name="episodic.tasks",
            exchange_type="topic",
            default_workload=WorkloadClass.IO_BOUND,
            queues=(
                WorkerQueueSpec(
                    name="episodic.shared",
                    workload=WorkloadClass.IO_BOUND,
                    routing_key="episodic.io.#",
                    diagnostic_routing_key="episodic.io.diagnostic",
                ),
                WorkerQueueSpec(
                    name="episodic.shared",
                    workload=WorkloadClass.CPU_BOUND,
                    routing_key="episodic.cpu.#",
                    diagnostic_routing_key="episodic.cpu.diagnostic",
                ),
            ),
        )


def test_load_runtime_config_requires_rabbitmq_broker_url() -> None:
    """Reject missing or non-AMQP broker URLs for the worker runtime."""
    from episodic.worker import load_runtime_config

    with pytest.raises(RuntimeError, match="EPISODIC_CELERY_BROKER_URL"):
        load_runtime_config({})

    with pytest.raises(RuntimeError, match="EPISODIC_CELERY_BROKER_URL"):
        load_runtime_config({"EPISODIC_CELERY_BROKER_URL": "   "})

    with pytest.raises(RuntimeError, match="RabbitMQ"):
        load_runtime_config({"EPISODIC_CELERY_BROKER_URL": "redis://localhost/0"})


@pytest.mark.parametrize(
    ("field_name", "field_value", "expected_match"),
    [
        pytest.param(
            "io_pool",
            "gevent",
            r"WorkerRuntimeConfig\.io_pool",
            id="invalid_io_pool",
        ),
        pytest.param(
            "cpu_pool",
            "prefork",
            r"WorkerRuntimeConfig\.cpu_pool",
            id="invalid_cpu_pool",
        ),
    ],
)
def test_worker_runtime_config_rejects_non_worker_pool_values(
    field_name: str,
    field_value: str,
    expected_match: str,
) -> None:
    """Reject non-enum pool values at dataclass construction time."""
    from episodic.worker import WorkerPool, WorkerRuntimeConfig

    with pytest.raises(TypeError, match=expected_match):
        WorkerRuntimeConfig(
            broker_url="amqp://guest:guest@localhost:5672//",
            result_backend=None,
            task_always_eager=False,
            io_pool=(
                typ.cast("WorkerPool", field_value)
                if field_name == "io_pool"
                else WorkerPool.GEVENT
            ),
            io_concurrency=128,
            cpu_pool=(
                typ.cast("WorkerPool", field_value)
                if field_name == "cpu_pool"
                else WorkerPool.PREFORK
            ),
            cpu_concurrency=4,
        )


@pytest.mark.parametrize(
    ("env_key", "env_value", "expected_message"),
    [
        pytest.param(
            "EPISODIC_CELERY_IO_POOL",
            "threads",
            "EPISODIC_CELERY_IO_POOL must be prefork or gevent.",
            id="invalid_io_pool",
        ),
        pytest.param(
            "EPISODIC_CELERY_CPU_POOL",
            "eventlet",
            "EPISODIC_CELERY_CPU_POOL must be prefork or gevent.",
            id="retired_cpu_pool",
        ),
        pytest.param(
            "EPISODIC_CELERY_IO_POOL",
            "eventlet",
            "EPISODIC_CELERY_IO_POOL must be prefork or gevent.",
            id="retired_io_pool",
        ),
        pytest.param(
            "EPISODIC_CELERY_IO_CONCURRENCY",
            "0",
            "EPISODIC_CELERY_IO_CONCURRENCY must be a positive integer.",
            id="zero_io_concurrency",
        ),
        pytest.param(
            "EPISODIC_CELERY_CPU_CONCURRENCY",
            "-1",
            "EPISODIC_CELERY_CPU_CONCURRENCY must be a positive integer.",
            id="negative_cpu_concurrency",
        ),
        pytest.param(
            "EPISODIC_CELERY_IO_CONCURRENCY",
            "not-a-number",
            "EPISODIC_CELERY_IO_CONCURRENCY must be a positive integer.",
            id="non_numeric_io_concurrency",
        ),
    ],
)
def test_load_runtime_config_rejects_invalid_env_values(
    env_key: str,
    env_value: str,
    expected_message: str,
    runtime_environ: dict[str, str],
) -> None:
    """Reject invalid environment values through runtime configuration."""
    from episodic.worker import load_runtime_config

    with pytest.raises(RuntimeError, match=expected_message):
        load_runtime_config({
            **runtime_environ,
            env_key: env_value,
        })


def test_build_worker_launch_profiles_maps_workloads_to_distinct_pools(
    runtime_environ: dict[str, str],
) -> None:
    """Capture the documented pool split between I/O and CPU workloads."""
    from episodic.worker import (
        WorkerPool,
        WorkloadClass,
        build_worker_launch_profiles,
        load_runtime_config,
    )

    config = load_runtime_config({
        **runtime_environ,
        "EPISODIC_CELERY_IO_POOL": "gevent",
        "EPISODIC_CELERY_IO_CONCURRENCY": "128",
        "EPISODIC_CELERY_CPU_CONCURRENCY": "6",
    })

    profiles = build_worker_launch_profiles(config)

    assert profiles[WorkloadClass.IO_BOUND].pool is WorkerPool.GEVENT, "must match"
    assert profiles[WorkloadClass.IO_BOUND].concurrency == 128, "must match"
    assert profiles[WorkloadClass.IO_BOUND].queue_name == "episodic.io", "must match"
    assert profiles[WorkloadClass.CPU_BOUND].pool is WorkerPool.PREFORK, "must match"
    assert profiles[WorkloadClass.CPU_BOUND].concurrency == 6, "must match"
    assert profiles[WorkloadClass.CPU_BOUND].queue_name == "episodic.cpu", "must match"


@pytest.mark.asyncio
async def test_cpu_task_inner_fan_out_uses_environment_executor_pattern(
    captured_interpreter_pool_workers: list[int | None],
) -> None:
    """Exercise the documented CPU task interpreter-pool integration seam."""
    results = await cpu_task_inner_fan_out((1, 3, 5))

    assert results == [2, 6, 10], (
        "Expected task-level executor fan-out to preserve input ordering."
    )
    assert captured_interpreter_pool_workers == [2], (
        "Expected task-level executor creation to honour interpreter-pool env."
    )


@pytest.mark.asyncio
async def test_cpu_task_inner_fan_out_falls_back_when_flag_is_disabled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Keep CPU task fan-out runnable when interpreter-pool dispatch is off."""
    monkeypatch.delenv("EPISODIC_USE_INTERPRETER_POOL", raising=False)
    monkeypatch.setattr(ci, "interpreter_pool_supported", lambda: True)
    monkeypatch.setattr(
        ci,
        "_create_interpreter_pool_executor",
        pytest.fail,
    )

    results = await cpu_task_inner_fan_out((2, 4))

    assert results == [4, 8], (
        "Expected documented task-level pattern to fall back to inline execution."
    )


def test_create_celery_app_registers_task_routes_and_queues(
    runtime_environ: dict[str, str],
) -> None:
    """Configure the documented queue topology on the Celery app."""
    from episodic.worker import (
        CPU_DIAGNOSTIC_TASK_NAME,
        DEFAULT_WORKER_TOPOLOGY,
        IO_DIAGNOSTIC_TASK_NAME,
        create_celery_app,
        load_runtime_config,
    )

    app = create_celery_app(load_runtime_config(runtime_environ))
    queues = typ.cast("tuple[Queue, ...]", app.conf.task_queues)

    assert app.conf.task_default_exchange == DEFAULT_WORKER_TOPOLOGY.exchange_name, (
        "must match"
    )
    assert app.conf.task_default_routing_key == "episodic.io.diagnostic", "must match"
    assert {queue.name for queue in queues} == {"episodic.io", "episodic.cpu"}, (
        "must contain"
    )
    routes = typ.cast("dict[str, dict[str, str]]", app.conf.task_routes)
    actual_routes = tuple(
        (routes[task_name]["queue"], routes[task_name]["routing_key"])
        for task_name in (IO_DIAGNOSTIC_TASK_NAME, CPU_DIAGNOSTIC_TASK_NAME)
    )
    assert actual_routes == (
        ("episodic.io", "episodic.io.diagnostic"),
        ("episodic.cpu", "episodic.cpu.diagnostic"),
    ), "task routes must match"
    assert IO_DIAGNOSTIC_TASK_NAME in app.tasks, "must contain"
    assert CPU_DIAGNOSTIC_TASK_NAME in app.tasks, "must contain"


def test_create_celery_app_executes_representative_tasks_through_dependencies(
    runtime_environ: dict[str, str],
) -> None:
    """Run eager tasks and prove that the task bodies depend on typed seams."""
    from episodic.worker import (
        CPU_DIAGNOSTIC_TASK_NAME,
        IO_DIAGNOSTIC_TASK_NAME,
        WorkerDependencies,
        create_celery_app,
        load_runtime_config,
    )

    io_handler = FakeIoDiagnostic(seen_messages=[])
    cpu_handler = FakeCpuDiagnostic(seen_iterations=[])
    app = create_celery_app(
        load_runtime_config(runtime_environ),
        WorkerDependencies(
            io_diagnostic=io_handler,
            cpu_diagnostic=cpu_handler,
        ),
    )

    io_result = app.tasks[IO_DIAGNOSTIC_TASK_NAME].delay({
        "message": "hello",
        "correlation_id": "trace-1",
    })
    cpu_result = app.tasks[CPU_DIAGNOSTIC_TASK_NAME].delay({
        "message": "hello",
        "iterations": 4,
    })

    assert io_handler.seen_messages == ["hello"], "must match"
    assert cpu_handler.seen_iterations == [4], "must match"
    assert io_result.get() == {
        "message": "hello",
        "correlation_id": "trace-1",
        "worker_kind": "io-bound",
    }, "must match"
    assert cpu_result.get() == {
        "digest": "digest-4",
        "iterations": 4,
        "worker_kind": "cpu-bound",
    }, "must match"


def test_task_payload_requests_require_json_object_payloads() -> None:
    """Reject non-mapping task payload containers before field validation runs."""
    from episodic.worker import CpuDiagnosticRequest, IoDiagnosticRequest

    with pytest.raises(
        TypeError,
        match=r"IoDiagnosticRequest payload must be a JSON object\.",
    ):
        IoDiagnosticRequest.from_mapping(["not", "an", "object"])

    with pytest.raises(
        TypeError,
        match=r"CpuDiagnosticRequest payload must be a JSON object\.",
    ):
        CpuDiagnosticRequest.from_mapping("not-an-object")


def test_cpu_diagnostic_request_rejects_iterations_above_scaffold_limit() -> None:
    """Reject diagnostic iteration counts above the scaffold safety ceiling."""
    from episodic.worker.tasks import CpuDiagnosticRequest

    with pytest.raises(
        ValueError,
        match=(r"iterations must not exceed 1000000 for the diagnostic scaffold\."),
    ):
        CpuDiagnosticRequest(message="too-much", iterations=1_000_001)


def test_worker_queue_spec_rejects_incompatible_diagnostic_routing_key() -> None:
    """Require diagnostic routing keys to match the queue binding pattern."""
    from episodic.worker import WorkloadClass
    from episodic.worker.topology import WorkerQueueSpec

    with pytest.raises(ValueError, match=r"must end with '\.#'"):
        WorkerQueueSpec(
            name="episodic.io",
            workload=WorkloadClass.IO_BOUND,
            routing_key="episodic.io",
            diagnostic_routing_key="episodic.io.diagnostic",
        )

    with pytest.raises(
        ValueError,
        match=(
            r"Worker diagnostic routing keys must be matched by the queue "
            r"routing key\."
        ),
    ):
        WorkerQueueSpec(
            name="episodic.io",
            workload=WorkloadClass.IO_BOUND,
            routing_key="episodic.io.#",
            diagnostic_routing_key="episodic.cpu.diagnostic",
        )


def test_create_celery_app_from_env_reads_runtime_configuration(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Expose an environment-driven worker runtime composition root."""
    from episodic.worker import create_celery_app_from_env

    monkeypatch.setenv(
        "EPISODIC_CELERY_BROKER_URL",
        "amqp://guest:guest@localhost:5672//",
    )
    monkeypatch.setenv("EPISODIC_CELERY_ALWAYS_EAGER", "true")

    app = create_celery_app_from_env()

    expected_broker_url = "amqp://guest:guest@localhost:5672//"
    assert app.conf.broker_url == expected_broker_url, "broker URL must match"
    assert bool(app.conf.task_always_eager) is True, "eager mode must be enabled"
