"""Helm contract tests for request-correlation edge composition."""

import pathlib as pl
import re
import shutil
import subprocess  # ruff: ignore[suspicious-subprocess-import] - chart tests invoke the Helm CLI.
import typing as typ

import pytest
import yaml

REPOSITORY_ROOT = pl.Path(__file__).resolve().parents[1]
CHART_PATH = REPOSITORY_ROOT / "charts" / "episodic"
LOCAL_VALUES_PATH = CHART_PATH / "values.local.yaml"
_MIDDLEWARE_ANNOTATION = "traefik.ingress.kubernetes.io/router.middlewares"
_CHART_MIDDLEWARE = "default-episodic-correlation@kubernetescrd"


def _helm_path() -> str:
    """Return the Helm executable path or skip when it is unavailable."""
    helm_path = shutil.which("helm")
    if helm_path is None:
        pytest.skip("helm executable not found in PATH")
    return helm_path


def _run_helm(
    args: list[str], *, expect_success: bool = True
) -> subprocess.CompletedProcess[str]:
    """Run Helm and assert its expected exit status."""
    result = subprocess.run(  # ruff: ignore[subprocess-without-shell-equals-true] - trusted Helm CLI args from tests.
        [_helm_path(), *args],
        check=False,
        cwd=REPOSITORY_ROOT,
        capture_output=True,
        text=True,
    )
    if expect_success:
        assert result.returncode == 0, (
            f"helm {' '.join(args)} failed\nstdout:\n{result.stdout}\n"
            f"stderr:\n{result.stderr}"
        )
    return result


def _render(
    tmp_path: pl.Path,
    overrides: dict[str, object],
    *,
    expect_success: bool = True,
) -> subprocess.CompletedProcess[str]:
    """Render the chart with local values plus one override file."""
    override_path = tmp_path / "overrides.yaml"
    override_path.write_text(yaml.safe_dump(overrides), encoding="utf-8")
    return _run_helm(
        [
            "template",
            "episodic",
            str(CHART_PATH),
            "--values",
            str(LOCAL_VALUES_PATH),
            "--values",
            str(override_path),
        ],
        expect_success=expect_success,
    )


def _resources(manifest: str) -> dict[str, dict[str, object]]:
    """Index rendered documents by kind."""
    resources: dict[str, dict[str, object]] = {}
    for document in yaml.safe_load_all(manifest):
        if document is not None:
            resources[str(document["kind"])] = document
    return resources


def _rendered_middleware_annotation(tmp_path: pl.Path, annotation: str) -> str:
    """Render one operator middleware annotation and return its composed value."""
    result = _render(
        tmp_path,
        {"ingress": {"annotations": {_MIDDLEWARE_ANNOTATION: annotation}}},
    )
    ingress = _resources(result.stdout)["Ingress"]
    metadata = typ.cast("dict[str, object]", ingress["metadata"])
    annotations = typ.cast("dict[str, str]", metadata["annotations"])
    return annotations[_MIDDLEWARE_ANNOTATION]


def test_ingress_preserves_operator_middlewares_and_adds_correlation(
    tmp_path: pl.Path,
) -> None:
    """Operator middleware references are kept and the chart middleware is added."""
    annotation = _rendered_middleware_annotation(
        tmp_path,
        "operator-auth@kubernetescrd, operator-other@kubernetescrd",
    )

    assert annotation == (
        f"{_CHART_MIDDLEWARE},operator-auth@kubernetescrd,operator-other@kubernetescrd"
    ), f"the composed middleware list is wrong: {annotation!r}"


def test_ingress_does_not_duplicate_existing_correlation_middleware(
    tmp_path: pl.Path,
) -> None:
    """An already-present chart middleware reference is not added twice."""
    annotation = _rendered_middleware_annotation(
        tmp_path,
        f"operator-auth@kubernetescrd, {_CHART_MIDDLEWARE}",
    )

    assert annotation == f"operator-auth@kubernetescrd,{_CHART_MIDDLEWARE}", (
        f"the middleware reference must appear once: {annotation!r}"
    )


def test_ingress_operator_annotations_survive_when_middleware_disabled(
    tmp_path: pl.Path,
) -> None:
    """Disabling correlation middleware leaves operator ingress annotations intact."""
    result = _render(
        tmp_path,
        {
            "ingress": {
                "annotations": {"example.com/owner": "platform"},
                "correlationMiddleware": {"enabled": False},
            }
        },
    )
    resources = _resources(result.stdout)
    ingress = resources["Ingress"]
    metadata = typ.cast("dict[str, object]", ingress["metadata"])

    assert metadata["annotations"] == {"example.com/owner": "platform"}, (
        "operator annotations must be preserved unchanged when middleware is disabled"
    )
    assert "Middleware" not in resources, "disabled middleware must not render"


