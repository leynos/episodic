"""Helm contract tests for the scheduled generation-run recovery sweep."""

import typing as typ

from tests.test_helm_chart_contract import (
    CHART_PATH,
    _run_helm,
    _string_key_mapping,
    rendered_resources,
)
from tests.test_helm_chart_contract import (
    _container as _deployment_container,
)

if typ.TYPE_CHECKING:
    import pathlib

    from syrupy.assertion import SnapshotAssertion

    from tests.helm_chart_types import Deployment

type _Mapping = dict[str, object]


def _object_list(value: object, description: str) -> list[object]:
    """Return a list value or fail with a clear diagnostic."""
    assert isinstance(value, list), f"{description} must be a list: {value!r}"
    return typ.cast("list[object]", value)


def _render_enabled(*extra: str) -> str:
    """Render the chart with the recovery CronJob enabled and owned."""
    return _run_helm([
        "template",
        "episodic",
        str(CHART_PATH),
        "--set",
        "runRecovery.enabled=true",
        "--set",
        "runRecovery.operationalOwner=Platform rota",
        *extra,
    ])


def _cronjob(manifest: str) -> _Mapping:
    """Return the single rendered CronJob or fail clearly."""
    cronjob = rendered_resources(manifest).get("CronJob")
    assert cronjob is not None, "enabled recovery must render one CronJob"
    return cronjob


def _cronjob_spec(cronjob: _Mapping) -> _Mapping:
    """Return the CronJob spec mapping."""
    return _string_key_mapping(cronjob["spec"], "CronJob spec")


def _job_template(cronjob: _Mapping) -> _Mapping:
    """Return the Job template mapping."""
    return _string_key_mapping(
        _cronjob_spec(cronjob)["jobTemplate"],
        "CronJob job template",
    )


def _job_spec(cronjob: _Mapping) -> _Mapping:
    """Return the Job spec mapping."""
    return _string_key_mapping(_job_template(cronjob)["spec"], "Job spec")


def _pod_spec(cronjob: _Mapping) -> _Mapping:
    """Return the CronJob pod spec mapping."""
    template = _string_key_mapping(_job_spec(cronjob)["template"], "pod template")
    return _string_key_mapping(template["spec"], "pod spec")


def _deployment_pod_spec(deployment: _Mapping) -> _Mapping:
    """Return the Deployment pod spec mapping."""
    spec = _string_key_mapping(deployment["spec"], "Deployment spec")
    template = _string_key_mapping(spec["template"], "Deployment template")
    return _string_key_mapping(template["spec"], "Deployment pod spec")


def _recovery_container(cronjob: _Mapping) -> _Mapping:
    """Return the sole run-recovery container mapping."""
    containers = _object_list(_pod_spec(cronjob)["containers"], "pod containers")
    assert len(containers) == 1, f"expected one container; got {containers}"
    container = _string_key_mapping(containers[0], "recovery container")
    assert container["name"] == "run-recovery", (
        f"expected a run-recovery container; got {container}"
    )
    return container


def _environment(container: _Mapping) -> dict[str, _Mapping]:
    """Index the container's environment entries by name."""
    entries = _object_list(container["env"], "container environment entries")
    environment: dict[str, _Mapping] = {}
    for entry in entries:
        variable = _string_key_mapping(entry, "environment entry")
        name = variable.get("name")
        assert isinstance(name, str), f"environment entry lacks a name: {variable}"
        environment[name] = variable
    return environment


def _secret_ref(
    environment: dict[str, _Mapping],
    env_name: str,
) -> _Mapping:
    """Return the secret key reference for one environment variable."""
    value_from = _string_key_mapping(
        environment[env_name]["valueFrom"],
        f"{env_name} valueFrom",
    )
    return _string_key_mapping(
        value_from["secretKeyRef"],
        f"{env_name} secretKeyRef",
    )


def _plain_value(
    environment: dict[str, _Mapping],
    env_name: str,
) -> object:
    """Return one plain environment variable value."""
    return environment[env_name]["value"]


def _assert_schedule_contract(spec: _Mapping) -> None:
    """Assert the CronJob schedule, history, and concurrency contract."""
    assert {
        "schedule": spec["schedule"],
        "timeZone": spec["timeZone"],
        "concurrencyPolicy": spec["concurrencyPolicy"],
        "startingDeadlineSeconds": spec["startingDeadlineSeconds"],
        "successfulJobsHistoryLimit": spec["successfulJobsHistoryLimit"],
        "failedJobsHistoryLimit": spec["failedJobsHistoryLimit"],
    } == {
        "schedule": "*/5 * * * *",
        "timeZone": "Etc/UTC",
        "concurrencyPolicy": "Forbid",
        "startingDeadlineSeconds": 120,
        "successfulJobsHistoryLimit": 1,
        "failedJobsHistoryLimit": 3,
    }, spec


