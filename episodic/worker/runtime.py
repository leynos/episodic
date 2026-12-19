"""Celery runtime composition root for the worker scaffold.

This module is the composition root that boots the Celery worker application.
It reads environment configuration via :func:`load_runtime_config`, delegates
queue and route taxonomy to :mod:`episodic.worker.topology`, and registers typed
task seams from :mod:`episodic.worker.tasks` via
:func:`~episodic.worker.tasks.register_scaffold_tasks`.

:func:`_build_task_routes` materialises the route table from
:class:`~episodic.worker.topology.WorkerTopology` and logs validation context
so that startup failures carry enough diagnostic information to identify the
offending task name or workload classification.

:func:`create_celery_app_from_env` is the Celery runtime entrypoint; it
configures the logging port, then chains :func:`load_runtime_config` and
:func:`create_celery_app`.
"""

import collections.abc as cabc  # ruff: ignore[typing-only-standard-library-import]  # This type remains available at runtime for annotation introspection.
import dataclasses as dc
import os

from celery import Celery

from episodic.logging import (
    configure_logging,
    get_logger,
    log_event,
    log_exception,
    log_info,
    log_warning,
)
from episodic.observability import MonotonicClockPort, PerfCounterClock
from episodic.request_correlation import (
    configure_celery_correlation,
    request_correlation_log_fields,
)

from .config import (
    WorkerPool,
    WorkerRuntimeConfig,
    _parse_bool,
    _parse_pool,
    _parse_positive_int,
)
from .startup_logging import log_worker_startup
from .tasks import SCAFFOLD_TASK_WORKLOADS, WorkerDependencies, register_scaffold_tasks
from .topology import DEFAULT_WORKER_TOPOLOGY, WorkerTopology
from .workloads import WorkloadClass

logger = get_logger(__name__)


@dc.dataclass(frozen=True, slots=True)
class WorkerLaunchProfile:
    """Describe how one workload class should be consumed by a worker process."""

    workload: WorkloadClass
    queue_name: str
    routing_key: str
    pool: WorkerPool
    concurrency: int


def load_runtime_config(
    environ: cabc.Mapping[str, str] | None = None,
) -> WorkerRuntimeConfig:
    """Read and validate runtime configuration from environment variables."""
    environment = os.environ if environ is None else environ
    broker_url = environment.get("EPISODIC_CELERY_BROKER_URL", "").strip()
    if not broker_url:
        msg = "EPISODIC_CELERY_BROKER_URL must be set before starting workers."
        raise RuntimeError(msg)
    try:
        return WorkerRuntimeConfig(
            broker_url=broker_url,
            result_backend=environment.get("EPISODIC_CELERY_RESULT_BACKEND"),
            task_always_eager=_parse_bool(
                environment,
                key="EPISODIC_CELERY_ALWAYS_EAGER",
                default=False,
            ),
            io_pool=_parse_pool(
                environment,
                key="EPISODIC_CELERY_IO_POOL",
                default=WorkerPool.GEVENT,
            ),
            io_concurrency=_parse_positive_int(
                environment,
                key="EPISODIC_CELERY_IO_CONCURRENCY",
                default=128,
            ),
            cpu_pool=_parse_pool(
                environment,
                key="EPISODIC_CELERY_CPU_POOL",
                default=WorkerPool.PREFORK,
            ),
            cpu_concurrency=_parse_positive_int(
                environment,
                key="EPISODIC_CELERY_CPU_CONCURRENCY",
                default=4,
            ),
            allow_uncorrelated_rpc_backend=_parse_bool(
                environment,
                key="EPISODIC_CELERY_ALLOW_UNCORRELATED_RPC_BACKEND",
                default=False,
            ),
        )
    except ValueError as exc:
        msg = "RabbitMQ-backed worker configuration is invalid."
        raise RuntimeError(msg) from exc


def build_worker_launch_profiles(
    config: WorkerRuntimeConfig,
    topology: WorkerTopology = DEFAULT_WORKER_TOPOLOGY,
) -> dict[WorkloadClass, WorkerLaunchProfile]:
    """Build per-workload launch profiles from runtime configuration."""
    io_queue = topology.queue_for(WorkloadClass.IO_BOUND)
    cpu_queue = topology.queue_for(WorkloadClass.CPU_BOUND)
    return {
        WorkloadClass.IO_BOUND: WorkerLaunchProfile(
            workload=WorkloadClass.IO_BOUND,
            queue_name=io_queue.name,
            routing_key=io_queue.diagnostic_routing_key,
            pool=config.io_pool,
            concurrency=config.io_concurrency,
        ),
        WorkloadClass.CPU_BOUND: WorkerLaunchProfile(
            workload=WorkloadClass.CPU_BOUND,
            queue_name=cpu_queue.name,
            routing_key=cpu_queue.diagnostic_routing_key,
            pool=config.cpu_pool,
            concurrency=config.cpu_concurrency,
        ),
    }


