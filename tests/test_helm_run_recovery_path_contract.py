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
    ],
    ids=["relative-directory", "relative-mount"],
)
def test_cronjob_rejects_relative_pricing_paths(
    tmp_path: pathlib.Path,
    pricing_directory: str,
    mount_path: str,
    fragment: str,
) -> None:
    """Relative paths are rejected when the recovery CronJob is enabled."""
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
    ("pricing_directory", "mount_path", "fragment"),
    [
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
    ids=["dot-dot-directory", "dot-dot-mount"],
)
def test_cronjob_rejects_dot_dot_pricing_paths(
    tmp_path: pathlib.Path,
    pricing_directory: str,
    mount_path: str,
    fragment: str,
) -> None:
    """Dot-dot paths are rejected because lexical cleaning differs from resolve."""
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
