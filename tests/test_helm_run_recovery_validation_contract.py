"""Helm rendering and schema validation tests for recovery settings."""

import typing as typ

from tests.test_helm_chart_contract import CHART_PATH, _string_key_mapping, run_helm
from tests.test_helm_run_recovery_contract import (
    _cronjob,
    _environment,
    _plain_value,
    _recovery_container,
    _render_enabled,
    _secret_ref,
)

if typ.TYPE_CHECKING:
    import pathlib


def test_enabled_recovery_requires_an_operational_owner() -> None:
    """Enabling the CronJob cannot omit the operational owner."""
    result = run_helm([
        "template",
        "episodic",
        str(CHART_PATH),
        "--set",
        "runRecovery.enabled=true",
    ])

    assert result.returncode != 0, result.stdout
    assert "operationalOwner" in result.stderr, result.stderr


def test_verified_alert_route_is_required_before_reclaiming() -> None:
    """Reclaim mode requires the owner's alert-route acknowledgement date."""
    result = run_helm([
        "template",
        "episodic",
        str(CHART_PATH),
        "--set",
        "runRecovery.enabled=true",
        "--set",
        "runRecovery.operationalOwner=Platform rota",
        "--set",
        "runRecovery.observeOnly=false",
    ])

    assert result.returncode != 0, result.stdout
    assert "alertRouteVerifiedOn" in result.stderr, result.stderr


def test_alert_route_date_is_schema_checked_and_annotated() -> None:
    """A valid acknowledgement date is rendered as an annotation."""
    invalid = run_helm([
        "template",
        "episodic",
        str(CHART_PATH),
        "--set",
        "runRecovery.enabled=true",
        "--set",
        "runRecovery.operationalOwner=Platform rota",
        "--set",
        "runRecovery.observeOnly=false",
        "--set",
        "runRecovery.alertRouteVerifiedOn=not-a-date",
    ])
    assert invalid.returncode != 0, invalid.stdout
    assert "runRecovery/alertRouteVerifiedOn" in invalid.stderr, invalid.stderr

    impossible = run_helm([
        "template",
        "episodic",
        str(CHART_PATH),
        "--set",
        "runRecovery.enabled=true",
        "--set",
        "runRecovery.operationalOwner=Platform rota",
        "--set",
        "runRecovery.observeOnly=false",
        "--set",
        "runRecovery.alertRouteVerifiedOn=2027-02-29",
    ])
    assert impossible.returncode != 0, impossible.stdout
    assert "runRecovery/alertRouteVerifiedOn" in impossible.stderr, impossible.stderr

    manifest = _render_enabled(
        "--set",
        "runRecovery.observeOnly=false",
        "--set",
        "runRecovery.alertRouteVerifiedOn=2026-12-20",
    )
    cronjob = _cronjob(manifest)
    metadata = _string_key_mapping(cronjob["metadata"], "CronJob metadata")
    assert _string_key_mapping(metadata["annotations"], "CronJob annotations") == {
        "episodic.dev/operational-owner": "Platform rota",
        "episodic.dev/alert-route-verified-on": "2026-12-20",
    }, metadata["annotations"]
    assert _recovery_container(cronjob)["args"] == ["--max-reclaim", "20"], cronjob

    leap = _render_enabled(
        "--set",
        "runRecovery.observeOnly=false",
        "--set",
        "runRecovery.alertRouteVerifiedOn=2028-02-29",
    )
    assert _recovery_container(_cronjob(leap))["args"] == [
        "--max-reclaim",
        "20",
    ], leap


def test_sentry_provider_requires_and_wires_dsn() -> None:
    """Sentry mode fails without a key and mounts it when supplied."""
    missing = run_helm([
        "template",
        "episodic",
        str(CHART_PATH),
        "--set",
        "runRecovery.enabled=true",
        "--set",
        "runRecovery.operationalOwner=Platform rota",
        "--set",
        "runRecovery.alerting.provider=sentry",
    ])
    assert missing.returncode != 0, missing.stdout
    assert "SENTRY_DSN" in missing.stderr, missing.stderr

    manifest = _render_enabled(
        "--set",
        "runRecovery.alerting.provider=sentry",
        "--set",
        "runRecovery.alerting.environment=staging",
        "--set",
        "secretEnvFromKeys.SENTRY_DSN.key=sentry-dsn",
        "--set",
        "secretEnvFromKeys.SENTRY_DSN.optional=false",
    )
    environment = _environment(_recovery_container(_cronjob(manifest)))
    assert _secret_ref(environment, "SENTRY_DSN") == {
        "name": "episodic",
        "key": "sentry-dsn",
        "optional": False,
    }, environment["SENTRY_DSN"]
    assert _plain_value(environment, "EPISODIC_ALERT_PROVIDER") == "sentry", environment
    assert _plain_value(environment, "EPISODIC_ALERT_ENVIRONMENT") == "staging", (
        environment
    )


def test_unknown_alert_provider_is_rejected_by_schema() -> None:
    """Only log and sentry are accepted providers."""
    result = run_helm([
        "template",
        "episodic",
        str(CHART_PATH),
        "--set",
        "runRecovery.enabled=true",
        "--set",
        "runRecovery.operationalOwner=Platform rota",
        "--set",
        "runRecovery.alerting.provider=pagerduty",
    ])

    assert result.returncode != 0, result.stdout
    assert "provider" in result.stderr, result.stderr


def test_database_url_secret_key_is_required_and_overridable(
    tmp_path: pathlib.Path,
) -> None:
    """The CronJob refuses a missing DB secret key and honours optionality."""
    values_file = tmp_path / "values.yaml"
    values_file.write_text("secretEnvFromKeys: null\n", encoding="utf-8")
    missing = run_helm([
        "template",
        "episodic",
        str(CHART_PATH),
        "--values",
        str(values_file),
        "--set",
        "runRecovery.enabled=true",
        "--set",
        "runRecovery.operationalOwner=Platform rota",
    ])
    assert missing.returncode != 0, missing.stdout
    assert "secretEnvFromKeys.DATABASE_URL.key is required" in missing.stderr, (
        missing.stderr
    )

    manifest = _render_enabled(
        "--set",
        "allowMissingSecret=true",
        "--set",
        "secretEnvFromKeys.DATABASE_URL.key=custom-db",
        "--set",
        "secretEnvFromKeys.DATABASE_URL.optional=true",
    )
    environment = _environment(_recovery_container(_cronjob(manifest)))
    assert _secret_ref(environment, "DATABASE_URL") == {
        "name": "episodic",
        "key": "custom-db",
        "optional": True,
    }, environment["DATABASE_URL"]
