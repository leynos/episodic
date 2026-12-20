"""Pricing-discovery settings and startup validation tests."""

import asyncio
import datetime as dt
import os
import pathlib
import random
import typing as typ

import pytest

from episodic.api import runtime as runtime_module
from episodic.api.pricing_runtime import (
    PricingRuntimeDependencies,
    _build_pricing_runtime,
)
from episodic.api.pricing_settings import (
    PricingDiscoverySettings,
    _load_pricing_settings,
)
from episodic.api.runtime_config import (
    RuntimeConfig,
    RuntimeConfigurationError,
    _load_runtime_config,
)
from episodic.cost.pricing_catalogue._errors import PricingCatalogueError
from episodic.generation import GenerationSourceLimits
from episodic.observability import NoopTracer, NoopValueMetrics

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from episodic.cost.pricing_discovery_ports import (
        FetchPolicy,
        PricingDocument,
    )


class _StubFetcher:
    """Fetcher recording shutdown without performing network I/O."""

    def __init__(self) -> None:
        """Start open with no requested URIs."""
        self.closed = False
        self.requested: list[str] = []

    async def fetch(self, uri: str, *, policy: FetchPolicy) -> PricingDocument:
        """Record a fetch request and fail because no bindings need one."""
        del policy
        self.requested.append(uri)
        msg = "no fetch expected in settings tests"
        raise AssertionError(msg)

    async def aclose(self) -> None:
        """Record closure of the injected fetcher."""
        self.closed = True


class _ForbiddenEnvironment:
    """Fail loudly if any runtime code reads process environment state."""

    def __getitem__(self, name: str) -> str:
        """Reject indexed process-environment access."""
        msg = f"os.environ[{name!r}] must not be read"
        raise AssertionError(msg)

    def get(self, name: str, default: object = None) -> object:
        """Reject process-environment lookups."""
        del default
        msg = f"os.environ.get({name!r}) must not be called"
        raise AssertionError(msg)


def _config(
    tmp_path: pathlib.Path,
    settings: PricingDiscoverySettings | None = None,
) -> RuntimeConfig:
    """Build a minimal runtime configuration for settings tests."""
    return RuntimeConfig(
        database_url="postgresql+psycopg://unused",
        source_intake_object_store_root=tmp_path,
        llm_base_url=None,
        llm_api_key=None,
        draft_model="draft-model",
        pricing_snapshot_directory=tmp_path,
        authorization_bearer_token="token",  # ruff: ignore[hardcoded-password-func-arg]  # Local-only test token.
        authorization_principal_id="principal",
        generation_source_limits=GenerationSourceLimits(),
        pricing_discovery=settings or PricingDiscoverySettings(),
    )


def _unexpected_session_factory() -> typ.NoReturn:
    """Fail if a settings-error path ever opens a session."""
    msg = "session factory must not be called"
    raise AssertionError(msg)


def _dependencies(
    *,
    document_fetcher: _StubFetcher | None = None,
    clock: cabc.Callable[[], dt.datetime] | None = None,
    sleep: cabc.Callable[[float], cabc.Awaitable[None]] | None = None,
    rng: random.Random | None = None,
) -> PricingRuntimeDependencies:
    """Build dependencies for construction tests."""
    return PricingRuntimeDependencies(
        _unexpected_session_factory,
        NoopValueMetrics(),
        NoopTracer(),
        autostart=False,
        document_fetcher=document_fetcher,
        clock=clock,
        sleep=sleep,
        rng=rng,
    )


def _runtime_environment(
    tmp_path: pathlib.Path,
    *,
    refresh_seconds: int = 600,
    timeout_seconds: int = 20,
) -> dict[str, str]:
    """Build a complete injected environment mapping for runtime tests."""
    return {
        "DATABASE_URL": "postgresql://example.test/episodic",
        "SOURCE_INTAKE_OBJECT_STORE_ROOT": str(tmp_path),
        "PRICING_SNAPSHOT_DIRECTORY": str(tmp_path),
        "API_AUTHORIZATION_BEARER_TOKEN": "test-token",
        "API_AUTHORIZATION_PRINCIPAL_ID": "test-principal",
        "OPENAI_BASE_URL": "https://llm.example.test/v1",
        "OPENAI_API_KEY": "test-key",
        "PRICING_DISCOVERY_REFRESH_SECONDS": str(refresh_seconds),
        "PRICING_DISCOVERY_TIMEOUT_SECONDS": str(timeout_seconds),
        "PRICING_DISCOVERY_MAX_STALENESS_SECONDS": str(max(1200, refresh_seconds)),
        "PRICING_DISCOVERY_MAX_REVISIONS_PER_DAY": "3",
    }


