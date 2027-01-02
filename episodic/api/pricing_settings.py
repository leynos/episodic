"""Validated pricing-discovery settings for ``RuntimeConfig.pricing_discovery``.

``_load_pricing_settings`` validates the optional ``PRICING_*`` discovery
settings from an injected environment mapping, and ``_load_runtime_config``
stores the result on ``RuntimeConfig.pricing_discovery``.
"""

import dataclasses as dc
import pathlib
import typing as typ

from .runtime_config_values import RuntimeConfigurationError, _optional_positive_int

if typ.TYPE_CHECKING:
    import collections.abc as cabc

_BINDINGS_SETTING = "PRICING_EVALUATOR_BINDINGS"
_CA_BUNDLE_SETTING = "PRICING_DISCOVERY_CA_BUNDLE"
_DEFAULT_REFRESH_SECONDS = 3600
_DEFAULT_TIMEOUT_SECONDS = 30
_DEFAULT_MAX_STALENESS_SECONDS = 86_400
_DEFAULT_MAX_REVISIONS_PER_DAY = 6


@dc.dataclass(frozen=True, slots=True)
class PricingDiscoverySettings:
    """Validated pricing-discovery settings read from the environment.

    Attributes
    ----------
    bindings_file : pathlib.Path or None
        Optional evaluator bindings YAML file.
    refresh_interval_seconds : int
        Nominal delay between successful refreshes.
    timeout_seconds : int
        Deadline covering one binding's fetch chain.
    max_staleness_seconds : int
        Limit after which a stale binding is logged as an error.
    max_revisions_per_day : int
        Churn-breaker limit for revisions effective in one rolling day.
    ca_bundle : pathlib.Path or None
        Optional private certificate authority bundle.
    """

    bindings_file: pathlib.Path | None = None
    refresh_interval_seconds: int = _DEFAULT_REFRESH_SECONDS
    timeout_seconds: int = _DEFAULT_TIMEOUT_SECONDS
    max_staleness_seconds: int = _DEFAULT_MAX_STALENESS_SECONDS
    max_revisions_per_day: int = _DEFAULT_MAX_REVISIONS_PER_DAY
    ca_bundle: pathlib.Path | None = None


def _optional_path(
    environment: cabc.Mapping[str, str],
    name: str,
) -> pathlib.Path | None:
    """Return an optional path setting, treating blank text as unset."""
    raw = environment.get(name, "").strip()
    return pathlib.Path(raw) if raw else None


def _load_pricing_settings(
    environment: cabc.Mapping[str, str],
) -> PricingDiscoverySettings:
    """Read and validate pricing-discovery settings from *environment*.

    Parameters
    ----------
    environment : collections.abc.Mapping[str, str]
        Environment mapping supplied by the caller; defaults are not read from
        process state.

    Returns
    -------
    PricingDiscoverySettings
        Validated settings.

    Raises
    ------
    RuntimeConfigurationError
        If a numeric setting is not a positive integer or the timeout and
        staleness settings contradict the refresh interval.
    """
    refresh = _optional_positive_int(
        environment,
        "PRICING_DISCOVERY_REFRESH_SECONDS",
        _DEFAULT_REFRESH_SECONDS,
    )
    timeout = _optional_positive_int(
        environment,
        "PRICING_DISCOVERY_TIMEOUT_SECONDS",
        _DEFAULT_TIMEOUT_SECONDS,
    )
    max_staleness = _optional_positive_int(
        environment,
        "PRICING_DISCOVERY_MAX_STALENESS_SECONDS",
        _DEFAULT_MAX_STALENESS_SECONDS,
    )
    max_revisions = _optional_positive_int(
        environment,
        "PRICING_DISCOVERY_MAX_REVISIONS_PER_DAY",
        _DEFAULT_MAX_REVISIONS_PER_DAY,
    )
    if timeout >= refresh:
        msg = (
            "PRICING_DISCOVERY_TIMEOUT_SECONDS must be less than "
            "PRICING_DISCOVERY_REFRESH_SECONDS."
        )
        raise RuntimeConfigurationError(msg)
    if max_staleness < refresh:
        msg = (
            "PRICING_DISCOVERY_MAX_STALENESS_SECONDS must be at least "
            "PRICING_DISCOVERY_REFRESH_SECONDS."
        )
        raise RuntimeConfigurationError(msg)
    return PricingDiscoverySettings(
        bindings_file=_optional_path(environment, _BINDINGS_SETTING),
        refresh_interval_seconds=refresh,
        timeout_seconds=timeout,
        max_staleness_seconds=max_staleness,
        max_revisions_per_day=max_revisions,
        ca_bundle=_optional_path(environment, _CA_BUNDLE_SETTING),
    )