def _assert_job_and_pod_labels(cronjob: _Mapping) -> None:
    """Assert the Job and Pod templates use the recovery-only name label."""
    job_template = _job_template(cronjob)
    job_template_metadata = _string_key_mapping(
        job_template["metadata"],
        "Job template metadata",
    )
    assert _string_key_mapping(job_template_metadata["labels"], "Job labels") == {
        "app.kubernetes.io/name": "episodic-run-recovery",
        "app.kubernetes.io/instance": "episodic",
    }, job_template_metadata["labels"]
    job_spec = _job_spec(cronjob)
    assert job_spec["activeDeadlineSeconds"] == 240, job_spec
    assert job_spec["backoffLimit"] == 0, job_spec
    pod_template = _string_key_mapping(job_spec["template"], "pod template")
    pod_metadata = _string_key_mapping(
        pod_template["metadata"], "pod template metadata"
    )
    assert _string_key_mapping(pod_metadata["labels"], "pod labels") == {
        "app.kubernetes.io/name": "episodic-run-recovery",
        "app.kubernetes.io/instance": "episodic",
        "app.kubernetes.io/version": "0.1.0",
    }, pod_metadata["labels"]


def _assert_pod_matches_deployment(cronjob: _Mapping, manifest: str) -> None:
    """Assert the CronJob pod and container reuse the Deployment settings."""
    pod_spec = _pod_spec(cronjob)
    resources = rendered_resources(manifest)
    deployment = resources["Deployment"]
    deployment_container = _deployment_container(typ.cast("Deployment", deployment))
    deployment_pod_spec = _deployment_pod_spec(deployment)
    assert pod_spec["restartPolicy"] == "Never", pod_spec
    assert pod_spec["terminationGracePeriodSeconds"] == 30, pod_spec
    assert (
        pod_spec["serviceAccountName"] == deployment_pod_spec["serviceAccountName"]
    ), pod_spec
    assert pod_spec["securityContext"] == deployment_pod_spec["securityContext"], (
        pod_spec
    )
    assert pod_spec["imagePullSecrets"] == [{"name": "registry-secret"}], pod_spec
    container = _recovery_container(cronjob)
    assert container["image"] == deployment_container["image"], container
    assert container["imagePullPolicy"] == deployment_container["imagePullPolicy"], (
        container
    )
    assert container["securityContext"] == deployment_container["securityContext"], (
        container
    )
    assert container["command"] == ["episodic-run-recovery", "sweep"], container
    assert container["args"] == ["--observe-only", "--max-reclaim", "20"], container


def _assert_observe_only_environment(container: _Mapping) -> None:
    """Assert the observe-only container environment is least-privilege."""
    environment = _environment(container)
    assert _secret_ref(environment, "DATABASE_URL") == {
        "name": "episodic",
        "key": "database-url",
        "optional": False,
    }, environment["DATABASE_URL"]
    assert "SENTRY_DSN" not in environment, environment
    assert _plain_value(environment, "GENERATION_RUN_RECOVERY_OWNER") == (
        "Platform rota"
    ), environment
    assert _plain_value(environment, "GENERATION_RUN_RECOVERY_SCHEDULE") == (
        "*/5 * * * *"
    ), environment
    assert _plain_value(environment, "EPISODIC_ALERT_PROVIDER") == "log", environment
    alert_environment = _plain_value(environment, "EPISODIC_ALERT_ENVIRONMENT")
    assert isinstance(alert_environment, str), environment
    assert not alert_environment, environment
    assert _plain_value(environment, "PRICING_SNAPSHOT_DIRECTORY") == (
        "/app/config/pricing-snapshots"
    ), environment
    assert "resources" not in container, container


def test_recovery_cronjob_is_disabled_by_default() -> None:
    """Neither the default nor the local preview chart schedules a sweep."""
    default_manifest = _run_helm(["template", "episodic", str(CHART_PATH)])
    local_manifest = _run_helm([
        "template",
        "episodic",
        str(CHART_PATH),
        "--values",
        str(CHART_PATH / "values.local.yaml"),
    ])

    assert "CronJob" not in rendered_resources(default_manifest), (
        "recovery must stay disabled by default; the local preview migrates by hand"
    )
    assert "CronJob" not in rendered_resources(local_manifest), (
        "the local preview must not schedule the recovery sweep"
    )


def test_observe_only_cronjob_matches_the_safe_deployment_contract() -> None:
    """The default enabled CronJob observes only and hardens its pod."""
    manifest = _render_enabled("--set", "imagePullSecrets[0].name=registry-secret")
    cronjob = _cronjob(manifest)
    metadata = _string_key_mapping(cronjob["metadata"], "CronJob metadata")
    metadata_labels = _string_key_mapping(metadata["labels"], "CronJob labels")

    assert metadata["name"] == "episodic-run-recovery", metadata
    assert metadata_labels["app.kubernetes.io/component"] == "run-recovery", (
        metadata_labels
    )
    assert metadata_labels["app.kubernetes.io/name"] == "episodic-run-recovery", (
        "the CronJob must carry only the recovery-only name label"
    )
    assert _string_key_mapping(metadata["annotations"], "CronJob annotations") == {
        "episodic.dev/operational-owner": "Platform rota",
    }, metadata["annotations"]
    _assert_schedule_contract(_cronjob_spec(cronjob))
    _assert_job_and_pod_labels(cronjob)
    _assert_pod_matches_deployment(cronjob, manifest)
    _assert_observe_only_environment(_recovery_container(cronjob))


