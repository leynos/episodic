"""Contract tests for the mutation-testing caller workflow.

The executable logic lives in the ``leynos/shared-actions`` reusable
workflow, which carries its own unit and integration tests; episodic's
caller is declarative configuration. These tests parse the caller with
PyYAML and assert the contract it must uphold, so drift (repointing the
reference at a mutable branch, widening permissions, or losing the
flat-layout configuration) fails CI on the pull request rather than
surfacing in a scheduled or manual run. The caller must reference the
correct reusable workflow at a commit SHA; Dependabot owns the SHA
value, so these tests assert its shape rather than its exact value.

Other tests here keep the suite and source fit for mutmut, which runs the
suite against an instrumented copy of ``episodic/``. They require a pragma
on runtime-checkable ports with default arguments, reject property tests
written as methods, and check that each ``--deselect`` entry under
``[tool.mutmut]`` in ``pyproject.toml`` names a test that exists. Pytest
ignores an unknown entry, so a stale exclusion would otherwise pass unseen.
"""

import ast
import pathlib as pl
import re
import tomllib
import typing as typ

import pytest
import yaml

REPOSITORY_ROOT = pl.Path(__file__).resolve().parents[1]
WORKFLOW_PATH = REPOSITORY_ROOT / ".github" / "workflows" / "mutation-testing.yml"

USES_RE = re.compile(
    r"^leynos/shared-actions/\.github/workflows/mutation-mutmut\.yml@[0-9a-f]{40}$"
)

#: The exact caller configuration: flat package layout, so the mutable
#: source lives under ``episodic/`` and no ``src/`` prefix is stripped;
#: Python 3.14 because the project declares ``requires-python >= 3.14``
#: and the shared workflow's default (3.13) cannot satisfy it;
#: mutmut 3.8.1 because the shared default cannot run under pytest 9.2;
#: 345 minutes because a full run outlasts the shared default of 90.
EXPECTED_WITH = {
    "paths": "episodic/",
    "module-prefix-strip": "",
    "python-version": "3.14",
    "mutmut-version": "3.8.1",
    "timeout-minutes": 345,
}

EXPECTED_CRON = "5 7 * * *"


def _load() -> dict[typ.Any, typ.Any]:
    """Parse the workflow file using PyYAML 1.1 key semantics."""
    return yaml.safe_load(WORKFLOW_PATH.read_text(encoding="utf-8"))


def _triggers(workflow: dict[typ.Any, typ.Any]) -> dict[str, typ.Any]:
    """Return the ``on:`` mapping (PyYAML parses the bare key as True)."""
    triggers = workflow.get("on", workflow.get(True))
    assert isinstance(triggers, dict), "the workflow must declare an on: mapping"
    return triggers


def _mutation_job(workflow: dict[typ.Any, typ.Any]) -> dict[str, typ.Any]:
    """Return the calling job."""
    jobs = workflow.get("jobs")
    assert isinstance(jobs, dict), "the workflow must declare a jobs mapping"
    assert "mutation" in jobs, f"expected a job named 'mutation', found {sorted(jobs)}"
    return jobs["mutation"]


def test_uses_reference_is_pinned_to_a_commit_sha() -> None:
    """The job must call the correct shared workflow at a full commit SHA."""
    uses = _mutation_job(_load()).get("uses")
    assert uses is not None, "jobs.mutation.uses is missing"
    assert USES_RE.match(uses), (
        "jobs.mutation.uses must reference "
        "leynos/shared-actions/.github/workflows/mutation-mutmut.yml "
        f"pinned to a full 40-character lowercase hex commit SHA, "
        f"not a branch or tag: {uses!r}"
    )


def test_job_permissions_are_exactly_least_privilege() -> None:
    """The job grants contents: read and id-token: write, nothing broader."""
    permissions = _mutation_job(_load()).get("permissions")
    assert permissions == {"contents": "read", "id-token": "write"}, (
        "jobs.mutation.permissions must be exactly "
        f"{{'contents': 'read', 'id-token': 'write'}}, got {permissions!r}"
    )


