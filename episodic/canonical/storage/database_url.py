"""Normalize operator-facing database URLs for SQLAlchemy and Psycopg.

The API runtime and the maintenance composition roots share one PostgreSQL
URL rule, so the async engine and the synchronous readiness probe always agree
about the driver and never render a credential into a URL string.
"""

import typing as typ

from sqlalchemy.engine import URL, make_url

_SUPPORTED_POSTGRES_DRIVERS = frozenset({"postgres", "postgresql"})
_SUPPORTED_ASYNC_POSTGRES_DRIVERS = frozenset({"asyncpg", "psycopg"})
_DEFAULT_ASYNC_POSTGRES_DRIVER = "psycopg"


class PsycopgConnectKwargs(typ.TypedDict, total=False):
    """Connection kwargs accepted by the database readiness probe."""

    host: str
    port: int
    dbname: str
    user: str
    password: str
    sslmode: str


def normalize_database_urls(
    database_url: str,
) -> tuple[URL, PsycopgConnectKwargs]:
    """Build async-engine and sync-probe URLs from one operator-facing setting.

    Parameters
    ----------
    database_url : str
        Operator-supplied PostgreSQL URL.

    Returns
    -------
    tuple[URL, PsycopgConnectKwargs]
        The async SQLAlchemy URL and the Psycopg probe connection kwargs.

    Raises
    ------
    RuntimeError
        If the URL does not use a supported PostgreSQL driver.
    """
    url = make_url(database_url)
    base_driver, separator, driver = url.drivername.partition("+")
    if base_driver not in _SUPPORTED_POSTGRES_DRIVERS:
        msg = (
            "DATABASE_URL must use PostgreSQL, for example "
            "postgresql://..., postgresql+asyncpg://..., or "
            "postgresql+psycopg://...."
        )
        raise RuntimeError(msg)

    if not separator:
        async_driver = _DEFAULT_ASYNC_POSTGRES_DRIVER
    elif driver in _SUPPORTED_ASYNC_POSTGRES_DRIVERS:
        async_driver = driver
    else:
        msg = (
            "DATABASE_URL async drivers must be one of asyncpg or psycopg "
            f"(got {url.drivername!r})."
        )
        raise RuntimeError(msg)

    normalized_driver = "postgresql"
    async_database_url = url.set(drivername=f"{normalized_driver}+{async_driver}")
    probe_database_url = url.set(drivername=normalized_driver)
    return async_database_url, _psycopg_connection_kwargs(probe_database_url)


def _query_param_scalar(value: str | tuple[str, ...]) -> str:
    """Return a query-parameter value as a plain comma-joined string."""
    return ",".join(value) if isinstance(value, tuple) else value


def _apply_query_connect_overrides(
    probe_kwargs: PsycopgConnectKwargs, url: URL
) -> None:
    """Apply psycopg connection kwargs that SQLAlchemy stores in the query."""
    if host := url.query.get("host"):
        probe_kwargs["host"] = _query_param_scalar(host)
    if port := url.query.get("port"):
        probe_kwargs["port"] = int(_query_param_scalar(port))
    if sslmode := url.query.get("sslmode"):
        probe_kwargs["sslmode"] = _query_param_scalar(sslmode)


def _psycopg_connection_kwargs(url: URL) -> PsycopgConnectKwargs:
    """Return Psycopg connection kwargs without rendering secrets into a URL."""
    connection_kwargs = url.translate_connect_args(
        username="user",
        database="dbname",
    )
    probe_kwargs = PsycopgConnectKwargs()
    if value := connection_kwargs.get("host"):
        probe_kwargs["host"] = value
    if value := connection_kwargs.get("dbname"):
        probe_kwargs["dbname"] = value
    if value := connection_kwargs.get("user"):
        probe_kwargs["user"] = value
    if value := connection_kwargs.get("password"):
        probe_kwargs["password"] = value
    if port := connection_kwargs.get("port"):
        probe_kwargs["port"] = int(port)
    _apply_query_connect_overrides(probe_kwargs, url)
    return probe_kwargs
