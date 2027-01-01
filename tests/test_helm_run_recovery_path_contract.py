"""Helm contract tests for normalized recovery pricing paths."""

import typing as typ

import pytest

from tests.test_helm_chart_contract import CHART_PATH, _string_key_mapping, run_helm
from tests.test_helm_run_recovery_contract import (
    _cronjob,
    _environment,
    _plain_value,
    _pod_spec,
    _recovery_container,
    _render_enabled,
)

if typ.TYPE_CHECKING:
    import pathlib


def _values_file(
    tmp_path: pathlib.Path,
    *,
    pricing_directory: str,
    mount_path: str,
) -> pathlib.Path:
    """Write the minimal values controlling pricing and one mount."""
    values = tmp_path / "values.yaml"
    values.write_text(
        f"""\
config:
  PRICING_SNAPSHOT_DIRECTORY: "{pricing_directory}"
volumeMounts:
  - name: pricing
    mountPath: "{mount_path}"
    readOnly: true
  - name: unrelated
    mountPath: /tmp
volumes:
  - name: pricing
    configMap:
      name: episodic-pricing
  - name: unrelated
    emptyDir: {{}}
""",
        encoding="utf-8",
    )
    return values


def _mount_names(container: dict[str, object]) -> list[str]:
    """Return the recovery container's mounted volume names in order."""
    mounts = container.get("volumeMounts")
    assert isinstance(mounts, list), container
    names = []
    for mount in typ.cast("list[object]", mounts):
        mapping = _string_key_mapping(mount, "recovery volume mount")
        name = mapping["name"]
        assert isinstance(name, str), mapping
        names.append(name)
    return names


def _pricing_mount(
    container: dict[str, object],
    *,
    name: str = "pricing",
) -> dict[str, object]:
    """Return one named recovery volume mount."""
    mounts = container.get("volumeMounts")
    assert isinstance(mounts, list), container
    for mount in typ.cast("list[object]", mounts):
        mapping = _string_key_mapping(mount, "recovery volume mount")
        if mapping.get("name") == name:
            return mapping
    msg = f"expected volume mount {name!r}; got {mounts!r}"
    raise AssertionError(msg)


def _assert_pricing_values_rejected(
    tmp_path: pathlib.Path,
    *,
    pricing_directory: str,
    mount_path: str,
    fragment: str,
) -> None:
    """Render values with bad pricing paths and assert Helm rejects them."""
    values = _values_file(
        tmp_path,
        pricing_directory=pricing_directory,
        mount_path=mount_path,
    )

    result = run_helm([
        "template",
        "episodic",
        str(CHART_PATH),
        "--set",
        "runRecovery.enabled=true",
        "--set",
        "runRecovery.operationalOwner=Platform rota",
        "-f",
        str(values),
    ])

    assert result.returncode != 0, result.stdout
    assert fragment in result.stderr, result.stderr


@pytest.mark.parametrize(
    ("pricing_directory", "mount_path"),
    [
        ("/srv/./pricing/", "/srv/pricing"),
        ("/srv/pricing", "/srv/./pricing/"),
        ("/srv//pricing/", "/srv/pricing"),
    ],
    ids=["configured-path", "mount-path", "duplicate-slash"],
)
def test_cronjob_normalizes_equivalent_noncanonical_pricing_paths(
    tmp_path: pathlib.Path,
    pricing_directory: str,
    mount_path: str,
) -> None:
    """Equivalent non-canonical paths mount pricing and emit a clean path."""
    values = _values_file(
        tmp_path,
        pricing_directory=pricing_directory,
        mount_path=mount_path,
    )

    manifest = _render_enabled("-f", str(values))
    container = _recovery_container(_cronjob(manifest))
    pod_spec = _pod_spec(_cronjob(manifest))

    assert _mount_names(container) == ["pricing"], container
    mount = _pricing_mount(container)
    assert mount["mountPath"] == "/srv/pricing", mount
    assert _plain_value(
        _environment(container),
        "PRICING_SNAPSHOT_DIRECTORY",
    ) == ("/srv/pricing"), container
    volumes = pod_spec.get("volumes")
    assert isinstance(volumes, list), pod_spec
    assert [
        _string_key_mapping(volume, "recovery volume")["name"]
        for volume in typ.cast("list[object]", volumes)
    ] == ["pricing"], volumes


@pytest.mark.parametrize(
    ("pricing_directory", "mount_path", "fragment"),
    [
        (
            "srv/pricing",
            "/srv/pricing",
            "config.PRICING_SNAPSHOT_DIRECTORY must be an absolute path",
        ),
        (
            "/srv/pricing",
            "relative/path",
            "volumeMounts mountPath must be an absolute path",
        ),
        (
            "/srv/link/../pricing",
            "/srv/pricing",
            "config.PRICING_SNAPSHOT_DIRECTORY must not contain a '..' path segment",
        ),
        (
            "/srv/pricing",
            "/srv/link/../pricing",
            "volumeMounts mountPath must not contain a '..' path segment",
        ),
    ],
    ids=[
        "relative-directory",
        "relative-mount",
        "dot-dot-directory",
        "dot-dot-mount",
    ],
)
def test_cronjob_rejects_noncanonical_pricing_paths(
    tmp_path: pathlib.Path,
    pricing_directory: str,
    mount_path: str,
    fragment: str,
) -> None:
    """Relative and dot-dot paths are rejected when the CronJob is enabled."""
    _assert_pricing_values_rejected(
        tmp_path,
        pricing_directory=pricing_directory,
        mount_path=mount_path,
        fragment=fragment,
    )