def test_defaults_match_the_operator_contract() -> None:
    """Unset settings use the documented defaults."""
    settings = _load_pricing_settings({})

    assert settings.bindings_file is None, "bindings are optional"
    assert settings.refresh_interval_seconds == 3600, "refresh default is one hour"
    assert settings.timeout_seconds == 30, "timeout default is thirty seconds"
    assert settings.max_staleness_seconds == 86_400, "staleness default is one day"
    assert settings.max_revisions_per_day == 6, "churn default is six revisions"
    assert settings.ca_bundle is None, "CA bundle is optional"


def test_explicit_settings_are_parsed() -> None:
    """Configured numeric, file, and CA settings parse from strings."""
    settings = _load_pricing_settings({
        "PRICING_EVALUATOR_BINDINGS": "/etc/episodic/bindings.yaml",
        "PRICING_DISCOVERY_REFRESH_SECONDS": "600",
        "PRICING_DISCOVERY_TIMEOUT_SECONDS": "20",
        "PRICING_DISCOVERY_MAX_STALENESS_SECONDS": "1200",
        "PRICING_DISCOVERY_MAX_REVISIONS_PER_DAY": "3",
        "PRICING_DISCOVERY_CA_BUNDLE": "/etc/ssl/private-ca.pem",
    })

    assert settings.bindings_file == pathlib.Path("/etc/episodic/bindings.yaml"), (
        "bindings path must be parsed"
    )
    assert settings.refresh_interval_seconds == 600, "refresh override must parse"
    assert settings.timeout_seconds == 20, "timeout override must parse"
    assert settings.max_staleness_seconds == 1200, "staleness override must parse"
    assert settings.max_revisions_per_day == 3, "revision override must parse"
    assert settings.ca_bundle == pathlib.Path("/etc/ssl/private-ca.pem"), (
        "CA bundle path must be parsed"
    )


@pytest.mark.parametrize(
    ("environment", "fragment"),
    [
        ({"PRICING_DISCOVERY_REFRESH_SECONDS": "0"}, "positive integer"),
        ({"PRICING_DISCOVERY_REFRESH_SECONDS": "abc"}, "positive integer"),
        ({"PRICING_DISCOVERY_TIMEOUT_SECONDS": "-1"}, "positive integer"),
        ({"PRICING_DISCOVERY_MAX_REVISIONS_PER_DAY": "x"}, "positive integer"),
        (
            {
                "PRICING_DISCOVERY_REFRESH_SECONDS": "60",
                "PRICING_DISCOVERY_TIMEOUT_SECONDS": "60",
            },
            "less than",
        ),
        (
            {
                "PRICING_DISCOVERY_REFRESH_SECONDS": "3600",
                "PRICING_DISCOVERY_MAX_STALENESS_SECONDS": "3599",
            },
            "at least",
        ),
    ],
)
def test_invalid_settings_name_the_setting(
    environment: dict[str, str],
    fragment: str,
) -> None:
    """Invalid numbers and contradictory intervals fail start-up."""
    with pytest.raises(RuntimeConfigurationError) as exc_info:
        _load_pricing_settings(environment)

    assert fragment in str(exc_info.value), f"error must mention {fragment!r}"


def test_runtime_policy_wires_operational_settings(tmp_path: pathlib.Path) -> None:
    """Runtime settings must reach RefreshPolicy including operational limits."""
    settings = _load_pricing_settings({
        "PRICING_DISCOVERY_REFRESH_SECONDS": "600",
        "PRICING_DISCOVERY_TIMEOUT_SECONDS": "20",
        "PRICING_DISCOVERY_MAX_STALENESS_SECONDS": "1200",
        "PRICING_DISCOVERY_MAX_REVISIONS_PER_DAY": "3",
    })

    runtime = _build_pricing_runtime(
        _config(tmp_path, settings),
        _dependencies(document_fetcher=_StubFetcher()),
    )

    policy = runtime.refresher._policy
    assert policy.refresh_interval_seconds == 600, "refresh setting must be wired"
    assert policy.discovery_timeout_seconds == 20, "timeout setting must be wired"
    assert policy.max_staleness_seconds == 1200, "staleness setting must be wired"
    assert policy.max_revisions_per_day == 3, "churn setting must be wired"
    assert policy.transient_initial_backoff_seconds == 15, (
        "normal intervals keep the fifteen-second transient backoff"
    )


def test_missing_bindings_file_fails_with_catalogue_error(
    tmp_path: pathlib.Path,
) -> None:
    """A configured but absent bindings file fails startup naming it."""
    missing = tmp_path / "missing-bindings.yaml"
    settings = PricingDiscoverySettings(bindings_file=missing)

    with pytest.raises(PricingCatalogueError) as exc_info:
        _build_pricing_runtime(
            _config(tmp_path, settings),
            _dependencies(document_fetcher=_StubFetcher()),
        )

    assert str(missing) in str(exc_info.value), "error must name the missing file"


