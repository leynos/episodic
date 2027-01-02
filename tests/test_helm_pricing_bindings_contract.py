"""Contract test for the documented pricing-bindings Helm values example."""

import typing as typ

from tests.documented_examples import load_users_guide_examples
from tests.test_helm_chart_contract import (
    CHART_PATH,
    _pod_spec,
    _run_helm,
    _string_key_mapping,
    rendered_resources,
)

if typ.TYPE_CHECKING:
    import pathlib as pl

    from tests.helm_chart_types import Deployment


def _sole_volume_mount(container: dict[str, object]) -> dict[str, object]:
    """Return the single volume mount of a rendered container."""
    mounts = container.get("volumeMounts")
    assert isinstance(mounts, list), (
        f"the container must declare volume mounts; got {container}"
    )
    assert len(mounts) == 1, f"the container must declare one mount; got {mounts}"
    return _string_key_mapping(mounts[0], "volume mount")


def test_users_guide_pricing_bindings_values_mount_read_only(tmp_path: pl.Path) -> None:
    """The documented Helm values render the bindings ConfigMap read-only."""
    example = load_users_guide_examples()["users-guide-pricing-helm-values"]
    values_path = tmp_path / "pricing-bindings-values.yaml"
    values_path.write_text(example, encoding="utf-8")

    rendered = _run_helm([
        "template",
        "episodic",
        str(CHART_PATH),
        "--values",
        str(values_path),
    ])
    resources = rendered_resources(rendered)
    config_map = _string_key_mapping(resources["ConfigMap"], "ConfigMap")
    assert config_map["data"] == {
        "PRICING_EVALUATOR_BINDINGS": "/etc/episodic/pricing-bindings.yaml"
    }, "the documented Helm example must render the bindings setting"

    deployment = typ.cast("Deployment", resources["Deployment"])
    pod_spec = _pod_spec(deployment)
    assert pod_spec["volumes"] == [
        {
            "name": "pricing-bindings",
            "configMap": {"name": "episodic-pricing-bindings"},
        }
    ], "the documented Helm example must render the bindings ConfigMap volume"

    containers = pod_spec["containers"]
    assert isinstance(containers, list), (
        "the documented Helm example must render a container list"
    )
    assert containers, (
        "the documented Helm example must render the application container"
    )
    container = _string_key_mapping(containers[0], "Deployment container")
    mount = _sole_volume_mount(container)
    assert mount["name"] == "pricing-bindings", (
        "the documented Helm example must mount the bindings volume"
    )
    assert mount["mountPath"] == "/etc/episodic/pricing-bindings.yaml", (
        "the documented Helm example must mount at the configured bindings path"
    )
    assert mount["subPath"] == "bindings.yaml", (
        "the documented Helm example must mount the bindings file key"
    )
    assert mount["readOnly"] is True, (
        "the documented Helm example must mount the bindings file read-only"
    )