def test_schedule_max_reclaim_and_resources_reach_the_container() -> None:
    """Operator-chosen schedule, limit, and resources are rendered."""
    manifest = _render_enabled(
        "--set",
        "runRecovery.schedule=*/10 * * * *",
        "--set",
        "runRecovery.maxReclaim=7",
        "--set",
        "runRecovery.resources.requests.cpu=100m",
        "--set",
        "runRecovery.resources.requests.memory=128Mi",
        "--set",
        "runRecovery.resources.limits.cpu=500m",
        "--set",
        "runRecovery.resources.limits.memory=256Mi",
    )
    cronjob = _cronjob(manifest)
    container = _recovery_container(cronjob)
    assert _cronjob_spec(cronjob)["schedule"] == "*/10 * * * *", cronjob["spec"]
    assert _plain_value(
        _environment(container),
        "GENERATION_RUN_RECOVERY_SCHEDULE",
    ) == ("*/10 * * * *"), container
    assert container["args"] == ["--observe-only", "--max-reclaim", "7"], container
    resources = _string_key_mapping(container["resources"], "container resources")
    requests = _string_key_mapping(resources["requests"], "resource requests")
    limits = _string_key_mapping(resources["limits"], "resource limits")
    assert requests == {"cpu": "100m", "memory": "128Mi"}, requests
    assert limits == {"cpu": "500m", "memory": "256Mi"}, limits


def _assert_name_labels(cronjob: _Mapping, name: str) -> None:
    """Assert the Job and Pod templates carry the truncated name label."""
    job_template = _job_template(cronjob)
    job_metadata = _string_key_mapping(
        job_template["metadata"], "Job template metadata"
    )
    job_labels = _string_key_mapping(job_metadata["labels"], "Job labels")
    pod_template = _string_key_mapping(_job_spec(cronjob)["template"], "pod template")
    pod_metadata = _string_key_mapping(
        pod_template["metadata"], "pod template metadata"
    )
    pod_labels = _string_key_mapping(pod_metadata["labels"], "pod labels")
    assert job_labels["app.kubernetes.io/name"] == name, job_labels
    assert pod_labels["app.kubernetes.io/name"] == name, pod_labels


def test_long_release_name_truncates_job_and_pod_labels() -> None:
    """The CronJob name and Job/Pod labels stay within Kubernetes limits."""
    override = "episodic-" + ("a" * 55)
    manifest = _render_enabled("--set", f"fullnameOverride={override}")
    cronjob = _cronjob(manifest)
    metadata = _string_key_mapping(cronjob["metadata"], "CronJob metadata")
    name = metadata["name"]
    assert isinstance(name, str), metadata
    assert len(name) == 52, name
    assert name.endswith("-run-recovery"), name
    _assert_name_labels(cronjob, name)


def test_cronjob_mounts_only_the_configured_pricing_volume(
    tmp_path: pathlib.Path,
    snapshot: SnapshotAssertion,
) -> None:
    """The sweep mounts the catalogue and a subPath card, not unrelated volumes."""
    values = tmp_path / "values.yaml"
    values.write_text(
        """\
config:
  PRICING_SNAPSHOT_DIRECTORY: /srv/pricing
volumeMounts:
  - name: pricing
    mountPath: /srv/pricing
    readOnly: true
  - name: pricing-card
    mountPath: /srv/pricing/custom.yaml
    subPath: custom.yaml
    readOnly: true
  - name: parent
    mountPath: /srv
    readOnly: true
  - name: pricing-old
    mountPath: /srv/pricing-old
    readOnly: true
  - name: tmp
    mountPath: /tmp
volumes:
  - name: pricing
    configMap:
      name: episodic-pricing
  - name: pricing-card
    configMap:
      name: episodic-pricing-card
  - name: parent
    emptyDir: {}
  - name: pricing-old
    emptyDir: {}
  - name: tmp
    emptyDir: {}
""",
        encoding="utf-8",
    )

    manifest = _render_enabled("-f", str(values))
    cronjob = _cronjob(manifest)
    container = _recovery_container(cronjob)
    pod_spec = _pod_spec(cronjob)
    volume_contract = {
        "volumes": pod_spec["volumes"],
        "volumeMounts": container["volumeMounts"],
    }
    mount_names = [
        _string_key_mapping(mount, "recovery volume mount")["name"]
        for mount in _object_list(container["volumeMounts"], "recovery volume mounts")
    ]

    assert mount_names == ["pricing", "pricing-card", "parent"], mount_names
    assert volume_contract == snapshot, (
        "the recovery CronJob pricing volume contract must match its snapshot"
    )
    assert _plain_value(
        _environment(container),
        "PRICING_SNAPSHOT_DIRECTORY",
    ) == ("/srv/pricing"), container