def test_runtime_build_reads_only_the_injected_environment(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
) -> None:
    """Configuration and runtime construction never touch os.environ."""
    environment = _runtime_environment(tmp_path)
    with monkeypatch.context() as scope:
        scope.setattr(os, "environ", _ForbiddenEnvironment())
        config = _load_runtime_config(environment)
        runtime = _build_pricing_runtime(
            config,
            _dependencies(document_fetcher=_StubFetcher()),
        )

    policy = runtime.refresher._policy
    assert policy.refresh_interval_seconds == 600, "injected refresh must be used"
    assert policy.max_revisions_per_day == 3, "injected churn limit must be used"


@pytest.mark.parametrize(
    ("refresh_seconds", "expected_backoff"),
    [
        (10, 10.0),
        (14, 14.0),
        (15, 15.0),
        (16, 15.0),
    ],
)
def test_short_refresh_intervals_bound_transient_backoff(
    tmp_path: pathlib.Path,
    refresh_seconds: int,
    expected_backoff: float,
) -> None:
    """Short refresh intervals cap transient backoff at the refresh interval."""
    environment = _runtime_environment(
        tmp_path,
        refresh_seconds=refresh_seconds,
        timeout_seconds=1,
    )
    config = _load_runtime_config(environment)
    runtime = _build_pricing_runtime(
        config,
        _dependencies(document_fetcher=_StubFetcher()),
    )

    policy = runtime.refresher._policy
    assert policy.refresh_interval_seconds == refresh_seconds, (
        "refresh interval must match the injected setting"
    )
    assert policy.discovery_timeout_seconds == 1, (
        "timeout must match the injected setting"
    )
    assert policy.transient_initial_backoff_seconds == expected_backoff, (
        "short intervals must cap the transient backoff at the refresh interval"
    )


@pytest.mark.asyncio
async def test_injected_collaborators_reach_refresher_and_close_fetcher(
    tmp_path: pathlib.Path,
) -> None:
    """Clock, sleep, RNG, and fetcher injection preserve their identities."""
    fetcher = _StubFetcher()
    fixed_now = dt.datetime(2026, 1, 2, tzinfo=dt.UTC)

    def clock() -> dt.datetime:
        """Return the fixed clock instant."""
        return fixed_now

    sleep_calls: list[float] = []

    async def sleep(seconds: float) -> None:
        """Record a retry delay."""
        await asyncio.sleep(0)
        sleep_calls.append(seconds)

    rng = random.Random(7)  # ruff: ignore[suspicious-non-cryptographic-random-usage]  # Test fixture only.

    runtime = _build_pricing_runtime(
        _config(tmp_path),
        _dependencies(
            document_fetcher=fetcher,
            clock=clock,
            sleep=sleep,
            rng=rng,
        ),
    )

    assert runtime.refresher._clock is clock, "clock injection must be preserved"
    assert runtime.refresher._sleep is sleep, "sleep injection must be preserved"
    assert runtime.refresher._rng is rng, "RNG injection must be preserved"
    await runtime.shutdown_hooks[0]()
    assert fetcher.closed, "shutdown must close the injected fetcher"
    assert not fetcher.requested, "construction must not fetch documents"
    assert not sleep_calls, "construction must not sleep"


def test_bindings_without_an_llm_fail_startup(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
) -> None:
    """PRICING_EVALUATOR_BINDINGS cannot take effect without an LLM."""
    monkeypatch.setenv("DATABASE_URL", "postgresql://example.test/episodic")
    monkeypatch.setenv("SOURCE_INTAKE_OBJECT_STORE_ROOT", str(tmp_path))
    monkeypatch.setenv("API_AUTHORIZATION_BEARER_TOKEN", "test-token")
    monkeypatch.setenv("API_AUTHORIZATION_PRINCIPAL_ID", "test-principal")
    monkeypatch.setenv("PRICING_SNAPSHOT_DIRECTORY", str(tmp_path))
    monkeypatch.setenv("PRICING_EVALUATOR_BINDINGS", str(tmp_path / "bindings.yaml"))
    monkeypatch.delenv("OPENAI_BASE_URL", raising=False)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)

    async def check_database() -> bool:  # ruff: ignore[unused-async]  # Replaces the awaited readiness probe.
        """Report a healthy database without connecting."""
        return True

    async def shutdown_database() -> None:
        """Do nothing during teardown."""

    def unit_of_work_factory() -> object:
        """Return a placeholder unit of work."""
        return object()

    probe = runtime_module.ReadinessProbe(name="database", check=check_database)
    monkeypatch.setattr(
        runtime_module,
        "_build_database_probe",
        lambda database_url, *, metrics=None, tracer=None: (
            probe,
            unit_of_work_factory,
            object,
            shutdown_database,
        ),
    )

    with pytest.raises(RuntimeConfigurationError, match="cannot take effect"):
        runtime_module.create_app_from_env()
