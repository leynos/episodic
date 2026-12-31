"""Contracts for the shared coverage generator in CI workflows."""

import pathlib as pl
import re

REPOSITORY_ROOT = pl.Path(__file__).resolve().parents[1]
WORKFLOW_PATHS = (
    REPOSITORY_ROOT / ".github" / "workflows" / "ci.yml",
    REPOSITORY_ROOT / ".github" / "workflows" / "coverage-main.yml",
)
GENERATE_COVERAGE_ACTION = "leynos/shared-actions/.github/actions/generate-coverage"


def test_coverage_workflows_pin_the_same_generator_revision() -> None:
    """Keep the pull-request and default-branch coverage generators aligned."""
    # Anchor on the `uses:` key and capture any revision. A pattern that
    # matched the action path anywhere in the file, and only 40-hex revisions,
    # would be satisfied by a comment repeating a SHA while the real reference
    # was downgraded to a mutable tag.
    action_pattern = re.compile(
        rf"uses:\s*{re.escape(GENERATE_COVERAGE_ACTION)}@(?P<revision>\S+)"
    )
    workflow_revisions = tuple(
        tuple(action_pattern.findall(path.read_text(encoding="utf-8")))
        for path in WORKFLOW_PATHS
    )

    pull_request, main = workflow_revisions
    assert len(pull_request) == 1, "ci.yml must use the generator once"
    assert re.fullmatch(r"[0-9a-f]{40}", pull_request[0]), (
        "the generator must be pinned to a full commit SHA"
    )
    assert main == pull_request, (
        "CI coverage workflows must use the same generator revision"
    )
