"""Worker runtime configuration parsing and validation.

Pool, concurrency, result-backend, and correlation-acknowledgement fields live
here so :mod:`episodic.worker.runtime` stays within the module size ceiling
while the environment contract remains in one place.
"""

import collections.abc as cabc  # ruff: ignore[typing-only-standard-library-import]  # This type remains available at runtime for annotation introspection.
import dataclasses as dc
import enum
import importlib
from urllib.parse import urlparse


class WorkerPool(enum.StrEnum):
    """Supported Celery worker pools for the scaffold."""

    PREFORK = "prefork"
    GEVENT = "gevent"
    EVENTLET = "eventlet"


@dc.dataclass(frozen=True, slots=True)
class WorkerRuntimeConfig:
    """Runtime configuration required to boot the Celery worker scaffold.

    Notes
    -----
    This configuration governs Celery-level dispatch concerns: broker
    connection settings, result backend configuration, worker pool selection,
    and per-pool concurrency.

    `EPISODIC_USE_INTERPRETER_POOL`,
    `EPISODIC_INTERPRETER_POOL_MIN_ITEMS`, and
    `EPISODIC_INTERPRETER_POOL_MAX_WORKERS` are task-level companion variables
    consumed by CPU-bound task implementations and related fan-out policy.
    Task code should pass its environment mapping to
    `build_cpu_task_executor_from_environment()` for the executor adapter.
    These variables are intentionally not surfaced here because they control
    intra-task parallelism inside a prefork worker process, not inter-task
    dispatch across Celery worker pools.
    """

    broker_url: str
    result_backend: str | None = None
    task_always_eager: bool = False
    io_pool: WorkerPool = WorkerPool.GEVENT
    io_concurrency: int = 128
    cpu_pool: WorkerPool = WorkerPool.PREFORK
    cpu_concurrency: int = 4
    allow_uncorrelated_rpc_backend: bool = False

    def __post_init__(self) -> None:
        """Validate runtime configuration values."""
        if not isinstance(self.io_pool, WorkerPool):
            msg = "WorkerRuntimeConfig.io_pool must be a WorkerPool value."
            raise TypeError(msg)
        if not isinstance(self.cpu_pool, WorkerPool):
            msg = "WorkerRuntimeConfig.cpu_pool must be a WorkerPool value."
            raise TypeError(msg)
        _validate_pool_backend(self.io_pool, field_name="io_pool")
        _validate_pool_backend(self.cpu_pool, field_name="cpu_pool")
        _validate_amqp_scheme(self.broker_url)
        _validate_result_backend(self.result_backend)
        _validate_positive_concurrency("io_concurrency", self.io_concurrency)
        _validate_positive_concurrency("cpu_concurrency", self.cpu_concurrency)


_BOOL_VALUES = {
    "1": True,
    "true": True,
    "yes": True,
    "on": True,
    "0": False,
    "false": False,
    "no": False,
    "off": False,
}


def _parse_bool(environ: cabc.Mapping[str, str], *, key: str, default: bool) -> bool:
    """Parse a boolean environment variable, raising RuntimeError if invalid."""
    value = environ.get(key)
    if value is None:
        return default
    try:
        return _BOOL_VALUES[value.strip().lower()]
    except KeyError as exc:
        msg = f"{key} must be a boolean string such as true/false."
        raise RuntimeError(msg) from exc


def _parse_positive_int(
    environ: cabc.Mapping[str, str],
    *,
    key: str,
    default: int,
) -> int:
    """Parse a positive integer, raising RuntimeError if invalid."""
    raw = (environ.get(key) or "").strip()
    if not raw:
        return default
    return _positive_int_value(raw, key=key)


def _positive_int_value(raw: str, *, key: str) -> int:
    """Convert a stripped value into a positive integer or raise RuntimeError."""
    try:
        parsed = int(raw)
    except ValueError as exc:
        msg = f"{key} must be a positive integer."
        raise RuntimeError(msg) from exc
    if parsed <= 0:
        msg = f"{key} must be a positive integer."
        raise RuntimeError(msg)
    return parsed


def _parse_pool(
    environ: cabc.Mapping[str, str],
    *,
    key: str,
    default: WorkerPool,
) -> WorkerPool:
    """Parse a WorkerPool environment variable, raising RuntimeError if invalid."""
    raw = (environ.get(key) or "").strip().lower()
    if not raw:
        return default
    try:
        return WorkerPool(raw)
    except ValueError as exc:
        msg = f"{key} must be one of prefork, gevent, or eventlet."
        raise RuntimeError(msg) from exc


def _validate_amqp_scheme(url: str) -> None:
    """Raise ValueError if broker_url does not use an AMQP scheme."""
    parsed = urlparse(url)
    if parsed.scheme not in {"amqp", "amqps", "pyamqp"}:
        msg = "WorkerRuntimeConfig.broker_url must point at RabbitMQ via AMQP."
        raise ValueError(msg)


def _validate_result_backend(backend: str | None) -> None:
    """Raise ValueError if result_backend is set but blank."""
    if backend is None or backend.strip():
        return
    msg = "WorkerRuntimeConfig.result_backend cannot be blank."
    raise ValueError(msg)


def _validate_positive_concurrency(name: str, value: int) -> None:
    """Raise ValueError if a concurrency field is not positive."""
    if value <= 0:
        msg = f"WorkerRuntimeConfig.{name} must be positive."
        raise ValueError(msg)


def _validate_pool_backend(pool: WorkerPool, *, field_name: str) -> None:
    """Raise ValueError when a selected worker pool backend is unavailable."""
    if pool is WorkerPool.PREFORK:
        return
    module_name = pool.value
    try:
        importlib.import_module(module_name)
    except ImportError as exc:
        msg = (
            f"WorkerRuntimeConfig.{field_name} requires the optional "
            f"{module_name!r} backend to be installed."
        )
        raise ValueError(msg) from exc
