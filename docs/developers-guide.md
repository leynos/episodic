# Episodic developers' guide

This guide documents internal development practices for Episodic. Follow the
documentation style guide in `docs/documentation-style-guide.md` when updating
this file.

Accepted design decisions relevant to current implementation work:

- [`adr-0001-reference-binding-resolution-algorithm.md`](adrs/adr-0001-reference-binding-resolution-algorithm.md)
- [`adr-0002-http-service-composition-root.md`](adrs/adr-0002-http-service-composition-root.md)
- [`adr-0003-celery-worker-scaffold.md`](adrs/adr-0003-celery-worker-scaffold.md)
- [`adr-0004-show-notes-tei-representation.md`](adrs/adr-0004-show-notes-tei-representation.md)
- [`adr-0005-structured-planning-and-tool-execution.md`](adrs/adr-0005-structured-planning-and-tool-execution.md)
- [`adr-0006-chrono-spoken-text-semantics.md`](adrs/adr-0006-chrono-spoken-text-semantics.md)
- [`adr-0007-durable-generation-checkpoints.md`](adrs/adr-0007-durable-generation-checkpoints.md)
- [`adr-0008-chapter-marker-tei-representation.md`](adrs/adr-0008-chapter-marker-tei-representation.md)
- [`adr-0009-source-to-script-rest-vertical-slice.md`](adrs/adr-0009-source-to-script-rest-vertical-slice.md)
- [`adr-0010-guest-bios-tei-representation.md`](adrs/adr-0010-guest-bios-tei-representation.md)
- [`adr-0011-tts-capability-negotiation.md`](adrs/adr-0011-tts-capability-negotiation.md)
- [`adr-0012-pronunciation-repository.md`](adrs/adr-0012-pronunciation-repository.md)
- [`adr-0013-speech-synthesis-adapters.md`](adrs/adr-0013-speech-synthesis-adapters.md)
- [`adr-0014-hexagonal-architecture-enforcement.md`](adrs/adr-0014-hexagonal-architecture-enforcement.md)
- [`adr-0031-generation-run-port-split.md`](adrs/adr-0031-generation-run-port-split.md)
- [`adr-0015-upload-and-idempotency-ports.md`](adrs/adr-0015-upload-and-idempotency-ports.md)
- [`adr-0034-source-intake-cancellation-claim-release.md`](adrs/adr-0034-source-intake-cancellation-claim-release.md)
- [`adr-0017-no-qa-generation-run-execution-and-tei-persistence.md`][adr-017]
- [`episodic-podcast-generation-system-design.md`](episodic-podcast-generation-system-design.md)

[adr-017]: adrs/adr-0017-no-qa-generation-run-execution-and-tei-persistence.md

## Local development

- Use `uv` to manage the virtual environment and dependencies.
- Run `make lint`, `make typecheck`, and `make test` before proposing changes.
- Use the canonical content modules under `episodic/canonical` for schema and
  repository logic.
- The pinned [`tei-rapporteur` revision][tei-rapporteur-pin] builds its
  native extension on CPython 3.14 with PyO3 0.28.3 and maturin 1.13.3. The
  Makefile, CI workflows and Dockerfile leave
  `PYO3_USE_ABI3_FORWARD_COMPATIBILITY` unset, so an unsupported interpreter
  fails the build instead of being masked. Verify a pin change with an isolated
  build and native parse and emit tests.
- The build backend is `uv_build` (`>=0.11.32,<0.12.0`), declared in the
  `[build-system]` table of `pyproject.toml`.
- `femtologging` is pinned to the PyPI pre-release `0.2.0b1`, replacing the
  former Git revision pin; see
  [ADR-035](adrs/adr-0035-request-correlation-propagation.md) for the pin
  rationale.
- `falcon-correlate[celery,httpx]` is constrained to `>=0.2.0,<0.3.0` and is
  imported only through the private `episodic._request_correlation_backend`
  seam.

[tei-rapporteur-pin]: https://github.com/leynos/tei-rapporteur/commit/b9ba8c420a6d087a5c462c596c928aba12ee5757

The transport-free validators in `episodic.canonical.validation` belong to the
canonical domain layer. They provide dependency-free, side-effect-free
argument-shape checks that adapters may call at their boundaries;
domain-specific validation remains with the domain type it guards.
`validate_callable(callback, attribute_name, allow_none=False)` checks a
runtime callback and can explicitly allow an absent optional callback.
`validate_sync_callable(callback, attribute_name, allow_none=False)` rejects
coroutine functions and objects with an async `__call__` when an adapter
invokes the callback synchronously.
`validate_async_callable(callback, attribute_name)` builds on the general check
and requires an async callback. The health port uses async validation in
`ProbeHealthObserver.from_checks`; the API dependency boundary uses it for
readiness probes, authorization decisions, and shutdown hooks, and uses sync
validation for unmapped-error emitters. Keep this module free of adapter
imports so the dependency direction remains inward.

The `Makefile` prepends `$(HOME)/.local/bin` and `$(HOME)/.bun/bin` to `PATH`
so that tools installed via `uv` and Bun are discoverable by all Make targets
without requiring manual shell `PATH` configuration.

## Coverage

The shared `generate-coverage` action measures coverage in both workflows. On
pull requests, its local ratchet compares total line coverage with the baseline
the default branch last saved; pull requests never contact CodeScene. The
default-branch workflow uploads `coverage.xml` in Cobertura format after it has
been measured, and is the only CodeScene consumer.