def test_workflow_default_permissions_are_empty() -> None:
    """The workflow-level default token scope is empty."""
    workflow = _load()
    assert workflow.get("permissions") == {}, (
        f"top-level permissions must be an empty mapping, got "
        f"{workflow.get('permissions')!r}"
    )


def test_concurrency_serializes_per_ref_without_cancelling() -> None:
    """Runs queue per ref instead of cancelling one another."""
    concurrency = _load().get("concurrency")
    assert isinstance(concurrency, dict), "the workflow must declare concurrency"
    assert concurrency.get("group") == "mutation-testing-${{ github.ref }}", (
        f"concurrency.group must key on the triggering ref, got "
        f"{concurrency.get('group')!r}"
    )
    assert concurrency.get("cancel-in-progress") is False, (
        f"concurrency.cancel-in-progress must be false, got "
        f"{concurrency.get('cancel-in-progress')!r}"
    )


def test_triggers_keep_schedule_and_plain_dispatch() -> None:
    """The daily schedule stays; dispatch declares no inputs."""
    triggers = _triggers(_load())
    schedule = triggers.get("schedule")
    assert schedule == [{"cron": EXPECTED_CRON}], (
        f"on.schedule must be the daily {EXPECTED_CRON!r} cron, got {schedule!r}"
    )
    assert "workflow_dispatch" in triggers, "on.workflow_dispatch is missing"
    dispatch = triggers.get("workflow_dispatch") or {}
    inputs = (dispatch or {}).get("inputs") or {}
    assert not inputs, (
        "on.workflow_dispatch must not declare inputs; the Actions "
        f"run-workflow control selects the ref, got {inputs!r}"
    )


def test_with_block_carries_the_flat_layout_configuration() -> None:
    """The caller passes exactly the flat-layout path configuration."""
    with_block = _mutation_job(_load()).get("with")
    assert with_block == EXPECTED_WITH, (
        f"jobs.mutation.with must be exactly {EXPECTED_WITH!r}, got {with_block!r}"
    )


def _report_failure_job() -> dict[str, typ.Any]:
    """Return the job that raises an issue for a failed scheduled run."""
    jobs = _load()["jobs"]
    assert "report-failure" in jobs, f"expected 'report-failure', found {sorted(jobs)}"
    return jobs["report-failure"]


def test_workflow_declares_only_the_known_jobs() -> None:
    """A new job needs its own contract here before it can run."""
    jobs = set(_load()["jobs"])
    assert jobs == {"mutation", "report-failure"}, f"unexpected jobs: {sorted(jobs)}"


def test_failure_report_runs_only_for_failed_scheduled_runs() -> None:
    """Report a failed schedule even though the job it needs did not succeed."""
    job = _report_failure_job()
    condition = " ".join(job["if"].split())

    assert job["needs"] == ["mutation"], f"unexpected needs: {job['needs']!r}"
    assert condition == (
        "${{ always() && github.event_name == 'schedule' "
        "&& contains(needs.*.result, 'failure') }}"
    ), f"unexpected condition: {condition!r}"


def test_failure_report_can_only_write_issues() -> None:
    """The reporter needs no access to the repository's contents."""
    permissions = _report_failure_job()["permissions"]
    assert permissions == {"issues": "write"}, f"got {permissions!r}"


def test_failure_reports_queue_instead_of_cancelling() -> None:
    """A second failure must not displace the report of the first."""
    concurrency = _report_failure_job()["concurrency"]
    assert concurrency == {
        "group": "report-failure-mutation-testing",
        "cancel-in-progress": False,
    }, f"got {concurrency!r}"


def test_failure_report_passes_every_job_result_to_a_pinned_action() -> None:
    """The action finds the failed job in ``needs`` and is pinned to a commit."""
    (step,) = _report_failure_job()["steps"]

    assert re.fullmatch(
        r"leynos/shared-actions/\.github/actions/report-scheduled-failure@[0-9a-f]{40}",
        step["uses"],
    ), f"unexpected action reference: {step['uses']!r}"
    assert step["with"] == {
        "lane": "mutation-testing",
        "needs": "${{ toJSON(needs) }}",
    }, f"unexpected inputs: {step['with']!r}"


