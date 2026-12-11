"""Worker startup diagnostics emitted while the Celery app is built.

Broker-endpoint redaction and startup event emission live here so the worker
composition root can call them explicitly, separate from Celery assembly.
"""

import typing as typ

from episodic.logging import log_event

if typ.TYPE_CHECKING:
    from .runtime import WorkerRuntimeConfig

_REDACTED_BROKER_ENDPOINT = "<redacted>"


def redacted_broker_endpoint(broker_url: str) -> str:
    """Return the broker scheme and host without credentials or URL extras.

    Parameters
    ----------
    broker_url : str
        AMQP broker URL from the worker runtime configuration.

    Returns
    -------
    str
        The scheme and authority only, or the fixed ``<redacted>`` marker when
        the input has no authority or an unencoded delimiter makes the
        authority ambiguous.

    Examples
    --------
    >>> redacted_broker_endpoint("amqps://user:secret@host:5671/vhost?x=1")
    'amqps://host:5671'
    """
    scheme, separator, remainder = broker_url.partition("://")
    if not separator:
        return _REDACTED_BROKER_ENDPOINT
    authority_end = len(remainder)
    for index, character in enumerate(remainder):
        if character in "/?#":
            authority_end = index
            break
    authority = remainder[:authority_end]
    tail = remainder[authority_end:]
    if "@" in tail:
        # A delimiter inside unencoded userinfo split the authority, so the
        # pieces are ambiguous; fail closed rather than guess a host.
        return _REDACTED_BROKER_ENDPOINT
    host = authority.rsplit("@", maxsplit=1)[-1]
    return f"{scheme.lower()}://{host}"


def log_worker_startup(config: WorkerRuntimeConfig) -> None:
    """Emit the configured pool settings and safe broker endpoint at INFO."""
    log_event(
        "info",
        "worker.startup",
        broker_url=redacted_broker_endpoint(config.broker_url),
        io_pool=config.io_pool,
        io_concurrency=config.io_concurrency,
        cpu_pool=config.cpu_pool,
        cpu_concurrency=config.cpu_concurrency,
    )