The ratchet baseline is stored in the GitHub Actions cache. Its default
publication mode saves on a push to `main`; this repository also permits a
manual dispatch on `main`, because a merge made by the Dependabot automerge
workflow's token fires no push event (see
[shared-actions issue 518](https://github.com/leynos/shared-actions/issues/518)).
That job uses `publish-baseline: 'always'` and carries no `if:` (the shared
contract refuses one on a publisher, per the library owner's ruling in
shared-actions); the upload step's own guard requires `main`, so a dispatch on
a feature branch uploads nothing, and the `codescene` environment's deployment
policy admits `main` alone as a second layer. The first ratcheting run has no
floor until a default-branch run saves one.

Publishers queue on the concurrency group `coverage-main-${{ github.ref }}`,
with `cancel-in-progress: false`: two runs writing the baseline at once would
be a lost update, and cancelling one would abandon its write half done. Runs in
the group never overlap, and a newly queued run replaces the existing pending
run. GitHub does not promise to start runs in trigger order, so the workflow
makes no commit-order promise either. This job saves the ratchet baseline on a
dispatch as well as a push, under a cache key naming the run
(`ratchet-baseline-<os>-<run_id>`), and pull requests restore the newest entry
under that prefix. A manual "Re-run jobs" on an older `main` run keeps its
`github.run_id`, so it republishes that commit's CodeScene coverage but cannot
replace a ratchet baseline already saved under that run's key. If the original
attempt never saved a key, a re-run saves one only if the action succeeds. It
restores the newest prefix match. If the action succeeds, it can save that
baseline unchanged, and advances it only when the older coverage exceeds it by
more than one percentage point. Cache eviction can end a baseline's lifetime
earlier than the next push or dispatch on `main`: if it removes the
prefix-matched entry first, the pinned action can initialize the missing
baseline to zero, and a later pull request then ratchets against zero.

No `env` that the publisher workflow declares holds the token, whether at
workflow, job or step level. The upload is a composite action, and a composite
action's nested steps inherit the calling step's environment, so a token there
reached every one of them. The token still enters one environment: the pinned
action binds `CS_ACCESS_TOKEN` from its `access-token` input in the `env` of
its own upload step (and of its gate-check step, which `mode: upload` skips),
where `cs-coverage` reads it. That step is inside the action's boundary and
sees the token alone; the action's other nested steps do not. A
`Check CodeScene token availability` step publishes only
`available=${{ secrets.CS_ACCESS_TOKEN != '' }}`, the upload's condition reads
that output, and the upload takes
`access-token: ${{ secrets.CS_ACCESS_TOKEN }}` directly. The shared contract
(`cv005-contracts`, its `token.check-step` and `publisher.upload` clauses)
holds the shape, including the positive half: the token is named exactly in the
check's command and the upload's input, so deleting it cannot pass for keeping
it out of an `env`. The upload happens exactly when the token exists and the
run is on `main`, and an absent token skips it rather than failing. A skipped
step reads as success, so a `Report a skipped CodeScene upload` step then
writes a `::notice` annotation saying coverage was not uploaded. It reads only
the check's boolean output and names no secret.

No caller checksum is passed to the upload action. It verifies its downloaded
archive against the `cli-manifest.json` stored in its pinned revision, so a
caller-supplied digest would add another value that can become stale.

### The shared contract checker

`make test-workflow-contracts` runs `cv005-contracts check --repository .`, the
shared contract library in `leynos/shared-actions`
(`packages/cv005-contracts`), from the full commit named by
`CV005_CONTRACTS_REF` in the `Makefile`. CI runs it as its own
`Check the CV-005 contracts` step in `lint-test`, and `make all` includes it.
The target needs `uv`, which fetches the Python 3.13 the library runs under; no
other install is needed. The repository's parameters are in
`.github/cv005.toml`: its `repository` name, `environment = true` (the
uploading job alone declares the `codescene` environment), and a `[selection]`
table holding the inputs the ratchet baseline measures, which the publisher's
generator must carry and every pull-request lane must match. A fix to the rules
is a pin bump: set `CV005_CONTRACTS_REF` to a full commit on shared-actions'
default branch, and re-run the target. The checker prints one `clause: message`
line per violation and exits non-zero. The library's own suite proves each rule
refuses the shape it exists to refuse, so this repository keeps no copy of the
readers.

The decision is recorded in
[ADR 023](adrs/adr-0023-adopt-the-shared-cv005-contract-library.md). What stays
local is what the library does not know:
`tests/test_action_revisions_contract.py` refuses retired action pins and
requires the coverage composites to be pinned to a full commit SHA.

### Production-only coverage scope

Both `Generate coverage` steps pass `python-source: episodic,alembic`, which
the shared action forwards to Slipcover as a single `--source` argument. That
restores the scope the Slipcover command these workflows replaced had, so the
published percentage measures application and migration code rather than test
implementation detail.

Keep the two workflows on the same value. The contract asserts both, because a
pull request ratcheting against a baseline the default branch measured over a
different set of files compares two numbers that do not mean the same thing.

The scope changes which files the report contains, in both directions. Measured
against this repository at `bb40bc85` with the action's own runner:

| Scope               | Files in report | Line coverage |
| ------------------- | --------------- | ------------- |
| Slipcover discovery | 473             | 89.64%        |
| `episodic,alembic`  | 211             | 90.85%        |

_Table 1: Coverage report scope comparison._

The unscoped run measures 258 test files, 5 scripts and 3 benchmark modules
(since moved to `df12-python-lints`) alongside the code under test. The scoped
run drops those and gains four `episodic` modules that no test imports, which
discovery never saw and which the scope counts as the noughts they are. The
first ratcheting run after a scope change therefore reads a baseline measured
over a different file set; expect one run of noise before the floor is
meaningful again.

### The coverage environment is not a document tree

`make markdownlint` globs `**/*.md` across the working tree, so anything a
build step writes into the workspace becomes a document it lints. The shared
coverage action builds its environment as `.venv-coverage` beside `.venv`,
which puts several hundred third-party README and licence files inside that
glob. `.markdownlint-cli2.jsonc` therefore ignores `**/.venv-coverage/**`
alongside `**/.venv/**`.

Continuous integration lints Markdown before it runs coverage, so only a local
run after coverage ever saw those files. That ordering is a coincidence of the
job's step order, not a guarantee, which is why the exclusion is asserted by
[`tests/test_markdownlint_config_contract.py`](../tests/test_markdownlint_config_contract.py)
rather than left as a configuration line. The contract evaluates the
configured globs against representative paths, so rewording a glob without
changing its meaning is allowed and deleting it is not, and it asserts that
this repository's own documents are still linted, so widening the list to `**`
fails too.

Add an entry here whenever a build step writes into the workspace.

### Keep the publisher off the pull-request path

`coverage-main.yml` answers a push to `main` and a manual dispatch, and nothing
else. A workflow that both uploads and serves pull requests would be required
to publish and forbidden from publishing at the same time, so the contract
asserts that workflow's exact trigger set rather than only the upload step's
guard. It also asserts that no workflow reachable from a pull request mentions
`CS_ACCESS_TOKEN` or the `codescene.io` host, because a fork's head runs in
that lane. The host clause is the one that closes the lane rather than its
known doors: a step could reach the project API with a plain `curl`, naming
neither the shared action, nor the `cs-coverage` client, nor the token.

When adding a clause that reads a workflow's triggers, read the key under both
its quoted spelling and the boolean `True` that PyYAML produces for an unquoted
`on:`. Every workflow here uses the unquoted form, so a reader that consults
only the string key sees no events and passes over an empty set.

The pull-request lane is a closure, not a trigger list. A workflow that
declares only `workflow_call` still runs on a pull request when a pull-request
workflow calls it, and `secrets: inherit` hands it the token, so enumerating
triggers alone cannot see it. The contract therefore follows same-repository
reusable-workflow calls transitively. A call is local when its reference, less
one of the two same-repository prefixes GitHub documents, names a file directly
under `.github/workflows/`. The prefixes are `./`, which is workspace-relative,
and `$/`, the self-repository form GitHub.com recommends. A local call naming a
missing workflow fails the contract instead of dropping out of the lane.
`tests/workflow_call_graph.py` owns the pure halves, the reference shape and
the closure over a call graph, and a property test holds that closure to an
independent fixed-point reference. The support module only reads the repository
into that graph, and names the file when a workflow cannot be read.

### Run the suite once per event

Each event runs the test suite once, and that run is the coverage run. A pull
request runs it in `ci.yml`'s coverage step; a push to `main` runs it in
`coverage-main.yml`. `ci.yml` has no plain `make test` or `pytest` step,
because on a push it would run every test a second time on the same commit. The
CrossHair PEP 316 proof that `make test` runs through its `crosshair`
prerequisite is also a test in the suite
(`tests/test_chrono_contracts.py::TestChronoContracts::test_chrono_crosshair_contracts_pass`),
so both coverage lanes run it.

[`tests/test_suite_runs_once_contract.py`](../tests/test_suite_runs_once_contract.py)
holds the three facts the arrangement stands on. `ci.yml` runs no plain suite.
The publisher runs the whole suite, unguarded, on every push to `main`, with no
input that could narrow what pytest collects. A default collection, read
through pytest with this repository's own configuration, still selects the
CrossHair test. A new coverage input must be added to the contract's
collection-neutral set deliberately, after checking that it does not narrow the
suite.

[`tests/test_publisher_upload_scenarios.py`](../tests/test_publisher_upload_scenarios.py)
runs the upload decision rather than reading its text. It renders the check
step's own script with and without a token, then evaluates the declared `if:`
conditions for a push and a dispatch on `main` and on a feature branch. The
publisher job carries no condition, which reads as always running, so only a
main run with a token uploads, and the skip notice runs exactly when the job
runs and the upload does not.

### Mutation testing

`.github/workflows/mutation-testing.yml` calls the shared mutmut workflow every
day, and on request for any branch. A daily run tests only modules that changed
on `main` in the last 25 hours; a requested run tests all of `episodic/`.
mutmut copies the project into `mutants/`, instruments the source, and must see
the suite pass there, apart from the exclusions below, before it tests a mutant.

A passing pull request does not prove that this baseline works, so after
changing the settings below, dispatch the workflow on the branch. The baseline
takes about 15 minutes, and it has passed once the log starts to count mutants.
A full run needs five to six hours, so it can reach the time limit and stop
before it has tested every mutant.

- **Version:** the caller pins `mutmut` 3.8.1. The shared default, 3.6.0, reads
  a private attribute that pytest 9.2 removed. Drop the pin once the shared
  default is 3.8.1 or later.
- **Time limit:** `timeout-minutes` is 345, because the shared default of 90
  covered only 9,000 of 31,000 mutants. The shared job itself ends at 360
  minutes and would lose the results.
- **Files:** a test that reads a new file from the repository root needs that
  path in `also_copy` under `[tool.mutmut]` in `pyproject.toml`.
- **Runtime-checkable ports:** mutmut adds members to every class that it
  mutates, so adapters would stop satisfying `isinstance`. Mark a port that has
  default arguments with `# pragma: no mutate block` on its `class` line. Its
  bodies never run, so no useful mutant is lost.
  `tests/test_mutation_workflow_contract.py` fails when the pragma is missing.
- **Source-checking tests:** tests that run a type checker or CrossHair over
  `episodic/`, or limit the length of its files, would judge the instrumented
  code. `pytest_add_cli_args` deselects them, and the same contract module
  fails when an entry names a test that no longer exists. Ordinary CI still
  runs them.
- **Property tests:** mutmut runs the suite more than once in one process, and
  Hypothesis fails a `@given` method that a second class instance calls. Write
  property tests as module-level functions. The same contract module checks
  this.
- **Captured logs:** a femtologging reset in one test leaves modules with stale
  logger handles. Use `collect_module_log_records` from
  `tests/log_record_support.py` to read what a module logs through its own
  `logger`.
- **Vidai Mock:** the shared workflow cannot install the binary, so the live
  scenarios skip under mutmut. In every other CI run a missing binary fails.

When a scheduled run fails, the `report-failure` job raises an issue, or
comments on the one that is already open. A failed manual run raises nothing.

### Maintain composite action pins

An immutable full SHA prevents a tag from moving, but does not freeze the
third-party action pins inside a composite action. GitHub can retire one of
those nested actions after the composite SHA was published, causing a job to
fail during action preparation before its first step runs.

The [retired-revision list](../tests/support/retired_action_revisions.json)
names the revisions known to be retired. When GitHub retires a nested action,
add it and each composite revision that reaches it, because the check reads
only what the workflows name. The
[action-revision contract](../tests/test_action_revisions_contract.py) checks
the workflows against it without network access, and requires the coverage
composites to be pinned to a full commit SHA. It keeps no list of approved
revisions, so a Dependabot update needs no edit to the tests.

## Linting

Run the full lint gate with:

```shell
make lint
```

The target runs this repository-wide pipeline, in order:

1. Interrogate docstring coverage (`make interrogate`), which runs Interrogate
   `1.7.0` on CPython 3.14 (it parses source with the interpreter that runs it)
   over `alembic`, `episodic`, `openai_test_types.py`, `scripts`, and `tests`.
   It fails when the tool exits non-zero and when the verbose report holds any
   `MISSED` row, including a lone gap that a rounded percentage would hide;
2. Hecate architecture import-boundary checks;
3. Ruff formatting-independent lint checks;
4. the focused built-in Pylint 4 rules under CPython 3.14;
5. the `df12-python-lints` Pylint plug-in under CPython 3.14, including its
   separate future-annotations pass;
6. `ambrleaks` over Syrupy snapshots under `tests`;
7. a blocking Skylos dead-code scan; and
8. a blocking nose code-duplication gate (`df12-duplication`).

The built-in Pylint pass runs the pinned `pylint==$(PYLINT_VERSION)` through
`uv tool run --managed-python --python 3.14`, isolated from the project
environment. It runs on CPython rather than PyPy because the source uses Python
3.14 syntax, PEP 758 unparenthesized `except` lists, that no managed PyPy
parses.

All three Pylint passes use `--jobs=$(PYLINT_JOBS)`. By default, the Makefile
assigns one tenth of the available cores to Pylint, with a floor of two workers
so small CI runners still run in parallel and other agents and builds retain
most of the machine. Override `PYLINT_JOBS` when invoking `make` to tune the
worker count.

Pylint's message selection is allow-listed in `pyproject.toml` with
`disable = ["all"]` and explicit `enable` entries for the logging, match,
refactoring, standard-library, and modified-iteration checks this repository
cares about. Keep rule rationale comments beside those entries, so future lint
changes explain why a rule is enabled, instead of only recording its name.

`syntax-error` stays enabled, so a module Pylint cannot parse fails the lint.
The pass previously ran on PyPy with `syntax-error` disabled, and every module
PyPy could not parse was skipped without a message, so it was never linted.

The lint target runs the `df12-python-lints` Pylint plug-in as a separate pass
under CPython 3.14, loading the plug-in into the project environment. The
project environment hard-pins the plug-in version in `pyproject.toml`. The
equivalent df12 command is:

```shell
uv run --python 3.14 pylint --disable=all \
  --load-plugins=df12_python_lints \
  --enable=R9101,C9102,R9103,R9104,C9105,C9106,C9107,R9108,R9109,R9110,R9111 \
  alembic episodic openai_test_types.py tests
```

The df12 pass covers the same `PYLINT_TARGETS` scope as the built-in pass:
application and migration code, the OpenAI test types, and the complete test
suite. Keep new df12 checks in the `DF12_PYLINT_MESSAGES` allow-list so their
adoption remains explicit. The C9112 future-annotations check runs separately
over the same scope:

```shell
uv run --python 3.14 pylint --disable=all \
  --load-plugins=df12_python_lints --enable=C9112 \
  --ignore-paths='^tests/steps/test_.*_steps[.]py$' \
  alembic episodic openai_test_types.py tests
```

Existing pytest-bdd step modules under `tests/steps/` match `test_*_steps.py`
and retain postponed annotations because pytest-bdd evaluates step annotations
at runtime. The anchored path expression in the separate C9112 pass exempts
only those modules; every other df12 check still covers them.

`ambrleaks`, provided by the same `df12-python-lints` package and run under the
same CPython 3.14 interpreter, checks Syrupy snapshot files under `tests` for
values that should have been redacted. Keep deterministic public test values in
`ambrleaks.toml` rather than weakening snapshot scanning. Run the standalone
command when investigating a snapshot finding:

```shell
uv tool run --python 3.14 \
  --from 'git+https://github.com/leynos/df12-python-lints.git@v0.2.0' \
  ambrleaks tests
```

The two commands intentionally provision the package differently:
`pyproject.toml` pins `df12-python-lints` at `v0.2.0` for the
project-environment Pylint pass, while `DF12_PYTHON_LINTS_REF` controls the
separately provisioned `ambrleaks` tool. `DF12_PYTHON` selects CPython 3.14 for
both commands. Maintainers must update both package pins together and validate
the complete `make lint` pipeline.

Skylos runs as the installed `df12-skylos` command from `df12-python-lints`,
pinned by `DF12_GATES_SHA` in the Makefile; the package's `skylos` extra
carries the one Skylos pin. `make lint` runs it through the `skylos`
prerequisite, and CI runs `make lint`. It runs locally and non-interactively
under CPython 3.14. Keep this interpreter requirement: Skylos's runtime `ast`
parser must understand the project's Python 3.14 syntax. The production roots
(`alembic`, `episodic` and `openai_test_types.py`) live in
`[tool.df12_skylos]`. The command disables uploads and provenance collection,
selects only dead-code analysis, fixes the hash seed that Skylos's module
naming depends on, and fails when an unexplained finding remains. It does not
invoke cloud or Large Language Model (LLM) analysis and never modifies source
files. `make skylos` runs the gate alone; it validates the `pyproject.toml`
configuration's shape before it scans, so a malformed rule fails there.

Treat every new finding as dead code until its runtime caller is verified.
Remove genuine dead code. For framework callbacks, protocol implementations, or
dataclass validation hooks that static analysis cannot see, prefer a precise
entry-point rule in `[tool.skylos.dead_code]`. Match the symbol's actual kind
and fully qualified name, and explain the verified runtime caller. In
particular, use `type = "method"` for instance methods rather than
`type = "function"`.

```toml
[[tool.skylos.dead_code.entrypoints]]
type = "method"
full_name = [
    "episodic.api.app._ShutdownHooksMiddleware.process_shutdown",
    "episodic.api.app._StartupHooksMiddleware.process_startup",
]
reason = "Falcon invokes these middleware lifecycle callbacks through its ASGI protocol."
```

`pyproject.toml` registers both lifecycle callbacks through this rule.

Use `make skylos-allow` only for a narrow named exception when an entry-point
rule cannot describe the boundary. Its reason must include who or what calls
the symbol and how that was verified, or — for a deferred implementation — the
three items listed under _Retaining deferred implementation_ below. Add one
with:

```shell
make skylos-allow SYMBOL=registered_handler \
  REASON="Loaded by the plugin registry; verified in the registry contract test"
```

The symbol must be a plain Python identifier, because Skylos matches whitelist
keys against a definition's simple name; use an entry-point rule for a
qualified name. The command refuses empty `SYMBOL` and `REASON` values and
stores the explanation under `[tool.skylos.whitelist.documented]`, serializing
edits through the ignored `.pyproject.toml.df12.lock`; it does not create
entry-point rules. Do not generate baselines, scrape reports into
configuration, or add bulk unexplained exceptions. Use inline suppression only
when neither an entry-point rule nor a named exception can describe the
boundary, and keep its reason beside the suppression. Temporary exceptions must
name an owner, tracking reference, and expiry condition. Remove exception
entries when the dynamic boundary disappears.

### Retaining deferred implementation

A completed roadmap item sometimes delivers a symbol whose only consumer is a
named, still-open roadmap item. The LangGraph QA graph builders and their node
callbacks, delivered by roadmap items `2.2.1` and `2.2.6` and awaiting the
run-path wiring of item `4.4.1`, are the current example. Such a symbol has no
caller at all, so an entry-point rule would assert a boundary that does not
exist, and deleting it would discard accepted prior work. Keep it, and exempt
it with a named exception, only when every condition below holds:

- a completed, checked-in roadmap item or an accepted Architecture Decision
  Record (ADR) delivered working behaviour, not a reserved signature;
- at least one test exercises the symbol directly;
- the reason names the completed item that delivered it, the still-open roadmap
  item that will call it, and the condition that deletes the entry.

Record the exception in the same commit as the code it covers, so no commit
leaves the gate broken. Delete the entry in the commit that lands the consumer:
an exception that outlives its consumer is dead-code suppression. Do not use
this route to park speculative interfaces, and do not use it where a framework,
protocol, or launcher boundary really exists — those take an entry-point rule.

## Module size and façade modules

AGENTS.md caps a code module at 400 lines, and Pylint enforces it through
`max-module-lines`. When a module outgrows the cap, split it by responsibility
into sibling modules named after the original (for example `domain_enums.py`
beside `domain.py`) and keep the original as the import path: it re-exports
every name its callers use with `from .sibling import Name`, never by
assignment. The canonical domain model (`episodic/canonical/domain.py`), the
API helpers (`episodic/api/helpers.py`), the generation-runs resource, the
draft-script, guest-bios, show-notes and launcher-support generation modules,
the OpenAI adapter utilities, the LangGraph graph and the in-process launcher
all follow this shape. A split module in a Hecate group must name its siblings
in that group's `prefixes`, because Hecate matches on dotted boundaries, and
Skylos entry points and duplication-gate exceptions name the module that now
holds the code.

## Code-duplication gate

`make lint` (and the standalone `make duplication` target) runs
`df12-duplication check`, the installed duplication command from
`df12-python-lints` (pinned by `DF12_GATES_SHA` in the Makefile; CI runs it
through `make lint`). It drives the nose detector with the `[tool.nose]`
settings in `pyproject.toml` and fails while unsuppressed duplication families
remain. Findings name every member as a `path:start-end ~ path:start-end`
family, with nose's unit name appended to each location it named, followed by
the witness kind and refactoring value, so a finding can be pasted directly
into a refactoring task or coding-agent prompt. The tool choice, settings, and
exception policy follow ADR-021 and
[the duplication head-to-head](pychase-pyscn-duplication-head-to-head.md).

The target first runs `df12-duplication install`, which downloads the nose
release named by `[tool.nose] version` into `.tools/nose` and verifies it
against the digest table shipped in the package; `[tool.nose] version` is the
only detector pin, so no second pin needs to agree with it. The install is a
no-op once the binary reports that version, and the command refuses to scan
with a binary at another version. Set `NOSE_BIN` to point the gate at another
binary.

`[tool.nose]` pins what is scanned and how: the `episodic` package and
`openai_test_types.py` as roots, `mode = "syntax,semantic,near"` so a change to
nose's defaults cannot widen or narrow the gate silently, a floor of 24
intermediate-language tokens, `surface = "all"` so families nose hides behind
its dashboard ranking are still adjudicated, and `top = 0`, which adjudicates
every family: the command refuses a saturated report, so a ranking cut cannot
hide a family from the gate. The semantic channel reports only exact
intermediate-language equivalence, so the gate blocks on a narrow,
witness-backed subset of semantic duplication; broader Type-4 duplication
remains a review concern.

Treat every new finding as copy-paste until proven otherwise: prefer extracting
the shared logic over suppressing the report. When the parallel structure is
intentional — wire-format declarations, Template Method subclasses over a
shared base, or independently versioned schemas — record a reasoned exception:

```shell
make duplication-allow FIRST='episodic/api/serializers.py::serialize_series_profile' \
  SECOND='episodic/api/serializers.py::serialize_episode_template' \
  REASON="Wire-format serializers are literal response-schema declarations for distinct resources"
```

Keys name locations, not line spans, because spans churn whenever code above
them moves. A key is a repository-relative path glob, optionally suffixed
`::name` to require nose's unit name as well; `::name` keys never match the
fragment-level findings nose reports without a name, such as shared import
blocks. An entry silences a family only when _every_ location in that family
matches one of its keys, so a new copy in an unlisted file still blocks the
gate. Omit `SECOND` to record a single-key entry, which silences every family
whose members all sit under that key. `SECOND` takes a space-separated list of
further keys, so a family of any size is recorded with one command.

The target refuses empty keys or reasons and stores entries under
`[tool.duplication_gate]`. The gate reports entries that no longer cover any
finding as stale; remove them in the same change. Declarative module patterns
(storage record models, record/domain mappers, repository protocols, typed
request modules) are covered by reasoned path-glob entries in that same table,
rather than by a separate exclusion list, so they stay reviewable and
stale-checked.

`df12-duplication allow` serializes updates through the ignored
`.pyproject.toml.df12.lock` beside `pyproject.toml` and replaces the file
atomically with its mode preserved, so concurrent updates cannot overwrite one
another.

nose is deterministic: repeated scans of the same tree produce byte-identical
reports without a hash-seed or interpreter pin, so the gate needs no
environment of its own beyond the pinned binary. The command's own behaviour is
tested in `df12-python-lints`, not here.

### Adjudicating every family

With `top = 0` the gate adjudicates every family nose reports, not a ranked
slice. The reasoned entries in `[tool.duplication_gate]` came from adjudicating
the whole report once: families whose repetition is a real, cleanly shareable
helper were refactored (the default clock and identifier providers in
`episodic/runtime_providers.py`, the shared generation field validator in
`episodic/generation/field_validation.py`, and one positive-integer validator in
`episodic/canonical/domain_validation.py`), and the rest are recorded with a
reason specific to that family: annotation-only import blocks, port and
protocol declarations, adapter pairs that implement one port, mapper
directions, and validators whose exception contracts differ by layer. A new
family is adjudicated the same way, in the change that introduces it.

## ADR numbering

Every file in `docs/adrs` must be named `adr-nnnn-title-slug.md` with a number
that no other ADR uses.
[`tests/test_adr_numbering_contract.py`](../tests/test_adr_numbering_contract.py)
fails `make test` otherwise. Git merges two ADRs that share a number without a
conflict, because their file names differ, so the second pull request must
renumber its ADR as the
[style guide](documentation-style-guide.md#naming-convention) describes.

## Spelling policy

Run `make spelling` to enforce en-GB-oxendict spelling; `make all` and
`make markdownlint` run it too. The gate is the shared `typos-config-builder`
release pinned by `TYPOS_CONFIG_BUILDER_VERSION` in the `Makefile`.

`typos.toml` is generated output. The gate regenerates it from the live shared
dictionary and the `typos.local.toml` overlay on every run, so a word added to
the shared dictionary needs no change here. Because the dictionary is live,
`typos.toml` must never be drift checked in continuous integration.

Do not edit generated entries in `typos.toml`; any edits are overwritten on the
next run. Put only narrow repository-specific proper nouns, identifiers, quoted
upstream titles, fixtures, stems or exclusions in `typos.local.toml`.

The builder requires Python 3.14, so the `Makefile` runs it with
`uv tool run --python 3.14`. `uv` downloads that interpreter when it is
missing; environments that forbid downloads must provide Python 3.14.

### Spelling cache and atomic writes

`make spelling` runs the external `typos-config-builder` gate, so no repository
script writes a spelling cache. The repository carries no atomic-write helper:
the duplication allowlist writer that used one is now `df12-duplication allow`
in `df12-python-lints`.

Keep upstream API spellings in fenced code where practical. The gate ignores
fenced code blocks but still checks inline code spans, so an identifier that
must appear inline needs its own `typos.local.toml` pattern.

## Workflow pins and Dependabot

Dependabot owns the upgrade of GitHub Actions and reusable workflows, including
calls into `leynos/shared-actions`. Contract tests that assert a caller's exact
commit SHA create a lockstep dependency: every time Dependabot opens a bump PR,
the test fails until a human edits the pinned constant to match. That defeats
the purpose of automated dependency updates and turns a routine bump into a
manual chore.

Contract tests may still verify the _shape_ of a reusable-workflow caller. They
must not verify the specific SHA value.

- Do assert the workflow references the correct reusable workflow path.
- Do assert the ref is pinned to a full 40-character commit SHA, not a
  mutable branch such as `main` or `rolling`.
- Do assert the expected `on:` triggers, least-privilege `permissions:`, and
  the inputs the caller relies on.
- Do not hard-code the current SHA value as an expected string. Match it with
  a pattern instead.
- Do not fail a test purely because Dependabot bumped the pinned SHA.

```python
import re

SHA_RE = re.compile(r"^[0-9a-f]{40}$")


def test_uses_pinned_full_sha(caller_step):
    ref = caller_step["uses"].split("@")[-1]
    assert SHA_RE.match(ref), f"expected a 40-hex commit SHA, got {ref!r}"
```

If a workflow's behaviour genuinely depends on a feature only present from a
particular commit onwards, express that as a comment or a changelog note, not
as a test assertion on the SHA string.

### Retired action revisions

A composite action's full SHA freezes the composite, not the third-party
actions nested inside it, so a retired nested pin can break job preparation on
a revision that never changed. The contract in
[`tests/test_action_revisions_contract.py`](../tests/test_action_revisions_contract.py)
refuses the revisions listed in `tests/support/retired_action_revisions.json`.
It does not inspect nested dependencies and keeps no list of approved
revisions, so a Dependabot update needs no edit to the tests. The coverage
composites follow the same pattern-matching rule as every other caller.

### The Vidai Mock pin

`ci.yml` and `coverage-main.yml` download a pinned Vidai Mock release, verify
its SHA-256, and put it on `PATH`. The two pins are kept identical: a release
that differs between the pull-request lane and the main-branch lane would make
behavioural results depend on the event that triggered them.

The pinned release must support `--isolated`. The behavioural fixtures pass it
so the server serves only the provider templates the test wrote, rather than
the release's embedded catalogue as well; `--isolated` was added in 0.2.8, and
0.1.3 exits `2` with `unexpected argument '--isolated' found`. When bumping the
pin, verify the published Linux x64 archive's digest before recording it, and
confirm the new release accepts `--isolated` (see the smoke test below).

### Behavioural inference harness

`tests/steps/vidaimock_harness.py` owns the Vidai Mock process lifecycle for
every live-server behavioural suite, so the startup, readiness, and cleanup
rules are written once rather than copied per module. Provider and template
content stays with the suite that needs it.

`start_vidaimock` starts one child per attempt on a fresh ephemeral port, passes
`--config-dir` and `--isolated`, and waits for the port to accept a
connection. Its failure handling follows how the binary actually fails:

- A child that exits before its port is reachable is reported with its exit
  code and a bounded capture of its standard error, and is never retried. An
  unrecognized argument or an unusable configuration fails identically every
  time, so retrying would only hide the cause behind a readiness timeout.
- Only a bind failure — the standard error naming an address already in use —
  is retried, up to `_VIDAIMOCK_PORT_START_ATTEMPTS` fresh ports.
- A child that stays alive without ever accepting a connection is reported as
  a readiness timeout, without inventing an exit code for a process that is
  still running.

Standard error is captured to a temporary file rather than a pipe, so a noisy
child cannot block on a full pipe buffer and the diagnostics survive the
child's exit. Only a bounded prefix reaches a failure message.

A missing executable keeps its existing contract: a skip when running locally,
and a failure under `CI`, because a silently skipped live-server scenario would
reduce coverage without saying so. The exception is a
[mutation run](#mutation-testing), where the scenarios skip even under `CI`.

Both the success and the failure path terminate the child through
`terminate_process_gracefully`, escalating to `SIGKILL` if it does not exit
promptly, so a failed attempt is reaped rather than leaked.

`tests/steps/test_vidaimock_harness.py` covers the failure paths with a small
stand-in child program, so the readiness, retry, diagnostic, and
bounded-capture contracts hold without depending on an installed binary.

### Vidai Mock smoke test

`scripts/check_vidaimock_isolated.py` runs the installed binary against this
repository's own fixture provider. It asserts that the binary starts with
`--config-dir` and `--isolated`, that the fixture provider loads, that its
Jinja template renders into a live `/v1/chat/completions` response, and that
`/v1/models` lists only the configured provider.

`ci.yml` runs it as a step of its own, before the coverage step. A pin that
loses `--isolated` therefore fails once, in one place, with the binary's own
diagnostic, instead of failing every live-server scenario in the coverage run.
Run it locally with:

```shell
uv run --group dev python scripts/check_vidaimock_isolated.py
```

## Falcon HTTP runtime

The canonical HTTP adapter has three layers:

- `episodic/api/app.py` is the Falcon application factory. It installs
  middleware and the error serializer, then delegates route registration.
- `episodic/api/routes.py` constructs canonical resources and binds them to
  Falcon paths. It is an internal helper used only by the application factory.
- `episodic/api/runtime.py` is the Granian composition root that reads
  `DATABASE_URL` and `SOURCE_INTAKE_OBJECT_STORE_ROOT`, creates the SQLAlchemy
  session factory and filesystem object-store adapter, and injects readiness
  probes through `ApiDependencies`. It also normalizes plain `postgresql://...`
  URLs to the supported async dialect and disposes the long-lived async engine
  via Falcon's ASGI shutdown lifecycle. Generation-launcher construction lives
  in `episodic/api/generation_runtime.py`; the composition root wires it with
  the optional pricing runtime.

Run the service locally with:

```shell
granian episodic.api.runtime:create_app_from_env --interface asgi --factory
```

Runtime environment:

- `DATABASE_URL` must point at PostgreSQL. Plain `postgresql://...` and
  `postgres://...` URLs are normalized to the async `psycopg` driver.
- `SOURCE_INTAKE_OBJECT_STORE_ROOT` must point at the local directory used by
  `FilesystemObjectStore` for source-intake upload bytes. The runtime fails
  fast when the value is missing, because `POST /v1/uploads` cannot accept
  payloads without an object-store adapter.
- `OPENAI_BASE_URL` and `OPENAI_API_KEY` are optional paired settings. Set both
  to configure the OpenAI-compatible provider; setting only one is invalid and
  prevents startup.
- `DRAFT_MODEL` defaults to `gpt-4o-mini`. When set explicitly, it must be a
  non-empty string after whitespace is trimmed.
- `GENERATION_MAX_OUTPUT_TOKENS` and `GENERATION_MAX_RESPONSE_BYTES` are
  optional positive-integer settings. They default to `4096` and `1048576`,
  respectively. The token setting becomes the output-token cap passed to the
  LLM request; the byte setting is enforced against the UTF-8 provider response
  before the generated JSON is parsed.
- `PRICING_SNAPSHOT_DIRECTORY` names the immutable rate-card directory and
  defaults to `config/pricing-snapshots`. The LLM-configured runtime builds a
  `DiscoveringPricingCatalogue` over it, and the optional discovery settings
  are defined by `PricingDiscoverySettings` in
  `episodic/api/pricing_settings.py` and loaded by `_load_runtime_config` from
  its injected environment mapping into `RuntimeConfig.pricing_discovery`. The
  six settings are `PRICING_EVALUATOR_BINDINGS` (unset),
  `PRICING_DISCOVERY_REFRESH_SECONDS` (3600),
  `PRICING_DISCOVERY_TIMEOUT_SECONDS` (30),
  `PRICING_DISCOVERY_MAX_STALENESS_SECONDS` (86400),
  `PRICING_DISCOVERY_MAX_REVISIONS_PER_DAY` (6), and
  `PRICING_DISCOVERY_CA_BUNDLE` (unset). Numeric values must be positive
  integers; the timeout must be less than the refresh interval and maximum
  staleness at least the refresh interval. A refresh interval shorter than the
  15-second default transient backoff still constructs: `_refresh_runtime` caps
  `transient_initial_backoff_seconds` at the refresh interval while normal
  intervals keep 15 seconds. Setting `PRICING_EVALUATOR_BINDINGS` without an
  LLM fails configuration validation with an error saying the bindings cannot
  take effect.
- When the OpenAI settings are configured, startup builds an
  `OpenAICompatibleLLMAdapter`, an `InProcessGenerationRunLauncher`, and the
  pricing discovery runtime. `_build_pricing_runtime(...)` consumes
  `RuntimeConfig.pricing_discovery` without reading `os.environ` and returns
  the catalogue, refresher, `startup_hooks`, and `shutdown_hooks`.
  `PricingRuntimeDependencies` accepts an optional document fetcher, clock,
  sleep callable, and random source; defaults preserve the HTTP adapter, system
  clock, `asyncio.sleep`, and a fresh generator. The startup hook launches and
  keeps a strong reference to the supervised refresher task, and
  `autostart=False` lets tests drive `run_pass()` directly. When the OpenAI
  settings are not configured, generation-run creation returns
  `503 Service Unavailable` because no launcher is available, and no pricing
  discovery runtime is built.
- During shutdown, the runtime runs the pricing discovery shutdown hook first
  (cancelling and draining the refresher under a five-second timeout and
  closing its HTTP client), then shuts down the launcher (cancelling and
  draining its scheduled tasks) before closing the provider client.

ASGI lifecycle hooks:

- `ApiDependencies.startup_hooks` and `ApiDependencies.shutdown_hooks` are the
  generic lifecycle seam in `episodic/api/dependencies.py`, typed as tuples of
  the `StartupHook` and `ShutdownHook` async aliases. `ApiDependencies`
  validates every entry with `validate_async_callable` when it is constructed,
  so a synchronous callback or non-callable is rejected with a `TypeError`
  naming the owning tuple.
- `create_app` installs `_StartupHooksMiddleware` when `startup_hooks` is
  non-empty. Falcon calls
  `_StartupHooksMiddleware.process_startup(scope, event)` during ASGI startup;
  it awaits each hook in order. If a hook raises, the middleware logs
  `ASGI startup hook failed.` with its traceback and re-raises, so startup
  aborts and later hooks do not run.
- When `shutdown_hooks` is non-empty, `create_app` installs the paired
  `_ShutdownHooksMiddleware`. Falcon calls its `process_shutdown(scope, event)`
  during ASGI shutdown; it awaits every hook in order, logs
  `ASGI shutdown hook failed.` for a failure, continues so remaining cleanup is
  attempted, and re-raises the first failure after the loop.
- `episodic/api/runtime.py` composes pricing discovery's start and stop hooks
  and the generation launcher's hooks through this contract; tests may inject
  their own async callables to observe or control the ASGI lifespan.

Health contract:

- `GET /health/live` is a process-level liveness check.
- `GET /health/ready` is an infrastructure readiness check. It currently
  verifies database connectivity and returns `503 Service Unavailable` when the
  probe fails.
- Health semantics are represented by `episodic.canonical.health`, so the
  domain-facing readiness contract is transport-free. Falcon resources convert
  those observations into HTTP status codes and JSON.

Versioned API routing:

- `/v1` is the target prefix for client-facing canonical API resources,
  including series-profile, episode-template, reusable-reference, and
  binding-resolution routes.
- Existing unversioned canonical routes are pre-v0.1.0 implementation details.
  They are not compatibility aliases and should return the shared
  `404 not_found` error envelope.
- Health checks remain root-level operator endpoints at `/health/live` and
  `/health/ready`.
- New terminal user interface (TUI)-facing and vertical-slice REST endpoints
  must be registered under `/v1`.
- The routing decision follows
  [`adr-0009-source-to-script-rest-vertical-slice.md`](adrs/adr-0009-source-to-script-rest-vertical-slice.md)
  and [`episodic-tui-api-design.md`](episodic-tui-api-design.md).

REST error contract:

- Every Falcon `HTTPError` raised by the canonical API is serialized as
  `{"code": "<machine-readable>", "message": "<human>", "details": {...}}` by
  `episodic/api/error_envelopes.py`; `episodic/api/errors.py` maps domain
  exceptions and re-exports the envelope helpers.
- Validation helpers attach field-level details where the request parser knows
  the field and constraint, for example
  `{"field": "limit", "constraint": "range"}`.
- Profile/template domain errors are mapped by `map_profile_template_error`.
  Stale optimistic-lock updates use `revision_conflict` and include `entity_id`
  plus `expected_revision` when the adapter has that context.
- Reusable-reference domain errors are mapped by `map_reference_error`.
  Validation failures use `validation_error`, missing entities use `not_found`,
  stale revisions use `revision_conflict`, and remaining persistence conflicts
  use `conflict`.
- `ApiDependencies.unmapped_error_emitter` optionally supplies the synchronous
  logging port for unmapped API failures. When omitted, `create_app` binds the
  production logger to the shared Falcon error serializer. Mappers return a
  generic HTTP 500 carrying detached diagnostic metadata; they do not emit it.
- Shared GET and history resource bases build typed handler requests and use a
  private response helper to apply each handler's `(media, status)` result.
  Keep that helper local to `resources/base.py`; concrete resources retain
  endpoint-specific response assembly.

The handler boundary in `episodic/api/handlers.py` uses frozen, slotted request
objects: `GetEntityRequest`, `HistoryRequest`, `UpdateEntityRequest`, and
`CreateEntityRequest`. Each request carries the endpoint inputs and its service
and serializer callbacks alongside a `HandlerContext`, which contains only the
unit-of-work factory. Handlers return a `(JsonPayload, Falcon status)` pair;
resource methods assign those values to `resp.media` and `resp.status`. Shared
GET and history resources use `_apply_handler_result` for that assignment,
while create and update resources assign the pair directly.

`GenerationRunsResource` receives its optional launcher, clock, UUID factory,
source-count limit, and tracer through `GenerationRunsResourceConfig`. The API
composition root creates that config from `ApiDependencies` when registering
the generation-run routes. Keep the construction seam in the config so tests
can provide deterministic clocks and identifiers without changing resource
behaviour.

REST pagination and filter contract:

- List resources parse pagination through `parse_pagination`. The shared
  contract is `limit=20`, `offset=0`, `1 <= limit <= 100`, and `offset >= 0`.
- List responses return
  `{"items": […], "limit": <int>, "offset": <int>, "total": <int>}`.
- Optional UUID query filters use `parse_optional_uuid_param`; invalid values
  raise `validation_error` with `{"field": "<name>", "constraint": "uuid"}`.
- Optional enum filters use `parse_enum_param`; invalid values raise
  `validation_error` with `{"field": "<name>", "constraint": "enum"}`.
- Resource adapters should validate filters before opening a unit of work, so
  malformed filters are not hidden behind later `404` or domain errors.

Authorization scaffold:

- Every `/v1` request passes through `AuthorizationMiddleware` before resource
  dispatch. Health checks remain operator endpoints and are not authorized by
  this scaffold.
- `ApiDependencies.authorization` accepts an `AuthorizationPort`. Production
  requests must carry `Authorization: Bearer <token>` and production wiring uses
  `StaticBearerTokenAuthorization`, configured by the required
  `API_AUTHORIZATION_BEARER_TOKEN` and `API_AUTHORIZATION_PRINCIPAL_ID`
  settings. Test composition may use `PermitAll` deliberately; it is not part
  of the production runtime.
- Authorization adapters receive an `AuthorizationContext` containing the HTTP
  method, request path, and raw `Authorization` header. The port is async, so
  future policy adapters can call external identity or permission services.
- Authorization adapters may return `AuthorizationResult` to carry the
  authenticated principal identifier. The middleware stores that principal on
  the Falcon request context before resource dispatch; source-intake
  idempotency scopes keys from that trusted context rather than from
  client-controlled principal headers.
- Generation-run creation records that trusted principal as the run actor and
  ignores the request body's actor value. Ingestion jobs retain their owner so
  creation, run polling, event listing, and TEI retrieval can return the same
  not-found response for absent and inaccessible resources.
- Non-permit decisions short-circuit with the canonical error envelope:
  `unauthorized` returns `401`, and `forbidden` returns `403`.
- Authorization adapter failures short-circuit with `service_unavailable` and
  `503`, so policy-backend outages are not reported as resource failures. When
  a metrics sink is configured, each failure also increments
  `authorization_adapter_failure_total` with only the bounded `category` label,
  providing an aggregate diagnostic signal without exposing exception details.
- Denial and adapter-failure warning records include only a fixed decision or
  failure-category label, an allow-listed standard HTTP method or the `<other>`
  placeholder, and an allow-listed resource root for recognized `/v1/`
  resources. An unrecognized resource root uses the fixed `/v1/<unknown>`
  label. Malformed adapter decisions use the fixed label `unknown`. Dynamic and
  unrecognized path segments are omitted because URLs can carry credentials.
  The adapter still receives the unmodified `AuthorizationContext.path`.
  Adapter-failure categories are scoped to these authorization audit warnings;
  they do not form a general exception taxonomy. The `os_error` category
  includes `OSError`, `ConnectionError`, and `TimeoutError`; `AssertionError`,
  `AttributeError`, `IndexError`, `KeyError`, `RuntimeError`, `TypeError`, and
  `ValueError` map to their corresponding category names. Other caught
  exceptions, including `LookupError`, use `unknown_error`. Those warnings add
  a 12-character SHA-256 prefix of the exception type's module and qualified
  name, without logging either name or exception text. The metric still uses
  only the fixed category label. Warnings omit exception metadata, which could
  contain the raw authorization header. Metrics are best-effort on adapter
  failures. If warning emission fails, the authorization boundary writes the
  fixed marker `Authorization warning sink failed; request details omitted.`
  directly to standard error; it never includes request data or exception
  details. This fallback is also best-effort: if standard error is unavailable
  or cannot be written, the marker may be lost, while the canonical `401`,
  `403`, or `503` response remains unchanged. The composition root injects the
  `AuthorizationObservabilityPort`; its `AuthorizationObserver` owns these
  bounded labels and best-effort sinks. The middleware also contains ordinary
  exceptions from custom observers at the HTTP boundary and attempts the same
  fixed marker through the shared `episodic.observability._warning_fallback`
  helper. Keep this observer scoped to authorization because it preserves that
  boundary's response contract; shared logging helpers retain their normal
  exception propagation for other callers. The system design records this
  metrics dependency and bounded diagnostic policy in
  [Authorization and adapter failure observability](episodic-podcast-generation-system-design.md#authorization-and-adapter-failure-observability).
- Roadmap item `5.1` is expected to add policy-backed role or scope checks
  behind the authorization port.

Testing guidance:

- Use `tests/test_http_service_scaffold.py` for in-memory ASGI coverage of the
  typed dependency contract and health endpoints.
- Use `tests/steps/test_http_service_scaffold_steps.py` and
  `tests/features/http_service_scaffold.feature` for the live Granian process
  path.
- Runtime-process tests should use the dedicated `migrated_database_url`
  fixture rather than sharing a long-lived migrated engine fixture. The full
  engine disposal step is required to keep the py-pglite-backed runtime probe
  responsive.

## Container and local Kubernetes previews

The deployment design is documented in
[`local-k3d-preview-design.md`](local-k3d-preview-design.md).

Container conventions:

- `Dockerfile` must keep the Granian factory target aligned with
  `episodic.api.runtime`.
- Runtime containers must stay non-root and keep `/health/live` as the image
  health check.
- Docker smoke tests stay opt-in through `EPISODIC_RUN_DOCKER_TESTS=1` because
  CI and agent hosts may not expose a Docker daemon.

Helm conventions:

- Keep chart values aligned with the Nile Valley example chart contract:
  `config`, `existingSecretName`, `allowMissingSecret`, `secretEnvFromKeys`,
  `externalSecret`, ingress, and HTTP probes.
- `volumes` and `volumeMounts` are pass-through chart values (default `[]`)
  applied verbatim to the Deployment pod template and container spec. Use them
  to make a path writable under the chart's `readOnlyRootFilesystem` default,
  such as the source-intake object store root; `values.local.yaml` mounts an
  `emptyDir` at `/tmp` for that purpose. The recovery CronJob copies only the
  `volumeMounts` whose `mountPath` equals the pricing snapshot directory, is a
  parent of it, or is below it (including a `subPath` file card), plus any
  absolute mount path listed in `runRecovery.allowedVolumeMounts` (for example
  a database client certificate mount), with the `volumes` they reference, so a
  volume-supplied pricing catalogue is readable without exposing unrelated
  volumes. Both the configured `config.PRICING_SNAPSHOT_DIRECTORY` and each
  `mountPath` are normalized with Helm `clean` before comparison; an enabled
  CronJob rejects relative paths and any `..` path segment in either, because
  lexical `clean` can differ from runtime filesystem resolution across
  symlinks, and renders canonical selected mount paths and environment values,
  so equivalent paths such as `/srv/./pricing/` and `/srv/pricing` select the
  same directory. A `secretEnvFromKeys` entry for `PRICING_SNAPSHOT_DIRECTORY`
  and a copied mount using `subPathExpr` both fail rendering, because the first
  would point the CronJob at a directory it does not mount and the second
  depends on environment expansion the CronJob cannot preserve. The CronJob
  also carries the chart's `nodeSelector`, `affinity`, and `tolerations` into
  its Pod template.
- Keep the Deployment pod-template `checksum/config` annotation aligned with
  `templates/configmap.yaml` so ConfigMap-backed environment changes roll pods.
- Validate chart edits with
  `uv run pytest tests/test_helm_chart_contract.py tests/test_helm_chart_correlation_contract.py`.
  The chart contract tests need the Helm CLI on the local host and skip when
  Helm is absent. CI installs Helm 4.3.3 through the pinned `azure/setup-helm`
  action with `checksum-policy: 'required'` in `.github/workflows/ci.yml` and
  `.github/workflows/coverage-main.yml`. Update this guide when the Helm pin
  changes.
- Update the syrupy snapshot when intentional local manifest output changes.
- Preserve explicit `secretEnvFromKeys.*.optional: false`; do not use Helm's
  `default` function where a boolean `false` has semantic meaning.

Local preview conventions:

- Makefile targets call `uv run --group dev scripts/local_k8s.py`.
- `scripts/local_k8s/commands.py` should contain command construction and
  re-export the manifest builders from `manifests.py` for existing callers.
- `scripts/local_k8s/manifests.py` should render local Kubernetes manifests
  and validate their input values.
- `scripts/local_k8s/validation.py` should contain host prerequisite checks.
- `scripts/local_k8s/orchestration.py` should sequence helpers without hiding
  command failures.
- `local-k8s-up` must apply the local-only Postgres dependency before invoking
  Helm with `--wait`, because `/health/ready` depends on database connectivity.
- The preview's application Secret is built as a manifest with credentials in
  `stringData` and applied with `kubectl apply -f -` on stdin, so secret values
  never appear in command arguments the runner would otherwise print in dry-run
  mode or echo to stderr on a failed command.
- Existing clusters must be reused only when the requested ingress port matches
  the k3d load-balancer mapping.
- Add focused tests in `tests/test_local_k8s_tooling.py` for new command
  construction or idempotency behaviour.

## Celery worker runtime

The worker scaffold mirrors the Falcon composition-root pattern:

- `episodic/worker/topology.py` defines the canonical exchange, queue, and
  routing-key contract.
- `episodic/worker/tasks.py` holds representative diagnostic tasks together
  with typed payload and dependency seams.
- `episodic/worker/config.py` owns `WorkerPool`, `WorkerRuntimeConfig`, and the
  environment parsers (`_parse_bool`, `_parse_pool`, `_parse_positive_int`)
  moved out of `runtime.py`; it is a composition-root module under Hecate.
- `episodic/worker/runtime.py` reads environment configuration through
  `worker/config.py`, exposes worker launch profiles, and builds the Celery
  application.
- `episodic/worker/startup_logging.py` owns the broker endpoint redaction and
  the `worker.startup` diagnostic emission called by the composition root.

`create_celery_app` accepts an injected `MonotonicClockPort` for route-build
timing (defaulting to `PerfCounterClock`), and `create_celery_app_from_env`
accepts an optional environment mapping. `startup_logging` exports
`redacted_broker_endpoint()` and `log_worker_startup()`; ambiguous or malformed
broker URLs are logged as `<redacted>`.

Run the worker app locally with:

```shell
celery --app episodic.worker.runtime:create_celery_app_from_env worker --pool prefork --queues episodic.cpu
```

and, for the I/O profile:

```shell
celery --app episodic.worker.runtime:create_celery_app_from_env worker --pool gevent --queues episodic.io
```

Required environment:

- `EPISODIC_CELERY_BROKER_URL` must point at RabbitMQ using an AMQP URL such
  as `amqp://guest:guest@localhost:5672//`.
- `EPISODIC_CELERY_RESULT_BACKEND` is optional in this scaffold slice.
- `EPISODIC_CELERY_ALLOW_UNCORRELATED_RPC_BACKEND=true` acknowledges that an
  `rpc://` result backend disables request-correlation propagation; without it
  the worker refuses such a backend.
- `EPISODIC_CELERY_IO_POOL` and `EPISODIC_CELERY_CPU_POOL` override the
  launch profile pool. Both accept `gevent` or `prefork` and default to
  `gevent` and `prefork` respectively. Pass the corresponding `--pool` flag
  when launching workers directly through the Celery CLI.
- `EPISODIC_CELERY_IO_CONCURRENCY` and `EPISODIC_CELERY_CPU_CONCURRENCY`
  override the default worker-profile concurrency values.
- `EPISODIC_LOG_LEVEL` selects the worker process log level and defaults to
  `INFO`. The worker entrypoint configures the logging port before emitting its
  startup diagnostics.
- `EPISODIC_CELERY_ALWAYS_EAGER=true` is for tests and local contract checks
  only, not for deployed workers.

Optional interpreter-pool flags:

- `EPISODIC_USE_INTERPRETER_POOL=1` enables the interpreter-pool seam for
  CPU-heavy pure-Python workloads inside repository adapters.
- `EPISODIC_INTERPRETER_POOL_MIN_ITEMS` tunes the minimum batch size before
  interpreter-pool dispatch activates after the seam is enabled.
- `EPISODIC_INTERPRETER_POOL_MAX_WORKERS` caps the interpreter-pool size when
  that seam is enabled.
- `create_celery_app_from_env()` and `load_runtime_config()` do not consume
  these flags directly; enable the interpreter-pool explicitly with
  `EPISODIC_USE_INTERPRETER_POOL=1`, then use the other two variables as the
  tuning thresholds for that path.

Worker startup emits `worker.startup` at INFO with the configured worker pools,
concurrency limits, and the broker scheme, host, and port. It omits broker
credentials, virtual hosts, and URL parameters. After route construction
succeeds, `worker.routes_materialized` records the route-table build time in
milliseconds at DEBUG. `configure_logging` applies the configured level to the
port's named loggers, so setting `EPISODIC_LOG_LEVEL=DEBUG` makes that record
observable.

Queue contract:

- Exchange: `episodic.tasks` (`topic`)
- I/O queue: `episodic.io`, bound with `episodic.io.#`
- CPU queue: `episodic.cpu`, bound with `episodic.cpu.#`
- I/O diagnostic route: `episodic.worker.io_diagnostic` routes to queue
  `episodic.io`, exchange `episodic.tasks`, exchange type `topic`, and routing
  key `episodic.io.diagnostic`.
- CPU diagnostic route: `episodic.worker.cpu_diagnostic` routes to queue
  `episodic.cpu`, exchange `episodic.tasks`, exchange type `topic`, and routing
  key `episodic.cpu.diagnostic`.

### Python 3.14 testing and coverage

LangGraph imports the Pydantic V1 compatibility layer through LangChain Core.
Pydantic 2.13 or later supports this import on CPython 3.14. The project
requires that compatibility floor even when the resolved LangChain Core release
permits older Pydantic versions. Pytest-bdd 9.0.1 uses the current pytest
fixture scoping API.

The serial coverage workflow starts Slipcover before pytest. The coverage steps
disable pytest plug-in discovery and explicitly load the test plug-ins from the
development environment. This avoids rewriting the already imported Slipcover
package, which instruments the run and writes the Cobertura report. Update the
plug-in list in both coverage steps when adding or removing a pytest plug-in;
`tests/test_ci_coverage_plugins_contract.py` fails when either list drifts from
the installed plug-ins. The contract ignores Slipcover's own plug-in, which the
coverage action installs and only xdist workers need.

### Python dependencies

The following packages were added to `pyproject.toml` as part of this scaffold
and must be present in the virtual environment:

| Package  | Constraint       | Purpose                                                                                                   |
| -------- | ---------------- | --------------------------------------------------------------------------------------------------------- |
| `celery` | `>=5.5,<6.0`     | Distributed task queue framework; provides the `Celery` app, worker process, and task-dispatch machinery. |
| `kombu`  | `>=5.5,<6.0`     | AMQP messaging library used by Celery; defines `Exchange`, `Queue`, and the RabbitMQ connection layer.    |
| `gevent` | `>=26.8.0,<27.0` | Coroutine-based concurrency pool and the default for I/O-bound workers (`episodic.io` queue).             |

After pulling this change, run:

```shell
uv sync
```

to install the new dependencies into the project virtual environment.

Testing guidance:

- Use `tests/test_worker_service_scaffold.py` for unit coverage of topology,
  runtime parsing, Celery app assembly, and eager task execution.
- Use `tests/test_worker_routing_contract.py` for route-table completeness,
  exchange metadata, and malformed route validation.
- Use `tests/features/worker_service_scaffold.feature` and
  `tests/steps/test_worker_service_scaffold_steps.py` for contract-level
  behavioural coverage.
- This roadmap slice does not yet include a broker-backed RabbitMQ test
  harness. Behavioural tests intentionally validate routing metadata and eager
  execution instead of a live queue round-trip.

When adding new worker tasks:

- Keep the task body single-responsibility and idempotent.
- Add typed payload dataclasses or other narrow data transfer objects (DTOs)
  in `episodic/worker/tasks.py` or a sibling worker-only module.
- Depend on ports or injected callables rather than importing concrete
  adapters directly into task code.
- Extend the explicit task-name tuple and workload map together, then update
  the topology-backed routing tests so the new task's queue assignment remains
  deliberate. Unknown or malformed task names, and non-`WorkloadClass` workload
  values, must fail during route-table construction instead of falling through
  to Celery's default queue.
- For CPU-bound tasks on `episodic.cpu` that can split pure-Python inner work
  into independent items, build the task-level executor from the environment:

  ```python
  import os

  from episodic.concurrent_interpreters import (
      build_cpu_task_executor_from_environment,
  )

  executor = build_cpu_task_executor_from_environment(os.environ)
  try:
      results = await executor.map_ordered(pure_python_fn, items)
  finally:
      shutdown = getattr(executor, "shutdown", None)
      if shutdown is not None:
          shutdown()
  ```

  `EPISODIC_USE_INTERPRETER_POOL=1` enables `InterpreterPoolCpuTaskExecutor`
  when the runtime supports interpreter pools, and
  `EPISODIC_INTERPRETER_POOL_MAX_WORKERS` caps its worker count. Keep
  `EPISODIC_INTERPRETER_POOL_MIN_ITEMS` as task-level fan-out policy, not
  Celery pool configuration. The task-level owner is responsible for executor
  lifetime and cleanup; inline executors do not need shutdown, while
  interpreter-pool executors must be shut down when their fan-out operation or
  explicit worker-scoped owner is finished.
- Export CPU-task executor metrics through `CpuTaskExecutorMetricsPort`; it
  extends the shared `BoundedValueMetricsPort` in `episodic/metrics_ports.py`
  for executor selection, interpreter-pool lifecycle, map item count, and
  shutdown-latency collection. Keep labels bounded to low-cardinality outcome
  and reason values. Wire production backends through
  `DefaultWeightingStrategy(metrics=...)` or by calling
  `build_cpu_task_executor_from_environment(..., metrics=...)` directly at the
  composition root.

## Structured orchestration metrics

Create one `PrometheusOrchestrationMetrics` instance per process that hosts
structured planning. Pass it through the shared `ValueMetricsPort` using
`StructuredPlanningOrchestrator(metrics=metrics, ...)` or
`GenerationGraphExtensions(orchestration_metrics=metrics, ...)`. When the host
also calls `resume_generation_orchestration`, pass
`stage_metrics=StageMetrics(metrics)` on that call.

`StageMetrics` pairs the sink with the monotonic clock that times stage
attempts. Each entry point takes its clock from a separate seam: the service
path uses `StructuredPlanningOrchestrator.clock`, the graph path uses
`GenerationGraphExtensions.stage_clock`, and resume uses the clock carried by
its `stage_metrics` argument. The execute stage shares its clock with action
timing, so a deterministic clock controls both the reported stage duration and
the action-duration log fields. Supply an explicit clock on those seams when a
host or test needs deterministic timings.

```python
from episodic.orchestration import StageMetrics
from episodic.orchestration.prometheus import PrometheusOrchestrationMetrics
from episodic.orchestration.prometheus_asgi import create_scrape_app

metrics = PrometheusOrchestrationMetrics()
stage_metrics = StageMetrics(metrics)
scrape_app = create_scrape_app(metrics)
```

Serve `scrape_app` using an ASGI server in the same process as the instrumented
workflow. For example, a host can expose the app on port 9108 on a private
interface reachable by Prometheus. The scrape listener has no authentication.
Configure a target for each process that records metrics, including processes
that handle checkpoint resume. Each process resets its series on restart.

```yaml
scrape_configs:
  - job_name: episodic-orchestration
    metrics_path: /metrics
    static_configs:
      - targets: [orchestration-worker:9108]
```

| Metric                                          | Type                       | Labels and limits                                                                                                                          |
| ----------------------------------------------- | -------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------ |
| `episodic_orchestration_stage_duration_seconds` | Summary (`_count`, `_sum`) | `stage` is `plan`, `execute`, `finish`, `suspend`, or `resume`.                                                                            |
| `episodic_orchestration_stage_failures_total`   | Counter                    | Same five stages.                                                                                                                          |
| `episodic_orchestration_tokens_total`           | Counter                    | `stage` is `plan`, `execute`, or `resume`. `direction` is `input` or `output`.                                                             |
| `episodic_orchestration_tool_executions_total`  | Counter                    | `action_kind` is a supported `ActionKind` (currently `generate_show_notes` or `generate_guest_bios`). `outcome` is `success` or `failure`. |

The orchestration families above expose 25 series per process; the families
described under
[generation metrics](#chapter-marker-and-show-notes-generation-metrics) add 19.
Labels come from fixed vocabularies and exclude identifiers, model names,
exception text, and request content. Stage metrics count attempts, including
retries. Cancellation contributes elapsed stage time. The failure counter
counts ordinary exceptions. Tool outcomes record returns and ordinary
exceptions from the local executor. Resume measures receipt of the external
result and reports its usage. Token counters accumulate reported usage as each
result arrives, including results from attempts that later fail. Missing usage
produces no increment.

Add a Prometheus rule file to `rule_files` and choose a threshold for the
expected workload. For example, to alert when a stage fails more than three
times within ten minutes for five consecutive minutes:

```yaml
groups:
  - name: episodic-orchestration
    rules:
      - alert: EpisodicOrchestrationStageFailures
        expr: >-
          sum by (stage) (increase(episodic_orchestration_stage_failures_total[10m]))
          > 3
        for: 5m
        annotations:
          summary: "Repeated failures in orchestration stage {{ $labels.stage }}"
```

Use `up{job="episodic-orchestration"}` to check scrape health. For average
stage latency, divide the rate of the duration summary's `_sum` by the rate of
its `_count`, aggregating each by `stage`. Cluster-wide Prometheus and
collector deployment are tracked separately in the roadmap.

To smoke-test the target, request `GET /metrics` before running a workflow and
check that all thirteen families have `HELP`, `TYPE`, and zero-valued samples.
Run a successful plan with a tool and one that raises from the executor. Scrape
again and check the stage counts, the reported token totals, the tool success
and failure counters, and the execute-stage failure counter.

## Observability port abstractions

Three canonical observability ports live in the `episodic/observability/`
package and must be the default when adding new operational instrumentation.
The package splits the port protocols (`_ports`), the structured-log adapters
(`_structured`), and the recording test doubles (`_recording`) into cohesive
modules; `episodic/observability/__init__.py` re-exports them so callers keep
importing from `episodic.observability`:

- `MetricsPort` is the canonical bounded-cardinality metrics interface. Its
  `labels` parameters are typed as `collections.abc.Mapping[str, str]` so
  callers can pass `dict` or any read-only mapping value, which keeps adapter
  wiring flexible at the boundary.
- `MonotonicClockPort` is the canonical clock port for measuring elapsed
  operation time. Feature modules (for example `episodic.qa.chrono`) must reuse
  this port rather than declaring parallel hierarchies. The matching default
  adapter `PerfCounterClock` is exported from the same module.
- `TracerPort` is the canonical tracing interface.
  `start_span(name, attributes=…)` returns a `SpanHandle`, a context manager
  that bounds an operation with `set_attribute(name, value)` calls recorded as
  the span completes.

`StructuredLogTracer` is the production tracer adapter; it logs the span name
and completion outcome as structured log lines. It only records attributes
whose name is in a fixed allow-list (`operation`, `outcome`, `failure_category`,
`representation`, `pagination`) and silently drops any other attribute, so
spans cannot leak request payloads, identifiers, or other sensitive operation
metadata into logs. `NoopTracer` is the default no-op adapter used when no
tracing backend is wired.

Composition roots that choose production tracing and metrics by
`EPISODIC_LOG_LEVEL` should use `configure_structured_observability(level)`. It
configures the femtologging backend and returns structured sinks when the level
admits INFO events, or no-op sinks at higher levels. Keep this selection in the
shared observability package rather than duplicating it in an adapter.

`episodic/operation_observation.py` supplies `OperationObservation`, the shared
helper for operation-level instrumentation: one span named from a fixed
vocabulary and one latency observation named `<span>.latency_ms`. The caller
supplies a bounded outcome through `succeeded(outcome)` or a stable failure
category through `failed(category)`; an exception no branch classified is
recorded as `unexpected_error` rather than read as a success. Optional
`span_attributes` add bounded values to the span alongside `operation`, while
`labels` carry the latency dimensions. An optional `classifier` maps an
escaping exception to a bounded failure category; returning `None` leaves it as
`unexpected_error`. Use it at an adapter boundary that has no richer
instrumentation of its own. The QA artefact store opens `qa_artefact.record`,
`qa_artefact.get`, `qa_artefact.list`, and `qa_artefact.supersede`, the CLI
opens `cli.qa_evaluations.list`, and pricing discovery opens
`pricing_discovery.fetch`, `pricing_discovery.discover`, and
`pricing_discovery.refresh_pass` through `PricingDiscoveryObservation`.
`PricingRefreshObserver` uses the same observation bundle to emit refresh
outcomes, pass health, last-success age, and staleness alarm logs. These
callers read their tracer, metrics sink, and monotonic clock from an injected
runtime and default to the no-op adapters, so instrumentation changes no
user-visible output.

`episodic/metrics_ports.py` retains the narrower `BoundedMetricsPort` and
`BoundedValueMetricsPort` protocols, whose `labels` parameters are typed as
`dict[str, str]`. They exist for the feature-specific ports
(`ChronoMetricsPort`, `CpuTaskExecutorMetricsPort`) that historically extended
them. New code should depend on the canonical `MetricsPort` unless extending
one of those existing feature ports.

### Chapter-marker and show-notes generation metrics

Both generators accept `runtime=`, an `ObservationRuntime` from
`episodic/operation_observation.py` that holds a `MetricsPort`, a
`MonotonicClockPort` and a `TracerPort`. `ShowNotesToolExecutor` passes its
runtime to the generator it constructs, and raises `ValueError` when given both
a runtime and a ready-made generator. The no-op metrics sink and tracer are the
defaults. Set the runtime's `metrics` to the process's
`PrometheusOrchestrationMetrics` instance to export these measurements from the
scrape endpoint. Each attempt opens one `chapter_markers.generate` or
`show_notes.generate` span on the injected tracer and closes it when the
attempt ends.

`ObservationRuntime` is scoped to services that observe operations through
`OperationObservation`; reuse it in new ones instead of declaring the three
collaborators separately, and leave feature runtimes that predate it as they
are.

`chapter_markers.generate.latency_ms` and `show_notes.generate.latency_ms`
measure each attempt from `LLMPort.generate` dispatch through parsing and
validation. The `outcome` label is `success` or `failed`. Failures also carry
`failure_category`, with `invalid_response` for validation rejections and
`unexpected_error` for other exceptional exits, including cancellation.

`observe_generation` in `episodic/generation/_validation_observation.py` wraps
each attempt for both generators. The generators only dispatch, parse and
raise. Each rejection cause has its own error type, which this module maps to
one event, logs as a warning, and counts under the same name with no labels.

- Malformed JSON increments `chapter_markers_response_invalid_json` or
  `show_notes_response_invalid_json`.
- Invalid object, list or field shape increments
  `chapter_markers_response_invalid_structure` or
  `show_notes_response_invalid_structure`.
- Invalid duration strings or non-increasing chapter starts increment
  `chapter_markers_response_invalid_timing` or
  `show_notes_response_invalid_timing`.
- Segment alignment and metadata failures increment
  `chapter_markers_alignment_validation_failed`. This includes locator
  conflicts and traversal depth exhaustion.

The Prometheus adapter exports each latency as the summary
`episodic_chapter_markers_generation_duration_seconds` or
`episodic_show_notes_generation_duration_seconds`, in seconds, with the
`outcome` and `failure_category` labels above. It exports each rejection event
as an unlabelled counter named `episodic_<event>_total`, for example
`episodic_show_notes_response_invalid_json_total`. A new rejection event needs
registering in the adapter, which ignores unknown names.

Adapters that satisfy `MetricsPort` also satisfy `BoundedMetricsPort` for
callers that construct their label dictionaries as concrete `dict` instances.
Tests should reuse `episodic.observability.NoopMetrics` and `PerfCounterClock`
(or the feature-specific noops, such as the private `_NoopChronoMetrics`) as
default test doubles for the boundary. For tracing, tests should reuse
`episodic.observability.RecordingTracer`, which records each started span as a
`RecordedSpan` (with its attributes, completion state and enclosing `parent`
span) for deterministic assertions.

Use `episodic.observability.operation_span(tracer, operation)` when a span only
needs an operation name and a bounded outcome. It starts the outcome as
`failed`, records `cancelled` when `asyncio.CancelledError` escapes, and leaves
the caller to record the outcome of a completed operation. Use
`episodic.operation_observation.OperationObservation` instead when the
operation also needs a latency metric.

Composition roots should use the feature-specific runtime bundles at adapter
boundaries: `OpenAICompatibleLLMRuntime` for the OpenAI-compatible LLM adapter
and `UnitOfWorkRuntime` for canonical storage. These frozen values keep related
collaborators together while retaining each feature's own defaults and
dependencies.

## Database migrations

Database migrations are managed with Alembic. The migration environment lives
under `alembic/`, and migration scripts are stored in `alembic/versions/`.
Schema changes must be expressed as migrations, and tests apply migrations
before executing database-backed scenarios.

Canonical and cost-accounting ORM models share `episodic.sqlalchemy_base.Base`.
Keep that module limited to the common SQLAlchemy declarative base so each
storage feature can import it without loading another feature's package. Domain
enums and feature-specific model declarations remain with their owning storage
modules. Alembic and schema tests use the combined `Base.metadata` registry.

### Creating a new migration

After modifying Object-Relational Mapping (ORM) models in either
`episodic/canonical/storage/` or `episodic/cost/storage/`, generate a migration
with Alembic's autogenerate feature:

```shell
DATABASE_URL=<database-url> alembic revision --autogenerate -m "description"
```

### Alembic database URL resolution

`alembic/env.py` delegates URL setup to `configure_database_url` in
`episodic.canonical.storage.alembic_helpers`. The helper gives `DATABASE_URL`
precedence over any existing `sqlalchemy.url` value in the Alembic
configuration. When `DATABASE_URL` is unset, a non-empty configured
`sqlalchemy.url` is retained as the fallback. Percent signs are doubled before
the URL is written to Alembic's `ConfigParser`, so percent-encoded credentials
round-trip correctly. If neither source provides a URL,
`configure_database_url` raises `ValueError`.

Migration files follow the naming convention
`YYYYMMDD_NNNNNN_short_description.py` (for example
`20260203_000001_create_canonical_schema.py`).

### Schema drift detection

The `make check-migrations` target detects drift between the ORM models and the
applied migration history. It starts an ephemeral Postgres via py-pglite,
applies all Alembic migrations, and uses
`alembic.autogenerate.compare_metadata()` to compare the migrated schema against
`Base.metadata`. If they differ, the check exits non-zero and reports the
discrepancies.

Run it locally before committing model changes:

```shell
make check-migrations
```

### Continuous integration enforcement

The Continuous Integration (CI) pipeline (`.github/workflows/ci.yml`) runs
`make check-migrations` on every push to `main` and on every pull request. A
pull request that modifies Object-Relational Mapping (ORM) models without an
accompanying Alembic migration will be blocked.

The CI job also sets two Cargo network overrides for builds that compile Rust
extensions. `CARGO_HTTP_MULTIPLEXING` is set to `"false"` so CI prefers network
reliability over HTTP/2 multiplexing on flaky runner networks.
`CARGO_NET_RETRY` is set to `"10"` based on empirical CI stability testing of
transient crates.io fetch failures. These settings are CI-specific and do not
change local development defaults.

### Developer workflow

1. Modify ORM models in their owning canonical or cost storage module.
2. Generate a migration: `alembic revision --autogenerate -m "description"`.
3. Run `make check-migrations` to verify the models and migrations are in sync.
4. Run `make test` to confirm existing tests still pass.
5. Commit both the model changes and the new migration together.

## Database testing with py-pglite

Tests that touch the database use py-pglite to run an in-process PostgreSQL
instance. The fixtures in `tests/conftest.py` implement the approach described
in `docs/testing-sqlalchemy-with-pytest-and-py-pglite.md`.

Key expectations:

- Node.js 18+ is required because py-pglite runs a WebAssembly-based Postgres
  runtime.
- Tests run against Postgres semantics, not SQLite.
- The shared fixture stack is fully asynchronous:
  - `_pglite_sqlalchemy_manager(work_dir, node_modules)` starts
    `SQLAlchemyAsyncPGliteManager` with the session-seeded module tree linked
    in, waits for the helper-managed engine to accept connections, and shuts
    the manager down after the test session.
  - `pglite_sqlalchemy_manager` is the public session-scoped manager fixture;
    `pglite_server_recycler` restarts it at interval boundaries and
    `serving_engine` obtains a serving engine from it.
  - `pglite_engine` yields the helper-managed `AsyncEngine`.
  - `migrated_engine` resets the shared py-pglite database's `public` schema
    and applies Alembic migrations to that engine for each database-backed
    test.
  - `session_factory` returns `async_sessionmaker[AsyncSession]` with
    `expire_on_commit=False`.
  - `pglite_session` yields a ready-to-use `AsyncSession`.
- Because `migrated_engine` drops and recreates the `public` schema before
  applying migrations, each database-backed test gets an isolated schema while
  the session-scoped `pglite_sqlalchemy_manager` process is shared for the
  pytest session.
- A session-scoped `pglite_node_environment` fixture owns the py-pglite work
  root, and a session-scoped `pglite_node_modules` fixture primes py-pglite's
  Node dependencies once for the session. The session manager retries startup
  up to three times with a fresh run directory before failing, because the
  external Node process can occasionally time out during startup on shared
  hosts.
- Most database-backed tests should use `session_factory` or `pglite_session`.
  Use `pglite_engine` only for lower-level engine assertions, and use
  `pglite_sqlalchemy_manager` only when a test genuinely needs direct manager
  access.
- `pglite_server_recycler` is session-scoped and restarts the shared py-pglite
  server every `EPISODIC_PGLITE_RECYCLE_INTERVAL` fixture setups (default 400).
  A non-integer or non-positive value raises `RuntimeError`. The recycler
  bounds WebAssembly heap growth from repeated schema resets.
- `pglite_engine` obtains its engine through
  `tests.fixtures.pglite_recycling.serving_engine`, which restarts a stopped or
  unresponsive server before waiting for readiness, so one crashed test cannot
  cascade into setup errors. The manager work directory links the session's
  seeded `node_modules`, so the shared server performs no `npm install`; the
  seed install retries `subprocess.SubprocessError`.
- `stage_pglite_server` in `tests/fixtures/pglite_runtime.py` installs the
  pinned server from `tests/fixtures/pglite_node` in place of the one py-pglite
  generates; see
  [the pinned PGlite server](testing-sqlalchemy-with-pytest-and-py-pglite.md#the-pinned-pglite-server).
- Keep direct driver tests narrowly scoped. Do not introduce a parallel
  `asyncpg` fixture stack or bespoke connection bootstrap unless py-pglite's
  async-driver compatibility has been verified for the current dependency set.
  In this repository, the helper-managed async SQLAlchemy engine is the source
  of truth; raw driver wiring is an implementation detail, not a public test
  pattern.
- Use `pytest.mark.asyncio` and `@pytest_asyncio.fixture` for asynchronous
  database tests. Synchronous Falcon API tests should use
  `canonical_api_client`, which is already wired to `SqlAlchemyUnitOfWork`
  backed by the shared `session_factory`.
- `make test` uses `PYTEST_XDIST_WORKERS=1` by default and does not load xdist
  in that mode. Override with `PYTEST_XDIST_WORKERS=<n> make test` when
  deliberately debugging worker-count behaviour; values above one add
  `pytest -n <n>`.
- The global pytest timeout is 180 seconds. Keep it high enough for
  function-scoped py-pglite startup and Alembic migration application under
  shared Continuous Integration (CI) or multi-agent host load, but investigate
  any individual database test that approaches the limit repeatedly.
- `EPISODIC_TEST_DB=sqlite` disables the py-pglite fixtures (tests that depend
  on them will be skipped).
- The opt-in real-PostgreSQL tests run only when `EPISODIC_TEST_POSTGRES_DSN`
  names a server. The DSN must select the psycopg async driver, and its base
  database must end in `_test`. Each fixture invocation creates its own
  uniquely named database and drops only that database at teardown, so the user
  needs `CREATE DATABASE` (and `DROP DATABASE`) permission. See
  `tests/canonical_storage/_postgres_claim_race_support.py` for the guard that
  enforces the `_test` suffix, and
  `docs/testing-sqlalchemy-with-pytest-and-py-pglite.md` for the full
  procedure. The concurrent source-intake transition property uses this fixture
  to run competing conditional updates in independent transactions, so it is
  opt-in through `EPISODIC_TEST_POSTGRES_DSN` and skips when that is unset. The
  default-run guard is
  `test_repeated_ingestion_job_transition_succeeds_only_once`, in the same
  module, which repeats the transition in separate units of work on py-pglite;
  it does not exercise concurrency. The same module races complete source
  attachments, also opt-in, and expects every attachment to persist while one
  advances the job. The HTTP idempotency properties in
  `tests/test_source_intake_history_properties.py` use the standard py-pglite
  fixtures to check replay, conflict and persisted resources across generated
  request histories for uploads, ingestion jobs and source attachments.
- If a non-SQLite backend is requested while py-pglite is unavailable, the
  fixtures raise a clear error instead of silently skipping tests.
- `make check-migrations` uses the same database technology, but a separate
  bootstrap path. `episodic/canonical/storage/migration_check.py` starts a plain
  `PGliteManager`, creates an async SQLAlchemy engine from
  `config.get_connection_string()`, applies Alembic migrations, and compares
  the migrated schema against `Base.metadata`.

## Canonical content persistence

Canonical content persistence follows the hexagonal architecture guidance:

- `episodic/canonical/ports.py` defines repository and unit-of-work interfaces.
- `episodic/canonical/storage/` implements SQLAlchemy adapters and keeps
  persistence concerns out of the domain layer.
- `episodic/canonical/services.py` orchestrates ingestion workflows using the
  ports.
- `CanonicalUnitOfWork.flush()` is available when dependent records must be
  persisted before creating related rows (for example, approval events that
  reference newly created episodes).

### Repository usage

Each repository provides `add()` to persist a domain entity and `get()` (or
`get_by_slug()`, `list_for_job()`, `list_for_episode()`) to retrieve persisted
entities. Repositories translate between frozen domain dataclasses and
SQLAlchemy ORM records via mapper functions in
`episodic/canonical/storage/mappers.py`. Access repositories through the
unit-of-work rather than constructing them directly:

```python
async with SqlAlchemyUnitOfWork(session_factory) as uow:
    await uow.series_profiles.add(profile)
    await uow.commit()

    fetched = await uow.series_profiles.get(profile.id)
```

Reference document, revision and binding repositories build their ordered
queries and pass them to `_RepositoryBase._list_paginated`. SQLAlchemy
repository adapters can share this helper with `_PageBounds`, which supports
unbounded queries through `limit=None`.

### Unit-of-work transaction semantics

The `SqlAlchemyUnitOfWork` manages transaction boundaries:

- `commit()` persists all pending changes to the database.
- `rollback()` discards all uncommitted changes within the current session.
- `flush()` writes pending changes to the database without committing, useful
  when dependent records require foreign-key references to exist within the
  same transaction.
- When the context manager exits with an unhandled exception, the unit of work
  rolls back automatically.
- When it exits cleanly, the unit of work does **not** commit. Pending writes
  are discarded, and the close emits a structured
  `canonical_unit_of_work.closed_with_uncommitted_changes` warning so the loss
  is visible rather than silent. Call `commit()` explicitly before leaving the
  context: the warning is a safety net, and it fires only after the changes are
  already unrecoverable.

Database-level constraints (unique slugs, foreign keys, and CHECK constraints
such as the weight bound on source documents) are enforced by Postgres and raise
`sqlalchemy.exc.IntegrityError` on violation.

### Architecture enforcement

Run the architecture checker directly when changing package boundaries:

```shell
make check-architecture
```

`make lint` runs this architecture gate before Ruff and Pylint. Hecate reads
`[tool.hecate]` from `pyproject.toml` and reports diagnostics as `ARCH001` with
the importer, imported module, and dependency direction.

The linting and formatting gates need Ruff 0.17.7 or later, which
`pyproject.toml` states as `required-version`. Select and suppress rules by
their current names; this Ruff reports the old names as errors.

The `logging_port` and `logging_backend` groups precede `external_libraries`,
so first-match prefix selection keeps `femtologging` restricted to the port.
The production policy tracks third-party imports with
`include_external_packages = true`; fixture tests assert the ordering to guard
against a broad prefix shadowing the logging rule.

Direct logger-method calls are also rejected by two checks. `LoggerHandle`
omits backend level methods, so `ty` reports a type error for direct calls. A
production-tree scanner rejects standard-library `logging` imports outside
`episodic.logging`, including aliased imports that a receiver-name pattern
would miss.

The enforced groups are:

- `logging_port`: the public `episodic.logging` seam used by every package.
- `logging_backend`: the `femtologging` implementation, which only
  `logging_port` may import.
- `external_libraries`: approved third-party libraries, tracked as import
  edges alongside the internal groups.
- `external_workers`: Celery and Kombu, restricted to the `composition_root`,
  `orchestration_tasks`, and `inbound_adapter` groups. The latter includes
  Falcon API modules and worker topology.
- `logging_internals`: private logger backend protocols and registry state
  (`episodic._logging_types`), dispatch helpers (`episodic._logging_dispatch`),
  the port-owned output formatter and structured-event serializer
  (`episodic._logging_format`), the opaque handle implementation
  (`episodic._logging_handle`), and the level-wrapper factory
  (`episodic._logging_wrappers`) used by the port. This group has no dependency
  on the femtologging backend.
- `request_correlation`: the public request-correlation facade, outbound client
  factories, and private correlation modules; it may depend on
  `request_correlation_backend`, external libraries and workers, domain ports,
  and the logging port for the bounded metrics-sink warning.
- `request_correlation_backend`: the `falcon_correlate` dependency, which only
  the `request_correlation` group may import.
- `domain_ports`: canonical domain types, canonical ports
  (`episodic.canonical.generation_graph_ports`, `generation_routing` and
  `generation_claim` among them), ingestion ports, canonical constraint names,
  LLM ports, and the cost domain. The cost modules belong here because each
  states a domain rule or a port rather than an adapter:
  `episodic.cost.primitives` holds the value types, `episodic.cost.ports` the
  ledger and usage contracts, `episodic.cost.engine` the pricing arithmetic,
  `episodic.cost.pricing_snapshot` and its `_hash`, `_payload`, `_ports`, and
  `_values` siblings the snapshot identity, payload codec, and integrity rules,
  and `episodic.json_canonicalization` the shared canonical encoding those
  hashes depend on. Pricing discovery also keeps its domain rules there:
  `pricing_discovery_ports`, `pricing_selection`, `pricing_amounts`, and the
  `sla4oai_document`, `sla4oai_parsing`, `sla4oai_pricing`, `sla4oai_refusals`,
  `sla4oai_reference`, `sla4oai_terms`, and `uri_policy` modules.
  `episodic.cost.recorder_types` holds the recorder value objects and ports and
  belongs to the `application` group beside `episodic.cost.recorder`.
  `discovering_catalogue`, `pricing_discovery`, `pricing_discovery_observation`,
  `pricing_refresh_state`, `pricing_refresh_ledger`,
  `pricing_refresh_archival`, `pricing_refresher`, and `recorder` are in
  `application`; `pricing_catalogue` (including `http_fetcher`,
  `evaluator_bindings`, `_decoding`, `_origins`, `_errors`, and `_document`) and
  `storage` are in `outbound_adapter`; and `episodic.api.pricing_runtime` is in
  `composition_root`. `tests/test_production_hecate_cost_config.py` is the
  regression guard: it asserts each of those modules is still grouped as
  intended, that the `domain_ports` group may depend only on itself and
  `logging_port`, that it is matched before `outbound_adapter`, and that every
  cost module — adapters and the catalogue included — keeps its intended group.
  Keep the production cost-config expectation map in step with those
  registrations.
- `application`: canonical services, profile/template workflows,
  reference-document workflows, generation services, and the QA evaluator
  runtimes (`episodic.qa.chrono` with its LangGraph adapters), which adapt
  third-party parsers and therefore may depend on `external_libraries`.
- `inbound_adapter`: Falcon API modules (`episodic.api`) and the worker
  topology seam (`episodic.worker.topology`).
- `outbound_adapter`: SQLAlchemy storage, canonical ingestion adapters, and
  OpenAI-compatible LLM adapters, including `episodic.llm.openai_adapter`, the
  `episodic.llm.openai_api` helper package, and `episodic.llm.openai_client`.
- `orchestration_nodes`: `episodic.orchestration._graph_nodes`,
  `episodic.orchestration._graph_protocols`,
  `episodic.orchestration._graph_state`,
  `episodic.orchestration._content_graph_nodes`,
  `episodic.orchestration._content_graph_state`,
  `episodic.orchestration._usage`, and `episodic.orchestration._metrics`, which
  defines the bounded stage, token-direction, and tool-outcome label
  vocabularies shared by both orchestration paths and the Prometheus adapter.
  This group may depend on the `orchestration_checkpoint` DTO group and
  `domain_ports`, and must be ordered before the broader `orchestration` group.
- `orchestration_checkpoint`: `episodic.orchestration._dto`,
  `episodic.orchestration._action_result_dto`,
  `episodic.orchestration._result_dto`,
  `episodic.orchestration._checkpoint_payload`,
  `episodic.orchestration._checkpoint_dto`, and
  `episodic.orchestration._payload_dto`, the provider-neutral checkpoint
  payload DTO and serialization modules.
- `orchestration`: LangGraph builders, planning orchestration, tool execution
  policy, `episodic.orchestration.content_generation` (the content-generation
  graph runner), and `episodic.orchestration.langgraph_costs`, which records
  provider costs for the direct generation path. This broad group excludes the
  dedicated node group and may depend on `orchestration_nodes` because graph
  builders and the public facade assemble and expose those nodes.
- `orchestration_tasks`: Celery task entrypoints.
- `composition_root`: modules that wire concrete adapters, currently
  `episodic.api.runtime`, `episodic.worker.runtime`, and
  `episodic.worker.config`.

`include_external_packages = true` makes Hecate classify third-party import
edges. The groups are ordered by first matching prefix: keep `logging_port` and
`logging_backend` before the broad `external_libraries` group so the latter
cannot silently permit direct femtologging imports. `logging_internals` has a
self-only policy and keeps private logging types out of the backend boundary.
Keep `external_workers` before `external_libraries` so Celery and Kombu retain
their narrower allowed groups. The `domain_ports`, `orchestration_checkpoint`,
`orchestration_nodes`, and `orchestration_tasks` groups must not allow the
broad external group. `orchestration_tasks` receives only the worker-specific
external group. Keep `composition_root`, `orchestration_nodes`, and
`orchestration_tasks` before their broader episodic prefixes. When adding a new
port or adapter, update `[tool.hecate]` in `pyproject.toml` in the same change
as the package.

`episodic.worker.workloads.WorkloadClass` is the canonical worker workload
contract that task modules may import without pulling in the Celery app or
runtime wiring. `episodic.worker.topology.WorkloadClass` remains an explicit
compatibility alias only. Worker runtime modules own concrete Celery
configuration.

Add or adjust fixture coverage in `tests/fixtures/architecture/` and run:

```shell
uv run pytest -q tests/test_architecture_enforcement.py \
  tests/steps/test_architecture_enforcement_steps.py
```

Port contract coverage lives in `tests/test_port_contracts.py`. Future
behavioural tests that exercise real `LLMPort` inference paths should use Vidai
Mock; structural conformance tests do not need an inference server.

For orchestration boundary fixtures, model the violating importer under the
same prefix Hecate will classify in production. Use
`orchestration/_graph_nodes.py` for node-only checks, `worker/tasks.py` for
Celery task checks, and `orchestration/_checkpoint_payload.py` for checkpoint
payload checks. Snapshot JSON diagnostics only after normalizing workspace
paths.

### Targeted type checking

`make typecheck` checks the configured project paths with the pinned `ty`
version. `TY_VERSION` selects that version; `make typecheck-path` checks one
explicit fixture or module using `TY_CHECK_PATH`:

```shell
make typecheck-path TY_CHECK_PATH=tests/fixtures/typecheck/logging_handle_direct_call.py
```

`TY_CHECK_PATH` is required. If it is empty, the target exits with status 2
before invoking `ty`; negative fixtures stay outside the regular
`make typecheck` scope and can be checked in isolation.

### TEI payload compression

Canonical TEI payload storage now supports transparent Zstandard compression
for large XML values:

- `tei_headers.raw_xml_zstd` stores compressed header XML.
- `episodes.tei_xml_zstd` stores compressed episode XML.
- `tei_headers.raw_xml` and `episodes.tei_xml` remain the backward-compatible
  legacy text columns for older rows and small payloads.

Compression is applied in repository write paths when the UTF-8 payload size is
at least 1024 bytes and only when compression reduces size. Repository read
paths always return plain `str` values to domain callers by decoding compressed
payloads automatically.

## Series profile and episode template APIs

Series profile and episode template workflows are implemented as a driving
adapter (`episodic/api/app.py` and `episodic/api/routes.py`) over domain
services in `episodic/canonical/profile_templates/`.

### Endpoints

- `POST /v1/series-profiles`
- `GET /v1/series-profiles`
- `GET /v1/series-profiles/{profile_id}`
- `PATCH /v1/series-profiles/{profile_id}`
- `GET /v1/series-profiles/{profile_id}/history`
- `GET /v1/series-profiles/{profile_id}/brief`
- `GET /v1/series-profiles/{profile_id}/resolved-bindings`
- `POST /v1/episode-templates`
- `GET /v1/episode-templates`
- `GET /v1/episode-templates/{template_id}`
- `PATCH /v1/episode-templates/{template_id}`
- `GET /v1/episode-templates/{template_id}/history`

### Optimistic locking and history

- Updates require `expected_revision`.
- If `expected_revision` does not match the latest persisted revision, the API
  returns `409 Conflict`.
- History is append-only and immutable:
  - `series_profile_history` stores profile snapshots per revision.
  - `episode_template_history` stores template snapshots per revision.

The typed profile and template services construct a private `_VersionedUpdate`
for each update. It carries the target, audit metadata, and entity-specific
repository and history operations used by the shared optimistic update helper.

### Structured brief payloads

`GET /v1/series-profiles/{profile_id}/brief` returns a stable payload
containing:

- `series_profile`: profile metadata, configuration, persisted `guardrails`,
  and current revision.
- `episode_templates`: one template when `template_id` is provided, or all
  templates for the series profile when omitted.
- `reference_documents`: reusable reference bindings resolved for the selected
  series profile and template context.

The brief endpoint accepts optional query parameters:

- `template_id`: restricts the template section to one episode template.
- `episode_id`: applies `effective_from_episode_id` precedence to
  series-profile bindings before the `reference_documents` payload is
  serialized. Omitting it preserves the legacy behaviour of returning all
  matching bindings.

`GET /v1/series-profiles/{profile_id}/resolved-bindings` returns the resolved
binding set directly. It requires `episode_id`, accepts optional `template_id`,
and responds with `items`, where each item includes serialized `binding`,
`document`, and `revision` payloads.

### Reusable reference-document APIs

Reusable reference-document workflows are implemented as Falcon resources in:

- `episodic/api/resources/reference_documents.py`
- `episodic/api/resources/reference_bindings.py`

Route wiring lives in `episodic/api/routes.py`, and service orchestration is
implemented in `episodic/canonical/reference_documents/services.py`.

See also:
[`docs/reference-binding-resolution.md`](reference-binding-resolution.md) for
the episode-aware resolver, provenance snapshot APIs, and endpoint-specific
binding-resolution behaviour.

Supported endpoints:

- `POST /v1/series-profiles/{profile_id}/reference-documents`
- `GET /v1/series-profiles/{profile_id}/reference-documents`
- `GET /v1/series-profiles/{profile_id}/reference-documents/{document_id}`
- `PATCH /v1/series-profiles/{profile_id}/reference-documents/{document_id}`
- `POST /v1/series-profiles/{profile_id}/reference-documents/{document_id}/revisions`
- `GET /v1/series-profiles/{profile_id}/reference-documents/{document_id}/revisions`
- `GET /v1/reference-document-revisions/{revision_id}`
- `POST /v1/reference-bindings`
- `GET /v1/reference-bindings`
- `GET /v1/reference-bindings/{binding_id}`

Implementation notes:

- Mutable `ReferenceDocument` updates use optimistic locking via
  `expected_lock_version`. Conflicts return `409 Conflict`.
- List endpoints for documents, revisions, and bindings use a shared pagination
  contract (`limit`, `offset`) with default `limit=20`, max `limit=100`, and
  default `offset=0`.
- Series alignment is enforced in service-layer ownership checks for host and
  guest documents. Cross-series access is treated as `404 Not Found` for
  profile-scoped routes.
- Inbound adapters map typed reusable-reference service errors to Falcon HTTP
  errors through `episodic/api/errors.py`, so callers receive the shared REST
  error envelope instead of Falcon's default `{title, description}` body.

### API error and request logging

Shared Falcon envelope construction and serialization live in
`episodic/api/error_envelopes.py`; `episodic/api/errors.py` maps domain
exceptions onto that contract.

For an unmapped domain exception, each API error mapper returns the generic
HTTP 500 error with detached diagnostic metadata attached privately to the
Falcon error. The shared Falcon error serializer emits that diagnostic through
`ApiDependencies.unmapped_error_emitter`; `create_app` binds the production
`episodic.logging` port there when no callback is injected. Query handlers and
REST resource methods do not receive the logging port or emit logs. Keeping
emission in the serializer gives every route the same explicit HTTP error
boundary and leaves expected mapped outcomes side-effect free.

The diagnostic contains detached `exc_info` with a synthetic redacted exception
and no live traceback. Sanitized source-frame metadata records the filename,
function, and line without retaining frames or locals. The profile-template
mapper records the exception type, known error code, and UUID entity ID;
unrecognized code or identifier values are redacted. The reference mapper
records its context and exception type; the source-intake mapper records only
the exception type. Original exception messages and chained causes are omitted
because they may contain credentials. The serializer returns a generic client
message for unmapped HTTP 500 errors. Expected mapped 400, 404, and 409
outcomes produce no error log. Request-level logging and correlation are
implemented for the HTTP boundary; see
[Request correlation](#request-correlation) and
[ADR-035](adrs/adr-0035-request-correlation-propagation.md). See the
[API logging](episodic-podcast-generation-system-design.md#api-logging) section
of the system design for the boundary.

The reference-document resource module keeps its fixed diagnostic context in a
private mapper helper shared by its routes. The mapper attaches the diagnostic
to the generic error; the shared serializer owns emission for every resource.

### Internal service-module decomposition

The binding and brief services use focused private submodules of at most 150
lines. The underscore prefix marks an implementation detail. Production code
outside the owning package imports through the public façade or package
exports. Integration and behavioural tests use the same entry points. Focused
unit tests may import a private helper directly to exercise its own contract,
without adding test-only public exports. The canonical façade boundary tests
check production imports, record the unit-test exceptions, limit those
exceptions to fixtures that cannot reach the database, and enforce the module
size limit.

**`reference_documents/bindings`**

- `bindings.py` re-exports creation and binding queries, including paged
  queries.
- `_binding_creation.py` coordinates validation and persistence.
- `_binding_factory.py` constructs bindings and translates domain validation
  errors into service errors.
- `_binding_payload.py` parses incoming identifiers and target kinds into the
  shared `_ParsedBindingIds` type in `types.py`.
- `_binding_validation.py` checks target shape, existence, and ownership.
- `_binding_effective_episode.py` checks whether the selected target accepts
  an effective-from episode and verifies episode ownership.
- `_binding_queries.py` retrieves and lists bindings.

These helpers are scoped to reference binding services.

**`profile_templates/brief`**

- `brief.py` exports `build_series_brief`.
- `_brief_loaders.py` handles repository reads, batch loading, and episode
  membership checks.
- `_brief_serializers.py` shapes brief payloads and performs no ownership
  checks, so it stays a pure data-shaping layer.
- `_brief_ownership.py` checks that each reference document belongs to the
  requested series profile before its binding is serialized.
- `_brief_reference_documents.py` coordinates episode-aware and unfiltered
  reference resolution, sharing the batch-loading path for unresolved bindings.

These helpers are scoped to structured brief assembly.

### Reusable reference-document repositories

The canonical unit of work now exposes reusable reference repositories
independent of ingestion-job scope:

- `reference_documents`
- `reference_document_revisions`
- `reference_bindings`

These repositories are implemented in
`episodic/canonical/storage/reference_repositories.py` and enforce these
invariants:

- A binding targets exactly one context kind (`series_profile`,
  `episode_template`, or `ingestion_job`).
- `effective_from_episode_id` is only valid for `series_profile` bindings.
- Host and guest profiles are represented through
  `ReferenceDocumentKind.HOST_PROFILE` and
  `ReferenceDocumentKind.GUEST_PROFILE`.

For profile/template brief assembly, `build_series_brief(...)` resolves
reference bindings from the selected profile and template contexts and emits
serialized `reference_documents` payload entries with pinned revision metadata.
When an episode context is present, the same resolution algorithm is exposed
through `ResolvedBindingsResource` and reused by ingestion to snapshot the
resolved reference revisions into provenance `source_documents`.

### Source-intake idempotency and errors

Roadmap item `4.3.1` implements the source-intake `POST` contract for
idempotent uploads, ingestion jobs, and source attachments. Each side-effecting
request in the slice accepts `Idempotency-Key`; the server scopes the key by
the authenticated principal from `AuthorizationResult`, route, and request-body
hash. A repeated request with the same key and same canonical body replays the
stored response. A repeated request with the same key and a different canonical
body returns `409 Conflict`.

The request hash for `POST /v1/ingestion-jobs/{job_id}/sources` covers the
ingestion job that the URL names as well as the canonical body.
`attach_source_body_hash` in `episodic/api/source_idempotency.py` builds it, so
one key and body sent to two jobs conflicts instead of replaying the first
job's response. When a new route names its target in the URL, include that
target in its hash in the same way.

When source-intake work is cancelled, the server attempts to mark its acquired
record failed; when that release succeeds, the same key and body can acquire
the claim again immediately. The route opts in with
`fail_on_cancellation=True`. Source-intake commands have no natural-key
deduplication, so a retry can create a duplicate upload, ingestion job or
source attachment; those rows are independently addressable and recovered by
the operational cleanup paths described below. Routes whose repeated write
would be unsafe keep the default, so cancellation does not release the claim;
an ordinary work failure still releases it, so such a route must tolerate a
retry after either outcome.

Claim-release persistence and observability live in
`episodic/api/idempotency_release.py`; the idempotency adapter in
`episodic/api/source_idempotency.py` delegates to that unit.
`IdempotencyPolicy` in `episodic/api/source_idempotency.py` carries only the
`fail_on_cancellation` opt-in (default false). Each source-intake `POST` route
holds an `IntakeRouteTelemetry` from `episodic/api/source_intake_telemetry.py`.
`episodic/api/routes.py` builds one from the metrics and tracer in
`ApiDependencies` for the ingestion-job and source routes; `UploadsResource`
builds its own from the same sinks in its `UploadResourceConfig`. Its
`idempotency_context` method returns the `IdempotencyContext` for one request:
it opts in to release on cancellation, and supplies the tracer and a
`ClaimReleaseObserver` for the route operation. `run_idempotent` groups the
policy and recorder into an `IdempotentExecution`. Every claim release
increments `source_intake_idempotency_release_total` and emits
`source_intake_idempotency_claim_released` with `operation`, `record_id`,
`reason` (`cancelled` or `failed`) and `transition=in_flight_to_released`;
neither the idempotency key, body nor principal is logged or labelled. A failed
release write increments the same counter with `reason="release_failed"` and
logs `source_intake_idempotency_claim_release_failed` at `ERROR` with
`outcome=release_failed` and `error_type` (the exception class only), then
propagates the original work error. Exception messages and tracebacks are never
logged because they may chain request data. An idempotency completion error
after successful acquired work can also leave the claim in flight; a retry then
returns `409 idempotency_in_progress` until expiry or operator recovery. Routes
that inject no recorder still observe releases through an inert default
recorder with operation `unknown`; injected recorders add the route operation
and metrics labels.

An injected recorder also counts how each request's claim was answered, in
`source_intake_idempotency_outcomes_total` with `operation` and `outcome`
labels. A request refused with `409` also emits
`source_intake_idempotency_claim_refused` at `WARNING` with `operation`,
`record_id` and `outcome` (`conflict` or `in_flight`). A conflict does not say
whether the key was reused for another job or was stored before keys were bound
to jobs, because the stored hash cannot show which. `complete_failed`, which
ADR 015 also lists, is not recorded yet.

`require_ingestion_job_owner` in `episodic/api/source_intake_support.py` treats
a job outside the authenticated principal as not found, so ownership failures
do not reveal that a job exists.

The following error codes are reserved for the source-intake implementation:

| Error code                 | HTTP status | Meaning                                                       |
| -------------------------- | ----------- | ------------------------------------------------------------- |
| `idempotency_conflict`     | 409         | Same key, different request-body hash.                        |
| `idempotency_in_progress`  | 409         | Same key and body while the first request is still in flight. |
| `upload_not_found`         | 404         | Referenced `upload_id` does not exist.                        |
| `upload_not_ready`         | 409         | Referenced `upload_id` is not yet in `ready` state.           |
| `upload_hash_mismatch`     | 400         | Server-computed SHA-256 differs from the client declaration.  |
| `upload_size_mismatch`     | 400         | Server-observed byte count differs from the declared size.    |
| `unsupported_content_type` | 415         | Declared content type is outside the allowlist.               |
| `payload_too_large`        | 413         | Streamed body exceeds the configured cap.                     |
| `source_payload_invalid`   | 422         | Source-attachment payload fails discriminator validation.     |
| `ingestion_job_not_found`  | 404         | Referenced ingestion job does not exist.                      |
| `series_profile_not_found` | 404         | Referenced series profile does not exist.                     |

_Table 4: Reserved source-intake API error codes._

Source-intake observability follows
[ADR 015](adrs/adr-0015-upload-and-idempotency-ports.md). Implement the metrics
through the shared `MetricsPort` boundary and keep labels bounded: route,
outcome, content-type family, operation, error code, error class, upload state,
intake state, and target kind are allowed. Never use upload ids, idempotency
keys, object-store keys, filenames, Uniform Resource Identifiers (URIs),
document hashes, or principal ids as metric labels.

Required metrics are:

- `source_intake_upload_requests_total`
- `source_intake_upload_duration_seconds`
- `source_intake_upload_bytes`
- `source_intake_upload_errors_total`
- `source_intake_object_store_operations_total`
- `source_intake_object_store_operation_duration_seconds`
- `source_intake_idempotency_outcomes_total` (labels: operation, outcome)
- `source_intake_idempotency_release_total` (labels: operation, reason;
  reason includes `cancelled`, `failed`, and `release_failed`)
- `source_intake_orphan_uploads_total`
- `source_intake_stuck_idempotency_records_total`
- `source_intake_stream_errors_total`

Trace these service and adapter boundaries with the span names from ADR 015:
upload registration, object-store `put`/`open`/`delete`, idempotency `acquire`/
`complete`, ingestion-job creation, and source attachment. Span attributes must
use the same bounded vocabulary as metrics.

The source-intake HTTP adapter opens `source_intake.idempotency.request` before
acquiring the claim and closes it after replay, rejection, or work and its
completion or failure transaction. SQLAlchemy nests
`source_intake.idempotency.insert_in_flight` under
`source_intake.idempotency.acquire` when it tries a new claim.
`source_intake.upload.register` covers upload validation and nests
`source_intake.upload.commit_pending`, `source_intake.object_store.put`, and
`source_intake.upload.commit_ready` around the three persistence phases. These
spans carry fixed `operation` and `outcome` attributes. The object-store `open`
and `delete`, idempotency `complete`, ingestion-job creation, and source
attachment spans listed above are not yet implemented.

`UploadObserver` in `episodic/canonical/source_intake_upload_observation.py`
holds the logs, metrics and most span outcomes for `register_upload`, which
opens the spans and sets the `ready` outcome of
`source_intake.upload.commit_ready` itself. Add upload telemetry there, and
keep the phase helpers in `source_intake_uploads.py` to persistence.

These spans go through the shared `TracerPort` that the composition root
supplies, so they reach the structured span logs. Collector export and
cross-service trace propagation belong to the observability roadmap, not to
source intake. Tests inject the shared `RecordingTracer` through the API and
unit-of-work dependencies.

Use log levels consistently:

- `INFO` for successful upload registration, idempotency replay, ingestion-job
  creation, source attachment, ready-for-generation transitions, and release of
  an acquired claim after failure or opted-in cancellation.
- `WARN` for client-correctable validation failures, idempotency conflicts,
  in-flight duplicate requests, hash or size mismatches, and recovery sweeps
  that find orphan uploads or stale idempotency records.
- `ERROR` for object-store failures, database transaction failures, accepted
  request stream failures, failed claim releases that can leave a record in
  flight, and idempotency completion failures that may make a committed side
  effect non-replayable.

Production alerting must page when upload errors exceed 5 percent of requests
over 15 minutes after excluding expected client rejections, when object-store
operation failures exceed 1 percent over 10 minutes, when any object-store
permission error occurs, when recovery finds pending or failed uploads older
than one hour, or when in-flight idempotency records are older than 15 minutes.
Emit warning alerts for high-volume `payload_too_large` or
`unsupported_content_type` responses so integrators can correct clients before
they become incidents.

Until the automated purge worker lands, operators can recover stale upload and
idempotency state manually. Stale `uploads` rows in `pending` or `failed` state
identify blobs that can be deleted through the configured object-store adapter.
Expired idempotency rows can be purged with a bounded SQL delete against
`idempotency_records.expires_at`. Retries after a cancellation or ordinary
failure delivered beyond a committed command can leave duplicate completed
uploads, ingestion jobs, or source attachments. Those rows are independently
addressable; delete the surplus row with a bounded SQL delete against `uploads`,
`ingestion_jobs` or `ingestion_job_sources`, delete any object-store blob
through the adapter, and keep the newest attempt as authoritative.

### Source-intake storage runtime

The SQLAlchemy source-intake adapters take their ambient dependencies from an
injectable provider bundle rather than reaching for module-level globals. The
bundle is the frozen dataclass `SourceIntakeStorageRuntime` in
`episodic.canonical.storage.source_intake_repository_runtime`, and it carries
five providers:

- `clock` returns the current timestamp used for idempotency records.
- `uuid_factory` returns identifiers for newly created rows.
- `metrics` is the `MetricsPort` implementation the adapters report through.
- `monotonic_clock` is the `MonotonicClockPort` used for latency measurement.
- `tracer` is the `TracerPort` used for idempotency spans.

Callers resolve the bundle through `source_intake_storage_runtime(runtime)`. A
supplied runtime is returned unchanged, so an explicit bundle always wins. When
`runtime` is `None`, the function constructs one from production defaults: UTC
time via `datetime.now(datetime.UTC)`, identifiers via `uuid.uuid4()`,
`NoopMetrics`, `PerfCounterClock`, and `NoopTracer`. The optional `metrics`,
`monotonic_clock`, and `tracer` keyword arguments override those defaults. The
unit of work forwards these ports from its `UnitOfWorkRuntime` to the
repositories.

Tests inject deterministic providers instead of patching module state. The
source-intake repository tests build a `SourceIntakeStorageRuntime` with a fixed
`clock`, a fixed `uuid_factory`, and test doubles for the observability ports,
then assert on the exact persisted timestamps and identifiers.

### Prompt scaffolding for generators

Use the canonical prompt helpers to build deterministic generation scaffolds
from structured briefs:

- `build_series_brief_prompt(...)` in `episodic.canonical` loads a structured
  brief and returns a rendered prompt payload.
- `build_series_guardrail_prompt(...)` in `episodic.canonical` loads the same
  structured brief and renders persisted profile/template `guardrails` into a
  provider-neutral system prompt.
- `episodic.canonical.prompts` exposes:
  - `build_series_brief_template(...)` to construct a Python 3.14 template
    string (`t"..."`) representation.
  - `build_series_guardrail_template(...)` to construct the persisted
    guardrail scaffold from the same brief payload.
  - `render_template(...)` to render prompt text while preserving static and
    interpolation metadata for audit trails.
  - `render_series_brief_prompt(...)` as the standard convenience renderer for
    brief payloads.
  - `render_series_guardrail_prompt(...)` as the standard convenience renderer
    for guardrail/system prompt payloads.

The renderer accepts an optional interpolation escape callback, so adapters can
apply policy-specific sanitization (for example, XML/HTML escaping) without
changing canonical prompt assembly rules.

## Quality-assurance evaluators

Pedante and Chrono are implemented in the `episodic/qa/` package.

### Pedante package structure

- `episodic/qa/pedante/` contains `PedanteEvaluator`, typed request/result
  objects, and strict response parsing for evaluator output.
- `episodic/qa/langgraph.py` contains the in-process LangGraph path for the
  Pedante evaluate-and-route flow.

### Chrono package structure

- `episodic/qa/chrono.py` contains `ChronoRuntimeEstimator`, typed
  request/result objects, estimator metadata, the deterministic local
  spoken-runtime heuristic, and `ChronoMetricsPort`. `ChronoMetricsPort`
  extends the shared `BoundedMetricsPort` in `episodic/metrics_ports.py`. The
  clock boundary reuses `MonotonicClockPort` from `episodic/observability/`
  rather than declaring a parallel hierarchy. The module delegates TEI P5
  parsing and spoken-text extraction to `tei-rapporteur`; it must not add a
  separate XML parser or local TEI traversal path. `ChronoEvaluationRequest`
  rejects blank payloads and payloads longer than `MAX_SCRIPT_TEI_XML_CHARS`
  (2,000,000 characters) at construction, before parsing; see
  [ADR 006](adrs/adr-0006-chrono-spoken-text-semantics.md).
- `episodic/qa/chrono_langgraph.py` contains the in-process LangGraph seam for
  running Chrono as a QA graph node without attaching Large Language Model
  (LLM) usage metadata.
- `tests/test_chrono.py` covers the request-size boundary and payload
  redaction; `tests/test_chrono_failures.py` covers failure logs and bounded
  error metrics; `tests/test_chrono_langgraph.py` asserts that failure logs
  omit evaluator exception text.

### Pedante maintainer rules

- Treat `PedanteEvaluationRequest.script_tei_xml` as the canonical script input
  and keep TEI P5 as the authoring-loop data spine.
- Use JSON only as a prompt-facing or transport-facing projection of that
  TEI-backed content, not as a second canonical document model.
- Keep Pedante dependent on evaluator contracts and LLM ports only. LangGraph
  state should hold evaluator metadata and results, not the sole canonical copy
  of editorial data.

### Chrono maintainer rules

- Keep Chrono local and deterministic. The domain module must not import
  Falcon, SQLAlchemy, Celery, Vidai Mock, HTTP adapters, or LLM ports. Its
  first heuristic receives spoken prose from `tei-rapporteur`, counts simple
  word tokens, estimates duration at 150 words per minute, and rounds up to
  whole seconds.
- Preserve Chrono metadata whenever results cross an orchestration boundary:
  estimator name, estimator version, input character count, spoken word count,
  and words-per-minute setting are the comparison baseline for later
  implementations.
- Wire Chrono operational metrics through `ChronoMetricsPort` and measure
  latency through the shared `MonotonicClockPort` from
  `episodic.observability`. Keep labels bounded to outcome and error class, and
  record estimator latency without including script text or other
  high-cardinality payload data. Keep the deterministic spoken-runtime
  calculation free of logging, metrics, and wall-clock reads; those side
  effects belong at the estimator orchestration boundary.
- Keep Chrono's numeric duration arithmetic in small pure helpers. The
  `_compute_estimated_seconds(...)` helper carries Python Enhancement Proposal
  (PEP) 316 contracts verified by CrossHair. Run `make crosshair` after
  changing the word-count, words-per-minute, or ceiling-rounding policy. Kani
  and Verus are Rust verification tools and are not applicable to this Python
  module.
- Treat `MAX_SCRIPT_TEI_XML_CHARS` (2,000,000) as the public input-size bound.
  `ChronoEvaluationRequest.__post_init__` rejects oversized payloads with
  `ValueError` before parsing; the bound is checked before stripping. Change
  the bound only through an ADR change, and link
  [ADR 006](adrs/adr-0006-chrono-spoken-text-semantics.md).
- Chrono failure logs must record only `input_character_count`, `error_type`,
  and boolean context. Use `classify_chrono_error` for every failure label; it
  maps exception families to `value_error`, `type_error`, `timeout_error`,
  `key_error`, `os_error`, `runtime_error`, or `unexpected_error`. Unexpected
  estimator failures also record the `chrono.runtime_estimator.evaluations`
  counter and `chrono.runtime_estimator.latency_ms` observation with the same
  bounded category; the default no-op sink emits nothing. Validation failures
  log at WARNING and graph failures at ERROR; neither may attach parser or
  evaluator exception text or raw TEI fragments.
- The pinned `tei-rapporteur` parser emits DEBUG Rust `tracing` events carrying
  input-derived fields. Episodic installs no Rust tracing subscriber; a
  deployment that adds one must route or redact those events. See
  [ADR 006](adrs/adr-0006-chrono-spoken-text-semantics.md) and the
  [Chrono ExecPlan](execplans/2-2-6-chrono-runtime-estimator.md).

### QA artefact persistence

Durable QA records live in the canonical package, not in `episodic/qa/`,
because the recording module knows both the evaluator result and the canonical
episode. See
[ADR 026: QA artefact persistence contract](adrs/adr-0026-qa-artefact-persistence-contract.md).

- `episodic/canonical/qa_artefacts.py` defines `QaEvaluationSummary`,
  `QaEvaluation`, `QaFinding`, the `QaEvaluator`, `QaComplianceStatus`, and
  `QaFindingSeverity` enums, the payload size bounds, and the construction-time
  validation.
- `episodic/canonical/qa_artefact_ports.py` defines `QaEvaluationListRequest`
  and the `QaArtefactRepository` protocol.
- `episodic/canonical/qa_artefact_validation.py` holds the construction-time
  invariant checks.
- `episodic/canonical/qa_artefact_errors.py` defines the errors a reader raises
  when a stored row cannot be interpreted.
- `episodic/canonical/qa_artefact_recording.py` projects Chrono results and
  evaluator failures onto artefacts, and holds the shared target, summary
  draft, and idempotency-key types. It raises `ValueError` when a result
  exceeds a stored bound; it never truncates.
- `episodic/canonical/qa_artefact_pedante.py` projects Pedante results onto
  artefacts. It is the only projection that contributes findings, so it owns
  the field-by-field finding mapping.
- `episodic/canonical/qa_artefact_compliance.py` holds the compliance policy,
  the single predicate that maps Pedante findings onto a verdict.
- `episodic/canonical/qa_artefact_service.py` is the application service that
  records and reads evaluations through the unit of work.
- `episodic/canonical/storage/` holds the SQLAlchemy models, the mappers, and
  the repository adapter.

Maintainer rules:

- `artefact_schema_version` versions the payload shape: `evaluator_metadata`,
  `QaFinding.details`, and the vocabulary of `QaFinding.code`. Adding an
  optional key does not bump it; changing a key's meaning, removing a key, or
  changing the code vocabulary does. A mapper carries the stored value through
  and never substitutes the module default. `summary_from_record` raises
  `UnsupportedQaArtefactSchemaError` when the stored version is newer than
  `QA_ARTEFACT_SCHEMA_VERSION`, and both API resources turn that into a `422`
  envelope with code `qa_artefact_schema_unsupported`; the detail resource
  applies the episode ownership check first, so an unreadable row owned
  elsewhere is still a `404`. `evaluation_from_record` resolves the summary
  before it maps any finding, because the version check must decide the outcome
  first: a finding that a newer release widened past this release's bounds
  would otherwise raise `ValueError` and surface as a `500`.
- `compliance_policy_version` versions the decision rule that produced
  `compliance_status` and `QaFinding.is_blocking`. Changing the blocking
  support-level set, or any evaluator's outcome-to-status mapping, obliges a
  bump and leaves historical rows as statements about the older policy.
- Stored rows are never rewritten by a version bump. The single exception is an
  `errored` artefact, which a later successful recording under the same
  idempotency key supersedes in place, keeping its identifier.
- Do not store `LLMUsage` on an artefact. Correlate to the cost ledger through
  `generation_run_id` plus `evaluator_metadata["provider_response_id"]`.
- Quantize `rubric_score` to four decimal places with `ROUND_HALF_EVEN` on
  construction, and serialize it as a JSON number; the API cannot serialize a
  `decimal.Decimal`.
- No evaluator populates `rubric_score` yet, and `errored` has no production
  producer in this slice. Both are reachable through the recording functions
  and are covered by tests that construct them directly.
- Pass the target to a projection as one `QaEvaluationTarget`, never as its
  component fields. Every projection needs the same episode, content hash,
  instant, optional run id, and UUID factory, so the bundle keeps a new target
  field a one-place change. `qa_idempotency_key` likewise takes
  `QaIdempotencyKeyInputs`: exactly the five fields that compose the key.
- Extending the `qa_evaluator` enum is a two-deploy operation, because
  PostgreSQL cannot add an enum value and use it in the same transaction. Add
  the value in a migration, then use it in a later release.
- The storage adapter opens one `qa_artefact.<operation>` span and emits one
  `<operation>.latency_ms` observation per call through `OperationObservation`.
  Outcomes are bounded (`recorded`, `replayed`, `superseded`, `success`,
  `not_found`) and failures carry a stable category (`integrity_violation`,
  `conflict_without_row`, `database_error`, `unsupported_schema`,
  `supersede_failed`); no identifier, summary, or finding text reaches a span
  or a metric. `QaArtefactStorageRuntime` carries the tracer and monotonic
  clock, and the unit of work forwards both from `UnitOfWorkRuntime`. Tests
  drive the adapter with `RecordingTracer`, `RecordingMetrics`, and `StepClock`.

### Testing the evaluator

- Unit tests live in `tests/test_pedante.py`.
- LangGraph seam tests live in `tests/test_pedante_langgraph.py`.
- Behavioural coverage lives in `tests/features/pedante.feature` and
  `tests/steps/test_pedante_steps.py`.
- Pedante behavioural tests use Vidai Mock. When configuring custom templates,
  `response_template` paths are resolved relative to the template root. For
  example, use `pedante/response.json.j2`, not
  `templates/pedante/response.json.j2`.
- Chrono unit tests live in `tests/test_chrono.py`; failure-path and
  observability tests live in `tests/test_chrono_failures.py` with shared fakes
  in `tests/chrono_test_support.py`. Its property tests live in
  `tests/test_chrono_properties.py`, its graph seam tests live in
  `tests/test_chrono_langgraph.py`, and its behavioural scenario lives in
  `tests/features/chrono.feature` with steps in
  `tests/steps/test_chrono_steps.py`.
- Chrono contract tests live in `tests/test_chrono_contracts.py`. They pin the
  public estimator behaviour backed by `_compute_estimated_seconds(...)` so the
  CrossHair gate has property-test coverage beside symbolic verification. The
  same module includes the `pytest.mark.crosshair` subprocess gate for
  `crosshair check --analysis_kind=PEP316 episodic/qa/chrono.py
  episodic/canonical/qa_artefact_validation.py`,
  which is the only place CI checks those contracts because CI runs pytest
  without `make crosshair`.
- Chrono behavioural tests do not launch Vidai Mock because Chrono has no
  inference-service boundary in roadmap item `2.2.6`.
- QA artefact tests are split by concern: `tests/test_qa_artefact_domain.py`
  for construction and bounds, `tests/test_qa_artefact_recording.py` and
  `tests/test_qa_artefact_recording_non_pedante.py` for the projections,
  `tests/test_qa_artefact_recording_properties.py` for the generative
  statements, `tests/test_qa_artefact_rubric_score.py` for the four-decimal
  contract, `tests/test_qa_artefact_idempotency_key.py` for the key,
  `tests/test_qa_artefact_service.py` for the recording and query services,
  `tests/test_qa_artefact_ports.py` for the persistence request value,
  `tests/test_qa_artefact_serializers.py` and `tests/test_qa_artefact_api.py`
  for the HTTP representation, `tests/test_qa_artefact_api_schema_version.py`
  for the unsupported-version response, and
  `tests/test_qa_artefact_observability.py` for the route spans and metrics.
  The PGlite-backed adapter suites live in `tests/canonical_storage/`:
  `test_qa_artefacts.py` for the store's own contracts,
  `test_qa_artefact_constraints.py` for the database constraints,
  `test_qa_artefact_ordering.py` and `test_qa_artefact_properties.py` for the
  ordering and count invariants, `test_qa_artefact_replay.py` for replay and
  supersession, `test_qa_artefact_failure_handling.py` for failed recordings,
  `test_qa_artefact_storage_observability.py` for the store's spans, outcomes,
  and latency observations, and `test_qa_artefact_migration.py` for the
  migration round trip. The behavioural scenario lives in
  `tests/features/qa_artefact_retrieval.feature` with steps in
  `tests/steps/test_qa_artefact_retrieval_steps.py`.
- Snapshot output that carries incidental identifiers passes through
  `tests.snapshot_redaction.redact_snapshot_uuids` so the `ambrleaks` gate does
  not treat a fixture UUID as a leak. The QA artefact serializers and the CLI
  renderers both use it; the structural contract is still pinned by row order,
  status, counts, and timestamps.

## Command-line interface

The `episodic` console script is a REST client of the HTTP API, not a second
database client. See
[ADR 027: CLI client boundary](adrs/adr-0027-cli-client-boundary.md).

### Package layout

- `episodic/cli/entrypoint.py` defines `main`; it is the only module that
  writes to standard output or chooses an exit status.
- `episodic/cli/app.py` builds the `cyclopts.App`, declares the global options,
  and owns the `CliApplication` launcher.
- `episodic/cli/qa.py` declares the `qa evaluations list` command.
- `episodic/cli/client.py` holds the `httpx` client and the resolved
  `ClientOptions`.
- `episodic/cli/base_url.py` validates the resolved API base URL while the
  global options resolve, so a malformed URL is a usage error rather than a
  traceback from the transport.
- `episodic/cli/responses.py` translates a completed response into a page
  payload or the matching `CliError`.
- `episodic/cli/errors.py` holds `CliError` and its exit-coded subclasses, so
  the decoder and the command modules name them without importing the client.
- `episodic/cli/rendering.py` holds the pure table and JSON renderers.
- `episodic/cli/__init__.py` re-exports `main` and nothing else.

### CLI maintainer rules

- The CLI may import its own modules, `domain_ports`, and the
  `external_libraries` group that holds its `httpx` transport and `cyclopts`
  parser. The Hecate group `cli` enforces this, so an import of `episodic.api`
  or a canonical service fails `make check-architecture`.
- Keep renderers pure functions from a parsed payload to a string. They must
  not print, exit, or read the environment; that is what makes them
  snapshottable.
- Declare a command as a typed function and register it on the application.
  `cyclopts` resolves annotations at registration time, so a type used only in
  an annotation still needs a runtime import; `episodic/cli/qa.py` imports
  `uuid` at runtime for exactly this reason.
- Pass explicit `choices=` for enum-valued options, built from the wire values,
  so help output shows `non_compliant` rather than the kebab-cased member name.
- Translate every failure into a `CliError` subclass with the documented exit
  code; nothing may escape `main` as a traceback. Validate configuration while
  the global options resolve, because `httpx` raises `InvalidURL` outside the
  `HTTPError` hierarchy and a schemeless URL raises plain `ValueError`.
- The top-level noun structure is provisional until roadmap item `4.6.1` adds
  a second command group.
- `main` accepts a `CliSinks` keyword and forwards it through `build_app` into
  `CliRuntime`. `CliSinks` groups the tracer, metrics sink, monotonic clock,
  and log flush so the entry point's parameter list stays bounded as sinks are
  added. When `sinks` is unset, `main` builds production sinks from
  `EPISODIC_LOG_LEVEL`. At the default `WARNING` level, the no-op adapters
  apply, so instrumentation changes no output or exit code. At `INFO`, `DEBUG`,
  or `TRACE`, records go to standard error. `QaApiClient.list_evaluations`
  opens one `cli.qa_evaluations.list` span with a bounded outcome (`success`,
  `api_error`, `rate_limited`, `transport_failure`, `invalid_url`) and emits
  its latency; tests inject `CliSinks` built from `RecordingTracer`,
  `RecordingMetrics`, and `StepClock` through `main`.

### Adding a command

1. Declare a typed function whose parameters are the command's options, with
   NumPy-style docstrings.
2. Register it on the `qa` sub-application in `episodic/cli/qa.py`.
3. Return a rendered string from a pure renderer, or a structured value the
   entry point can render.
4. Cover it with a unit test that stubs `httpx` with `httpx.MockTransport`, and
   a behavioural scenario that runs the real Falcon application in process.

### Testing the CLI

- `tests/test_qa_cli.py` covers rendering and request shaping;
  `tests/test_qa_cli_errors.py` covers exit codes and base-URL validation;
  `tests/test_qa_cli_credentials.py` covers token redaction;
  `tests/test_qa_cli_observability.py` covers the client span and its bounded
  outcomes.
- `tests/qa_cli_fixtures.py` holds the canned payloads and the stubbed
  transport. The `clean_environment` fixture lives in `tests/conftest.py`, and
  the CLI test modules apply it with `pytest.mark.usefixtures`.
- `tests/features/qa_cli_retrieval.feature`, `tests/steps/test_qa_cli_steps.py`,
  and `tests/steps/qa_cli_support.py` drive the genuine command against the
  genuine Falcon application. The harness bridges `httpx.MockTransport` to the
  ASGI app and runs the synchronous command in a worker thread on the
  scenario's event loop.
- `tests/__snapshots__/test_qa_cli.ambr` pins the table, JSON envelope, empty
  page, and query-parameter contract.

## Content generation services

Content-enrichment services that sit on the generation side of the authoring
loop live in `episodic/generation/`. This package is separate from
`episodic/qa/`: it creates or enriches content, whereas QA modules score or
critique draft output.

### Show-notes generation

- `episodic/generation/show_notes.py` defines the `ShowNotesGenerator` and is
  the import path for `ShowNotesEntry`, `ShowNotesResult`,
  `ShowNotesGeneratorConfig`, and the `enrich_tei_with_show_notes(...)` helper.
  The data contracts live in `show_notes_models.py`, response parsing in
  `show_notes_parsing.py`, and TEI enrichment in `show_notes_enrichment.py`;
  import them from `show_notes`.
- `ShowNotesEntry` is an immutable dataclass with constructor-time
  validation:

  Table: `ShowNotesEntry` fields.

  | Field         | Type          | Constraints                                                                         |
  | ------------- | ------------- | ----------------------------------------------------------------------------------- |
  | `topic`       | `str`         | Non-empty; whitespace-only values raise `ValueError`                                |
  | `summary`     | `str`         | Non-empty; whitespace-only values raise `ValueError`                                |
  | `timestamp`   | `str or None` | Optional; when present must match ISO 8601 duration pattern (for example, `"PT5M"`) |
  | `tei_locator` | `str or None` | Optional; blank strings are normalized to `None` at construction                    |

- `ShowNotesResult` is an immutable dataclass:

  Table: `ShowNotesResult` fields.

  | Field                  | Type                         | Notes                                                             |
  | ---------------------- | ---------------------------- | ----------------------------------------------------------------- |
  | `entries`              | `tuple[ShowNotesEntry, ...]` | Ordered sequence of parsed show-notes entries                     |
  | `usage`                | `LLMUsage`                   | Normalized token-usage counters from the provider response        |
  | `model`                | `str`                        | Model identifier echoed from the provider response (default `""`) |
  | `provider_response_id` | `str`                        | Provider-assigned response identifier (default `""`)              |
  | `finish_reason`        | `str or None`                | Provider finish reason, for example `"stop"` (default `None`)     |

- `ShowNotesGeneratorConfig` is a dataclass:

  Table: `ShowNotesGeneratorConfig` fields.

  | Field                | Type                          | Notes                                                                                                    |
  | -------------------- | ----------------------------- | -------------------------------------------------------------------------------------------------------- |
  | `model`              | `str`                         | Model identifier to pass in the LLM request                                                              |
  | `provider_operation` | `LLMProviderOperation or str` | Defaults to `LLMProviderOperation.CHAT_COMPLETIONS`                                                      |
  | `token_budget`       | `LLMTokenBudget or None`      | Optional token-budget constraints forwarded to `LLMPort`                                                 |
  | `system_prompt`      | `str`                         | System instruction sent alongside the user prompt; defaults to the built-in show-notes extraction prompt |

Standalone usage pattern:

```python
import asyncio
from episodic.generation import (
    ShowNotesGenerator,
    ShowNotesGeneratorConfig,
    ShowNotesResponseFormatError,
    enrich_tei_with_show_notes,
)
from episodic.llm.ports import LLMTokenBudget

config = ShowNotesGeneratorConfig(
    model="gpt-4o-mini",
    token_budget=LLMTokenBudget(
        max_input_tokens=4096,
        max_output_tokens=1024,
        max_total_tokens=5120,
    ),
)


async def enrich(llm_port, script_tei_xml: str) -> str:
    generator = ShowNotesGenerator(llm=llm_port, config=config)
    try:
        result = await generator.generate(script_tei_xml)
    except ShowNotesResponseFormatError as exc:
        # handle malformed LLM response
        raise
    return enrich_tei_with_show_notes(script_tei_xml, result)
```

- `ShowNotesGenerator` depends only on `LLMPort` and the normalized LLM
  request/response contract. Keep it free of HTTP, Falcon, Celery, and
  LangGraph dependencies.
- `ShowNotesGenerator.build_prompt(...)` accepts a TEI script payload and an
  optional `template_structure` mapping. `generate(...)` sends that prompt
  through `LLMPort` and strictly parses JSON output into typed entries.
- `enrich_tei_with_show_notes(...)` inserts a `<div type="notes">` element
  into the TEI body using the representation defined by
  [`adr-0004-show-notes-tei-representation.md`](adrs/adr-0004-show-notes-tei-representation.md):
  `<list>` contains one `<item>` per note, `<label>` carries the topic, the
  summary is inline text, `@n` stores an optional timestamp, and `@corresp`
  stores an optional source locator.
- `ShowNotesResponseFormatError` is a `ValueError` subclass raised by
  `ShowNotesGenerator` whenever the LLM response cannot be parsed into a valid
  `ShowNotesResult`. Callers should catch this exception to handle malformed or
  unexpected LLM output gracefully. It is raised when the response text is not
  valid JSON; when the top-level JSON object does not contain an `entries`
  list; when an entry in `entries` is not a JSON object; when a required field (
  `topic` or `summary`) is absent, empty, or not a string; when an optional
  field (`timestamp` or `tei_locator`) is present but is not a string or null;
  and when a `timestamp` value does not match the ISO 8601 duration format.
- `ChapterMarkersGenerator` follows the same boundary in
  `episodic/generation/chapter_markers.py`. It depends only on `LLMPort` and
  accepts a TEI script plus optional `segment_structure` metadata describing
  segment starts and identifiers.
- `ChapterMarker` carries a title, required `start` time, optional summary,
  optional `end`, optional `duration`, and optional `tei_locator`. Start, end,
  and duration values must be non-negative integer-only ISO 8601-style
  `PT#H#M#S` durations. Days and fractional units are not accepted. A
  `ChapterMarkersResult` rejects duplicate or descending starts, and
  `ChapterMarkersGenerator.generate(...)` rejects outputs that do not align to
  explicit starts and locators in supplied `segment_structure` metadata.
- `enrich_tei_with_chapter_markers(...)` inserts a
  `<div type="chapters">` element into the TEI body using the representation
  defined by
  [`adr-0008-chapter-marker-tei-representation.md`](adrs/adr-0008-chapter-marker-tei-representation.md).
  The `<list>` contains one `<item>` per chapter, `<label>` carries the title,
  `@n` stores the required start time, and `@corresp` stores an optional source
  locator. Optional DTO `end` and `duration` values are validated but not
  emitted into TEI until the TEI tooling exposes supported attributes.
- `ChapterMarkersResponseFormatError` is a `ValueError` subclass raised when
  the LLM response is not valid JSON, when the top-level object does not
  contain a `chapters` list, when a chapter entry is not an object, when
  required fields are absent or blank, when optional fields are not strings or
  null, or when timing values fail validation.

Standalone chapter-marker usage pattern:

```python
from episodic.generation import (
    ChapterMarkersGenerator,
    ChapterMarkersGeneratorConfig,
    ChapterMarkersResponseFormatError,
    enrich_tei_with_chapter_markers,
)
from episodic.llm.ports import LLMTokenBudget

chapter_config = ChapterMarkersGeneratorConfig(
    model="gpt-4o-mini",
    token_budget=LLMTokenBudget(
        max_input_tokens=4096,
        max_output_tokens=1024,
        max_total_tokens=5120,
    ),
)


async def enrich_with_chapters(llm_port, script_tei_xml: str) -> str:
    generator = ChapterMarkersGenerator(llm=llm_port, config=chapter_config)
    try:
        result = await generator.generate(
            script_tei_xml,
            segment_structure={
                "segments": [
                    {"id": "seg-intro", "title": "Introduction", "start": "PT0S"},
                    {"id": "seg-main", "title": "Main", "start": "PT5M30S"},
                ]
            },
        )
    except ChapterMarkersResponseFormatError:
        # handle malformed LLM response
        raise
    return enrich_tei_with_chapter_markers(script_tei_xml, result)
```

- `GuestBiosGenerator` follows the same boundary rules. It depends only on
  `LLMPort`, resolved reference-document projections, and canonical TEI XML.
  Keep reference-document retrieval outside the generator itself unless using
  the application helper `generate_guest_bios_from_reference_bindings(...)`,
  which composes around a `CanonicalUnitOfWork` and the existing binding
  resolver.
- `project_guest_bio_sources(...)` filters resolved bindings to
  `ReferenceDocumentKind.GUEST_PROFILE`. Do not broaden this function to use
  host profiles, style guides, or research briefs; those documents may
  influence other generation steps, but they are not biography subjects.
- `enrich_tei_with_guest_bios(...)` inserts one canonical
  `<div type="guest-bios">` block into the TEI body. Each `<item>` contains a
  `<label>` with the guest display name, inline biography text, and `@corresp`
  pointing at the pinned reference-document revision. The representation is
  defined by
  [`adr-0010-guest-bios-tei-representation.md`](adrs/adr-0010-guest-bios-tei-representation.md).
- `GuestBiosResponseFormatError` is raised when the provider response is not a
  JSON object with a `guests` list, when required fields are missing or blank,
  when a revision identifier is unknown, or when the response duplicates a
  source revision. Treat this as malformed model output and surface it without
  silently dropping guests.

### Testing published examples

`tests/documented_examples.py` loads the runnable examples from user-facing
documents, for integration tests and behavioural scenarios alike.
`load_users_guide_examples()` returns the users' guide's examples by identifier;
`load_tested_examples()` accepts any other document's text. Use them instead
of extracting a fence in the test.

Loading fails on an unmarked or unterminated example, and on a missing,
duplicate or detached marker. The users' guide has 21 unmarked examples that
predate the loader, listed in the module by content digest, so replacing one
also fails. To add or change an example, mark it and test it. When marking one
of the 21, delete its digest.

### Testing content generation services

- Unit coverage for show notes lives in `tests/test_show_notes.py`.
- Behavioural coverage lives in `tests/features/show_notes.feature` and
  `tests/steps/test_show_notes_steps.py`.
- Unit and property coverage for chapter markers lives in
  `tests/test_chapter_markers.py`.
- Behavioural coverage lives in `tests/features/chapter_markers.feature` and
  `tests/steps/test_chapter_markers_steps.py`.
- Unit and property coverage for guest biographies lives in
  `tests/test_guest_bios.py`, `tests/test_guest_bios_properties.py`, and
  `tests/test_guest_bios_executor.py`.
- Guest-bio behavioural coverage lives in
  `tests/features/guest_bios.feature` and
  `tests/steps/test_guest_bios_steps.py`.
- The behavioural scenarios use Vidai Mock in the same style as Pedante. When
  writing provider fixtures, keep the prompt assertions structural and the
  response template minimal so prompt wording can evolve without making the
  scenario brittle. Guest-bio scenarios should assert that pinned guest profile
  content reaches the provider request and that the enriched TEI contains the
  canonical `guest-bios` block.

## Structured generation orchestration

Roadmap item `2.4.1` introduces a dedicated orchestration package in
`episodic/orchestration/`.

### Package structure

- `episodic/orchestration/_dto.py` contains public request/config DTOs and
  compatibility re-exports.
- `episodic/orchestration/_payload_dto.py` contains provider-neutral planner,
  plan, and action-result payload DTOs.
- `episodic/orchestration/_checkpoint_dto.py` and
  `episodic/orchestration/_checkpoint_payload.py` contain checkpoint state DTOs
  and JSON payload serialization helpers.
- `episodic/orchestration/_protocols.py` contains the planner, executor,
  checkpoint, and resume ports that keep graph policy independent of storage,
  queue, and provider adapters.
- `episodic/orchestration/generation.py` implements and exports
  `StructuredGenerationPlanner`, `StructuredPlanningOrchestrator`, and the
  orchestration result builder. It also re-exports the orchestration ports and
  checkpoint DTOs.
- `episodic/orchestration/_show_notes_executor.py` contains the concrete
  `ShowNotesToolExecutor` implementation.
- `episodic/orchestration/_guest_bios_executor.py` contains the concrete
  `GuestBiosToolExecutor` implementation. It resolves the request's
  `series_profile_id`, optional `episode_id`, and optional `template_id`
  through the configured binding resolver before invoking the generation helper.
- `episodic/orchestration/_graph_nodes.py` contains node functions that depend
  on orchestration ports and DTOs only.
- `episodic/orchestration/langgraph_costs.py` records provider costs for the
  direct graph execution path.
- `episodic/orchestration/_graph_builder.py` wires nodes, callbacks, and cost
  recording into the compiled graph.
- `episodic/orchestration/langgraph.py` is the public graph facade for
  `plan -> execute -> finish` and the checkpointing path that pauses after
  planning.
- `episodic/orchestration/checkpoints.py` contains the in-memory checkpoint
  adapter used by fast tests.
- `episodic/canonical/storage/workflow_checkpoints.py` contains the SQLAlchemy
  adapter for durable checkpoint persistence.

`build_generation_orchestration_graph(...)` accepts an optional
`finish_callback: Callable[[GenerationOrchestrationResult], None]` for
observability and test event recording. The hook fires only on the direct
`plan -> execute -> finish` path, after finish-node aggregation has produced
the domain result and before the graph returns. It is not invoked on the
checkpoint suspend path. Callback exceptions are logged without replacing the
already computed graph result. The graph does not serialize concurrent
invocations of a shared callback; callbacks that mutate shared state must
provide their own synchronization.

`GenerationGraphExtensions.metrics` optionally supplies a bounded metrics port
for checkpoint payload validation failures during suspension. A rejected
payload increments `workflow_checkpoint.payload_validation_failures` with
`operation=suspend` and `reason=invalid_payload`. Workflow and action
identifiers may appear in rejection logs, but are not metric labels.

`GenerationGraphState` is part of the public orchestration API for callers that
invoke the LangGraph graph directly. Treat it as the framework state carrier
for graph nodes rather than as a domain DTO exposed through hooks.

`resume_generation_orchestration(...)` is the public API for completing a
checkpointed run. Pass the same `CheckpointPort` used by the suspend path, a
`TaskResumePort` that returns the externally completed action result, and a
`ResumeWorkflowCommand` naming the checkpoint. The helper reloads the persisted
planner result, combines it with the resumed action result, marks the
checkpoint resumed, and returns the final `GenerationOrchestrationResult`. It
raises `ValueError` for unknown checkpoints and `TypeError` for malformed
stored planner-result payloads.

### Checkpoint atomicity and observability

Durable checkpoint suspend uses `CheckpointPort.save_or_reuse(...)` as the
atomic idempotency boundary. Callers do not perform a pre-save lookup. They
construct a fresh `WorkflowCheckpoint`, call `save_or_reuse(...)`, and treat
the returned checkpoint identifier as authoritative. The SQLAlchemy adapter
inserts inside a nested savepoint and relies on the `idempotency_key`
uniqueness constraint for first-write-wins convergence. Concurrent suspend
attempts for the same workflow step therefore either persist the first
checkpoint or reuse the checkpoint that already owns the idempotency key.

`mark_resumed(...)` participates in the caller's unit of work. A committed unit
of work records the checkpoint as `resumed`; a rolled-back unit leaves the
checkpoint `suspended`, so the recovery path is non-destructive. Any retry
after a resume-side partial failure depends on the concrete `TaskResumePort`
adapter treating duplicate resume commands idempotently.

Checkpoint storage metrics use the shared `MetricsPort` contract from
`episodic.observability` and must keep labels bounded. The SQLAlchemy adapter
emits:

- `workflow_checkpoint.payload_validation_failures` when a SQL row cannot be
  mapped to a checkpoint DTO because its payload is invalid, with `operation`
  set to `load`, `persist`, or `resume` and `reason=invalid_payload`. Rejection
  logs may include workflow and action identifiers; these are not metric labels.

- `workflow_checkpoint.save_or_reuse.operations` with `outcome` values
  `persisted`, `reused`, or `recovery_failure`.
- `workflow_checkpoint.save_or_reuse.idempotency_conflicts` with `outcome` set
  to `conflict`.
- `workflow_checkpoint.save_or_reuse.latency_ms` with the same `outcome` labels
  as the save operation counter.
- `workflow_checkpoint.mark_resumed.operations` and
  `workflow_checkpoint.mark_resumed.latency_ms` with `outcome` values `marked`
  or `unknown_checkpoint`.
- `workflow_checkpoint.recovery_failures` with `operation=save_or_reuse` and
  `reason=conflict_missing_checkpoint`.

Production alerting should page on any non-zero
`workflow_checkpoint.recovery_failures{reason="conflict_missing_checkpoint"}`
event, because it means duplicate-key convergence failed after the database
reported an idempotency conflict. Trend
`workflow_checkpoint.save_or_reuse.idempotency_conflicts` and save latency for
load and retry pressure, but do not label checkpoint metrics with workflow ids,
checkpoint ids, or idempotency keys.

### Generation-run domain ports

User-facing generation runs live in the canonical domain, separate from the
LangGraph workflow checkpoint mechanism. The core entities are `GenerationRun`,
`GenerationEvent`, and `Checkpoint` in `episodic.canonical.domain`. The
composite `GenerationRunPort` and its run-repository and event-log sub-ports
live in `episodic.canonical.generation_run_ports`, while the checkpoint,
lease-reclamation, and usage-replay sub-ports live in their own modules
(`generation_checkpoint_ports`, `generation_run_lease_ports`, and
`generation_run_usage_replay_ports`), mixed into the composite.

The port surface is intentionally split:

- `GenerationRunRepository` creates, fetches, lists, and updates run state.
  `list_runs(episode_id, *, filters=NO_RUN_FILTERS, limit=50, offset=0)` and
  `count_runs(episode_id, *, filters=NO_RUN_FILTERS)` take a frozen
  `RunFilters` carrying optional `actor` and `status` fields; `NO_RUN_FILTERS`
  applies neither, while `count_runs` applies the same predicates without
  pagination. The two reads are not a shared snapshot, so a concurrent status
  change can make a page and its total disagree at the boundary.
  `get_run_by_idempotency_key(principal_id, key)` resolves durable reuse before
  creation policy runs. Filtering happens in storage.
  `GenerationRunStatusUpdate.expected_status` makes an update conditional: the
  SQL adapter checks it while holding the row lock, the in-memory adapter
  checks it under its mutex, and a mismatch raises `RunStatusConflict`.
  Scheduling uses it to record a launch failure only while the run is still
  pending.
- `validate_page_bounds(limit, offset)` in `episodic.canonical.pagination`
  raises `ValueError` for a negative bound. Paginated storage and checkpoint
  adapters call it before querying, so the refusal is identical everywhere and
  callers may match on its message.
- `GenerationEventLog` appends events and allocates per-run `EventSeq` values
  inside the adapter.
- `event_page_minimum_sequence` owns the shared cursor, limit, and offset
  invariant for every `GenerationEventLog` adapter. Keep transport parsing in
  the inbound adapter and invoke this helper only after values become domain
  types.
- `GenerationRunEventStore` composes the run repository and event log for
  durable generation-run storage, and remains the narrower seam for callers
  that need only run-plus-event persistence. `SqlAlchemyGenerationRunStore`
  implements it; `GenerationRunStorageRuntime` supplies the adapter's clock and
  UUID providers, with production defaults and deterministic injection
  available to tests. `CanonicalUnitOfWork.generation_runs` no longer exposes
  this port — see `GenerationRunPort` below.
- The event-log methods live in `InMemoryGenerationRunEventLogMixin`
  (`episodic/canonical/adapters/generation_run_event_log.py`) and
  `SqlAlchemyGenerationRunEventLogMixin`
  (`episodic/canonical/storage/generation_run_event_log.py`); the in-memory and
  SQL stores inherit them rather than declaring the methods themselves.
- `GenerationCheckpointPort`, declared in
  `episodic.canonical.generation_checkpoint_ports`, creates checkpoints, reads
  them back, and records reviewer responses through the
  `Checkpoint.respond(...)` domain transition. `get_checkpoint` returns `None`
  for an unknown identifier, whereas `list_checkpoints` raises `RunNotFound`
  for an unknown run and returns that run's checkpoints in `(created_at, id)`
  order, oldest first. The listing takes an optional `status` filter plus
  `limit`/`offset` paging, and rejects a negative bound with `ValueError`. Both
  reads run inside the adapter's `no_autoflush` boundary described under
  [Read purity and explicit flushing](#read-purity-and-explicit-flushing), so a
  caller may read while holding unflushed work.
- `GenerationRunLeaseReclamationPort` declares `fail_expired_leases`, which
  fails runs abandoned by a worker holding an expired execution lease. It is
  the only sub-port that reads two tables: a run is eligible only when no
  checkpoint is still in `created`, so a run suspended awaiting human review is
  never reclaimed out from under its reviewer. `RunRecoveryService` is its only
  production caller; it selects candidates with `FOR UPDATE SKIP LOCKED` and
  treats a locked candidate as not mine. `fail_expired_leases` takes an optional
  `run_ids` allow-list, defaulting to `None`; the recovery service supplies
  the identifiers it observed as reclaimable so the guard, report, and terminal
  writes share one candidate set. See
  [Generation-run execution deadline and recovery sweep](#generation-run-execution-deadline-and-recovery-sweep).
- `GenerationRunUsageReplayPort` declares `replay_suspended_usage(run_id)`,
  which replays and retires a run's suspended spooled usage inside the caller's
  open transaction. It is declared on the composite `GenerationRunPort` because
  the replay appends `draft.generated` under the run's row lock, so it is
  neither the narrow repository nor the event log alone. Both terminal writers
  call it through `replay_transaction_usage` inside their terminal transaction
  (the failure writer after `_failure_authority` returns a token); the SQL
  adapter forwards to the store, and the in-memory reference adapter implements
  the explicit no-spool behaviour by requiring a mutable run and returning
  zero. A store lacking the method raises rather than being read as a zero-row
  replay. See
  [Generation-run execution deadline and recovery sweep](#generation-run-execution-deadline-and-recovery-sweep).
- Generation-run write resources read bodies through
  `episodic.api.request_body.read_bounded_json`, which caps buffering at the 16
  KiB request ceiling before JSON parsing. Episode ownership is one application
  policy in `episodic.generation.episode_run_access`; the collection page comes
  from `episode_run_queries.list_episode_runs`, creation and scheduling from
  `episode_run_commands.EpisodeRunCommandService`, and the ingestion
  scope-collision check from `ingestion_run_creation.persist_ingestion_run`.
  These raise application errors that the Falcon resource maps to its shared
  envelopes, so the resource keeps no ownership or scheduling policy. The
  server-owned creation marker has a typed `GenerationScope` view in
  `episodic.generation.run_scope`; its configuration encoding is private, and
  it carries the accepted-input fingerprint used for durable reuse.
- `episodic.api.resources.request_fields` holds the shared optional-field
  checks. `FieldRule` names the expected type, message, and constraint for one
  field; `present_field` returns `None` for an absent key and raises the
  field's validation error when a present value has the wrong type. A present
  `null` is not treated as absent. Parsers declare only the rules they need.
- `GenerationRunPort` composes the five sub-ports for callers that need the
  complete surface. `CanonicalUnitOfWork.generation_runs` exposes this port, and
  `SqlAlchemyUnitOfWork` binds a `SqlAlchemyGenerationRunPortAdapter` to its
  session, so callers use the same unit of work and own its commit or rollback.

`SqlAlchemyGenerationRunPortAdapter` holds a `SqlAlchemyGenerationRunStore` and
a `SqlAlchemyReviewCheckpointStore` and delegates to each explicitly, rather
than mixing both into one class.

Use `InMemoryGenerationRunStore` from
`episodic.canonical.adapters.generation_runs` as the reference adapter in fast
tests. It implements first-write-wins idempotency for run creation and uses a
per-run `asyncio.Lock` so concurrent event appends produce gap-free sequence
numbers.

Naming matters: `episodic.canonical.domain.Checkpoint` is the user-facing human
review checkpoint attached to a generation run. It is not the same as
`episodic.orchestration.WorkflowCheckpoint`, which stores internal LangGraph
suspend/resume state through `CheckpointPort`. Do not convert between the two
implicitly; bridge logic belongs in the later orchestration and REST work.

Migrations lead the code. `SqlAlchemyReviewCheckpointStore` writes
`review_checkpoints`, which exists only once revision `20261020_000014` has
been applied, so a deployment that ships the new code before running
`alembic upgrade head` fails at its first checkpoint write. Apply migrations
first; the application does not apply them itself.

#### Generation-run REST composition

The delivered REST surface has three inbound resources:

- `episodic/api/resources/episode_generation_runs.py` owns
  `GET` and `POST /v1/episodes/{episode_id}/generation-runs`.
- `episodic/api/resources/generation_runs.py` owns initial creation from a
  ready ingestion job and re-exports the polling resources.
- `episodic/api/resources/generation_run_checkpoints.py` owns
  `POST /v1/generation-runs/{run_id}/checkpoint`.

Framework-free policy lives under `episodic/generation/`:

- `run_creation.py` derives the durable key, validates durable reuse against
  every accepted input, checks fresh eligibility, and persists the pending run.
  Episode ownership is checked first in the same unit of work, before durable
  reuse or launcher availability, so a caller without access cannot distinguish
  those states. Durable reuse is then resolved before eligibility, so a retry
  keeps its pinned source after the episode pointer moves. The server-owned
  creation scope is a typed `GenerationScope` field on the run; the SQL mapper
  owns its encoding into the configuration column, and
  `episodic/api/generation_serializers.py` emits the domain configuration
  directly.
- `ingestion_run_creation.py` persists runs created from an ingestion job and
  rejects a key that resolves to a regeneration-scope run. A stored run written
  before typed scopes has no fingerprint, so an identical retry is recognized
  by comparing the canonical JSON encodings of its recorded inputs, with
  integral floats normalized to integers so a JSONB round trip still matches,
  while a changed retry still conflicts.
- `run_scheduling.py` owns the shared launch policy through
  `launch_pending_run` and `record_launch_failure`: a pending run is offered to
  the launcher, an admission rejection is recorded as `launcher.overloaded`,
  and any other scheduling fault as `launcher.scheduling`. Ingestion creation
  and regeneration call the same functions. The conditional failure write skips
  a terminal, missing, or no-longer-pending run and logs the skip with its
  bounded reason; a successful failure write is logged with the run and
  category.
- `episode_run_commands.py` owns creation-plus-scheduling orchestration and is
  the only place that maps launcher failures to `RunSchedulingError`.
  `run_offers.py` holds `RunOfferRegistry`, `RunOfferSweeper`,
  `RunOfferAdmission`, and `LaunchOutcomeObserver`. `RunOfferAdmission` owns
  the claim, release, and sweep calls the command service uses. The registry is
  process-local: every command-service instance that receives the same registry
  suppresses a duplicate offer for a run, while a second API process has no
  visibility into it. The launcher's execution claim prevents duplicate
  execution, and the conditional failure write protects a claimed `RUNNING`
  run; neither covers an admitted run that is still `PENDING` when another
  process retries it. The supported topology is therefore one API process at a
  time. The chart's Deployment uses a `Recreate` rollout so a deploy never
  overlaps the old and new pods; scaling the API above one replica, or
  switching back to a rolling update with `maxSurge` above zero, is unsupported
  for generation-run scheduling. The API factory creates one registry in
  `ApiDependencies` and passes it through the resource config. An offer is
  released whenever launch admission does not complete, including cancellation
  while a failure is being recorded, and when a capacity sweep fails before
  launch, so a retry may offer the run again. A cancellation after the launcher
  admitted the run may therefore re-offer it by identifier; the launcher's
  claim keeps execution single. A run observed outside `PENDING` releases its
  entry, and once the registry passes 4,096 entries it prunes entries whose
  runs are claimed or gone. Each sweep resumes after the previous sweep's last
  examined entry, so a prefix of pending entries cannot hide later claimed
  entries; an entry for a still-pending run is never evicted. A scheduled task
  reports its completion through `GenerationRunScheduler.on_task_done`, which
  `InProcessGenerationRunLauncher.on_run_task_done` forwards to
  `RunOfferRegistry.release`, so an entry cannot outlive the task that admitted
  it. Launch failures increment `generation_launch_failure_total` with the fixed
  `launcher.overloaded` or `launcher.scheduling` category and log the run and
  category.
- Offer-capacity telemetry: `generation_run_offer_registry_size` and
  `generation_run_offer_sweep_pending` are scalar observations, and
  `generation_run_offer_pruned_total` counts releases under the fixed `reason`
  labels `run_missing` and `run_not_pending`. A prune call observes the size
  before and, when it sweeps, after pruning, so capacity recovery is logged in
  the call that frees space rather than a later one.
  `generation_run.offer_registry_over_capacity`,
  `generation_run.offer_registry_recovered`, and
  `generation_run.offer_sweep_failed` are structured log events. When a launch
  failure cannot be persisted, `generation_run_launch_failure_record_total`
  increments with the original category and
  `generation_run.failure_record_failed` logs that the run remains pending; the
  launch-failure metric keeps the original category.
- `launch_policy.py` declares `SchedulingPolicy` and its launcher-backed
  `LauncherSchedulingPolicy`; `EpisodeRunCreationService` takes an optional
  `scheduling` policy and refuses to persist fresh work when it cannot schedule.
- `run_creation_errors.py` holds the creation, ownership, prerequisite,
  request-conflict, scope-conflict, launcher-unavailable, and scheduling
  errors. The HTTP resources map each subclass to its documented status and
  code; no application error carries request payloads or credentials.
- `checkpoint_submission.py` stages a `checkpoint.responded` event, applies
  the checkpoint's compare-and-set transition, and commits once. It is the only
  place that ties a review decision to its event.

`episodic/canonical/storage/generation_run_queries.py` owns the SQL predicates
and queries: `run_predicates` builds the shared actor/status filter,
`filtered_run_query` builds the paged and counted listings, and
`run_by_idempotency_key_query` resolves a principal-scoped durable key.
`episodic/api/resources/generation_runs_errors.py` holds the shared error
builders used by the generation-run resources.

`episodic/api/generation_metrics.py` keeps the route instrumentation out of
`app.py`, including `_GenerationRouteMetricsMiddleware`. Operation labels are
constants; request identifiers, payloads, reviewer notes, patches, and raw
idempotency keys must never become labels or log fields.

The locking run read in `SqlAlchemyGenerationRunStore._require_mutable_run` sets
`populate_existing=True`. Without it, a request that already loaded the run
could decide terminal status from a stale identity-map copy. The checkpoint
store's compare-and-set remains the arbiter for the checkpoint row; the run
lock orders submissions for one parent.

Run the focused suites while iterating:

```shell
uv run pytest tests/test_episode_generation_run_api.py \
  tests/test_episode_generation_run_properties.py
uv run pytest tests/test_episode_generation_run_idempotency.py \
  tests/test_episode_generation_run_validation.py
uv run pytest tests/test_episode_generation_run_creation_service.py
uv run pytest tests/test_generation_run_checkpoint_api.py \
  tests/canonical_storage/test_checkpoint_submission.py
uv run pytest tests/steps/test_generation_run_rest_steps.py \
  tests/steps/test_generation_run_regeneration_steps.py
```

The regeneration behavioural scenarios need a local Vidai Mock binary on
`PATH`; the shared harness described under
[Behavioural inference harness](#behavioural-inference-harness) owns its
lifecycle, and a missing binary skips locally and in mutation runs, and fails
in any other `CI` run. The replay scenario asserts one inference request across
two identical creations, so a broken replay fails on the provider count rather
than only on run identity.

`tests/integration/test_checkpoint_submission_postgres.py` is opt-in and runs
only when `EPISODIC_TEST_POSTGRES_DSN` names a PostgreSQL database. Its fixture
creates a unique schema, applies Alembic head inside that schema through
`search_path`, and drops only that schema afterwards; it never drops or
migrates the database's `public` schema, so a shared database keeps its
existing tables. Each fixture invocation derives its own submitter and holder
`application_name` values from the schema suffix, so the `pg_locks` probe
attributes waiting sessions to this test alone even when tests share a
database. Connection establishment is bounded by `connect_timeout` and the
probe query by a server-side statement timeout. Task settlement uses
`asyncio.wait` with a deadline, records tasks that ignore cancellation, and
reports them; a stalled lock probe is observed the same way, and a result read
after its deadline is rejected. Teardown refuses to drop a schema while a test
session is connected or a worker task is still pending, so a resistant worker
cannot race the drop. A coroutine that never settles cannot be reaped
in-process; the fixture then leaves the schema in place. An `asyncio.Barrier`
releases the racing pair together. A submission is proven to be waiting on the
parent-run row lock before the holder commits a terminal status, and two
barrier-released submissions are proven to wait together before one wins. A
normal PGlite run skips the file; the broader concurrency tier remains roadmap
item `2.6.7`.

Lease reclamation does not fail a pending run: it accepts only a `running` run
with an expired lease, and a pending run was never claimed, so there is no
lease to expire. The recovery sweep reports a pending run older than four hours
as `stuck.pending_unclaimed`, and the operator can fail one such run with
`episodic-run-recovery fail-pending RUN_ID` after confirming no launcher will
claim it; the command records `operator.abandoned` and does not reuse the run.
If its launcher task ended without claiming it, the task-completion callback
releases the process-local offer and a same-key retry can offer the run again.
If the process died, a restart clears the process-local registry.

While the HTTP idempotency record for the original request is still completed,
a same-key replay returns the stored response and does not re-offer the run.
After the 24-hour replay window expires, resubmit the identical request with
the same key; durable reuse returns the waiting pending run and offers it
again. A cancelled request fails its idempotency record immediately, so the
same-key retry can acquire it without waiting. A failed replay-response write
never justifies creating a second run identifier.

#### Review-checkpoint observability

Metrics are optional wiring. `SqlAlchemyUnitOfWork` passes
`UnitOfWorkRuntime.value_metrics` into the checkpoint store, and the store
falls back to `NoopValueMetrics` when it receives `None`. With no sink
configured the store still logs its transitions but skips the open-count query
entirely, so a deployment without a metrics sink pays no extra `COUNT` per
checkpoint operation. Wire a `ValueMetricsPort` to emit the series below.

An explicitly constructed `SqlAlchemyReviewCheckpointStore` follows the same
rule: `metrics=` is the only switch, and there is no separate enable flag to
keep in step with it.

The store emits four series:

- `review_checkpoint_created_total` counts accepted creations.
- `review_checkpoint_resolved_total{status}` counts terminal transitions,
  labelled with the status the checkpoint reached (`responded`, `timed_out` or
  `cancelled`). The label is the resulting status rather than the reviewer's
  response action, because the action describes one input to a transition while
  the status describes where the checkpoint actually ended up.
- `review_checkpoint_open_gauge` observes the number of checkpoints still in
  `created` across _all_ runs, after every creation and resolution. It is
  deliberately global: a per-run value emitted without a run label would be
  attributed to whichever run wrote last, so resolving one run's final
  checkpoint would report a zero backlog while another run still had one.
- `review_checkpoint_terminal_conflict_total` counts transitions refused
  because the checkpoint was already terminal. Both routes count: a rejection
  raised by the domain precondition before any write, and a compare-and-set
  that lost to another writer. Counting only lost races would hide the ordinary
  retry storm where callers keep re-submitting a response that was resolved
  earlier.

Creation and resolution metrics are emitted after the insert or compare-and-set
has run but before the caller commits, so they describe accepted work in the
current transaction rather than durable commit outcomes. The terminal-conflict
counter is not tied to a write: it also records domain-precondition refusals,
which happen before any write is attempted. A later rollback is not reflected
in these counters.

### Read purity and explicit flushing

A read must never flush the caller's staged work. `AsyncSession.get` and
`AsyncSession.execute` both autoflush before emitting SQL, so a query issued
while unrelated changes are pending would turn the read into a write and could
surface a pending constraint failure against a statement that never wrote it.

The storage adapters own that boundary, and callers do not manage ORM flush
behaviour:

- `_RepositoryBase._read` wraps every generic repository read, so
  `_get_one_or_none`, `_get_many`, `_list_where`, `_list_paginated`,
  `_get_latest_where`, and the repositories built on them read without flushing.
- `SqlAlchemyGenerationRunStore` wraps the reads it issues directly —
  `_get_record`, `list_runs`, `list_events`, and `count_events` — in
  `session.no_autoflush`. Its write-path reads, such as `append_event`'s
  maximum-sequence query, stay outside the boundary because they run after the
  caller's work has been flushed deliberately.
- `CanonicalUnitOfWork` therefore exposes no `no_autoflush()` helper.
  `episodic.api.episode_access.read_owned_episode` reads the episode and its
  launcher run through the repositories, so the ownership check cannot flush a
  caller's staged work even when the request holds pending changes.
- `SqlAlchemyQaArtefactStore` behaves the same way for `get_evaluation` and
  `list_evaluations`. Only the recording paths refresh a loaded record
  (`populate_existing=True`), because `_require_stored` and
  `_replay_after_conflict` have just flushed the rows they read back; an
  ordinary read must leave the caller's unflushed edits in place.

A caller that wants its own staged write visible to a subsequent read must
flush it explicitly first with `await uow.flush()` rather than relying on the
read's autoflush.

### No-QA launcher and TEI retrieval

The no-QA path is deliberately a small application service around the
`GenerationRunLauncher` scheduling seam. `GenerationRunsResource` creates the
run only after `materialise_episode_from_ingestion` has materialized a ready
ingestion job into a canonical episode, placeholder TEI header, and source
documents. It commits that request-scoped unit of work before calling
`launch(run_id)`. `EpisodeTeiResource` remains the retrieval boundary: it
serves the persisted episode TEI as JSON by default or raw
`application/tei+xml` with content negotiation.

TEI representation selection is centralized in
`episodic.api.resources.episode_tei.negotiate_tei_media_type`. Keep JSON as the
default, raw XML for `application/tei+xml`, and `406` for unsupported types.
Both serialized representations receive representation-specific strong ETags; a
matching `If-None-Match` (including `*`) returns `304` with no body. Apply
`Content-Disposition` only to the raw TEI representation.

The end-to-end contract lives in
`tests/features/no_qa_generation_slice.feature`. Its steps start Vidai Mock
through the shared process helper, configure deterministic valid and invalid
draft completions, inject provider failure with `X-Vidai-Chaos-Drop`, and drive
the real Falcon, SQLAlchemy, launcher, and LLM adapter stack. CI installs the
pinned Vidai Mock binary before tests; local runs skip only when the binary is
absent.

`InProcessGenerationRunLauncher` (`episodic/generation/launcher.py`) is the
orchestration boundary over four purpose-shaped components.
`GenerationRunScheduler` (`launcher_scheduling.py`) owns the task set,
admission limits, execution semaphore, cancellation bookkeeping, and the
pending-depth and admission metrics. `GenerationRunClaimer`
(`launcher_claim.py`) takes the unit-of-work factory, source loader, source
limits, clock, draft generator, and metrics, and owns claim, hydration and
draft generation. `GenerationRunPersistence` (`launcher_persistence.py`) takes
the unit-of-work factory, clock, cost-recorder factory, provider metadata and
metrics, and owns draft events, TEI persistence, costs and successful terminal
status. `GenerationRunFailurePersistence` (`launcher_failure.py`) owns failed
terminal writes: it obtains authority from a claim token, a reconciled claim or
a pending-to-running claim inside the same transaction as the write, appends
the failure events including an escalation's `qa.result` and `qa.escalated`,
records the supplied draft's costs, and emits the terminal metric and log only
after the commit. Each component is a dataclass with explicit constructor
collaborators, so unit tests construct it with fakes rather than a launcher.
The launcher builds the long-lived scheduler in `__post_init__` and, for each
run, builds the stateless claimer and persistence components over live views of
its fields. It delegates `launch`, `drain`, `shutdown` and
`scheduled_run_count` to the scheduler, and keeps the graph invocation plus
failure classification in `_execute_run`: it reads the run's quality mode, runs
the content-generation graph with a `_LauncherRunSession` step port, and
reports the branch and terminal on the execution span. The runtime views live in
`launcher_runtime_views.py`.

Each component reads its collaborators through a narrow live view supplied by
`episodic/generation/launcher_runtime_views.py` (`_LauncherClaimerRuntime`,
`_LauncherPersistenceRuntime`, `_LauncherSourceLoadRuntime` and
`_LauncherSchedulerRuntime`), and reads each one at the stage that uses it.
That preserves the base's use-time behaviour: assigning `draft_generator`,
`source_limits`, `metrics`, `tracer`, `cost_recorder_factory`, `clock` or
another collaborator while a run is at any stage affects the later reads in
that run, not only the next run. `source_from_document` is resolved when a run
hydrates, so a patch applied to `launcher.py` at any point before hydration is
observed. `BoundedSourceLoader` implements the `GenerationSourceLoader` seam
and reads the object store and limits for each document it loads, so a change
made while one document is loading applies to the next. The scheduler keeps its
task registry and cancellation bookkeeping across view changes, and a changed
`max_concurrency` affects admission but does not resize the semaphore created
at construction, as before. Replacing the mixins with injected scheduling,
claim and persistence components was tracked in
[#350](https://github.com/leynos/episodic/issues/350).

`episodic.canonical.episode_factory.build_draft_episode` owns the common
initial field set for new draft episodes. Ingestion services call it after they
have chosen the owning profile and parsed the TEI header; do not use it when
rehydrating persisted episodes or applying lifecycle transitions.

`DraftScriptGenerator` is the generation seam. The launcher projects canonical
source documents and resolved host or guest reference-document revisions into
`DraftScriptRequest`; `LLMDraftScriptGenerator` is the current single-pass
`LLMPort` implementation. The generator returns `DraftScriptResult`, but does
not open a unit of work or persist domain entities. Lifecycle repositories
receive the frozen, slotted `GenerationRunStatusUpdate` value object so status,
current node, terminal time, and optional failure details travel as one
immutable command.

`persist_draft_script` is the persistence boundary. It validates the generated
TEI, applies the expected `tei_revision` check, and updates the episode with
the TEI, content hash, generation-run identifier, and `QaStatus.SKIPPED`. The
`EpisodeTeiUpdate` command carries that TEI, QA status, generation-run
provenance, timestamp, and expected revision as one immutable update. The SQL
episode repository updates only when the stored revision equals
`expected_revision`, then increments the revision; a lost compare-and-set is
reported as an episode revision conflict. The surrounding unit of work still
controls commit or rollback. Materialization and persistence use
`CanonicalUnitOfWork` repository ports and leave commit or rollback to their
caller. The launcher therefore uses detached units of work: one to claim and
load inputs, another for `draft.generated`, another to pin the draft's pricing
snapshot, and another to persist TEI, cost records, ordered terminal events,
and status. A request-scoped unit of work must never be captured by a
background task.

When configured, `CostRecorder` records the provider call and final run roll-up
in the persistence unit of work. It first calls
`PricingSnapshotRepository.ensure` to persist the resolved pricing snapshot
idempotently, either before pinning it to the run or before recording an
unpinned provider call; identical content always maps to the same stored row.
This ordering ensures the snapshot exists before the run-pin or provider-call
foreign key references it; a call with an existing pin relies on that pin's
foreign key. Pricing snapshots are immutable and content-addressed, so an
edited rate card becomes a new version rather than overwriting the stored one.
`ensure` carries the validated timezone-aware `effective_from` datetime from
the resolved catalogue snapshot through to the persisted row without parsing
it; when the catalogue entry has none, the stored value remains unset. This
preserves the same effective-date precedence the catalogue used to resolve it.
`CostRecorder` then records usage with a run-scoped idempotency key.
`pin_run_pricing` accepts an optional keyword-only `at` instant and
`finalize_run` accepts an optional keyword-only `recorded_at` instant, both
validated as timezone-aware datetimes; a draft terminal write supplies the
captured call start (`provider_call_usage.started_at`) when present or the
`draft.generated` event's `occurred_at` otherwise through
`draft_captured_instant`. Card resolution, the billing period (the captured
instant's UTC calendar month), and ledger timestamps use that captured instant,
while `pinned_at` remains the wall-clock pin-creation instant and the terminal
run and failure event keep the terminal transaction instant. When a draft is
recorded, `record_draft_generated` resolves and embeds the draft's immutable
pricing snapshot in the `draft.generated` payload, commits the event in one
transaction, and pins the embedded snapshot immediately afterwards in a
separate transaction (when a cost recorder is configured), using the captured
instant and UTC billing month. The event and its usage therefore survive a pin
failure or cancellation, a process stop between the two commits, and a later
rate-card edit or removal, because pinning and recovery reuse the embedded
snapshot instead of resolving the catalogue again; a terminal path reuses the
existing pin, and a terminal write that cannot price the committed draft rolls
back rather than committing a terminal state without its cost.
`PRICING_SNAPSHOT_DIRECTORY` is optional: its default is
`config/pricing-snapshots`; a configured relative path is resolved from the
repository root, and startup rejects a path that is not an existing directory.
The runtime constructs `FilePricingCatalogue` from the validated directory and
wraps it in `DiscoveringPricingCatalogue` through
`episodic.api.pricing_runtime`, so non-evaluator subjects resolve exactly as
before and bound evaluator subjects resolve from the installed revision view.
The Helm recovery CronJob is stricter: when enabled it requires absolute
configured and mount paths, rejects any `..` path segment because lexical Helm
cleaning can differ from runtime filesystem resolution across symlinks, and
normalizes both before deciding which volumes to copy.

Generation input is bounded before it reaches the draft provider. The optional
`GENERATION_MAX_SOURCE_COUNT`, `GENERATION_MAX_SOURCE_BYTES`,
`GENERATION_MAX_AGGREGATE_SOURCE_BYTES`, and
`GENERATION_MAX_NORMALIZED_SOURCE_BYTES` settings must be positive integers.
The launcher rejects a source as soon as its stream or normalized text exceeds
one of these limits and records the stable `generation.source_limit` failure
category without logging source text. The claim transaction commits the
conditional claim and `run.started` event. A detached read unit of work then
loads the episode, source-document metadata, and presenter bindings and closes
before bounded object-store or filesystem streaming starts. Hydration and text
normalization therefore happen after the metadata read unit of work has closed,
so external reads do not retain a generation-run row lock or database
connection.

Generation-run polling, event listing, TEI retrieval, and QA-artefact retrieval
emit the bounded `generation_run.read`, `generation_run.events.list`,
`episode_tei.read`, `qa_evaluations.list`, and `qa_evaluation.read` spans.
Their only route attributes are operation, outcome, representation, pagination
mode, and stable failure category; they never include content, principal
identifiers, idempotency keys, evaluation identifiers, or run identifiers.

The API composition root emits `generation_api_request_total` and
`generation_api_request_latency_ms` for generation creation, polling, event
listing, TEI retrieval, QA-evaluation listing, and QA-evaluation detail
requests. Their only labels are `operation` and the bounded `outcome`
(`success`, `rejected`, `failed`, or `not_modified` for TEI cache responses);
they contain no request data or principal identity.

`GET /v1/generation-runs/{run_id}/events` returns append-only events after an
optional `after_seq` cursor, with `items`, `after_seq`, `limit`, `offset`, and
`total` in its response envelope. `serialize_generation_event` copies each
event payload without its server-private `pricing_snapshot` key, so the durable
recovery snapshot is never exposed in the public event response. It orders by
sequence and treats `after_seq` as an exclusive lower bound. Cursor pagination
is distinct from the general offset-pagination convention: callers may use
`after_seq` or a non-zero `offset`, but not both; the API rejects that
combination before the event store is queried.

Admission is bounded before task allocation. The default capacity is four
running tasks plus sixteen admitted pending tasks; exhaustion raises
`GenerationRunAdmissionError`, and the API records `launcher.overloaded` on the
run before returning `503 Service Unavailable`. Claims remain conditional
`pending -> running` transitions with a lease. A process restart does not
recover the in-memory task registry: the scheduled recovery sweep fails expired
leases, as described in
[Generation-run execution deadline and recovery sweep](#generation-run-execution-deadline-and-recovery-sweep),
while a pending run left behind is reported and can be failed with
`episodic-run-recovery fail-pending`. Neither path retries or reassigns a run.

The lifecycle ordering is part of the contract. `launch` retains a strong task
reference; `drain` waits for all retained tasks; `shutdown` closes admission,
cancels unfinished tasks, and drains them. Cancellation shields its failure
recording so the run receives `run.failed` with `launcher.shutdown`. Runtime
shutdown calls launcher shutdown, then closes the LLM provider, and only then
disposes the database engine. After the drain, shutdown applies a fallback
cancellation write for each task that was unfinished when cancellation began.
This covers tasks cancelled before `_run_task` starts; terminal-state guards
prevent duplicate failure events when the task handled cancellation itself.
Both shutdown waits are bounded: the scheduler by
`cancellation_write_timeout_seconds` and the claimer by its own
`reconcile_timeout_seconds`, each defaulting to 10 seconds and independently
configurable. A shielded write that does not finish is abandoned rather than
cancelled, and each miss increments
`generation_run_cancellation_write_timeouts_total`. A reconciliation that
misses its own deadline increments
`generation_run_claim_reconcile_timeouts_total` and logs
`generation_run_launcher.claim_reconcile_timeout` with the run id; a
reconciliation whose stored proof does not match logs
`generation_run_launcher.claim_unverified`. The failure component reconciles
inside the caller's unit of work rather than opening a second one, and QA
outcome metrics are published only after the terminal write succeeds. An
unverified claim is never adopted, so recovery depends on the run's shape: a
run whose earlier execution claim committed is running with that claim's lease
and is recovered by expired-lease reclamation, while a failure-only claim
commits with its terminal write and a stalled one leaves the run pending for
the next launcher's compare-and-set. During shutdown, run tasks are bounded by
the same deadline, because a unit of work's rollback or session close can stall
after cancellation arrives; that case increments
`generation_run_shutdown_task_timeouts_total`. A normal `drain()` remains
unbounded, rechecking both registries until both are empty, and returns only
once the work has finished. A transaction that stalls while holding the row
lock is recovered by terminating its backend, which aborts the transaction and
releases the row for the next claim. The launcher emits a
`generation_run.execute` span and bounded terminal, draft-error, QA-bypass, and
latency metrics; the API command span and stable failure categories provide the
corresponding request and outcome trace without unbounded run identifiers in
metric labels.

### Content-generation graph and quality routing

`episodic.orchestration.content_generation.LangGraphContentGenerationGraph`
implements `ContentGenerationGraphPort`. Its `run` takes a
`ContentGenerationRequest` (run id and quality mode) plus a
`ContentGenerationSteps` implementation, and returns the terminal name. The
graph owns topology only: every side effect arrives through the steps port, so
the same graph can be driven by the launcher or by a test double.

- **Ports.** `QualityEvaluatorPort` is the evaluator seam; a
  `QualityEvaluatorSet` carries the configured evaluators and their timeout.
  `ContentGenerationSteps` exposes `initialize`, `generate_draft`,
  `begin_evaluation`, `evaluation_subject`, `complete_with_draft` and
  `escalate`. The launcher's `_LauncherRunSession` implements that port over
  the claim, persistence and failure components.
- **Topology.** A shared `initialize` node runs once, then a conditional edge
  routes on the quality mode. Both branches generate a draft:
  `draft_without_qa` generates one and goes straight to the persist-without-QA
  terminal, while `qa_gated` generates a candidate, records `begin_evaluation`,
  evaluates, and reaches either the persisted or the escalated terminal. The
  conditional edge's targets are exactly its declared `path_map`, and the
  topology test pins that.
- **Routing policy.** `episodic.canonical.generation_routing.route_quality_mode`
  and `QualityVerdict` decide the branch. `aggregate_verdicts` is fail-closed:
  any failed evaluation fails the gate, and an error-tagged pass is treated as
  inconclusive rather than passing.
- **Adding an evaluator.** Implement `QualityEvaluatorPort`, include it in the
  `QualityEvaluatorSet` the composition root builds, and add it to the QA-gated
  matrix test's expectations. No graph change is needed.
- **Claims.** A `RunClaim` takes an optional `proof_factory`, defaulting to
  `uuid.uuid4`, so a test can supply a deterministic per-attempt proof; the
  launcher injects its `source_document_loader` the same way, defaulting to the
  module's patchable seam. `episodic.canonical.generation_claim.ExecutionClaim`
  is the pending-to-running command: the node it starts, the lease bounds, and
  a per-attempt `claim_token`. `ClaimToken(run_id, proof)` is the launcher's
  proof that this attempt won that transition. Every terminal write names it:
  `GenerationRunStatusUpdate.claim_token` carries the proof, and both store
  adapters compare it with the stored value under the row lock, raising
  `RunClaimMismatch` for an absent or different token. A run with no stored
  claim — a launch failure before any claim, or a reclamation candidate — has
  no owner to check, so an internal path may still terminate it. A
  launcher-side guard also refuses a token naming a different run.
- **Capability gate.** `ContentGenerationGraphPort.accepted_quality_modes()`
  feeds `ApiDependencies.accepted_quality_modes` and
  `GenerationRunsResourceConfig`. The REST layer applies, in order: parser body
  rules, then the capability `422`, the budget check and the gated-rationale
  `400`. A keyless request, and a keyed `draft_without_qa` request, validate
  and resolve the launcher **before** idempotency, so a body error or a removed
  launcher is reported ahead of a reused key and a missing launcher is a `503`.
  A keyed `qa_gated` request validates inside the idempotent work, so a
  rejected request releases its key and a stored `202` still replays after the
  capability is withdrawn. A conflict or in-flight outcome validates through
  the same `prepare_request` precondition before its `409`, so a malformed body
  still reports its `400`, while an acquired request validates once in the work.
- **Graph implementation rules.** Node functions in
  `episodic/orchestration/_content_graph_nodes.py` take `(state, context)` and
  import no framework. `_wrap` in `content_generation.py` supplies
  `runtime.context`, names each node task for its run, and registers it so
  shutdown cancels only that invocation's tasks. `NODE_OWNERSHIP` in
  `_content_graph_state.py` maps every node to the branch that owns it, or to
  `None` for the shared `initialize`; the builder registers nodes by iterating
  that table, and the runner rejects a terminal the requested mode's branch
  does not own. The single-writer rule is structural: a node reaches run state
  only through the steps port, never by opening a unit of work or touching a
  repository, and each session method runs inline in the launcher task.
- **Testing conventions.** Hypothesis properties drive the production runner
  rather than a copy, with `@example` witnesses for named cases, an in-test
  `Counter` or reached-class set to prove the examples cover the intended
  cells, literal truth tables for finite rules, and seeded faults for the
  failure paths. `tests/test_content_generation_graph_properties.py` and
  `tests/test_generation_run_launcher_no_qa_characterization.py` are the worked
  examples.
- **Launcher components.** `GenerationRunClaimer` (`launcher_claim.py`)
  claims and hydrates, with `launcher_claim_context.py` providing its
  value-backed `ClaimerContext`, `launcher_claim_defaults.py` owning the lease
  and reconciliation deadlines, and `launcher_reconcile.py` bounding cleanup of
  a shielded reconciliation task; `GenerationRunPersistence`
  (`launcher_persistence.py`) owns the draft, evaluation-start and success
  writes; `GenerationRunFailurePersistence` (`launcher_failure.py`) owns
  terminal failure writes and observation. `launcher_scheduling.py` owns
  admission, the execution semaphore, task retention and shutdown;
  `launcher_cancellation_writes.py` holds `CancellationWrites`, which owns the
  shielded cancellation writes, their pending and cancelled sets, the timeout
  getter each wait applies, the timeout counter and the drain. The scheduler
  delegates every write through `record_cancellation_owned`, which is the
  single seam for cancellation bookkeeping. The timeout is read from the live
  runtime view when each wait starts, so a changed deadline bounds the next
  write and the shutdown drain alike.
- **Run session seams.** `launcher_session.py` defines `_LauncherRunSession`
  (the `ContentGenerationSteps` implementation) plus the narrow Protocols it
  depends on — `ClaimerSteps`, `FailureSteps`, `SessionPersistenceSteps` — and
  `RunNotClaimedError`, which tells the launcher the claim was lost:
  `initialize` raises it before any inference is spent, and `escalate` raises
  it when the store refuses the escalation write. `launcher_quality.py` holds
  `QaOutcome`, `qa_result_payload` and `record_qa_metrics`; the session records
  QA outcome metrics only after the terminal write commits.
- **Terminal claim gate.** `generation_run_terminal_claim.py` holds
  `require_terminal_claim`, the one rule both store adapters apply to a
  terminal write: a stored claim token must equal the update's, and a run with
  no stored claim may still be terminated by an internal path.
  `generation_run_claim_store.py` holds `InMemoryClaimTokens`, the reference
  adapter's token map. `RunClaimMismatch` is the refusal both adapters raise.
- **QA failure categories.** `qa.unavailable` means a QA-gated run had no
  evaluator to consult and fails closed before spending inference;
  `qa.escalation_required` is the terminal for a gated run whose aggregated
  verdict did not pass, and it keeps the provider cost of the draft it rejected.
- **QA metrics.** `generation_run_qa_bypass_total` (label `quality_mode`)
  counts claimed runs that skip QA; `generation_run_qa_gate_total` (label
  `verdict`) counts the aggregate gate verdict recorded after the terminal
  write commits; `generation_run_qa_evaluator_errors_total` (label `evaluator`)
  counts evaluator faults that produced an inconclusive result.
  `generation_run_qa_evaluation_latency_ms` (labels `evaluator` and `verdict`)
  observes each evaluator once, whatever its outcome, so a slow or failing
  evaluator is visible separately from the aggregate gate. Alert on its p95
  against the configured `evaluator_timeout_seconds`: a p95 approaching that
  timeout predicts inconclusive results and QA escalations, and a rising
  `verdict="inconclusive"` share alongside it points at the evaluator rather
  than at draft quality.

### Generation-run interfaces added by 4.4.1

- **Execution claims.** `claim_run_for_execution(run_id, claim)` and
  `claim_token_for(run_id)` are declared on `GenerationRunRepository` in
  `episodic/canonical/generation_run_ports.py`. The first is the
  pending-to-running compare-and-set: it returns `None` when another claimant
  already won, raises `RunAlreadyTerminal` for a terminal run and `RunNotFound`
  for a missing one, and otherwise records the claim's node, start time, lease,
  and per-attempt `claim_token`. The second returns the stored proof, or `None`
  when the run holds no claim. `ExecutionClaim` itself is defined in
  `episodic/canonical/generation_claim.py`.
- **Status updates.** `apply_status_update(run, update)` lives in
  `episodic/canonical/domain_generation.py` and is re-exported from
  `episodic.canonical.domain`. Both store adapters resolve a
  `GenerationRunStatusUpdate` through it before writing:
  `episodic/canonical/storage/generation_runs.py` and
  `episodic/canonical/adapters/generation_runs.py`. The `UNCHANGED` sentinel in
  `update.qa_status` keeps the persisted QA status. The resolved run is rebuilt
  with `dataclasses.replace`, so `GenerationRun.__post_init__` re-validates it
  before any write.
- **Scheduling.** `episodic/api/resources/generation_runs_scheduling.py`
  provides `SchedulingContext(uow_factory, clock)`,
  `create_and_schedule_run(create_run, launcher, span, context)` and
  `mark_launch_failed(context, run_id, *, error_message, error_category)`. Run
  creation failures propagate unchanged. A launcher admission refusal becomes
  the overloaded error only after the persisted run is marked terminal, so a
  run that was never scheduled cannot stay pending. Any other failure while
  scheduling the persisted run marks it terminal before propagating.
- **Failure values.** `episodic/generation/launcher_support_events.py` defines
  `Failure`, the stable terminal description: a message, an `error_category`,
  whether to emit `tei.invalid`, the QA status to write (defaulting to the
  `UNCHANGED` sentinel), whether the failure counts as a draft error, and an
  optional `EscalationEvent(verdict, evaluations, content_hash)`.
  `classify_failure` maps an exception to these categories, and an escalation
  failure is appended as `qa.result` and `qa.escalated` events inside the same
  transaction as the terminal write.
- **Run observations.** `episodic/generation/launcher_observations.py` defines
  `QaBypassed(quality_mode)`, `QaConcluded(verdict, evaluations)` and
  `record_run_observations(metrics, observations)`. `_LauncherRunSession`
  reports these observations, and the launcher records them in a `finally`
  after the graph finishes, so every observation follows the committed write it
  describes.
- **Idempotency precondition.** `run_idempotent` in
  `episodic/api/source_idempotency.py` accepts an optional `precondition`. It
  runs after a stored replay has been ruled out and before a conflict or
  in-flight outcome is reported, so a reused key cannot turn a malformed body
  into a `409` while a completed replay still returns its stored response. It
  never runs for a newly acquired record: the work validates, so a rejection
  can release the key.
- **Episode ownership.** `read_owned_episode_and_run(uow, episode_id, actor)`
  in `episodic/api/episode_access.py` resolves an episode and its producing run
  only when the run's actor equals `actor`, and returns `None` for an unknown
  actor, episode, or run. It reads through the repositories, which do not
  flush, so the check cannot turn a caller's staged work into a write.
  `read_owned_episode` is the episode-only wrapper.
- **Request-rule ordering.** `RequestRuleOrder`,
  `_request_rule_order(request, idempotency_key)`, and
  `prepare_request(submission, *, accepted_quality_modes, resolve_launcher)`
  live in `episodic/api/resources/generation_runs_create_support.py`. The
  ordering has three cases: a keyless request, in any quality mode, runs its
  rules before idempotency; a keyed `draft_without_qa` request also runs them
  before idempotency; and a keyed `qa_gated` request runs them inside the
  idempotent work. `prepare_request` is the one validation call per path. On
  the in-work path, `run_idempotent`'s `precondition` is
  `functools.partial(prepare_request, submission, ...)`, so a `Conflict` or
  `InFlight` outcome validates again and a malformed body reports its `400`
  rather than a `409`; an acquired request validates once in the work.

### Generation-run execution deadline and recovery sweep

`InProcessGenerationRunLauncher` gives each claimed run a lease-derived
execution deadline. `LeaseSettings`
(`episodic/generation/launcher_deadline.py`) holds `lease_seconds` (default
900) and `margin_seconds` (default 60); the execution window is
`lease_seconds - margin_seconds` (840 seconds by default). The HTTP runtime
reads `GENERATION_RUN_LEASE_SECONDS` and `GENERATION_RUN_LEASE_MARGIN_SECONDS`,
rejects a margin that leaves no positive window, and enforces `L-CONFIG`:
`OPENAI_TIMEOUT_SECONDS` plus the one-second provider start headroom must not
exceed the execution window. A retry schedule that needs more than the window
logs a warning, because later attempts will be refused at the deadline rather
than started. The execution claim writes the lease expiry that covers the run.

`run_within_lease` awaits the complete run invocation — hold acquisition, the
quality-mode read, and the content-generation graph — inside one
`asyncio.timeout` scope bounded by the invocation's `ExecutionDeadline` (or by
`execution_seconds` when no deadline is passed) and converts an expired scope
into `GenerationExecutionTimeoutError`; an inner timeout or external
cancellation passes through unchanged. The deadline also travels as an
`ExecutionDeadline` (`episodic/canonical/execution_deadline.py`), a reading of
the monotonic clock that answers `remaining()` and `admits(seconds)`. The
launcher creates one deadline and attaches it to `ContentGenerationRequest`,
the draft `LLMRequest`, and each evaluator's `EvaluationSubject`, so a slow
pre-graph step shortens the graph's remaining window. Every provider and
evaluator request made for a run must carry that deadline:

- The OpenAI-compatible adapter checks
  `deadline.admits(timeout_seconds + PROVIDER_START_HEADROOM_SECONDS)`
  immediately before every attempt, including retries, and again at the send
  boundary after instrumentation starts. The one-second headroom keeps
  instrumentation between admission and the POST from letting the enclosing
  deadline interrupt an admitted request. If the attempt cannot finish before
  the deadline it raises `LLMDeadlineExceededError` without sending the
  request; tenacity does not retry that error. Each attempt is also wrapped in
  `asyncio.timeout(timeout_seconds)` as a total elapsed-time bound, in addition
  to HTTPX's per-operation timeout, so a slowly progressing stream cannot
  outlive the attempt budget. A request without a deadline behaves as before.
- `_invoke_evaluator` refuses to start an evaluator whose timeout does not fit
  before the deadline, raising the same error instead of returning a verdict.
- `classify_failure` maps both timeout errors to the stable
  `launcher.execution_timeout` category. The launcher records
  `generation_run_execution_timeouts_total{cause}` with `cause="deadline"` for
  the outer scope and `cause="provider_start_refused"` for an adapter or
  evaluator refusal.

A provider may still charge for work that continues after this system times out
or closes the connection; that spend has no usage response and cannot be shown
in the ledger.

#### Cost recording on every terminal path

`_LauncherRunSession` records `billable` (a `BillableDraft` pairing the draft
with its captured instant and any pricing snapshot selected before an
interrupted event write) as soon as the provider returns, before the
`draft.generated` event write can be interrupted by a cancellation or deadline,
and updates it through a synchronous post-commit callback passed to
`record_draft_generated`, before unit-of-work cleanup can be cancelled and
before TEI validation, while `draft` keeps its validation meaning. An optional
`on_pricing_snapshot` callback retains a snapshot as soon as resolution
succeeds, together with the writer's event instant, so a fallback
`draft.generated` event or the terminal in-memory cost path uses that immutable
price and timestamp rather than resolving a changed catalogue or keeping a
provisional provider-return instant. The callback runs after the
`draft.generated` commit and before the separate pricing-pin transaction, so a
pin failure or cancellation cannot lose the handed-off draft, and a
cancellation while the event write is still blocked still costs the draft
because the terminal writers receive the in-memory `BillableDraft`. The event
payload includes `provider_name`, `provider_operation`, the provider call's
detailed `provider_call_usage` facts (`usage_metrics`, `usage_source`,
`usage_complete`, `started_at`, and `latency_ms`), and the selected immutable
`pricing_snapshot` serialized by `episodic.cost.pricing_snapshot_payload`, so
the event alone is enough to cost a later reclamation with the same cached,
audio, and other metrics as the in-process path. `record_draft_generated`
resolves that snapshot before the event commits, embeds it in the payload,
commits the `draft.generated` event, and then pins the embedded snapshot in a
separate transaction immediately afterwards; a process stop between the
commits, or a card edit or removal later, cannot change the cost because
pinning and recovery pass the embedded snapshot as `selected_snapshot` rather
than resolving the catalogue. A draft's captured snapshot is authoritative for
its own provider call: `record_draft_cost` forwards it as
`ProviderCallRecord.selected_snapshot`, and `record_provider_call` prices and
persists that snapshot in preference to a run-level pin, so two drafts in one
billing month across a same-month card change keep their separate captured
prices even though `run_pricing_pins` holds one row per run and pricing key. A
call without a captured snapshot, such as a planning call, still reuses the run
pin or resolves at its recorded instant. If that pin fails or is cancelled, the
committed event keeps the returned usage for a terminal or recovery retry. The
payload decoder lives in `episodic/generation/draft_cost_payload.py`; an event
without a `pricing_snapshot` key is a legacy event that still resolves the
catalogue at its captured instant, while a present but malformed,
hash-mismatched, or mismatched-subject snapshot is counted as unledgered rather
than repriced. Success records costs through `GenerationRunPersistence`;
escalation, failure, cancellation, and execution timeout write costs in their
terminal transaction, and the failure and cancellation writers reconcile
committed `draft.generated` events strictly and cost the in-memory
`BillableDraft` when no committed event carries its provider response
identifier, so neither a cancelled event write nor a cancelled cleanup after
commit can leave a draft unbilled. A terminal write that cannot price a
committed draft, including one whose committed event cannot be decoded (which
raises `DraftCostDecodeError` before any cost is recorded), rolls back rather
than committing a terminal state that omits its cost; the run remains
non-terminal with the committed usage for recovery to retry or count. Before
attempting a terminal failure write while holding an in-memory `BillableDraft`,
`GenerationRunFailurePersistence` commits a `draft.generated` event carrying
its provider response, usage, and any pricing snapshot selected before an
interrupted event write in a separate best-effort transaction guarded by the
invoking claim under the run's row lock (unless a committed event already names
that response), so an expired-lease sweep cannot overtake the preservation and
reclaim the run without its draft; a failed terminal transaction retries
preservation before propagating, and recovery costs the preserved snapshot
rather than a changed catalogue. Preservation locks the run
(`GenerationRunRepository.lock_mutable_run`) and compares the caller's claim
proof with the stored claim under that lock; a mismatch logs
`generation_run_launcher.draft_usage_preservation_failed` and refuses. A failed
preservation is retried a bounded number of times (three attempts with short
backoff) and returns one of `PreservationResult`'s outcomes: durable usage
(`"preserved"` or `"already-committed"`), a run some other writer owns
(`"terminal"`, `"missing"`, or `"refused"`), or `"exhausted"` when every
attempt failed transiently. When even those attempts fail, the launcher keeps
the real `BillableDraft` in `episodic/generation/retained_draft_usage.py`
(`RetainedDraftUsage`) and retries preservation in the background while the
worker's usage hold stays open. An exhausted background attempt keeps the draft
and its hold, so a later attempt can still preserve the usage; only a terminal,
missing, or foreign-claimed run ends the retries without durable usage. Each
retained draft is also saved to a durable usage spool
(`episodic/canonical/generation_usage_spool_ports.py` and
`episodic.canonical.storage.usage_spool.SqlAlchemyGenerationUsageSpool`) as a
suspended `workflow_checkpoints` row holding the run id, provider response
identifier, claim proof, captured instant, and `draft.generated` payload; a
shutdown final attempt tries once more and then spools every draft it still
holds before clearing memory. Lease reclamation replays suspended spool rows
for the run it has locked inside `_fail_run`, before `run.failed`,
deduplicating against committed draft events. A sweep therefore skips a held
run until a retry preserves the usage, the run is terminated elsewhere, or the
hold expires; usage that outlives the hold or the process is costed from the
spool when the sweep reclaims the run. A spool save locks the run row
`FOR KEY SHARE` and refuses a missing or terminal run, a run with a suspended
spool row refuses terminal transitions, and the failure writer replays
suspended spool rows inside its authorized terminal transaction after its
authority check; a save to an existing suspended row merges rather than reusing
it unchanged, preferring a snapshot-bearing payload and then the later captured
instant (`usage_spool_save.py`). Recovery replays suspended rows of both spool
workflow types, grouping them by provider response identifier, costing the
preferred payload once (snapshot-bearing before snapshot-less, then the later
captured instant), and resuming every grouped row. A refused re-arm that
already requested a spool offer makes `refresh_guarded` commit a dedicated
hand-off row (`save_handoff`, workflow type
`generation_run_draft_pricing_handoff`) through `spool_handoff` before the
writer may append its `draft.generated` event, so the selected snapshot and
event instant are durable from that commit onward; if the process exits after
selection but before the hand-off row commits, only earlier committed facts
survive and recovery replays them at their captured instant against the
catalogue in force at recovery (an offer made before selection carries no
snapshot and is replayed at its provisional instant). A hand-off row that
cannot commit raises and aborts the event write, retaining the draft and its
hold, while the usage-row upgrade that follows is best effort because the
hand-off row already covers the facts. `SpoolOffers` in
`retained_draft_spool.py` tracks detached spool offers per run; a committed
draft event makes `complete_guarded_write` drain every outstanding offer for
the run and resolve its rows before the writer returns (a failed write clears
the request), so a late offer cannot leave a suspended row that blocks the
success transition. A transient resolution failure is harmless as well:
`persist_success` replays any row still suspended inside its terminal
transaction through `replay_transaction_usage`, which calls the typed
`GenerationRunUsageReplayPort.replay_suspended_usage` the composite run port
declares (the SQL adapter forwards to the store; the in-memory adapter reports
zero because it stores no durable spool), and the failure writer does the same
inside its terminal transaction after `_failure_authority` returns a token, so
the run still succeeds with the usage counted and resumed and an unauthorized
fallback cancellation write cannot replay a retained draft. `resolve`,
`is_spooled` and `count_suspended_spool_rows` cover both workflow types, and a
failed spool save is treated as a hand-off only when a committed row of either
type is resolved or its payload covers the offered facts
(`is_spooled(…, expected=…)`, `payload_covers`, `spool_row_covers`). Shutdown
keeps a draft whose spool save fails and keeps a draft and its hold whose only
committed row is provisional, and releases an owner's hold only when the run
has no retained draft and is neither still executing nor awaiting a
cancellation write (`GenerationRunScheduler.active_run_ids`). Shutdown bounds
`RetainedDraftUsage.close(deadline_seconds=...)` to the cancellation-write
timeout: a stalled final preservation or spool save logs
`generation_run_launcher.draft_usage_close_timeout` and leaves the draft, its
hold and its spool row attempt behind. A draft retained after `close` is still
kept and offered to the spool, and `retain` starts a retry worker for every
retained draft that lacks one, so a failed first spool save is retried without
another `resume()` call; `close` stops the workers cooperatively (a sleeping
worker wakes and drains, and `close` then makes one final preservation and
spool pass) and `resume()` restarts workers for drafts that survive a bounded
`close`. Each retained draft has its own `_retry_draft` worker, so a stalled
retry of one draft never delays another's. Retry timing is its own unit:
`RetainedDraftScheduler` in `episodic/generation/retained_draft_retry.py` owns
the per-draft workers, the doubling delay and the early-wake wait, while
`RetainedDraftUsage` keeps spool policy and hold release, and tests can
substitute the scheduler through `RetainedDraftUsage.retry_scheduler` or stop
its `stop_background_work()`. A hold keepalive (`HoldKeepalive` in
`episodic/generation/retained_hold_keepalive.py`), started by `retain` before
it awaits the first spool save, gives each held draft its own worker that
re-arms that draft's hold every third of the hold lifetime through
`_LauncherHoldHooks.keep_hold` (`launcher_hold_hooks.py`) and
`UsageHoldPort.rearm`, so a stalled retry, spool save, or another draft's
stalled re-arm cannot let the hold lapse. The supervisor that starts those
workers stays alive until `stop()`, so a draft arriving after the retained set
emptied is still picked up and re-armed; `HoldKeepalive.suspend()` pauses
re-arming while a guard owns the hold. Each re-arm is a detached task that the
worker awaits under a shield and never cancels, and repeated cancels are
absorbed until the in-flight re-arm finishes, so a shutdown deadline or a
second cancel cannot abort re-arm SQL and drop the row lock. The session's
`draft.generated` event write, including a unit-of-work cleanup stalled after
rollback, and the failure writer's first preservation attempt run under
`RetainedDraftUsage.guard_hold` (`HoldGuard` behind `guarded_hold`), so a draft
event write or first preservation stalled past the hold lifetime keeps its
hold; the guarded draft is refreshed with the pricing snapshot the event write
selects (`RetainedDraftUsage.refresh_guarded`), which the writer awaits as the
dedicated spool hand-off row before appending the event, and is exposed to the
keepalive and to the refused-re-arm spool offer for the guard's lifetime only,
so a refused re-arm during the write or initial preservation still spools the
draft with that price. A cancellation that interrupts that first preservation
hands the draft and its hold to retention (`_hand_over_draft`, which flags
`claim.usage_retained` before `retain` records the draft), so the scheduler's
fallback cancellation write never terminalizes the run without its usage. While
a draft is under a guard the persistent keepalive withholds that draft only and
keeps re-arming every other retained draft (`GuardedDrafts` in
`episodic/generation/retained_hold_guards.py`), and the guard re-arms the run
on entry and exit, so one hold's session is never re-armed by two workers at
once; `HeldRows.enter_rearm_lock` also serializes any number of concurrent
re-arms of the same hold through an exclusive per-hold flag that is rechecked
after each wake-up. Each retry worker waits only while its own run is retained
(`RetainedDraftScheduler.is_active`), and a finished worker removes itself from
the scheduler's task map through `_forget`, so a resolved draft's worker stops
while another draft remains retained. A keepalive worker that sees its draft
leave its view exits and its done callback `_forget_worker` drops it from
`_workers`. A release waits for in-flight re-arms before committing and closes
a replacement opened for a released owner; a re-arm that raises or is refused
offers the draft (retained or guarded) to the spool again. A storage fault that
outlasts the hold's server timeout therefore does not leave the run reclaimable
ahead of a retry once storage recovers; `LeaseSettings.usage_hold_seconds` is
the lifetime one hold covers before its server-side timeout, not a deadline for
a live worker, and a worker stalled in the draft event write or its cleanup is
re-armed the same way. If every database write path fails past the hold's
server timeout and the process exits, the in-memory draft is lost and the sweep
reclaims the run without it; this is the accepted storage-failure limit, and
the hold keeps the run skipped until then. The domain port for that guarantee is
`UsageHoldPort` in `episodic/canonical/generation_usage_hold_ports.py`, with
`UsageHoldToken` and `InertUsageHolds`; application code in
`episodic/generation/` never imports SQLAlchemy (a guard test in
`tests/test_generation_import_purity.py` enforces it). The PostgreSQL adapter is
`SqlAlchemyUsageHolds` (`episodic/canonical/storage/usage_hold.py`), composed
once per composition root (`episodic/api/runtime.py`) and injected as the
launcher's `usage_holds` field, which defaults to `InertUsageHolds` for
backends without durable hold storage. Each launcher holds only the port
instance it was given, so two launchers with separate instances keep separate
hold state. The worker opens the hold through `UsageHoldPort.acquire` on a
dedicated transaction before it claims the run and releases it once the usage
is durable or the invocation ends with no returned usage to preserve. A
terminal or cancellation write receives the returned draft and the invocation's
hold together as a `DraftFailure` (`episodic/generation/launcher_support.py`),
so the failure writer releases the hold exactly when preservation makes the
usage durable, resolves it without retry, or when no draft was returned to
preserve; `record_failure` returns a `FailureWriteResult` carrying `written`,
`token` and `usage_retained` instead of mutating the caller's `RunClaim`, and
the caller (`record_owned_failure` in
`episodic/generation/launcher_failure_records.py`) schedules the committed
notification after the write commits. The failure writer's claim step is named
`resolve_or_claim_failure_authority` to state that it can write. The sweep's
`FOR UPDATE SKIP LOCKED` skips the held row, while the worker's own appends and
status transitions lock `FOR NO KEY UPDATE` so they stay compatible with the
hold. While the row is `pending` the guard is `FOR KEY SHARE`; a missing,
terminal, or already-running row refuses the hold, so that worker stops before
claiming. A hold belongs to the invocation that took it:
`SqlAlchemyUsageHolds.acquire` returns a `UsageHoldToken`, and a release naming
another invocation's token is ignored, so a duplicate invocation that loses the
claim cannot release the owner's hold. Each invocation owns its hold through
its own `LauncherHoldOwner` (`launcher_hold_hooks.py`), and the launcher keeps
its owners in a weak set: shutdown calls
`UsageHoldPort.release_owned(owner, deadline_seconds=...)` for each owner whose
run has no retained draft and is not active, bounded by the remaining
cancellation-write timeout, so one invocation on the same launcher and one
launcher's shutdown never release another's hold, and a stalled hold commit logs
`generation_run_launcher.usage_hold_release_timeout` without being cancelled
(its transaction keeps protecting the row until the commit lands or the
server-side idle timeout lapses). Every invocation opens its own row-lock
transaction under its own owner and lifetime, tracked per `(run, owner)` by
`HeldRows` (`episodic/canonical/storage/usage_hold_registry.py`), so a later
claimant's hold outlives an earlier holder's lapse and no join shares or
touches another owner's session; a commit that fails on a lapsed transaction is
logged and its connection discarded. Because the hold opens before the
quality-mode read while the lease starts at claim time, the owning invocation
re-arms its own hold through `UsageHoldPort.rearm` right after its claim returns
(`_RowLockHold.set_timeout` in
`episodic/canonical/storage/usage_hold_row_lock.py` on its own session,
replacing a lapsed hold on its own `running` row while the stored claim proof
and unexpired lease match, and rolling back and closing the replaced session
through `_RowLockHold.discard`), so the lifetime starts at that re-arm (the
claim also hydrates the run before it returns, so it is not exactly the claim
instant) and a delayed step cannot leave the hold expiring before the lease; a
join still never runs SQL on another owner's session. Whether a session factory
can serve two concurrent sessions is probed rather than inferred from the
connection URL, so a regular PostgreSQL Unix-socket server is held while a
serializing test backend such as py-pglite is left unheld. The probe
(`probe_session_concurrency` in
`episodic/canonical/storage/usage_hold_concurrency.py`) starts its second
session only after the first session's transaction is open, treats a timeout or
probe failure as inconclusive and retries at doubling deadlines; with three
inconclusive probes `SqlAlchemyUsageHolds.acquire` returns `None`, and
`_LauncherRunSession.acquire_usage_hold` (`launcher_session_holds.py`) raises
`RunNotClaimedError` so the run stays `pending` and unclaimed rather than being
claimed unheld. Pool contention on a concurrent server therefore never disables
holds for the instance's life. Holds are bounded by a lease-derived
`idle_in_transaction_session_timeout` and best-effort: a hold failure logs
`generation_run_launcher.usage_hold_failed` without failing the draft. A
preservation failure is logged as
`generation_run_launcher.draft_usage_preservation_failed` without masking the
original failure. Captured call or event instants drive pricing and billing,
while terminal run timestamps keep the terminal transaction instant.
`episodic/generation/draft_cost_recording.py` holds the shared
`DraftCostRecord`, `record_draft_cost`, `finalize_run_rollup`,
`pin_draft_pricing`, `draft_cost_record_for_result`, `draft_captured_instant`,
and `draft_cost_from_event` used by the launcher and the sweep, while
`episodic/generation/draft_cost_reconciliation.py` holds the
terminal-transaction reconciliation (`DraftCostSource`, `DraftCostDecodeError`,
`draft_cost_from_committed_event`, `draft_cost_record_for_source`, and
`record_run_draft_costs`), and
`episodic/generation/draft_usage_preservation.py` holds `preserve_draft_usage`,
the claim-guarded best-effort event write the failure writer calls before a
terminal transaction and retries after one fails. A reclaimed run has no
session, so the sweep reads its `draft.generated` events and records each cost
inside the reclaiming transaction. An event that lacks the provider fields, or
a draft that cannot be costed, increments `unledgered_drafts` rather than
guessing a price; events written before the provider fields were added are the
expected legacy case. Events without `provider_call_usage` but with the
provider fields fall back to the aggregate `usage` tokens, while a malformed
usage object is counted as unledgered. Each path records at most once because
the terminal write is single-shot. `record_draft_cost` records only the draft's
pricing pin and provider call; the reconciliation helper and the sweep then call
`finalize_run_rollup` once after every draft is recorded, so a run with more
than one recorded draft stores a roll-up totalling all of them under its single
`run:{id}:rollup` idempotency key, stamped with the latest draft's captured
instant, and a run with no costed draft writes no roll-up. The failure and
cancellation writers keep the same terminal transaction semantics and
`record_costs` authority; a failure raised after an escalation adds nothing.

#### The recovery sweep and its phases

`episodic-run-recovery` (`episodic/maintenance/run_recovery.py`) is a one-shot
Cyclopts command. Its command boundary is typed: `RunContext`
(`episodic/maintenance/run_recovery_context.py`) carries the validated
settings, session factory, metrics, tracer, catalogue, alert timeouts and an
injectable `clock: Clock` defaulting to `utc_now`; `sweep_context()`,
`fail_pending_context()` and `alert_test_context()` narrow it by type (raising a
`RuntimeError` naming the missing input) into `SweepContext`,
`FailPendingContext` and `AlertTestContext`, so `run_recovery_execution.py`
casts nothing and tests can fix the clock for a deterministic report. Its
`sweep` subcommand runs `RecoverySweepCoordinator.sweep()`
(`episodic/generation/run_recovery_coordinator.py`), which composes alert
delivery around the `RunRecoveryService` observation and reclamation engine
(`episodic/generation/run_recovery.py`) and hands the final report to a
`ReportObserver` (`episodic/generation/run_recovery_metrics.py`, defaulting to
`RecoveryMetrics`, which records the sweep counters and stuck gauges) after
alerting settles; cancellation during the final alert phase yields an
`interrupted` report. The sweep runs in four phases, with observation and
reclamation inside a 120-second `asyncio.timeout`, and a `SIGTERM`/`SIGINT`
handler that cancels the sweep task:

1. Observe. `SqlAlchemyGenerationRunLivenessReader`
   (`episodic/canonical/storage/generation_run_liveness.py`) opens one
   read-only repeatable-read transaction, reads the database's `now()`, and
   yields every non-terminal run in identifier order through
   `GenerationRunLivenessPort.observe_non_terminal_runs`. The service
   classifies each page with `classify_run_liveness` at the database instant
   and records counts, oldest onset per reason, up to five sample identifiers
   per stuck reason, and reclaimable identifiers. It stops at 200 pages of 500
   runs and reports `incomplete` rather than silently truncating.
2. Reclaim, unless the mode is observe-only, observation was incomplete, or the
   observed reclaimable count exceeds `max_reclaim` (default 20). In the last
   case it reclaims nothing and sets outcome `refused`. Otherwise it calls
   `fail_expired_leases(now, limit, run_ids=observed_candidates)` in a fresh
   unit of work per batch of at most `batch_size` (default 20) runs, records
   reclaimed draft costs before the commit, and repeats until the batch is
   empty or `max_reclaim` runs are done. An empty observed candidate set skips
   reclamation entirely. Committed batches are never rolled back by a later
   failure or stop.
3. Report. Build the immutable `RecoveryReport` from whatever committed, with
   backlog computed as observed reclaimable identifiers minus those failed. A
   reclamation exception gives outcome `error`; an ordinary observation
   exception or a collaborator-raised `TimeoutError` is logged as
   `generation_run_recovery.sweep_failed` and also gives outcome `error`, so
   the coordinator still publishes `sweep.failed` and finishes the heartbeat as
   failed; only an expired sweep operation timeout or cancellation gives
   `interrupted`; an incomplete observation gives `incomplete`.
4. Alert. Publish the finding snapshot and finish the heartbeat as described in
   [Operational alerting port](#operational-alerting-port). Nothing in phases
   one to three reads a delivery receipt.

`fail_expired_leases` selects only `running` runs with a non-null lease at or
before the database instant and no `created` checkpoint, using
`FOR UPDATE SKIP LOCKED` so a locked candidate does not block the batch. When
the sweep supplies `run_ids`, the statement first restricts candidates to that
observed allow-list, so a run that becomes reclaimable after observation waits
for the next sweep. It rechecks the checkpoint guard after the row lock is
held, then appends `run.failed` with category `launcher.lease_expired` and
message "Generation lease expired before the run finished." and applies the
terminal update with the stored claim token in the same transaction. A run
awaiting review is protected; an expired lease is not proof of abandonment by
itself, but a healthy worker now cannot outlive the lease because its execution
deadline fires first. The terminal guard rejects late writes from a worker that
resumes after reclamation: once the run is `failed`, `update_run_status` and
`append_event` raise `RunAlreadyTerminal`.

`PendingRunFailer.fail` (the `fail-pending` subcommand) claims one pending run
without a lease through the shared `claim_run_for_failure` helper, refuses one
that is not pending or is younger than `minimum_age`, and in one transaction
appends `run.failed` and sets status `failed` with category
`operator.abandoned`. Detection never mutates a pending run automatically; it
only reports it.

Table 2 gives the liveness rule. The first matching row wins, "at least" is
inclusive, and an open checkpoint means a checkpoint in `created`:

| Order | Condition                                             | Verdict                    | Default    |
| ----- | ----------------------------------------------------- | -------------------------- | ---------- |
| 1     | `pending`, created at least this long ago             | stuck: `pending_unclaimed` | 4 hours    |
| 2     | `pending`                                             | healthy                    |            |
| 3     | open checkpoint, oldest opened at least this long ago | stuck: `review_overdue`    | 72 hours   |
| 4     | open checkpoint                                       | healthy                    |            |
| 5     | `is_reclaimable`: `running`, lease at or before `now` | reclaimable                |            |
| 6     | `running`, lease after `now`                          | healthy                    |            |
| 7     | anything else, in that state at least this long       | stuck: `unleased`          | 15 minutes |
| 8     | anything else                                         | healthy                    |            |

_Table 2: Liveness rule for non-terminal runs._

Rows 7 and 8 cover a `running` run with no lease and any `paused` run; no
production code writes either today. Row 7 measures from `started_at`, falling
back to `updated_at` then `created_at`. A reclaimable verdict also marks
whether the lease expired at least fifteen minutes ago; that drives the overdue
count in `reclaim.backlog` without changing the verdict. `is_reclaimable` is
the only definition of eligibility, and a property test requires the SQL
candidate query to select exactly the runs it accepts.

#### Report schema, command, and exit status

The command prints exactly one compact JSON object to standard output,
including on failure, with stable keys:

```json
{
  "schema": 1,
  "outcome": "completed",
  "mode": "reclaim",
  "owner": "Platform rota",
  "swept_at": "2026-12-18T10:00:00+00:00",
  "clock_offset_seconds": 0.4,
  "observation_complete": true,
  "non_terminal": 3,
  "reclaimable": 1,
  "reclaimed": 1,
  "backlog": {"count": 0, "overdue": 0},
  "unledgered_drafts": 0,
  "stuck": {
    "pending_unclaimed": {
      "count": 1,
      "oldest_since": "2026-12-18T04:00:00+00:00",
      "sample_run_ids": ["0f3c7a52-5d0e-4c58-9d36-6f0c1f1f6c11"]
    },
    "review_overdue": {"count": 0, "oldest_since": null, "sample_run_ids": []},
    "unleased": {"count": 0, "oldest_since": null, "sample_run_ids": []}
  },
  "alerting": {"provider": "sentry", "delivered": true, "heartbeat": true}
}
```

`outcome` is `completed`, `refused`, `incomplete`, `interrupted`, or `error`;
`mode` is `reclaim` or `observe_only`; `swept_at` is the database's instant (or
the sweep clock if interruption happens before the first page). Every reason is
always present. `sample_run_ids` are for operator follow-up and are never sent
to an alert provider. `alerting.provider` names the configured or combined
provider, `delivered` covers the findings snapshot, and `heartbeat` covers both
start and finish check-ins. A failure before a report exists prints
`{"schema": 1, "outcome": "error", "error_type": "..."}` and never a message or
credential.

Usage and settings:

- `episodic-run-recovery sweep [--observe-only] [--batch-size 20]
  [--max-reclaim 20]`
- `episodic-run-recovery fail-pending RUN_ID [--minimum-age-seconds 14400]`
- `episodic-run-recovery alert-test`

`sweep` and `fail-pending` read `DATABASE_URL`, `EPISODIC_LOG_LEVEL` (default
`INFO`), `GENERATION_RUN_RECOVERY_OWNER` (optional, reported as `null`),
`PRICING_SNAPSHOT_DIRECTORY` (default `config/pricing-snapshots`, must exist;
relative paths resolve from the repository root at runtime, while the recovery
CronJob requires an absolute path and canonicalizes it),
`EPISODIC_ALERT_PROVIDER` (`log` default, or `sentry`), and
`EPISODIC_ALERT_ENVIRONMENT` (default `production`). The CronJob also sets
`GENERATION_RUN_RECOVERY_SCHEDULE` (default `*/5 * * * *`) so the heartbeat
monitor matches its schedule. When the provider is `sentry`, `SENTRY_DSN` is
required and parsed once without being logged. `alert-test` needs no database
or pricing directory but uses the alert settings. Invalid arguments or settings
exit 2. A completed or refused sweep exits 0 regardless of findings; a sweep
that did not complete (an incomplete observation, an error, or an interruption)
exits 1; a completed or refused sweep whose findings or heartbeat were not
delivered exits 3. A refused sweep changed nothing and is not retried over
automatically; the owner investigates and may run `sweep --max-reclaim <n>` by
hand. The command and report are the contract; dashboards and alerts must not
restate the eligibility or stuckness rules.

#### Recovery metrics

All metrics go through `ValueMetricsPort` and carry no run identifiers:

- `generation_run_execution_timeouts_total{cause}` counts timeout outcomes with
  `cause` of `deadline` or `provider_start_refused`.
- `generation_run_recovery_sweeps_total{outcome,mode}` increments once per
  sweep through `RecoveryMetrics.observe`, after the report and alerting
  settle, so a crash can lose it.
- `generation_run_recovery_reclaimed_total` increments once per committed
  reclaimed run, after each batch commit.
- `generation_run_stuck{reason}` observes the count for each stuck reason as a
  gauge from the same observer call.
- `operational_alert_deliveries_total{provider,outcome}` counts each delivery
  receipt with `outcome` of `delivered` or `failed`.

Metrics and findings are independent statements of related facts; removing the
alert adapters leaves the metrics and logs unchanged. See also
[Structured orchestration metrics](#structured-orchestration-metrics) and
[Review-checkpoint observability](#review-checkpoint-observability) for the
existing generation-run series.

#### Manual recovery and emergency stop

Automatic reclamation is the ordinary recovery path. An operator must not
rewrite lease fields or reset a run to `pending`; a failed run is terminal and
cannot be revived. If a sweep reports `refused`, investigate first: a clock
fault or a release without the execution deadline can make many leases look
expired at once. Only after confirming the orphans should the owner run
`episodic-run-recovery sweep --max-reclaim <n>` once by hand; a committed
reclamation cannot be undone. A pending run that is never claimed is reported,
not failed automatically; use `fail-pending` after confirming no launcher can
claim it. To stop the scheduled sweep immediately, follow
[Runbook: emergency stop](#runbook-emergency-stop).

### Operational alerting port

`episodic/alerting/ports.py` defines the provider-neutral contract added for
operational findings and heartbeats. It is separate from metrics, logs, and
traces; `episodic.observability` and `episodic.logging` are unchanged. The
contract terms:

- **Actionable finding.** A finding states a condition that an owner should act
  on, in the system's own vocabulary. It names no provider concept: no issue,
  monitor, incident, or route. Its `runbook` is an anchor in this guide, so
  every finding arrives with its remedy.
- **Identity.** `source`, `condition`, and `scope` identify a finding. The
  identity never contains a run, a time, or a count, so all reports of one
  condition in one environment are one finding. Conditions come from a fixed
  catalogue; an adapter may refuse one it does not know.
- **Severity.** `critical` means the system has stopped protecting itself and
  needs a person now. `error` means something is wrong and will not correct
  itself; act the same day. `warning` means a person should look in working
  hours. `info` needs no action. Severity belongs to the catalogue entry, with
  the stated exception for observe-only mode, not to the provider's rules.
- **Deduplication.** The emitter holds no state. It asserts each active state
  finding at every evaluation; the adapter maps equal identities to one
  provider-side object. An occurrence is deduplicated by `occurrence_id`, which
  the emitter derives from the identity and the evaluation instant, so a
  retried publish is the same occurrence.
- **Recurrence.** A state finding that clears and is later active again is the
  same identity with a new `since`. Whether that pages again is the provider's
  rule; the contract guarantees only that the adapter is told both transitions.
  A repeated occurrence is a new occurrence.
- **Recovery.** Every snapshot lists every state condition of its source, as
  active or clear. Clear is an explicit statement. An adapter that cannot
  express it must document what the provider does instead. Occurrences have no
  recovery.
- **Delivery failure.** `publish` and `finish` return a receipt and do not raise
  for transport, authentication, quota, or timeout failures. `delivered` means
  the provider acknowledged every request, and nothing more: not that a rule
  matched, and not that a person was told. Delivery is at least once and
  unordered. An adapter enforces its own time budget. The caller records the
  receipt and continues.
- **Sensitive data.** A finding has no field for free text taken from data.
  `summary` is a catalogue template filled only with counts. `attributes`
  accepts only keys the catalogue declares for that condition, with scalar
  values. Run, episode, series, and tenant identifiers, titles, source or
  script text, prompts, exception messages, hostnames, connection strings, and
  the owner's name or address must not appear in a finding. An adapter builds
  its payload from an allow-list of fields, sets nothing implicitly, and treats
  its credential as a secret.
- **Scope of use.** The port is for conditions that need a person, not a second
  logging API. A new source adds a catalogue and a pure function from its own
  report to a snapshot, as recovery does.

`episodic/generation/run_recovery_findings.py` is the only constructor of
recovery findings. `build_recovery_findings` maps a `RecoveryReport` to a
`FindingSnapshot` with `source="generation-run-recovery"` and the configured
environment as `scope`; `build_delivery_test_snapshot` builds the marked
occurrence for `alert-test`. Table 3 is the catalogue, defined as data in
`episodic/generation/run_recovery_finding_catalogue.py`:

| Condition                      | Kind       | Severity | Active when                                          |
| ------------------------------ | ---------- | -------- | ---------------------------------------------------- |
| `sweep.failed`                 | state      | error    | outcome is `error` or `interrupted`                  |
| `sweep.observation_incomplete` | state      | error    | outcome is `incomplete`                              |
| `reclaim.refused_mass_expiry`  | state      | critical | outcome is `refused`                                 |
| `reclaim.backlog`              | state      | error    | an overdue reclaimable run remains after reclaiming  |
| `stuck.pending_unclaimed`      | state      | warning  | its count is above zero                              |
| `stuck.review_overdue`         | state      | warning  | its count is above zero                              |
| `stuck.unleased`               | state      | error    | its count is above zero                              |
| `cost.unledgered_drafts`       | occurrence | warning  | a reclaimed run had a draft that could not be costed |
| `reclaim.performed`            | occurrence | warning  | this sweep reclaimed at least one run                |
| `clock.skew`                   | state      | warning  | sweep and database clocks differ by over 15 seconds  |
| `alerting.delivery_test`       | occurrence | info     | only from `alert-test`                               |

_Table 3: Catalogue of recovery findings._

In observe-only mode `reclaim.backlog` is a warning, because nothing was meant
to be reclaimed. A state condition that is not active is published as clear. A
sweep that never starts publishes nothing; the heartbeat covers that. The
catalogue's `runbook` field names these anchors:
[`sweep.failed`](#runbook-sweep-failed),
[`sweep.observation_incomplete`](#runbook-sweep-observation-incomplete),
[`reclaim.refused_mass_expiry`](#runbook-reclaim-refused-mass-expiry),
[`reclaim.backlog`](#runbook-reclaim-backlog),
[`stuck.pending_unclaimed`](#runbook-stuck-pending-unclaimed),
[`stuck.review_overdue`](#runbook-stuck-review-overdue),
[`stuck.unleased`](#runbook-stuck-unleased),
[`cost.unledgered_drafts`](#runbook-cost-unledgered-drafts),
[`reclaim.performed`](#runbook-reclaim-performed),
[`clock.skew`](#runbook-clock-skew), and
[`alerting.delivery_test`](#runbook-alerting-delivery-test).

#### Alert adapters and payload allow-list

`StructuredLogAlertAdapter` and `StructuredLogHeartbeatAdapter`
(`episodic/alerting/structured_log.py`) write `alert_finding` and
`alert_heartbeat` events through `log_event`. They are always installed, so
findings remain in the deployment's log pipeline whatever external provider is
selected; their receipt is always delivered because the log port cannot report
a downstream pipeline failure. When `EPISODIC_ALERT_PROVIDER=sentry`,
`build_alert_ports` in `episodic/maintenance/run_recovery_alerting.py` wraps
the log adapters and `SentryAlertAdapter` in `FanoutAlertAdapter` and
`FanoutHeartbeatAdapter`. Fan-out delivers to every adapter, preserves the
first fixed failure code, and reports the combined provider label; one
adapter's failure does not stop another.

`SentryAlertAdapter` (`episodic/alerting/sentry.py`) calls Sentry's documented
HTTP endpoints directly through an injected `httpx.AsyncClient`. It does not use
`sentry-sdk`, so a short-lived Job gets a per-request receipt and cannot lose
a background queue at exit. `episodic/alerting/sentry_protocol.py` owns DSN
parsing and wire payloads without an HTTP client dependency. The DSN is parsed
once, its public key is excluded from representations, and it is never logged.

- **Heartbeat.** Two check-ins POST to the cron check-in URL for monitor
  `generation-run-recovery`: `status=in_progress`, then `ok` or `error`, linked
  by `check_in_id`. The first carries the monitor configuration derived from
  `GENERATION_RUN_RECOVERY_SCHEDULE`: `checkin_margin` 2 minutes, `max_runtime`
  5 minutes, `failure_issue_threshold` 2, `recovery_threshold` 1, and time zone
  UTC. `ok` means outcome `completed` or `refused`. `alert-test` uses monitor
  `generation-run-recovery-test`.
- **Findings.** The adapter sends one envelope request per active finding,
  each carrying one event item, because Sentry permits at most one `event` item
  per envelope. It dispatches all active envelopes concurrently before
  inspecting receipts, so a slow request cannot starve later findings such as
  `cost.unledgered_drafts`; `delivered` means every request was acknowledged.
  `fingerprint` is `[source, condition, scope]`; `level` is `fatal` for
  `critical` and otherwise the lowercase severity; `message` is the catalogue
  summary. An occurrence uses its `occurrence_id` as `event_id`, so a retried
  request is not a second event; a state finding uses a deterministic event
  identifier from its identity and evaluation instant. Clear state findings
  send nothing, because a DSN cannot resolve an issue; the log report remains
  the authoritative statement of current state.
- **Delivery.** Each request has a five-second timeout and at most two
  attempts, with a second attempt only after a transport error or a 5xx status.
  A 429 or other 4xx fails at once. The receipt records the status code or a
  fixed failure code and never a response body or the DSN. The sweep gives the
  heartbeat start five seconds before observation. The twenty-second alert
  phase budget is split: findings get the phase budget minus a reserved
  heartbeat-finish budget, and the finish gets the smaller of ten seconds or
  half the phase budget. Each delivery call has its own timeout, so a hanging
  findings provider cannot consume the heartbeat finish. Adapter exceptions and
  timeouts become failed receipts, so alerting never changes what a sweep
  reclaims.
- **Payload allow-list.** An event contains only `event_id`, `timestamp`,
  `level`, `message`, `fingerprint`, and `tags`. Tags are limited to `source`,
  `condition`, `scope`, `kind`, `severity`, `runbook`, `is_active`, optional
  `since` and `count`, and the catalogue's scalar attributes `outcome`,
  `reclaimable`, `backlog_count`, and `overdue`. No run, episode, series, or
  tenant identifier, stored text, exception message, owner value, hostname, or
  connection string can enter a payload.

Sentry is the provisional first provider and is qualified in
[ADR-0036][adr-0036]: the cron monitor fits the heartbeat well and events
notify adequately on a new finding, but a DSN cannot resolve an issue
explicitly, state recovery is delayed, and acceptance is neither assured
delivery nor proof that a person was told. Clear-state recovery is visible in
the logs. Independent alerts that must not depend on the sweep or its provider
remain owed work for roadmap items 6.3.2 and 6.3.4; see
[Generation-run recovery workload][recovery-workload] and ADR-0036.

To add a provider:

1. Implement `OperationalAlertPort` and `HeartbeatPort` in a new module under
   `episodic/alerting/`, or reuse one adapter object where both fit. Return a
   `DeliveryReceipt` with a fixed failure code, catch transport errors rather
   than raise them, and enforce a request timeout.
2. Build payloads from an explicit allow-list of the finding and heartbeat
   fields. Never send run, episode, or tenant identifiers, free text, exception
   messages, the owner value, hostnames, connection strings, credentials, or
   response bodies.
3. Register the module in Hecate as an `outbound_adapter` (or its appropriate
   group), and add tests with a loopback HTTP server covering delivery,
   retry/failure receipts, payload shape, and credential redaction.
4. Extend `EPISODIC_ALERT_PROVIDER` validation in
   `episodic/maintenance/run_recovery_settings.py`, the provider choice in
   `build_alert_ports`, the chart's `runRecovery.alerting.provider` schema, and
   this section. When using an external provider, update the egress and route
   documentation and repeat `alert-test` with the owner.

#### Runbook entries

Each entry names the diagnosis, the action, and the verification. The report's
`sample_run_ids` are for operator follow-up only and never appear in an alert.

##### Runbook: sweep failed

**Diagnosis.** The finding is active when a sweep report's outcome is `error` or
`interrupted`. `error` means a reclamation batch raised, logged as
`generation_run_recovery.reclaim_failed` with `error_type`, or an ordinary
observation exception, logged as `generation_run_recovery.sweep_failed`;
inspect both log entries. `interrupted` means `SIGTERM`/`SIGINT` or the
120-second operation budget expired. An open batch rolled back; batches
committed before the fault stand. A failure before a report exists prints
`{"schema": 1, "outcome": "error", "error_type": "..."}` and is visible through
the failed Job and missed heartbeat instead.

**Action.** Read the Job logs and the report line. If the cause is a database
connection, lock, or query fault, repair it and rerun one sweep; do not reset
rows, rewrite lease fields, or delete events. If the stop was deliberate, do
nothing. If the timeout recurred, investigate database latency and the volume
of reclaimable runs before rerunning.

**Verification.** The next sweep reports `completed` (or an expected
`refused`), the heartbeat finishes `ok`, and this finding clears. Runs in
committed batches remain failed; they are not retried or reassigned.

##### Runbook: sweep observation incomplete

**Diagnosis.** The report has `outcome: incomplete` and
`observation_complete: false`, meaning observation reached the 200-page ceiling
of 500 runs (100,000 non-terminal runs). The sweep skipped reclamation when
observation was incomplete.

**Action.** Treat this as urgent. Use the report's counts and database queries
to find the non-terminal backlog and stop new runaway creation or address the
stuck shape. The page ceiling is deliberate protection; do not raise it ad hoc.
If the deployment legitimately exceeds it, plan a reviewed code change.

**Verification.** A later report has `observation_complete: true` and outcome
`completed` or `refused`, with `non_terminal` below the ceiling; this finding
clears.

##### Runbook: reclaim refused mass expiry

**Diagnosis.** The report has `outcome: refused` and `reclaimable` greater than
`max_reclaim` (20 by default and in the chart). The sweep made no writes.
Common causes are a clock fault, a release without the execution deadline, too
short a lease configuration, or many crashed workers. Check `clock.skew`,
recent deployments, lease settings, database time, and the reclaimable count.
The finding is critical, and committed reclamation cannot be undone.

**Action.** Do not blindly raise the limit. Confirm the candidates are
genuinely orphaned and fix the root cause first. Only then may the owner run
`episodic-run-recovery sweep --max-reclaim <n>` by hand with `n` at least the
observed reclaimable count; stopping it with `SIGTERM` leaves committed batches
standing and rolls back the open one.

**Verification.** The manual report has `outcome: completed` and the expected
`reclaimed` count, with `backlog.overdue` zero. The next scheduled sweep finds
nothing reclaimable and this finding clears.

##### Runbook: reclaim backlog

**Diagnosis.** The finding is active when overdue reclaimable runs remain after
reclamation: `backlog.overdue > 0`. In reclaim mode, candidates can be skipped
by `FOR UPDATE SKIP LOCKED` while another transaction holds their row, or
dropped by the post-lock checkpoint recheck. In observe-only mode the backlog
is expected and published as a warning because nothing was meant to be
reclaimed.

**Action.** In observe-only mode no action is needed beyond the rollout plan.
In reclaim mode, inspect active transactions and locks with `pg_stat_activity`
and `pg_locks`; resolve the long-held lock or stalled worker transaction and
let the next sweep run. Do not force-unlock or update run rows by hand.

**Verification.** The next reclaim sweep reports `backlog.overdue: 0` (or the
observe-only warning disappears after automatic reclaim is enabled), and this
finding clears.

##### Runbook: stuck pending unclaimed

**Diagnosis.** One or more `pending` runs have been pending for at least four
hours. Use the report's `sample_run_ids` to inspect the runs, their events, and
launcher logs. A pending run is never failed automatically because it may still
be claimable; a same-key replay does not re-offer a run while the 24-hour HTTP
idempotency record is completed.

**Action.** Confirm that no launcher can claim the run. Then fail that one run
with `episodic-run-recovery fail-pending RUN_ID` (the default minimum age is
14,400 seconds). The command records `operator.abandoned`; it does not fail
runs automatically or in a batch. The run keeps its idempotency key, so the
client must start a new attempt with a new key.

**Verification.** The command prints `status: failed` and
`error_category: operator.abandoned`; the run has one `run.failed` event and
its status is terminal. The next report's `pending_unclaimed` count falls and
the finding eventually clears.

##### Runbook: stuck review overdue

**Diagnosis.** A run has an open review checkpoint in `created` older than 72
hours. The run may be `running` with an expired lease, but reclamation guards
it out; the report lists sample identifiers. Check the checkpoint's
`created_at` and owning run with `sample_run_ids`.

**Action.** Route the run to its reviewer or owner and resolve the checkpoint
through `POST /v1/generation-runs/{run_id}/checkpoint` with one of the allowed
actions. Do not delete the checkpoint or force the run terminal while reviewer
work is open. If the workflow cannot resume, escalate to the operational owner;
roadmap item 2.6.6 will replace this age threshold with a checkpoint deadline.

**Verification.** The checkpoint is terminal and the run proceeds or ends
normally; no open checkpoint remains older than 72 hours and this finding
clears.

##### Runbook: stuck unleased

**Diagnosis.** A non-terminal run matches neither pending, a reclaimable lease,
nor a running lease: it is `running` without a lease or is `paused`, and has
persisted in that state for at least 15 minutes. No production code writes
either state today. Use `sample_run_ids` and the event log to identify any new
writer, manual SQL, migration fault, or data anomaly.

**Action.** Do not mutate the run automatically. Fix the code path that created
the shape, or escalate to the owner if a new paused or review workflow owns it.
The classifier measures the condition from `started_at`, then `updated_at`, then
`created_at`.

**Verification.** The run reaches an expected state with a valid lease or
terminal status, or the faulty writer is removed; a later sweep reports zero
`unleased` runs and this finding clears.

##### Runbook: cost unledgered drafts

**Diagnosis.** This occurrence is emitted when a sweep reclaimed a run whose
`draft.generated` event could not be costed: the event predates provider
metadata or lacks usable provider/model/response/usage fields, or no recorder
was available. The report's `unledgered_drafts` count gives the total for the
sweep.

**Action.** Treat the provider spend as outside the ledger. Reconcile the
affected runs with provider billing rather than inventing a price, and ensure
the API or worker release that writes provider fields is deployed before more
drafts are reclaimed. Do not insert guessed ledger entries.

**Verification.** Later reclaimed drafts produce cost entries and reports with
`unledgered_drafts: 0`; the occurrence is not repeated for those drafts.

##### Runbook: reclaim performed

**Diagnosis.** This occurrence is emitted when a sweep reclaimed one or more
expired leases. Confirm the `run.failed` events with category
`launcher.lease_expired` around the sweep and check for API process restarts,
out-of-memory kills, or worker loss.

**Action.** No manual reclamation is required. Notify the client to start a new
run with a new idempotency key if it needs the script; the reclaimed draft's
cost is recorded when possible. Repeated occurrences warrant the independent
API-restart and timeout alerts.

**Verification.** Each affected run is `failed` with `current_node: null` and a
non-null `ended_at`, has exactly one `run.failed` event, and is absent from the
next sweep's reclaimable set.

##### Runbook: clock skew

**Diagnosis.** The absolute value of the report's `clock_offset_seconds`
exceeds 15 seconds. The value is the sweep host's clock minus the database's
`now()` when the first observation page arrives; a slow first query can
contribute. Classification itself uses the database instant, not the host clock.

**Action.** Check NTP time synchronization on the database server and the
Kubernetes nodes, and check database latency. Correct the clock source or query
latency; do not adjust lease or stuck thresholds to compensate.

**Verification.** A later sweep reports `clock_offset_seconds` within 15
seconds of zero and this finding clears.

##### Runbook: alerting delivery test

**Diagnosis.** This info occurrence is emitted only by
`episodic-run-recovery alert-test`. That command needs no database or pricing
directory; it sends a complete heartbeat to monitor
`generation-run-recovery-test` and one `alerting.delivery_test` occurrence,
prints the receipts as JSON, and exits 0 when every request is acknowledged or
3 otherwise. Use the same settings as the CronJob.

**Action.** During rollout, run `episodic-run-recovery alert-test` after
configuring the provider route. If it fails, inspect the fixed failure code in
the receipt, the DSN, provider quota or monitor state, alert rules, and egress
to the ingest host; fix the cause and repeat. Have the operational owner
acknowledge the test alert in the provider, then record that date in
`runRecovery.alertRouteVerifiedOn` before setting `observeOnly: false`. Repeat
the test whenever the provider, route, or owner changes. This is the rollout
test alert; it proves provider acknowledgement, not that a person acted.

**Verification.** All three receipts report `delivered: true` and the command
exits 0; the owner acknowledges the alert; the chart carries the
acknowledgement date. The occurrence itself is not a failure.

##### Runbook: emergency stop

**Action.** To stop recovery immediately, suspend the CronJob and delete its
running Jobs in this order:

```bash
kubectl patch cronjob <name>-run-recovery -p '{"spec":{"suspend":true}}'
kubectl delete jobs -l app.kubernetes.io/name=<name>-run-recovery
```

Suspension stops the next tick but does not affect a Job already started.
Deleting the Jobs sends `SIGTERM` to their Pods, which roll back the open
batch, print a report with outcome `interrupted`, and exit within the 30-second
grace period; if a Pod is killed instead, the database rolls the open batch
back. Batches committed before the stop stand, and a reclaimed run cannot be
revived. `helm upgrade --set runRecovery.enabled=false` also removes the
CronJob and its Jobs, but takes longer to apply.

**Verification.** The CronJob shows `spec.suspend: true`, no Job or Pod matches
the recovery label, and no new Job appears on the next tick. Any interrupted
Job has an `interrupted` report; committed failures remain as recorded.

[adr-0036]: adrs/adr-0036-operational-alerting-port-and-provisional-sentry-adapter.md
[recovery-workload]: infrastructure-design.md#generation-run-recovery-workload

### Maintainer rules

- Keep the planner strict: parse model output into typed DTOs immediately and
  raise deterministic validation errors for malformed JSON.
- Keep model-tier selection in `GenerationOrchestrationConfig`. Cost-accounting
  side effects belong behind the optional `CostRecorder` collaborator, and
  orchestration code may depend on `episodic.cost.recorder` but not on
  `episodic.cost.ports` or concrete cost adapters.
- Keep LangGraph nodes dependent on ports and orchestration DTOs only. Tool
  implementations may call generation services, but the graph should see only
  `ToolExecutorPort`.
- Persist suspend state through `CheckpointPort` and resume external task
  results through `TaskResumePort`. Do not import SQLAlchemy, Celery, Falcon,
  or provider adapters into graph nodes.
- Build idempotency keys by constructing a `WorkflowStepIdentity` containing
  the workflow id, workflow type, step name, and action id, then passing that
  identity plus a separate `attempt` retry count to
  `build_workflow_step_idempotency_key(...)`.
- In-memory checkpoints are for tests only. They use an injected clock and an
  `asyncio.Lock` to model first-write-wins idempotency, but they do not evict
  entries or coordinate across processes.
- Durable checkpoints rely on the `workflow_checkpoints.idempotency_key`
  uniqueness constraint. The SQLAlchemy adapter attempts the insert first and
  falls back to loading the existing row only when the database reports a
  duplicate key.
- Treat `ShowNotesToolExecutor` and `GuestBiosToolExecutor` as tool adapters,
  not as special cases that other orchestration code may import around. Use
  `RoutingToolExecutor` when one orchestration run needs to dispatch multiple
  action kinds.

### Testing the orchestration slice

- Unit coverage for DTO validation, planner behaviour, orchestration dispatch,
  show-notes execution, guest-bio execution, and properties lives in the focused
  `tests/test_orchestration_*.py`, `tests/test_show_notes_executor.py`, and
  `tests/test_guest_bios_executor.py` modules.
- Issue `#72` property coverage lives in
  `tests/test_orchestration_properties.py` and the focused sibling modules for
  config/model-tier boundaries, planner format errors, and LangGraph invariants.
- `tests/test_generation_orchestration_snapshots.py` pins planner format-error
  messages and orchestration artefacts with Syrupy snapshots.
- LangGraph seam coverage lives in
  `tests/test_generation_orchestration_langgraph.py`.
- Behavioural coverage lives in
  `tests/features/generation_orchestration.feature` and
  `tests/steps/test_generation_orchestration_steps.py`.
- The orchestration behaviour scenario uses Vidai Mock to return two distinct
  responses from one OpenAI-compatible endpoint: the first for structured
  planning, and the second for the show-notes tool call. Keep that fixture
  model-driven so prompt wording can evolve without breaking the scenario.
- Durable checkpoint coverage lives in
  `tests/canonical_storage/test_workflow_checkpoints.py` and uses py-pglite via
  the migrated SQLAlchemy fixtures.

## Cost accounting and pricing snapshots

`episodic.cost` owns the cost-accounting ports and their adapters.
`PricingCataloguePort` resolves a `PricingSnapshot` for a subject;
`FilePricingCatalogue` is the file-backed adapter and parses schema-version-1
cards strictly, rejecting unknown keys, legacy fields, and malformed rates with
`PricingCatalogueError` that names the file. Constructing the adapter loads and
validates every card, so a broken catalogue fails at start-up and the `resolve`
query performs no file I/O. `PricingSnapshotRepository` persists and reads
snapshots, and `SqlAlchemyPricingSnapshotStore` implements it inside the
canonical unit of work. The store performs no reporting; the unit of work wraps
it in `InstrumentedPricingSnapshotRepository`
(`episodic/cost/storage/pricing_snapshot_telemetry.py`), which emits the
counters, latency observations, and spans. `CostRecorder` composes the ledger,
snapshot repository, catalogue, and `PricingEngine`, and prices a pinned call
from the stored row rather than from the card file. `record_provider_call`
reads an existing pin in `_read_pinned_snapshot`, then persists an unpinned
snapshot in `_persist_snapshot` before the ledger write, so the write is named
at the call site rather than hidden in a lookup helper.

### Snapshot identity and integrity

`PricingSnapshot` is a frozen value object whose `content_hash` is derived in
`__post_init__`; adapters never supply one. `ensure` inserts with
`ON CONFLICT ON CONSTRAINT uq_pricing_snapshots_content_hash DO NOTHING
RETURNING id`
and falls back to a `SELECT` by content hash, so identical content always maps
to one identifier and an existing row is never rewritten. `get` rebuilds the
snapshot from the stored columns, recomputes the hash, and raises
`PricingSnapshotIntegrityError` when the two differ. A missing identifier raises
`PricingSnapshotNotFoundError`; both derive from `PricingSnapshotError`, which
the launcher maps to `cost.pricing_snapshot`.

The instrumented repository emits the `pricing_snapshot.ensure` and
`pricing_snapshot.get` counters with `operation` and `outcome` labels, plus
matching `*.duration_ms` latency observations. Each observation times the whole
delegate call, so the duration operators use to spot database trouble includes
statement construction, which a persistence-only timer would hide. The store
itself reads no clock and writes no metric, so a test or a script can call it
with no sink at all.

Labels are limited to the fixed `operation`, `outcome`, and `failure_category`
values, the last being `pricing_snapshot.integrity`,
`pricing_snapshot.not_found`, or `pricing_snapshot.tampered`; a snapshot
identifier appears on the span only. Extracting the decorator from the store
preserved the ensure vocabulary, so dashboards and alerts that match the
`pricing_snapshot.ensure` counter, latency, and span names keep working.

A driver-level integrity failure outside the content hash, such as a
primary-key conflict, is not reclassified. It propagates as
`sqlalchemy.exc.IntegrityError` while a conflicted content hash without a
stored row raises `PricingSnapshotIntegrityError`, so callers can tell a
storage fault from untrustworthy pricing content.

### Telemetry changes since the comparison base

The vocabulary above is not the one the store emitted at `7e4704cf`. A
dashboard or alert keyed on a retired signal does not fail loudly; it simply
stops matching, so each one needs a deliberate migration. The new signals are
not drop-in equivalents of the names they replace.

| Retired signal                                                                                                   | Status now                                                                                                                                                                                                                                                                                                                                                                      |
| ---------------------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `pricing_snapshot.input_validation` counter and span, labelled `failure_category=pricing_snapshot.input_invalid` | Retired with no replacement. A snapshot is now a validated value object, so the store never receives the naive instant whose encoding used to fail. An unusable rate card fails earlier, while the runtime builds the catalogue, as `PricingCatalogueError`; that error is a `ValueError`, not a `PricingSnapshotError`, so the launcher's taxonomy reports it as `unexpected`. |
| `outcome=collision` and `failure_category=pricing_snapshot.collision` on `pricing_snapshot.ensure`               | Retired, and the two cases it named are now distinct. Byte-identical content at a shared hash is a reuse (`outcome=reused`); a stored row that does not match its hash is a failure (`outcome=error` with `failure_category=pricing_snapshot.integrity`).                                                                                                                       |
| `failure_category=pricing_snapshot.integrity` for any `IntegrityError`                                           | Same label, wider meaning: it now also covers a stored row failing verification, not only a driver-level constraint failure.                                                                                                                                                                                                                                                    |

The `pricing_snapshot.ensure` counter, its
`pricing_snapshot.ensure.duration_ms` observation, and the
`pricing_snapshot.ensure_snapshot` span keep their names. The
`pricing_snapshot.get` counter, `pricing_snapshot.get.duration_ms` observation,
and `pricing_snapshot.get_snapshot` span are new, together with the
`pricing_snapshot.not_found` and `pricing_snapshot.tampered` categories a read
can report.

### Schema version 1 canonical form

The canonical document is the JSON object defined by
`PRICING_SNAPSHOT_V1_FIELDS` and encoded with
`episodic.json_canonicalization.canonical_json_bytes`. Instants are UTC strings
with exactly six fractional digits, absent optional fields are `null`, and a
source document is represented by its media type and SHA-256 digest. The hash is
`sha256:` followed by the lowercase digest. ADR-028 records the normative
encoding rules and test vectors; a new schema version defines its own field
tuple and encoder, so adding a field never changes the hash of a version 1 row.

### Metric vocabulary and units

Metric names are validated against `^[a-z][a-z0-9_]{0,63}$` but are not a
closed set, because no TTS usage producer exists yet. Each rate carries a
`UsageUnit` from `token`, `character`, `millisecond`, or `request`. The
recommended vocabulary is:

- LLM: `input_tokens`, `output_tokens`, `cached_input_tokens`,
  `cache_write_tokens`, `reasoning_tokens`, `audio_input_tokens`, and
  `audio_output_tokens`.
- TTS: `input_characters`, `output_characters`, and
  `output_audio_milliseconds`.
- Helper services: `requests`.

`episodic.llm.openai_validation` makes cached and audio token counts mutually
exclusive with their parent metric before pricing, so a card never needs a rate
for a modality the provider did not report.

### Cost timestamps and provider types

Cost types carry instants as timezone-aware `datetime` values, never as strings:

- `ProviderCallUsage.started_at` (`None` when the adapter does not capture a
  call start)
- `ProviderCallRecord.recorded_at`
- `ProviderCallLedgerEntry.recorded_at`
- `TaskRollupLedgerEntry.recorded_at`
- `PricingSnapshot.retrieved_at` and `PricingSnapshot.effective_from` (the
  latter may be `None`)

Each type checks its instants at construction with `require_aware` from
`episodic.cost._time`, which raises `ValueError` for a value without a UTC
offset and `TypeError` for a value that is not a `datetime`.
`SqlAlchemyCostLedgerStore.pin_run_pricing` applies the same check to
`pinned_at`. `CostRecorder.pin_run_pricing(at=...)` and
`CostRecorder.finalize_run(recorded_at=...)` validate their optional captured
instants the same way; draft cost paths pass the captured provider call start or
`draft.generated` event instant, while terminal run and failure-event
timestamps keep the terminal transaction or sweep instant. The embedded
`pricing_snapshot` payload encodes `retrieved_at` and `effective_from` as
ISO-8601 strings and `pricing_snapshot_from_payload` parses them through
`parse_instant`, rejecting a naive or malformed instant as an unledgered draft.
ISO-8601 strings are parsed only at the pricing-catalogue file boundary, where
`parse_instant` reads rate cards and the loader names the offending file.

`ProviderCallRecord.provider_type` and `ProviderCallLedgerEntry.provider_type`
are `PricedService` members. Construction raises `ValueError` for a plain
string, even one that spells a member's value, so a caller holding a wire
string converts it with `PricedService(value)` before constructing the record.

### Test fixtures

`tests/fixtures/cost.py` provides `v1_pricing_snapshot()` for store and
recorder tests. `tests/steps/pricing_snapshots_support.py` writes temporary
cards and drives the real recorder over py-pglite for the behavioural scenarios,
`tests/test_cost_pricing_snapshot_payload.py` covers the
`pricing_snapshot_payload` / `pricing_snapshot_from_payload` round trip and
tamper rejection, and `tests/test_shipped_pricing_cards.py` loads the shipped
directory and asserts the corrected cached-input rate.

### Pricing-source discovery

The discovery path keeps each responsibility in its own module:

- `episodic/cost/discovering_catalogue.py` owns the immutable view and pure
  resolution; `episodic/cost/pricing_selection.py` owns shared effective-date
  selection and `next_revision` dating.
- `episodic/cost/pricing_discovery.py` fetches one binding's OpenAPI and plans
  documents and builds its snapshot; `episodic/cost/sla4oai_reference.py`
  resolves `info.x-sla`; `sla4oai_document.py` owns the immutable model,
  `safe_json_pointer` redaction of document-supplied pointer tokens (only
  origin-marked `SchemaToken` values and integer indices are retained), and
  JSON pointer escaping; `sla4oai_parsing.py`, `sla4oai_terms.py`,
  `sla4oai_pricing.py`, and `sla4oai_refusals.py` enforce dialect,
  exact-pricing rules, and their shared refusal shape. Its `*` path matcher is
  an iterative, bounded-time matcher rather than a backtracking regular
  expression. `pricing_amounts.py` reduces numerator and denominator with
  `math.gcd` before `MeteredRate.reduced` applies its range check, and
  `sla4oai_parsing._validate_amount_scales` validates only decimal scale,
  leaving the rate bound to `_rate_from_overage` with the actual overage count.
- `pricing_discovery_ports.py` owns the `PricingRevisionLedgerPort`,
  `PricingDocumentFetcherPort`, `SubjectRevisions`, and `RateCardCatalogue`
  protocols; `pricing_discovery_observation.py` owns the shared tracer,
  latency, transition-log vocabulary, and `PricingRefreshObserver` (with the
  narrow `RefreshObserver` protocol), which records outcome metrics, pass
  health, last-success age, staleness alarm logs, and revision-ledger metrics.
  The `staleness_alerted` flag belongs to `BindingSchedule` and changes only
  through `advance_binding` and `mark_staleness_alarm` in
  `pricing_refresh_state.py`; `record_pass` returns no scheduling state and
  logs staleness alarms reported in `RefreshPassObservation`.
- The `episodic/cost/pricing_catalogue/` adapters decode strictly in
  `_decoding.py`, validate origins in `_origins.py`, fetch over HTTP in
  `http_fetcher.py`, and load bindings in `evaluator_bindings.py`. The strict
  decoder translates `decimal.DecimalException` and YAML `RecursionError` into
  bounded decode failures. Origin canonicalization uses the same IDNA policy as
  HTTPX for non-ASCII hosts, canonicalizes IP literals before DNS delimiter
  checks, validates the built request destination before sending, and maps
  `httpx.InvalidURL` to a fixed permanent `origin_refused` refusal.
- `episodic/cost/storage/pricing_revision_ledger.py` implements the revision
  ledger port, with `pricing_revision_ledger_subject.py` holding the
  advisory-locked latest/count/record operations and
  `pricing_revision_ledger_telemetry.py` supplying their bounded operation
  observations. `episodic/cost/pricing_refresh_state.py`,
  `pricing_refresh_ledger.py`, `pricing_refresh_archival.py`,
  `pricing_refresh_runtime.py`, and `pricing_refresher.py` own scheduling,
  revision caching and subject-locked recording, rate-card archival,
  `RefreshRuntime` and its result records, and the background pass.
  `RefreshRuntime` is a deliberate composition bag whose optional `observer`
  field replaces the default `PricingRefreshObserver` built from `observation`
  in `PricingDiscoveryRefresher.__init__`; the refresher does not construct a
  second observer. `RevisionLedgerCache` returns `LoadedRevisions` with a
  duplicate count and emits no telemetry; its `refresh_cache` method refreshes
  the private revision map, remembers a just-recorded revision, and exposes
  `cached_revisions` so a failed post-record reload can still publish committed
  revisions. `PricingDiscoveryRefresher._load_stored_revisions` refreshes the
  cache without changing schedules, states, observer calls, or metrics, and
  then applies the load to install revisions, log unavailable bindings, publish
  cached revisions for unavailable bindings, report duplicate counts through
  the observer, and apply due integrity outcomes. Duplicate keys are marked
  reported only in the apply step, so an interrupted load before apply reports
  them on the next pass. `run_pass` marks crossed staleness alarms inside
  `_pass_lock` through `_mark_pass_alarms`, and `_record_pass_observation` only
  builds the observation and calls the write-only observer. `RateCardArchiver`
  (behind the narrow `RateCardArchive` protocol) owns the per-process archive
  record, deferred retries that stop on ledger unavailability, and archive
  failure counting; `PricingDiscoveryRefresher` coordinates passes and injects
  both collaborators. `episodic/api/pricing_settings.py` validates the
  discovery settings described under "Runtime environment", and
  `episodic/api/pricing_runtime.py` is the composition root consuming
  `RuntimeConfig.pricing_discovery`. The Helm chart enables discovery by setting
  `config.PRICING_EVALUATOR_BINDINGS` and declaring a read-only volume and
  mount for the bindings file, because the container runs with
  `readOnlyRootFilesystem`.

The revision protocol is D7 in
[ADR-0041](adrs/adr-0041-pricing-source-discovery.md). `next_revision` stores
unchanged content as no revision, leaves the first revision undated, and dates
a changed revision at its fetch instant. A candidate fetched before the latest
effective instant (or, for an undated first revision, before its retrieval
instant) is stale and returns `None`; a later fetch at an equal dated instant
is clamped one microsecond after its predecessor. The ledger port owns short
transactions with five-, ten-, and fifteen-second lock, statement, and idle
timeouts. `subject_revisions` takes `pg_advisory_xact_lock` using a stable
64-bit key derived from SHA-256 of the canonical JSON of the subject's four
fields; never use Python's salted `hash()`. Its protocol exposes `latest()`,
`count_recent(since)`, and `record(snapshot)` so the churn check and record
share one locked transaction. A binding's revisions filter on its subject,
`source_kind='sla4oai_plan'`, and the presence of `openapi_uri` metadata, so
archived rate cards and legacy handwritten rows never appear. SQLSTATE `55P03`
and `57014` and connection errors map to the transient
`PricingLedgerUnavailableError`; `PricingSnapshotIntegrityError` remains
permanent. `revisions(subject)` returns every stored row: PostgreSQL's `now()`
default uses transaction-start time, so a `recorded_at` cursor could hide a
late-committing revision; the refresher instead reloads all rows and merges by
content hash. Adjacent stored rows with equal pricing content, tolerated after
an untestable race, are reported by the apply command to the observer for
`pricing_revision_duplicates_total{binding}` once per process. A per-binding
integrity failure during revision loading is returned without changing
schedules, states, observer calls, or metrics, then classified as permanent
`ledger_integrity` without aborting other bindings or rate-card archival; the
binding is skipped on the second load of the same pass, and the outcome is
applied only when its retry schedule is due so intervening passes neither
consume strikes nor move `next_attempt_at`. Refusal messages keep bounded
categories and origin names needed by operators but never echo document URIs,
paths, queries, references, untrusted header values, document-supplied keys or
values (including currency, metric, schema-colliding, and parser pointer keys),
decoder document keys or snippets, raw transport exception text, invalid port
text, invalid host spelling or scheme text, or raw malformed-URI and redirect
`Location` parser text. Explicit port zero is refused as `origin_refused` with
a fixed diagnostic rather than treated as the default port.
`uri_policy.split_uri_text` centralizes malformed-URI parsing refusals for the
CLI base URL and pricing origin policy. The additive index
`ix_pricing_snapshots_subject_effective` comes from Alembic revision
`20261218_000020`. Revision-ledger steps emit bounded
`pricing_revision.revisions`, `pricing_revision.subject_lock`,
`pricing_revision.latest`, `pricing_revision.count_recent`, and
`pricing_revision.record` spans with matching `.latency_ms` latency
observations. A real concurrent advisory-lock race needs two live PostgreSQL
backends and remains tracked by roadmap item `2.6.7`.

`pyyaml` is a runtime dependency in `pyproject.toml` because discovery decodes
YAML documents in production, and the strict decoder uses `decimal.Decimal` for
JSON floats, rejects duplicate keys and non-finite constants, translates
`decimal.DecimalException` and excessive YAML nesting (`RecursionError`) into
bounded decode failures, and configures PyYAML with a unique-key loader
restricted to the YAML 1.2 core subset. Anchors, aliases, explicit tags,
non-string keys, NUL characters, timestamps, sexagesimal, octal, hexadecimal,
merge, and value resolution are refused. Text must be UTF-8 without a
byte-order mark. Decode failures report a bounded reason without echoing
untrusted document keys or snippets. Accepted JSON and YAML media types and the
1 MiB OpenAPI and 262,144-byte plans caps are in D6 and D10 of ADR-0041;
`httpx.MockTransport` covers adapter edge cases, while real loopback sockets
cover the runtime path.

`PricingDiscoveryRefresher` is built only through
`_build_pricing_runtime(..., autostart=True)` in the LLM-configured runtime.
The composition root's `startup_hooks` launch `run_forever` and keep a strong
task reference; `shutdown_hooks` cancel and drain the task and close the HTTP
client before the database engine disposes. `autostart=False` is the test seam.
The refresher, its `PricingRefreshObserver` and `RateCardArchiver`
collaborators, `RevisionLedgerCache`, `DiscoveringPricingCatalogue`,
`SqlAlchemyPricingRevisionLedger`, and their protocol-dispatched methods
(including `_SqlAlchemySubjectRevisions` and dynamic private helpers) have
Skylos entry-point rules. Those rules record real callers through protocol
seams or `asyncio.create_task`; there is no temporary whitelist exception for
this work (D15).

Behavioural coverage lives in `tests/features/pricing_source_discovery.feature`
with scenarios in `tests/steps/test_pricing_source_discovery_steps.py`. Step
definitions are registered as pytest plugins from `tests/conftest.py` and split
across `pricing_source_discovery_given_steps.py`,
`pricing_source_discovery_step_definitions.py`, and
`pricing_source_discovery_failure_step_definitions.py` to keep each module
under 400 lines; `pricing_source_discovery_support.py` composes the runtime and
bindings, `pricing_source_discovery_documents.py` builds scenario documents,
`pricing_source_discovery_fixtures.py` holds shared constants and context, and
`pricing_source_discovery_evidence.py` holds ledger and archival assertions.
Shared loopback document servers live in
`tests/pricing_document_server_support.py` and are also used by the runtime
loopback tests. SLA4OAI fixtures live under `tests/fixtures/sla4oai/`, and the
state-machine and policy tests use the fake ledger and scripted sources in
`tests/cost_pricing_refresher_support.py` and
`tests/cost_pricing_refresh_test_support.py`.

Vidai Mock serves the inference path that exists: a chat completion through the
OpenAI-compatible adapter priced from an archived rate card. Vidai Mock 0.3.1
rejects `GET`, so it cannot serve OpenAPI or plans documents; those come from
loopback `ThreadingHTTPServer` fixtures over real sockets. Evaluator requests
are recorded directly as `ProviderCallRecord` values because no evaluator
client exists yet.

## LLM adapter boundary

`episodic.llm` now owns a richer outbound contract:

- `LLMRequest` carries the prompt text, optional system prompt, target model,
  provider operation (`chat_completions` or `responses`), token budget, and the
  provider-neutral `json_response` flag.
- `OpenAICompatibleLLMAdapter` implements `LLMPort` over explicit
  OpenAI-compatible HTTP calls, so OpenRouter-style chat completions and OpenAI
  Responses stay behind the same port.
- Token budgets are enforced twice: a preflight estimate rejects obviously
  impossible requests, and normalized provider usage is checked again after the
  response returns.
- `OpenAICompatibleLLMConfig(chars_per_token=...)` controls the preflight
  estimate. The value defaults to `4.0`, must be finite and greater than zero,
  and is applied as `ceil(len(prompt_text) / chars_per_token)` across the
  request prompt and optional system prompt. Tune it by comparing sampled
  prompt character counts with provider-reported input-token usage for the
  target model and prompt shape.
- Persisted `guardrails` belong to canonical profile/template state and are
  composed before the adapter call, not inside the vendor transport layer.
- `LLMRequest.json_response` requests a JSON object without surrounding prose
  or markdown fences. It does not define a JSON Schema or validate the
  application-level shape; callers validate that after receiving the response.
  An adapter must honour the request or fail explicitly when it is unsupported.
  The OpenAI-compatible adapter maps the flag onto the operation-specific
  provider shape: `response_format={"type": "json_object"}` for chat
  completions, and `text.format={"type": "json_object"}` for the Responses API.
- `OpenAIPayloadOptions` carries provider-specific request options applied to
  outbound payloads: `reasoning_effort` (read from `OPENAI_REASONING_EFFORT`),
  `service_tier` (read from `OPENAI_SERVICE_TIER`), and `token_limit_param`
  (read from `OPENAI_TOKEN_LIMIT_PARAM`, one of `max_tokens` or
  `max_completion_tokens`, defaulting to `max_tokens`).
  `OPENAI_TIMEOUT_SECONDS` bounds the total elapsed time of each adapter
  attempt and defaults to `30.0`; HTTPX's own per-operation timeouts are also
  set to that value, and a total attempt timeout is raised as
  `httpx.ReadTimeout`. `episodic.api.runtime_config` reads these settings and
  `episodic.api.runtime` builds the adapter configuration; the adapter applies
  the options to provider payloads and the timeout to HTTP requests.

The adapter opens one `llm.provider_retries` span around the HTTP retry loop,
including backoff. Each attempt opens its own `llm.provider_request` span and
emits one counter of the same name and one `llm.provider_request.duration_ms`
observation. An unexpected exception records `outcome=error` with
`failure_category=provider.unexpected_error`. Cancellation records
`outcome=cancelled` with `failure_category=provider.cancelled`. A deadline
refusal records `outcome=error` with
`failure_category=provider.deadline_exceeded`. When retries run out, the outer
span records `outcome=exhausted` and the last attempt's fixed failure category.
The `openai_adapter.retries_exhausted` counter increments once with the
operation and that category.

The preflight and post-response checks each log the configured
`chars_per_token` ratio on rejection. They increment
`openai_adapter.preflight_budget_exceeded` or
`openai_adapter.usage_budget_exceeded` once with the first exceeded limit as the
`reason` label (`input`, `output`, or `total`). Request payloads, credentials,
and token counts stay out of metric labels and span attributes.

`telemetry.py` owns the emission of these signals. `_observe_provider_retries`
wraps the retry loop, so `_send_with_retries` holds only the tenacity policy
and error translation. `_record_budget_rejection` logs and counts one rejection
for both budget checks, which keep only the choice of the first exceeded limit.

`_BudgetEnforcement` in `utils_config.py` carries the `chars_per_token` ratio
and metrics sink. The adapter builds one at construction and passes it to both
budget checks. It is private to this adapter package; add to it only settings
that both checks share.

### OpenAI-compatible adapter package layout

`episodic.llm.openai_adapter` is the compatibility facade exported to callers.
The implementation lives in the outbound-adapter package
`episodic.llm.openai_api`, whose modules split transport concerns by
responsibility. Keep the split focused on adapter reuse points: request
construction, response normalization, and validation helpers are imported both
by the facade compatibility tests and by the async adapter, while the adapter
module remains responsible for HTTP lifecycle and retry orchestration.

- `adapter.py` owns `OpenAICompatibleLLMConfig`,
  `OpenAICompatibleLLMAdapter`, HTTP client lifecycle, and the retry loop.
- `attempt.py` owns the immutable `ProviderAttempt` request context and
  `_require_attempt_fits`, which enforce deadline admission before retry
  scheduling and again at the send boundary. It re-exports the domain-owned
  `PROVIDER_START_HEADROOM_SECONDS`
  (`episodic/canonical/execution_deadline.py`) so the adapter and runtime
  configuration share the one-second start headroom; the adapter is the sole
  production caller and tests import the constant to model the same boundary.
- `request.py` coerces provider operations and builds the operation-specific
  endpoint path and JSON payload.
- `response.py` classifies HTTP status codes, decodes JSON bodies, and
  normalizes OpenAI-compatible payloads through `openai_client` adapters.
- `telemetry.py` observes individual HTTP attempts and provider response
  validation, and classifies failures for both attempt and retry-loop spans.
- `utils.py` is a façade over four helper modules and re-exports their
  functions for existing callers: `utils_config.py` validates configuration,
  `utils_preflight.py` estimates preflight token counts and enforces the input
  budget, `utils_usage.py` checks concrete provider usage against the budget,
  and `utils_logging.py` emits structured diagnostic logs.
- `__init__.py` is a package namespace for these internal helpers; depend on
  the facade or the `LLMPort` contract rather than importing helper functions
  directly.

`episodic.llm.openai_validation` normalizes raw provider usage into the
canonical `ProviderCallUsage.usage_metrics` used for cost accounting. Cached
and audio token counts are subsets of the prompt and completion totals, so they
are made mutually exclusive with the parent metric: subset counts are
subtracted from `input_tokens`/`output_tokens` and priced under their own rates
(`cached_input_tokens`, `audio_input_tokens`, `audio_output_tokens`). Reasoning
tokens remain inside `output_tokens` and are never priced as a separate metric.
A zero-valued optional metric is omitted entirely, so a pricing snapshot never
needs a rate for a modality the provider did not report.

## Multi-source ingestion

The multi-source ingestion service normalizes heterogeneous source documents,
applies source weighting heuristics, resolves conflicts, and merges the result
into a canonical TEI episode. The service is implemented as an orchestrator (
`ingest_multi_source`) that composes around the existing low-level
`ingest_sources` persistence function.

### Port protocols

Three Protocol-based interfaces in `episodic/canonical/ingestion_ports.py`
define the pipeline extension points:

- `SourceNormalizer` — converts a `RawSourceInput` into a `NormalizedSource`
  containing a TEI XML fragment and quality, freshness, and reliability scores.
- `WeightingStrategy` — computes a `WeightingResult` for each normalized
  source using series-level configuration coefficients.
- `ConflictResolver` — produces a `ConflictOutcome` that selects preferred
  sources, rejects lower-weighted alternatives, and merges the canonical TEI.

### Reference adapters

Reference implementations in `episodic/canonical/adapters/` are suitable for
testing and initial deployments:

- `InMemorySourceNormalizer` — assigns quality, freshness, and reliability
  scores based on source type defaults. Known types and their defaults:
  - `transcript`: quality=0.9, freshness=0.8, reliability=0.9
  - `brief`: quality=0.8, freshness=0.7, reliability=0.8
  - `rss`: quality=0.6, freshness=1.0, reliability=0.5
  - `press_release`: quality=0.7, freshness=0.6, reliability=0.7
  - `research_notes`: quality=0.5, freshness=0.5, reliability=0.6
  - Unknown types receive mid-range fallback scores (0.5 each).
- `DefaultWeightingStrategy` — computes a weighted average using
  coefficients from the series configuration or defaults. The configuration
  dictionary may contain a `"weighting"` key with `"quality_coefficient"`
  (default 0.5), `"freshness_coefficient"` (default 0.3), and
  `"reliability_coefficient"` (default 0.2). Pass optional `metrics=` when
  constructing the strategy so production deployments can wire
  `CpuTaskExecutorMetricsPort` through to the environment-built executor.
- `HighestWeightConflictResolver` — selects the highest-weighted source as
  canonical; all others are rejected with provenance preserved.

### Orchestration flow

```python
from episodic.canonical.adapters import (
    DefaultWeightingStrategy,
    HighestWeightConflictResolver,
    InMemorySourceNormalizer,
)
from episodic.canonical.ingestion import MultiSourceRequest, RawSourceInput
from episodic.canonical.ingestion_service import (
    IngestionPipeline,
    ingest_multi_source,
)

pipeline = IngestionPipeline(
    normalizer=InMemorySourceNormalizer(),
    weighting=DefaultWeightingStrategy(),
    resolver=HighestWeightConflictResolver(),
)
request = MultiSourceRequest(
    raw_sources=[...],
    series_slug="my-series",
    requested_by="user@example.com",
)
async with SqlAlchemyUnitOfWork(session_factory) as uow:
    episode = await ingest_multi_source(uow, profile, request, pipeline)
```

### TEI header provenance metadata

TEI header provenance is built in `episodic/canonical/provenance.py` and
applied by `ingest_sources` in `episodic/canonical/services.py`.

- `build_tei_header_provenance()` generates a stable provenance payload with
  capture context, source priorities, ingestion timestamp, and reviewer
  identities.
- `merge_tei_header_provenance()` attaches that payload under the
  `episodic_provenance` key in the parsed TEI header dictionary.
- Source priorities are sorted by descending weight, preserving source input
  order for ties.
- `capture_context` currently uses `source_ingestion`; `script_generation` is
  reserved for future generation workflows and must reuse the same builder.

### Implementing custom adapters

To implement a custom adapter, create a class that satisfies the corresponding
protocol. For example, a custom normalizer for RSS feeds:

```python
class RssNormalizer:
    async def normalize(self, raw_source: RawSourceInput) -> NormalizedSource:
        # Parse RSS XML, extract title and content, build TEI fragment.
        ...
```

The adapter can then be passed to `IngestionPipeline` in place of the reference
normalizer.

## Logging

`episodic.logging` is the project's logging port. Call sites obtain a
`LoggerHandle` through `get_logger` (or the stdlib-compatible `getLogger`
alias) and emit through `log_debug`, `log_info`, `log_warning`, `log_error`, or
`log_exception`. Pass percent-style templates and arguments to the port; it
eagerly formats the final message for femtologging.

The handle deliberately exposes no level methods. The raw femtologging logger
is an implementation detail, not a public surface: logging behaviour that
crosses package boundaries must pass through the port. This gives each call
site a stable emission contract while allowing the port to attach the request
correlation identifier and future common fields consistently.

Keep `configure_logging(...)` as the local configuration seam. `log_exception`
records exception information by default; the other wrappers accept optional
`exc_info` explicitly when a caller needs it.

Selecting a structured-log sink is not enough on its own. femtologging's logger
registry starts empty, so a sink writing through `get_logger` delivers nothing
until the process calls `configure_logging`. `episodic.cli.entrypoint`
therefore configures logging as part of choosing its production sinks, and
`tests/test_qa_cli_telemetry_delivery.py` runs the entry point in a fresh
interpreter to prove the records arrive before the process exits. The port
applies the configured level to its named loggers, so records below that level
are filtered; a command that must stay quiet above `INFO` still declines the
sinks itself rather than relying on level filtering alone. Keep that pair
together: a new adapter that logs through femtologging needs a configuration
seam and an end-to-end delivery test, not only a unit test of the adapter.

femtologging writes from worker threads. Code that writes directly to a stream
a log handler shares must call `flush_logging()` first. Otherwise the text can
land between a record and its newline, which corrupts the JSON line. The CLI
takes the flush through `CliSinks.flush_logs` and writes its own failure text in
`episodic.cli.entrypoint`. Production passes `flush_structured_logging()` from
`episodic.observability`, because the CLI may not import the logging port;
tests pass a recording function.

The wait is bounded, so ordering is best effort. The bound comes from the
pinned femtologging revision: each logger allows its worker two seconds and
each handler applies its own flush timeout. `flush_logging()` returns `False`
when a logger runs out of time or a handler fails; the backend does not say
which. The CLI then prints a notice before its message.
`tests/test_logging_flush.py` checks that a stalled standard error cannot block
the flush. That depends on the port's stream handler having its own queue: a
handler that can block a femtologging logger's worker would remove the bound.

The wrappers fall back to the backend's generic `log` method when a level
method is absent or its explicit signature capability rejects the helper's
keyword arguments. `LoggerHandle` inspects each backend once at construction
and selects its call strategy from that capability check. Backend errors,
including `TypeError`, propagate without a retry. For bounded diagnostics that
must omit ambient context fields, call `log_warning_without_context`; it leaves
the configured provider and the caller's ambient context unchanged.

Use `log_event(...)` for structured event fields on the port's configured
logger. When an event must use a caller's `LoggerHandle`, use
`format_log_event(event, **fields)` to build the stable JSON message, then emit
it through the matching `log_*` wrapper. Both paths normalize enum values,
dates, times, and other non-JSON values consistently.

The import boundary is enforced by Hecate's `logging_port` and
`logging_backend` groups. The direct-call boundary has two independent gates:
the opaque `LoggerHandle` is rejected by `ty` when code accesses `.info` or
another level method, and `tests/test_logging_port_enforcement.py` scans the
production tree so a regression reports every offending file. The port group
does not allow the broad `external_libraries` group, keeping its dependencies
limited to its backend and private type support.

The architectural decision and its consequences are recorded in
[ADR-025](adrs/adr-0025-central-logging-port.md).

Authorization warnings log only a standard HTTP method or `<other>`, and an
allow-listed resource root for `/v1/` requests. Dynamic and unrecognized path
segments are omitted because URLs can carry credentials. The authorization
adapter still receives the original path through `AuthorizationContext`.

`episodic.logging.log_event(level, message, **fields)` is the public helper for
event-oriented logging. Its signature is:

```python
def log_event(level: str, message: str, **fields: object) -> None: ...
```

The `level` argument is a lowercase logger method name: `debug`, `info`,
`warning`, `error`, `critical`, or `exception` (it is looked up directly and is
not normalized). The `message` is the event name. Other keyword fields are
combined with it in a JSON object and serialized as one message; enum values
are normalized to their underlying values, dates and times to ISO 8601 strings,
and other non-JSON values to strings. `exc_info` and `stack_info` are forwarded
to the logger and excluded from the JSON fields. With no structured fields, the
message passes through unchanged. Backend errors propagate unchanged; the
helper does not retry with a different message shape.

```python
from episodic.logging import log_event

log_event(
    "error",
    "generation.failed",
    workflow_id="workflow-42",
    exc_info=True,
)
```

### LogLevel

`episodic.logging.LogLevel` is a `StrEnum` with the following members:

Table: Log levels used by the application

| Value      | Notes                                                       |
| ---------- | ----------------------------------------------------------- |
| `TRACE`    | Verbose trace-level output                                  |
| `DEBUG`    | Debug-level output                                          |
| `INFO`     | Informational output (default)                              |
| `WARNING`  | Warning output                                              |
| `WARN`     | Deprecated alias for `WARNING`; raises `DeprecationWarning` |
| `ERROR`    | Error output                                                |
| `CRITICAL` | Critical error output                                       |

### configure_logging

```python
def configure_logging(
    level: str | None,
    *,
    force: bool = False,
    context_fields: Callable[[], Mapping[str, str]] | None = None,
) -> tuple[LogLevel, bool]: ...
```

`level` is matched case-insensitively against `LogLevel` members. Returns a
`tuple[LogLevel, bool]` — the normalized effective level and a flag that is
`True` when the default (`INFO`) was substituted because the input was absent
or unrecognized. The first element is always a `LogLevel` member; because
`LogLevel` is a `StrEnum`, those values are also `str` instances. Passing
`"WARN"` (any case) normalizes to `WARNING` and emits a `DeprecationWarning`.
The `force` parameter is forwarded directly to `femtologging.basicConfig`.
`context_fields` is an optional provider of ambient structured fields, called
on the producer thread for each emitted record; `None` disables ambient fields.
Each `LoggerHandle` owns its provider explicitly; `configure_logging` applies
the configured provider to every registered handle, and a handle created after
configuration receives it on registration. Composition roots pass
`episodic.request_correlation.request_correlation_log_fields`, which returns
`{"request_correlation_id": <id>}` inside a request and an empty mapping
otherwise. The port never imports the correlation seam: the provider is
injected so the logging port's dependency direction stays one-way.

`_emit` and `log_event` attach the provider's non-empty mapping as `extra=`, so
the field reaches femtologging's `key_values`. A port-owned callable formatter
renders `request_correlation_id=<id>` as a trailing suffix only when the field
is present, leaving records emitted outside a request unchanged.
`log_warning_without_context` emits a warning through the same strategy without
consulting the handle's provider, without changing the provider or the caller's
ambient context.

### Request correlation

`episodic.request_correlation` is the public facade for request correlation.
Its implementation is split by responsibility across private modules:

- `episodic._request_correlation_backend` is the only module that imports
  `falcon_correlate` and re-exports the upstream middleware, identifier
  variable, validator, and Celery hook functions.
- `episodic._request_correlation_settings` owns
  `load_correlation_settings`, `CorrelationSettings`, the public
  `validate_correlation_header_name`, and the hard identifier contract
  (`CORRELATION_ID_PATTERN`, `^[A-Za-z0-9_-]{1,64}$`). `CorrelationSettings`
  keeps its cached upstream config private and exposes
  `build_backend_config(metrics_recorder=...)` for building the configured
  upstream object.
- `episodic._request_correlation_logging` owns the ambient read
  (`current_request_correlation_id`) and the logging provider
  (`request_correlation_log_fields`).
- `episodic._request_correlation_middleware` wraps the upstream ASGI
  middleware so selection metrics are emitted after the identifier exists.
- `episodic._request_correlation_celery` owns `configure_celery_correlation`.

`episodic.request_correlation_http` owns the outbound helpers
(`CorrelatedClientConfig`, `build_correlated_async_client`, `correlate_client`)
and depends on the facade; the facade does not import it. Hecate enforces the
boundary with the `request_correlation` group (prefixes
`episodic.request_correlation`, `episodic.request_correlation_http`, and
`episodic._request_correlation`) and the `request_correlation_backend` group for
`falcon_correlate`, which only `request_correlation` may import. The
`outbound_adapter` group allows the seam so the OpenAI-compatible adapter can
build or retrofit its client; no domain or application module may import it.

The Falcon middleware is registered first in `episodic/api/app.py`, ahead of
authorization, so the identifier exists when a denial is logged. The wrapper
buffers `CorrelationIDSelectionEvent` callbacks in a module-level per-request
`ContextVar` until the upstream `process_request` has stored the identifier,
then flushes them to a metrics emitter backed by the bounded metrics port; a
metric log record emitted for `http.request_correlation.selections` therefore
carries `request_correlation_id`. The composition root injects a logging-port
handle into `build_correlation_middleware`. If a metrics-sink increment raises,
the metrics emitter delegates to a dedicated warning emitter, which logs one
warning containing the metric name and exception type through
`log_warning_without_context`, never the identifier, and the HTTP response is
unchanged. The no-context warning helper omits the handle's provider without
setting or resetting the correlation-id context variable, so the caller's
ambient value is unchanged; the metrics emitter, warning emitter, and
per-request buffer are separate units. If the warning sink also fails, the
warning emitter writes a fixed marker to standard error through the shared
`episodic.observability._warning_fallback` helper.

**Header-name validation.** `validate_correlation_header_name` requires an RFC
token and rejects `traceparent`, `tracestate`, and standard transport,
authentication, content-negotiation, caching, or provider headers (including
`Authorization`, `Content-Type`, `Host`, `Cookie`, and `X-Forwarded-For`). The
same validation runs for `API_CORRELATION_HEADER_NAME`,
`OpenAICompatibleLLMConfig`, and `CorrelatedClientConfig`, so a collision fails
at construction rather than at request time.

**Outbound client construction.** `build_correlated_async_client` constructs a
native `httpx.AsyncClient` instead of supplying an explicit transport unless
the caller supplies one. This preserves httpx's environment proxy mounts, so
`HTTP_PROXY`, `HTTPS_PROXY`, `ALL_PROXY`, and `NO_PROXY` keep working for
provider calls, and omitting `limits` preserves httpx's default connection-pool
limits instead of replacing them with unbounded ones. Correlation is injected
by a request event hook shared with `correlate_client`. Both accept an
`identifier_provider` callable defaulting to `current_request_correlation_id`,
which makes tests deterministic and keeps the ambient dependency explicit. The
owned client still sets `transport` when `OpenAICompatibleLLMConfig.transport`
is supplied for mock tests.

**Helm edge composition.** The chart's Ingress merges its Traefik stripping
middleware into any operator-supplied
`traefik.ingress.kubernetes.io/router.middlewares` annotation, prepending the
chart entry unless it is already present. When the middleware and ingress are
enabled, `ingress.correlationMiddleware.headerName` must match
`config.API_CORRELATION_HEADER_NAME` case-insensitively; Helm fails rendering
otherwise. It also fails rendering if `secretEnvFromKeys` maps
`API_CORRELATION_HEADER_NAME`, because Kubernetes explicit `env` values override
`envFrom` and a secret could desynchronize the stripping header from the API.
Operators who generate the header at another edge component still disable the
chart middleware and configure `API_CORRELATION_TRUSTED_SOURCES`.

**Naming rule.** Log records and configuration use `request_correlation_id`.
The domain and orchestration layer already use `correlation_id` for workflow
and generation-run identifiers (see
[ADR-015](adrs/adr-0015-upload-and-idempotency-ports.md)); never rename that or
reuse its key for the HTTP identifier. The two have different lifetimes and
meanings.

**Eager-mode trap.** With `task_always_eager=True` Celery never publishes, so
`before_task_publish` does not fire and the task body runs in the caller's
context, where the variable is already set regardless of whether any
integration exists. A test that only runs an eager task proves nothing. The
Celery propagation tests use a non-eager `memory://` application and publish
through `send_task`, with a negative control that omits
`configure_celery_correlation`. Celery signals are process-global once any
application in a process is configured, so do not mix configured and
unconfigured applications in one test process.

**Concurrency boundaries where correlation ends.**

- `asyncio.create_task`, `asyncio.to_thread`, and the generation-run launcher
  inherit the active context; launched runs keep the launching request's
  identifier.
- `gevent.spawn` starts with a fresh empty context.
- A bare `threading.Thread` does not inherit the context variable.
- Subinterpreters (`episodic/concurrent_interpreters.py`) cannot carry context
  variables.
- Celery's `prefork` pool copies no context, so a missed `task_postrun` would
  leak a stale identifier into the next task in that child; the seam's
  `configure_celery_correlation` installs the clearing signal.
- WebSocket connections carry no identifier: the upstream ASGI middleware
  defines no WebSocket hooks.

**Local debugging workflow.** Run the service locally with the standard
environment (or `make local-k8s-up`), then send a request and read the response
header. The header value is the same identifier that appears as the trailing
`request_correlation_id=` field on every log line emitted while handling it.

```shell
curl -i http://127.0.0.1:8080/health/live
curl -i -H 'Authorization: Bearer wrong' http://127.0.0.1:8080/v1/series-profiles
```

To confirm the identifier reaches a provider, inspect the provider request or
the captured log line for the provider call; the outbound client sends the
configured header. To inspect a denial or unmapped error, grep the captured
stderr for the header value. Setting
`API_CORRELATION_ECHO_RESPONSE_HEADER=false` removes the response header while
keeping the identifier on log records, which is useful for confirming log-only
correlation. When testing trusted ingress propagation locally, remember the
peer address is the TCP source; an `httpx.ASGITransport` test with a configured
client address is the reliable way to exercise the trusted-source path without
a real gateway.

### Internal protocol interfaces

Two private Protocol types define the backend logger surface wrapped by
`LoggerHandle`. Both `_SupportsConvenienceLog` and `_SupportsLogMethod` live in
`episodic/_logging_types.py`:

- `_SupportsConvenienceLog` — objects exposing the five stdlib-style
  convenience methods (`debug`, `info`, `warning`, `error`, `exception`):

  ```python
  def debug(
      self,
      message: str,
      /,
      *,
      exc_info: object | None = None,
      stack_info: bool = False,
  ) -> None: ...


  def info(
      self,
      message: str,
      /,
      *,
      exc_info: object | None = None,
      stack_info: bool = False,
  ) -> None: ...


  def warning(
      self,
      message: str,
      /,
      *,
      exc_info: object | None = None,
      stack_info: bool = False,
  ) -> None: ...


  def error(
      self,
      message: str,
      /,
      *,
      exc_info: object | None = None,
      stack_info: bool = False,
  ) -> None: ...


  def exception(
      self,
      message: str,
      /,
      *,
      exc_info: object | None = None,
      stack_info: bool = False,
  ) -> None: ...
  ```

- `_SupportsLogMethod` — objects exposing the generic stdlib-style entry
  point:

  ```python
  def log(
      self,
      level: int | LogLevel,
      message: str,
      /,
      *,
      exc_info: object | None = None,
      stack_info: bool = False,
  ) -> None: ...
  ```

  `level` accepts an `int | LogLevel` value.

`episodic/_logging_types.py` owns the public `LogLevel` enum, the private
wrapper configuration, and the `_NamedLoggerRegistry` behind `_named_loggers`.
`episodic/_logging_handle.py` owns `LoggerHandle`, its pre-selected dispatch
strategy, and its explicit ambient-fields provider;
`episodic/_logging_wrappers.py` builds the public level wrappers;
`episodic/_logging_dispatch.py` owns the signature capability check, dispatch
helpers, and structured-event field split. `episodic/logging.py` supplies the
resolved level name to those helpers, so the private logging modules keep no
dependency on the stdlib `logging` module. `get_logger` registers each
port-owned backend logger and weakly tracks each handle with the registry;
`configure_logging` applies the normalized level and provider to every
registered logger and live handle, and registrations after configuration
receive the stored level and provider. Released handles are therefore
reclaimable, while live handles still observe reconfiguration. Duplicate
registrations are ignored.

In every signature, the message (and `level` plus message for `log`) are
positional-only before `/`, and `exc_info` and `stack_info` are keyword-only
after `*`. Backend adapters stored inside `LoggerHandle` must implement the
full surface, including both keyword-only parameters. Call sites obtain a
`LoggerHandle` from `get_logger` and pass it to the public logging helpers;
they do not pass a backend adapter directly.

## Asyncio task utilities

`episodic.asyncio_tasks` provides `create_task` and `create_task_in_group` as
thin wrappers around `loop.create_task` and `TaskGroup.create_task`. Both
helpers accept an optional set of extra keyword arguments that are validated by
the internal `_validate_task_create_kwargs` helper before being forwarded to
the underlying task-creation call. The helper validates accepted keys and
nested metadata so the public wrappers share one validation path while binding
their own task creator.

`_validate_task_create_kwargs` accepts a `cabc.Mapping[str, object]` rather
than a concrete `dict[str, object]`, so read-only mappings such as
`types.MappingProxyType` are accepted at runtime. The helper converts the
validated mapping to a plain `dict` before returning a `TaskCreateKwargs`
payload.

Accepted keys are those defined in `TaskCreateKwargs`: `name`, `context`,
`eager_start`, and `metadata` (see `TaskMetadata` for the metadata field
schema). Passing an unrecognized key raises `TypeError`.

### Task-validation diagnostics

Validation helpers in `episodic.asyncio_tasks` are pure: they raise a typed
validation error carrying the validation kind, field name, expected and actual
types, or unexpected keys. `TaskCreator` owns a `TaskValidationReporter` with
explicit logging and metrics ports. It emits one ERROR record with the
`task_validation_failed` event and increments
`episodic.task_validation.failures`, then the original `TypeError` or
`ValueError` is re-raised, so a deployment does not need to reproduce the call
to learn why validation failed:

- The record names the caller's task (`<unnamed>` when the `name` kwarg is
  absent), the exception type, the rejected field or unexpected keys, and the
  expected and actual types. Metadata values are not logged; only type names
  and key names appear.
- Counter labels stay bounded: `error_type` plus either `validation_kind`
  (`unsupported_task_kwargs` or `unsupported_metadata_keys`) or `field_name`
  (`operation_name`, `correlation_id`, or `priority_hint`).
- The counter reaches a sink only when the host supplies one to
  `build_task_creator(metrics)`; the API runtime does not run ingestion and
  builds no task-validation creator. A host that builds the creator from
  `configure_structured_observability` records the counter only when
  `EPISODIC_LOG_LEVEL` admits INFO telemetry. At `WARNING`, `ERROR`, or
  `CRITICAL` that configuration installs no-op adapters, so the ERROR record is
  still emitted but no increment is recorded; only explicit handler or logger
  filters suppress the record. An independently supplied sink is not governed
  by that selection.

Telemetry is best-effort: each emission is isolated, so a failing logging or
metrics sink can never replace the `TypeError` or `ValueError` the caller
expects. Process-control `BaseException` failures still propagate.

`TaskValidationMetricsPort` narrows the canonical
`episodic.observability.MetricsPort` without adding methods, so a composition
root can share one sink across features. The multi-source ingestion service is
a library: a host that owns ingestion composes
`IngestionPipeline(task_creator=build_task_creator(metrics))` and calls
`ingest_multi_source`. This repository's API intake routes persist uploads,
ingestion jobs, and source attachments; they do not run normalization, so no
in-process API path constructs the pipeline. The legacy `create_task` and
`create_task_in_group` helpers, and an `IngestionPipeline` built without an
explicit creator, use the no-op metrics sink, so counters are discarded unless
a host supplies metrics; validation logging still follows the host's logging
configuration.

## YAML lint

`make lint` runs `make yamllint` and `make actionlint` as prerequisites.
`make yamllint` runs `yamllint --strict` over every tracked `.yml` and `.yaml`
file, reading `.yamllint.yml`, which extends the estate base
`.yamllint-estate.yml` (a verbatim copy of the estate canon; do not edit it).
The base ignores Helm chart templates (`**/charts/**/templates/`), so a tracked
file there is passed to yamllint but not checked, and a local `ignore` in
`.yamllint.yml` replaces that entry rather than adding to it. The local
`ignore` also exempts `tests/fixtures/sla4oai/metered-plans.yaml`, which
deliberately stores CRLF line endings, non-ASCII text, and no trailing newline.
Run it from the repository root, because yamllint resolves `extends` against
the current directory. `make actionlint` checks the GitHub Actions workflows,
accepting the runner labels in `.github/actionlint.yaml`, and runs ShellCheck
over their Bash and `sh` `run:` scripts when it is on `PATH` (it skips
PowerShell steps).

Install the tools locally at the versions CI uses:
`uv tool install yamllint==1.38.0`, and the `actionlint` 1.7.12 and
`shellcheck` 0.11.0 release binaries (a package manager's builds can differ and
change what the lint reports). CI installs the same pinned versions with the
`install-yaml-lint` action of `leynos/shared-actions` before it runs
`make lint`. The `YAMLLINT` and `ACTIONLINT` variables name the commands when
they are not on `PATH`.

## Running uv through the helper

Every `uv` call in the Makefile goes through `scripts/uv_gate.py`, a copy of
the helper in
[shared-actions](https://github.com/leynos/shared-actions/tree/main/uv_gate),
with one exception, which does not use the helper: the spelling baseline
requires typos-config-builder at a release tag to be called directly. The
helper cleans the environment, uses the global uv cache, runs offline first,
and goes online at most once, only when uv proves a cache entry, a managed
Python or a Git source is missing. The copy is vendored byte for byte and is
never edited in place: the concordat `uv-gate-baseline` rule audits its digest,
so the repository's file-length and scripting-stack conventions do not apply to
it, and Ruff excludes it. `make prepare` installs the locked environment, and
every gate that runs the project depends on it. A caller's `UV=/path/to/uv` is
honoured by putting that uv's directory on `PATH`, so the executable must be
named `uv`. A Git-sourced tool that is not cached yet needs uv 0.11.28 or
newer; with an older uv, running the tool once with `uvx` warms the cache.
`uv.lock` changes only through a manual `uv lock`; the gates never change it.