def create_celery_app(
    config: WorkerRuntimeConfig,
    dependencies: WorkerDependencies | None = None,
    topology: WorkerTopology = DEFAULT_WORKER_TOPOLOGY,
    *,
    clock: MonotonicClockPort | None = None,
) -> Celery:
    """Build and return the Celery worker scaffold application.

    Parameters
    ----------
    config : WorkerRuntimeConfig
        Broker, backend, pool, and concurrency settings.
    dependencies : WorkerDependencies | None, optional
        Task dependencies; a default container is built when omitted.
    topology : WorkerTopology, optional
        Queue and routing contract; the default worker topology when omitted.
    clock : MonotonicClockPort | None, optional
        Clock used for route-build timing; a performance-counter clock when
        omitted.

    Returns
    -------
    Celery
        Configured worker application.
    """
    worker_dependencies = WorkerDependencies() if dependencies is None else dependencies
    timing_clock = PerfCounterClock() if clock is None else clock
    app = Celery(
        "episodic.worker", broker=config.broker_url, backend=config.result_backend
    )
    default_queue = topology.queue_for(topology.default_workload)
    log_worker_startup(config)
    task_routes = _materialize_task_routes(topology, timing_clock)
    app.conf.update(
        broker_url=config.broker_url,
        result_backend=config.result_backend,
        task_always_eager=config.task_always_eager,
        task_store_eager_result=config.task_always_eager,
        task_serializer="json",
        accept_content=["json"],
        result_serializer="json",
        task_default_exchange=topology.exchange_name,
        task_default_exchange_type=topology.exchange_type,
        task_default_queue=default_queue.name,
        task_default_routing_key=default_queue.diagnostic_routing_key,
        task_create_missing_queues=False,
        task_queues=topology.kombu_queues(),
        task_routes=task_routes,
    )
    _guard_rpc_result_backend(app, config)
    configure_celery_correlation(app)
    register_scaffold_tasks(app, worker_dependencies)
    return app


def _guard_rpc_result_backend(app: Celery, config: WorkerRuntimeConfig) -> None:
    """Refuse or acknowledge an rpc:// result backend that disables correlation."""
    backend_uri = str(app.backend.as_uri())
    if not backend_uri.startswith("rpc://"):
        return
    if not config.allow_uncorrelated_rpc_backend:
        msg = (
            "Celery result backend rpc:// disables request correlation propagation; "
            "set EPISODIC_CELERY_ALLOW_UNCORRELATED_RPC_BACKEND=true to acknowledge it."
        )
        raise RuntimeError(msg)
    log_warning(
        logger,
        "Celery result backend rpc:// disables request correlation propagation; "
        "continuing because EPISODIC_CELERY_ALLOW_UNCORRELATED_RPC_BACKEND is true.",
    )


def _materialize_task_routes(
    topology: WorkerTopology,
    clock: MonotonicClockPort,
) -> dict[str, dict[str, str]]:
    """Build task routes and emit their build duration at DEBUG."""
    started = clock.monotonic_seconds()
    task_routes = _build_task_routes(topology)
    log_event(
        "debug",
        "worker.routes_materialized",
        elapsed_ms=(clock.monotonic_seconds() - started) * 1000,
    )
    return task_routes


def _build_task_routes(
    topology: WorkerTopology,
    task_workloads: cabc.Mapping[str, WorkloadClass] | None = None,
) -> dict[str, dict[str, str]]:
    """Build task routes and log route-table validation context."""
    if task_workloads is None:
        task_workloads = SCAFFOLD_TASK_WORKLOADS

    log_info(
        logger,
        "Building Celery worker task routes for %s tasks.",
        len(task_workloads),
    )
    try:
        task_routes = topology.task_routes(task_workloads)
    except (TypeError, ValueError) as exc:
        validation_error = str(exc)
        log_exception(
            logger,
            "Celery worker task route validation failed for tasks=%r, workloads=%r: %s",
            tuple(task_workloads),
            tuple(task_workloads.values()),
            validation_error,
        )
        raise
    log_info(
        logger,
        "Built Celery worker task routes for %s tasks.",
        len(task_routes),
    )
    return task_routes


def create_celery_app_from_env(
    environ: cabc.Mapping[str, str] | None = None,
) -> Celery:
    """Build the Celery worker scaffold from environment configuration.

    The logging port is configured from ``EPISODIC_LOG_LEVEL`` first, because
    femtologging starts with no handlers and would otherwise drop the startup
    diagnostics emitted while the application is built.

    Parameters
    ----------
    environ : Mapping[str, str] | None, optional
        Environment mapping to read; the process environment when omitted.

    Returns
    -------
    Celery
        Configured worker application built from the supplied environment.
    """
    environment = os.environ if environ is None else environ
    configure_logging(
        environment.get("EPISODIC_LOG_LEVEL"),
        context_fields=request_correlation_log_fields,
    )
    return create_celery_app(load_runtime_config(environment))