def test_middleware_rejects_secret_backed_header_override(
    tmp_path: pl.Path,
) -> None:
    """Secret env overrides cannot desynchronize the stripping header."""
    result = _render(
        tmp_path,
        {
            "secretEnvFromKeys": {
                "API_CORRELATION_HEADER_NAME": {"key": "api-correlation-header"}
            }
        },
        expect_success=False,
    )

    assert result.returncode != 0, "a secret-backed header override must fail rendering"
    assert re.search(
        r"secretEnvFromKeys\.API_CORRELATION_HEADER_NAME.*"
        r"ingress\.correlationMiddleware\.enabled",
        result.stderr,
    ), f"expected a secret-override error, got {result.stderr!r}"


def test_secret_backed_header_override_allowed_without_stripping(
    tmp_path: pl.Path,
) -> None:
    """Disabling the stripping middleware permits a secret-backed header."""
    result = _render(
        tmp_path,
        {
            "ingress": {"correlationMiddleware": {"enabled": False}},
            "secretEnvFromKeys": {
                "API_CORRELATION_HEADER_NAME": {"key": "api-correlation-header"}
            },
        },
    )
    resources = _resources(result.stdout)
    deployment = resources["Deployment"]
    spec = typ.cast("dict[str, object]", deployment["spec"])
    template = typ.cast("dict[str, object]", spec["template"])
    pod_spec = typ.cast("dict[str, object]", template["spec"])
    containers = typ.cast("list[dict[str, object]]", pod_spec["containers"])
    env = typ.cast("list[dict[str, object]]", containers[0]["env"])

    assert {
        entry["name"]
        for entry in env
        if entry.get("name") == "API_CORRELATION_HEADER_NAME"
    } == {"API_CORRELATION_HEADER_NAME"}, "the secret-backed env override must render"
    assert "Middleware" not in resources, "disabled middleware must not render"


def test_middleware_rejects_header_name_mismatch(tmp_path: pl.Path) -> None:
    """The chart refuses a stripping header that differs from the API header."""
    result = _render(
        tmp_path,
        {
            "config": {"API_CORRELATION_HEADER_NAME": "X-Request-ID"},
            "ingress": {"correlationMiddleware": {"headerName": "X-Correlation-ID"}},
        },
        expect_success=False,
    )

    assert result.returncode != 0, "a header-name mismatch must fail rendering"
    assert re.search(
        r"correlationMiddleware\.headerName.*must match "
        r"config\.API_CORRELATION_HEADER_NAME",
        result.stderr,
    ), f"expected a header-name mismatch error, got {result.stderr!r}"


@pytest.mark.parametrize(
    "middleware_header",
    [
        pytest.param("X-Request-ID", id="case-insensitive"),
        pytest.param(" x-request-id ", id="trimmed"),
    ],
)
def test_middleware_accepts_case_insensitive_header_match(
    tmp_path: pl.Path,
    middleware_header: str,
) -> None:
    """HTTP header names match case-insensitively and ignore surrounding space."""
    result = _render(
        tmp_path,
        {
            "config": {"API_CORRELATION_HEADER_NAME": "x-request-id"},
            "ingress": {"correlationMiddleware": {"headerName": middleware_header}},
        },
    )
    middleware = _resources(result.stdout)["Middleware"]
    spec = typ.cast("dict[str, object]", middleware["spec"])
    headers = typ.cast("dict[str, object]", spec["headers"])

    assert headers["customRequestHeaders"] == {middleware_header.strip(): ""}, (
        f"the middleware must strip the configured header: {middleware!r}"
    )


def test_schema_rejects_empty_correlation_header_name(tmp_path: pl.Path) -> None:
    """The values schema rejects an empty correlation middleware header name."""
    result = _render(
        tmp_path,
        {"ingress": {"correlationMiddleware": {"headerName": ""}}},
        expect_success=False,
    )

    assert result.returncode != 0, "an empty header name must fail rendering"
    assert re.search(
        r"/ingress/correlationMiddleware/headerName.*minLength",
        result.stderr,
    ), f"expected a header-name schema error, got {result.stderr!r}"


def test_schema_rejects_non_boolean_correlation_enabled(tmp_path: pl.Path) -> None:
    """The values schema rejects a non-boolean correlation enabled value."""
    result = _render(
        tmp_path,
        {"ingress": {"correlationMiddleware": {"enabled": "yes"}}},
        expect_success=False,
    )

    assert result.returncode != 0, "a non-boolean enabled value must fail rendering"
    assert re.search(
        r"/ingress/correlationMiddleware/enabled.*want boolean",
        result.stderr,
    ), f"expected an enabled schema error, got {result.stderr!r}"