def test_cronjob_rejects_secret_based_pricing_directory(tmp_path: pathlib.Path) -> None:
    """A Secret-supplied pricing directory cannot silently diverge from config."""
    values = tmp_path / "values.yaml"
    values.write_text(
        """\
config:
  PRICING_SNAPSHOT_DIRECTORY: /srv/pricing
secretEnvFromKeys:
  DATABASE_URL:
    key: database-url
  PRICING_SNAPSHOT_DIRECTORY:
    key: pricing-directory
""",
        encoding="utf-8",
    )

    result = run_helm([
        "template",
        "episodic",
        str(CHART_PATH),
        "--set",
        "runRecovery.enabled=true",
        "--set",
        "runRecovery.operationalOwner=Platform rota",
        "-f",
        str(values),
    ])

    assert result.returncode != 0, result.stdout
    assert "secretEnvFromKeys.PRICING_SNAPSHOT_DIRECTORY" in result.stderr, (
        result.stderr
    )


def test_cronjob_copies_allowed_database_certificate_mount(
    tmp_path: pathlib.Path,
) -> None:
    """An explicit allowlist carries mounts such as PostgreSQL certificates."""
    values = tmp_path / "values.yaml"
    values.write_text(
        """\
config:
  PRICING_SNAPSHOT_DIRECTORY: /srv/pricing
runRecovery:
  allowedVolumeMounts:
    - /app/.postgresql
volumeMounts:
  - name: pricing
    mountPath: /srv/pricing
    readOnly: true
  - name: postgresql-certs
    mountPath: /app/./.postgresql/
    readOnly: true
  - name: unrelated
    mountPath: /tmp
volumes:
  - name: pricing
    configMap:
      name: episodic-pricing
  - name: postgresql-certs
    secret:
      secretName: postgresql-client-certs
  - name: unrelated
    emptyDir: {}
""",
        encoding="utf-8",
    )

    manifest = _render_enabled("-f", str(values))
    cronjob = _cronjob(manifest)
    container = _recovery_container(cronjob)
    pod_spec = _pod_spec(cronjob)

    assert _mount_names(container) == ["pricing", "postgresql-certs"], container
    cert_mount = _pricing_mount(container, name="postgresql-certs")
    assert cert_mount["mountPath"] == "/app/.postgresql", cert_mount
    volumes = pod_spec.get("volumes")
    assert isinstance(volumes, list), pod_spec
    assert [
        _string_key_mapping(volume, "recovery volume")["name"]
        for volume in typ.cast("list[object]", volumes)
    ] == ["pricing", "postgresql-certs"], volumes


def test_cronjob_rejects_sub_path_expression_mount(tmp_path: pathlib.Path) -> None:
    """A copied mount using subPathExpr cannot resolve its missing variable."""
    values = tmp_path / "values.yaml"
    values.write_text(
        """\
config:
  PRICING_SNAPSHOT_DIRECTORY: /srv/pricing
volumeMounts:
  - name: pricing
    mountPath: /srv/pricing
    subPathExpr: "$(PRICING_REVISION)"
    readOnly: true
volumes:
  - name: pricing
    configMap:
      name: episodic-pricing
""",
        encoding="utf-8",
    )

    result = run_helm([
        "template",
        "episodic",
        str(CHART_PATH),
        "--set",
        "runRecovery.enabled=true",
        "--set",
        "runRecovery.operationalOwner=Platform rota",
        "-f",
        str(values),
    ])

    assert result.returncode != 0, result.stdout
    assert "subPathExpr" in result.stderr, result.stderr


def test_cronjob_carries_scheduling_settings() -> None:
    """Node selection, affinity, and tolerations reach the recovery Pod."""
    manifest = _render_enabled(
        "--set",
        "nodeSelector.kubernetes\\.io/os=linux",
        "--set",
        "tolerations[0].key=dedicated",
        "--set",
        "tolerations[0].operator=Equal",
        "--set",
        "tolerations[0].value=recovery",
        "--set",
        "tolerations[0].effect=NoSchedule",
        "--set",
        "affinity.nodeAffinity.requiredDuringSchedulingIgnoredDuringExecution"
        ".nodeSelectorTerms[0].matchExpressions[0].key=workload",
        "--set",
        "affinity.nodeAffinity.requiredDuringSchedulingIgnoredDuringExecution"
        ".nodeSelectorTerms[0].matchExpressions[0].operator=In",
        "--set",
        "affinity.nodeAffinity.requiredDuringSchedulingIgnoredDuringExecution"
        ".nodeSelectorTerms[0].matchExpressions[0].values[0]=recovery",
    )

    pod_spec = _pod_spec(_cronjob(manifest))
    expected_tolerations = [
        {
            "key": "dedicated",
            "operator": "Equal",
            "value": "recovery",
            "effect": "NoSchedule",
        }
    ]
    expected_affinity = {
        "nodeAffinity": {
            "requiredDuringSchedulingIgnoredDuringExecution": {
                "nodeSelectorTerms": [
                    {
                        "matchExpressions": [
                            {
                                "key": "workload",
                                "operator": "In",
                                "values": ["recovery"],
                            }
                        ]
                    }
                ]
            }
        }
    }

    assert pod_spec["nodeSelector"] == {"kubernetes.io/os": "linux"}, pod_spec
    assert pod_spec["tolerations"] == expected_tolerations, pod_spec
    assert pod_spec["affinity"] == expected_affinity, pod_spec