def _is_runtime_checkable(node: ast.ClassDef) -> bool:
    """Return whether a class is decorated with ``runtime_checkable``."""
    return any("runtime_checkable" in ast.unparse(item) for item in node.decorator_list)


def _declares_default_argument(node: ast.ClassDef) -> bool:
    """Return whether any method signature gives mutmut a default to mutate."""
    return any(
        method.args.defaults or any(method.args.kw_defaults)
        for method in node.body
        if isinstance(method, ast.FunctionDef | ast.AsyncFunctionDef)
    )


def test_mutable_runtime_checkable_ports_are_excluded() -> None:
    """Keep mutmut from adding members that adapters would then lack."""
    unprotected = [
        f"{path.relative_to(REPOSITORY_ROOT)}:{node.lineno} {node.name}"
        for path in sorted((REPOSITORY_ROOT / "episodic").rglob("*.py"))
        for source in [path.read_text(encoding="utf-8")]
        for node in ast.walk(ast.parse(source))
        if isinstance(node, ast.ClassDef)
        and _is_runtime_checkable(node)
        and _declares_default_argument(node)
        and "# pragma: no mutate block" not in source.splitlines()[node.lineno - 1]
    ]

    assert not unprotected, f"add '# pragma: no mutate block' to {unprotected}"


def test_property_tests_are_not_methods() -> None:
    """Keep property tests runnable twice in one process, as mutmut runs them.

    Hypothesis fails a ``@given`` method when a second class instance calls it.
    """
    methods = [
        f"{path.relative_to(REPOSITORY_ROOT)}:{method.lineno} {method.name}"
        for path in sorted((REPOSITORY_ROOT / "tests").rglob("*.py"))
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8")))
        if isinstance(node, ast.ClassDef)
        for method in node.body
        if isinstance(method, ast.FunctionDef | ast.AsyncFunctionDef)
        and any(
            ast.unparse(item).startswith(("given(", "hypothesis.given("))
            for item in method.decorator_list
        )
    ]

    assert not methods, f"move these property tests to module level: {methods}"


def _defines_node(source: bytes, names: list[str]) -> bool:
    """Return whether nested definitions match a pytest node's exact path."""
    scope: ast.AST = ast.parse(source)
    for name in names:
        match = next(
            (
                node
                for node in ast.iter_child_nodes(scope)
                if isinstance(
                    node, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef
                )
                and node.name == name
            ),
            None,
        )
        if match is None:
            return False
        scope = match
    return bool(names)


@pytest.mark.parametrize(
    ("node", "expected"),
    [
        ("TestA::test_x", True),
        ("test_y", True),
        ("TestB::test_x", False),
        ("test_x", False),
        ("", False),
    ],
)
def test_node_lookup_follows_nesting(node: str, *, expected: bool) -> None:
    """A test that moved to another class no longer matches its old path."""
    source = b"""
class TestA:
    def test_x(self): ...
class TestB: ...
async def test_y(): ...
"""
    names = [name for name in node.split("::") if name]

    assert _defines_node(source, names) is expected, node


def test_deselected_tests_exist() -> None:
    """Pytest ignores an unknown ``--deselect``, so a rename would go unnoticed."""
    config = tomllib.loads(
        (REPOSITORY_ROOT / "pyproject.toml").read_text(encoding="utf-8")
    )
    missing = []
    for argument in config["tool"]["mutmut"]["pytest_add_cli_args"]:
        path, *names = argument.removeprefix("--deselect=").split("::")
        module = REPOSITORY_ROOT / path
        if not (module.is_file() and _defines_node(module.read_bytes(), names)):
            missing.append(argument)

    assert not missing, f"Update the mutmut exclusions for renamed tests: {missing}"
