"""Contract for the pytest plug-ins that CI coverage loads explicitly.

The coverage steps disable plug-in discovery, so pytest would silently skip a
newly installed plug-in that the workflows do not name.
"""

import importlib.metadata as importlib_metadata
import pathlib as pl
import shlex

import pytest
import yaml

WORKFLOW_DIRECTORY = pl.Path(__file__).resolve().parents[1] / ".github" / "workflows"
GENERATE_COVERAGE_ACTION = "leynos/shared-actions/.github/actions/generate-coverage"


def _coverage_step_env(workflow_name: str) -> dict[str, str]:
    """Return the environment of the workflow's only coverage step."""
    workflow = yaml.safe_load(
        (WORKFLOW_DIRECTORY / workflow_name).read_text(encoding="utf-8")
    )
    (step,) = (
        step
        for job in workflow["jobs"].values()
        for step in job.get("steps", ())
        if step.get("uses", "").startswith(f"{GENERATE_COVERAGE_ACTION}@")
    )
    return step["env"]


@pytest.mark.parametrize("workflow_name", ["ci.yml", "coverage-main.yml"])
def test_coverage_step_loads_every_installed_pytest_plugin(
    workflow_name: str,
) -> None:
    """Name each installed pytest plug-in while discovery is disabled."""
    env = _coverage_step_env(workflow_name)
    options = shlex.split(env["PYTEST_ADDOPTS"])
    loaded = options[1::2]
    installed = {
        entry_point.value
        for entry_point in importlib_metadata.entry_points(group="pytest11")
    }

    assert env["PYTEST_DISABLE_PLUGIN_AUTOLOAD"] == "1", (
        "Slipcover must not be rewritten through plug-in discovery"
    )
    assert set(options[::2]) == {"-p"}, "the step should only load plug-ins"
    assert sorted(loaded) == sorted(installed), (
        f"{workflow_name} must name every installed pytest plug-in exactly once"
    )
