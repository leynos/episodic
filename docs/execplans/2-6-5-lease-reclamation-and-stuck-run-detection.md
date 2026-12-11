# Schedule generation-run lease reclamation and stuck-run detection (2.6.5)

This ExecPlan (execution plan) is a living document. The sections `Constraints`,
`Tolerances`, `Risks`, `Progress`, `Surprises & discoveries`, `Decision log`,
`Outcomes & retrospective`, `Conformance basis`, and `Verification plan` must
be kept up to date as work proceeds.

Status: DRAFT (design review applied; awaiting user approval)

Branch: `2-6-5-lease-reclamation-and-stuck-run-detection`

Roadmap item: `2.6.5` in `docs/roadmap.md`.

## Purpose / big picture

Episodic turns source material into podcast scripts. A client asks for a script
by creating a _generation run_: a durable row in the `generation_runs` table
that moves from `pending` to `running` and then to a terminal status
(`succeeded`, `failed`, or `cancelled`). Work happens inside the API process. A
component called the _launcher_ claims a pending run, calls a Large Language
Model (LLM) provider, and records the outcome. The claim writes a _lease_: the
column `lease_expires_at`, a deadline after which the claiming worker is
presumed gone.

Today that presumption is never acted upon. If the API process is killed while
a run is in flight, the run stays `running` for ever and the client polls for
ever. The primitive that would repair it, `fail_expired_leases` on
`GenerationRunPort`, has no caller outside tests. Runs that were created but
never claimed are worse off: they hold no lease, so that primitive cannot see
them. An operator finds out only when somebody complains.

Simply putting the primitive on a timer would be wrong, because the lease does
not bound the work it covers. It is a fixed 900 seconds written at claim time,
and nothing stops a healthy run from taking longer. The shipped local preview
sets a 600-second provider timeout and the provider adapter makes up to three
attempts. A timer would fail such a run while it was still doing paid work.

After this change:

- Every run executes under a hard deadline that is shorter than its lease. A
  healthy worker stops its own run before the lease can lapse, so an expired
  lease means that no correctly functioning worker still holds the run.
- A scheduled _recovery sweep_ fails every run whose lease has expired. Each
  such run receives exactly one `run.failed` event and one terminal transition,
  however many sweeps overlap, crash, or repeat.
- The same sweep reports every run that is stuck but not reclaimable, under one
  of four named reasons, and never alters those runs.
- Each deployment that enables the sweep must name the operational owner who
  receives its findings. The Helm chart refuses to render without one.
- The owner has one audited remedy for the commonest stuck state: a command
  that fails a single abandoned pending run.

A client polling `GET /v1/generation-runs/{run_id}` for a run whose worker was
killed now observes `status: failed` with
`error_category: launcher.lease_expired`, typically within twenty minutes of
the claim: fifteen for the lease and up to five for the schedule. An operator
can run `episodic-run-recovery sweep --observe-only` at any time and read a
one-line JSON report of what is stuck and why.

Two limits are deliberate. A reclaimed run is failed, not retried; the client
starts a new one. A run that was never claimed stays `pending` and is reported,
not failed, until the owner acts.

Existing behaviour is preserved except where stated. The stored failure message
changes from "Generation lease expired; failed manually." to a statement that
is true of an automatic failure. One new failure category,
`launcher.execution_timeout`, appears when a worker stops its own run. Start-up
now rejects a configuration whose provider timeouts cannot fit inside the
lease.

## Constraints

- **Dependency rule.** Domain policy and ports import no framework, storage, or
  adapter module. Application services depend on ports only. Hecate, the
  import-boundary linter configured under `[tool.hecate]` in `pyproject.toml`,
  enforces this. Its `allowed` lists must not be widened. Adding a new module
  to an existing group's `prefixes` is permitted, and is mandatory for every
  new module here, because Hecate does not check ungrouped modules.
- **CLI boundary.** The `episodic` command is a pure HTTP client
  ([ADR-0027](../adrs/adr-0027-cli-client-boundary.md)). It must gain no
  database access. The recovery command is a separate entry point.
- **Detection is read-only.** Only an expired, unguarded lease may cause an
  automatic status change. Every stuck-run finding is a report.
- **Review guard.** A run with a checkpoint in `created` is never reclaimed.
  Both the predicate and the post-lock recheck in
  `episodic/canonical/storage/generation_run_lease_reclamation.py` stay.
- **Claim fencing.** The `claim_token` rule delivered by roadmap item 4.4.1
  stays as it is: a terminal write must name the stored claim.
- **No schema change.** No Alembic revision, enum label, or column is added.
- **No new dependency.** Celery beat, APScheduler, and `pg_cron` are excluded.
- **Public HTTP surface.** No route, field, or status code changes. Lease
  fields stay out of the serialized run.
- **Out of scope.** Lease renewal; retrying or reassigning a reclaimed run;
  relaunching pending runs at start-up; checkpoint expiry (2.6.6); the general
  real-PostgreSQL test tier (2.6.7); deploying an alerting backend.
- **File size.** No code file may exceed 400 lines (Pylint `too-many-lines`).
  Functions take at most four arguments.
- **Language.** Python 3.14. Unparenthesized `except A, B:` is valid here.
- **Historical documents.** Completed ExecPlans must not be edited.
- **Commits.** Each commit passes `make check-fmt`, `make typecheck`,
  `make lint`, and `make test`, run sequentially. Set `UV_PYTHON=3.14` when
  running gates, because the build can otherwise select a free-threaded
  interpreter for which a dependency has no wheel.
- Implementation begins only after the user approves this plan.

## Tolerances (exception triggers)

Compare against the merge base with `main`. ExecPlan files are excluded from
every count, and snapshot files (`*.ambr`) are excluded as generated. All
limits are net lines (additions minus deletions), counted with:

```bash
BASE=$(git merge-base origin/main HEAD)
git diff --numstat "$BASE" -- episodic tests scripts ':!*.ambr'      # code
git diff --numstat "$BASE" -- charts pyproject.toml uv.lock .github \
  ':!charts/episodic/README.md'                                     # config
git diff --numstat "$BASE" -- docs charts/episodic/README.md \
  ':!docs/execplans'                                                # docs
```

- **Files:** more than 65 non-ExecPlan files.
- **Code:** more than 6,000 net lines in total, or more than these by
  milestone: `EP-M1` 1,300; `EP-M2` 1,000; `EP-M3` 2,600; `EP-M4` 1,100.
- **Configuration:** more than 300 net lines.
- **Documentation:** more than 800 net lines.
- **Interface:** any change to a port, or any new public symbol, beyond those
  in `Interfaces and dependencies`.
- **Dependencies:** any new package or version change.
- **Architecture:** any widened Hecate `allowed` list or reordered group.
- **Persistence:** any need for a migration.
- **Performance:** the observation query takes a sequential scan of
  `generation_events` on PostgreSQL 17 with seeded, analysed tables, or the
  sweep exceeds five seconds with 1,000 non-terminal and 100,000 terminal runs.
- **Iterations:** a milestone's gates still fail after three focused attempts.
- **Ambiguity:** an unsettled choice would change observable behaviour.

The basis for these numbers is in `Context and orientation`. Deliver as two
stacked pull requests: `EP-M0` to `EP-M2` (leases that mean something, and
safe reclamation), then `EP-M3` to `EP-M5` (detection, command, schedule, and
documents). Each is coherent on its own.

## Risks

- Risk: the sweep is enabled while API pods without the execution deadline are
  still running. Severity: high. Likelihood: medium. Mitigation: the two pull
  requests deploy in order; the chart defaults to disabled and to observe-only;
  the runbook requires an observation period after the rollout completes.
- Risk: cancellation at the deadline is slow or swallowed. A design-review
  probe showed a database call against a paused server taking eleven seconds
  to unwind, and an evaluator adapter can swallow a cancellation and return.
  Severity: medium. Likelihood: low. Mitigation: the deadline bounds when
  cancellation is _requested_; the 60-second margin absorbs the unwinding;
  beyond that, the row lock, terminal guard, and claim token refuse the late
  write. Only the worker's effort is lost, never correctness.
- Risk: clocks differ between the API pod, the database, and the sweep.
  Severity: medium. Likelihood: low. Mitigation: the sweep compares its clock
  with the database's and refuses to reclaim beyond 15 seconds of skew; the
  margin covers the rest. See AXIOM-CLOCK.
- Risk: one unreadable candidate row aborts every batch that selects it.
  Severity: medium. Likelihood: low. Mitigation: accepted; the Job fails
  visibly, observation still runs first, and the backlog is reported as
  `lease_unreclaimed`. See D9.
- Risk: no alerting backend exists in this repository, so a named owner may
  still not be paged. Severity: high. Likelihood: medium. Mitigation: deliver
  the alert conditions as a written contract with queries, a Job that fails
  visibly, and an explicit open item against the infrastructure design. `REQ-owner`
  is recorded as partly discharged until routing exists. See D10.
- Risk: the structured metrics sink is silent above `INFO`. Severity: medium.
  Likelihood: medium. Mitigation: the authoritative report is a line of JSON on
  standard output, independent of log level; the command defaults to `INFO`.
- Risk: femtologging delivers records asynchronously and a short-lived process
  exits before they are written. Severity: medium. Likelihood: medium.
  Mitigation: `EP-M0` probes it; standard output carries the report either way.
- Risk: the decisive concurrency tests need a real PostgreSQL server and are
  skipped in continuous integration (CI). Severity: medium. Likelihood: high.
  Mitigation: a compiled-SQL assertion that runs everywhere guards the
  `SKIP LOCKED` clause; the real-server transcript is recorded in this plan;
  roadmap item 2.6.7 is annotated to adopt the new module.
- Risk: the in-memory adapter retains no lease, so a shared contract test could
  treat its emptiness as agreement. Severity: low. Likelihood: medium.
  Mitigation: keep lease-time assertions in SQL-only suites, as 2.6.2 does.

## Progress

- [x] (2026-11-25 15:05Z) Reconnaissance by three Wyvern agents: state machine
  and races; worker, deployment, and Hecate; tests and budget history.
- [x] (2026-11-25 15:10Z) Prior art gathered with Firecrawl.
- [x] (2026-11-25 15:20Z) Feasibility probes for the deadline scope and for
  `SKIP LOCKED` run; results under `Artefacts and notes`.
- [x] (2026-11-25 15:40Z) First draft written.
- [x] (2026-11-25 16:30Z) Four-reviewer community-of-experts design review
  completed; verdicts were three "proceed with conditions" and one "revise".
- [x] (2026-12-11) Rebased onto `main` after #405 (4.4.1) and #425 (2.6.3)
  merged; facts re-verified; review findings applied (see `Revision note`).
- [ ] Plan approved by the user.
- [ ] `EP-M0` feasibility probes.
- [ ] `EP-M1` a lease bounds the work it covers.
- [ ] `EP-M2` reclamation is safe to run unattended.
- [ ] `EP-M3` one command sweeps, reports, and remedies.
- [ ] `EP-M4` the sweep is scheduled and owned.
- [ ] `EP-M5` documentation and delivery closure.

## Surprises & discoveries

- Observation: healthy runs can outlive the lease in a shipped configuration.
  Evidence: `charts/episodic/values.local.yaml` sets
  `OPENAI_TIMEOUT_SECONDS: "600"`; `episodic/llm/openai_api/adapter.py` defaults
  `max_attempts` to 3; `DEFAULT_LEASE_SECONDS` is 900. Impact: bounding
  execution is a precondition of scheduling (D3).
- Observation: lease renewal, the first draft's answer to that, is unsafe as
  drafted. Evidence: a reviewer's probe on PostgreSQL 17 forced a renewal to
  overlap a run's final transaction; in 12 of 40 trials a run that had
  committed `succeeded` was then reported as a lost lease, because the renewal
  waited on the row lock and found the run terminal. Impact: D3 was replaced.
- Observation: the only non-reclaimable stuck state that production code can
  produce today is `pending`. Evidence: no production caller writes `paused` or
  creates a review checkpoint (2.6.3 added responses only), and every execution
  claim writes a lease. Impact: `pending_unclaimed` is the reason expected to
  fire; the others exist so that the classification is total.
- Observation: a client usually cannot revive its own pending run. Evidence:
  within the 24-hour idempotency window a retry replays the stored `202`;
  [ADR-0033](../adrs/adr-0033-generation-run-rest-completion.md) allows a
  re-offer only after that window. Impact: pending runs lost at restart are
  invisible for a day without this work.
- Observation: the API `Service` selects pods by the chart's `selectorLabels`.
  A CronJob pod carrying those labels would receive HTTP traffic. Evidence:
  `charts/episodic/templates/service.yaml`. Impact: the CronJob pod carries a
  different `app.kubernetes.io/name`, asserted by test.
- Observation: plain `FOR UPDATE` lets one stalled worker transaction block the
  whole sweep. Evidence: probe B below. Impact: D4.
- Observation: a Kubernetes label cannot hold an email address or a space.
  Evidence: a reviewer rendered both through `helm template`; the API server
  would reject them. Impact: the owner is an annotation.
- Observation: 4.4.1 budgeted 65 files and 3,500 lines and merged at roughly
  120 files and 13,000 net lines. Impact: budgets here are set per milestone
  with the measured test-to-production ratio.

## Decision log

- D1. Decision: build on the claim token, run session, and real-PostgreSQL
  harness that 4.4.1 delivered.
  Rationale: all three are on `main` as of 2026-12-02. The token already
  fences terminal writes, so this plan adds no second fencing mechanism.
  Date/Author: 2026-11-25, planning agent; updated 2026-12-11.
- D2. Decision: schedule with a Kubernetes `CronJob` that runs a one-shot
  command every five minutes.
  Rationale: it adds no dependency, runs with only the database credential,
  gives the operator the same command by hand, and produces failures that
  Kubernetes already reports. The strongest alternative is an asyncio loop in
  the API process. With one replica it would work, and at-most-once (D5) makes
  duplicates harmless. It was rejected because it needs start-up and shutdown
  lifecycle code, runs once per replica and per server worker, cannot be run by
  hand, and is silent when the API is down. Celery beat was rejected because
  neither a worker nor a broker is deployed and beat itself requires exactly
  one scheduler. `pg_cron` was rejected because it moves domain transitions
  into SQL. The sweep is an application service, so a Celery task can call it
  unchanged once Celery owns execution.
  Date/Author: 2026-11-25, planning agent.
- D3. Decision: bound each run by a hard execution deadline derived from its
  lease; do not renew leases.
  Rationale: the deadline is `lease - margin`, enforced with `asyncio.timeout`
  around the run. The first draft chose renewal for faster crash detection.
  Review falsified it three ways: a renewal can race the run's own terminal
  commit (see `Surprises`); a hung run with a live event loop would renew for
  ever and hold one of four execution slots; and a database outage shorter
  than today's lease would cancel paid provider work that needs no database.
  A fixed deadline has none of these faults and needs no new port. Its cost is
  detection time of about one lease, and that a deployment with long provider
  timeouts must lengthen the lease. Renewal can be added later, with an
  absolute cap, if iterative redrafting (4.4.3) makes one lease too coarse.
  Date/Author: 2026-12-11, planning agent, from design review.
- D4. Decision: add `SKIP LOCKED` to the candidate query.
  Rationale: a run row locked by somebody else is either being worked on or
  being reclaimed already; both mean "not mine". 2.6.2 omitted the clause
  because py-pglite could not demonstrate it. The 4.4.1 harness can, and probe
  B did. Plain `FOR UPDATE` with `lock_timeout` was rejected: one locked row
  aborts the batch, and because selection is oldest-first the same row aborts
  every later batch too.
  Date/Author: 2026-11-25, planning agent.
- D5. Decision: at-most-once is a property of the database effect, not of the
  schedule.
  Rationale: Kubernetes documents that a CronJob may start two Jobs or none and
  asks that Jobs be idempotent. The guarantee therefore rests on one
  transaction per batch, the row lock, the `running` predicate that PostgreSQL
  re-evaluates on the locked row version, and the terminal guard. No advisory
  lock or leader election is added; neither could strengthen a per-row
  guarantee that already holds.
  Date/Author: 2026-11-25, planning agent.
- D6. Decision: automatic detection reports and never mutates.
  Rationale: an expired lease is proof under the stated axioms. Age is only
  suspicion. Failing an old pending run automatically could destroy work that
  a queue, a re-offer, or a later claim would still perform. A human may decide
  otherwise, one run at a time (D12).
  Date/Author: 2026-11-25, planning agent.
- D7. Decision: read liveness through a new, separate port.
  Rationale: `GenerationRunPort` already composes four sub-ports. Reporting is
  a query with its own shape (run, oldest open checkpoint, database time) and
  no place in a unit of work. Adding it to the composite would oblige the
  in-memory adapter to fake a join.
  Date/Author: 2026-11-25, planning agent.
- D8. Decision: read all non-terminal runs, bounded and oldest first, and
  classify them in Python.
  Rationale: the set is small, the rule stays in one pure function, and there
  is no SQL prefilter whose completeness would need its own proof. The reader
  also returns the total count, so truncation cannot hide newer stuck runs.
  Date/Author: 2026-11-25, planning agent.
- D9. Decision: do not isolate candidates with savepoints.
  Rationale: the first draft did. Review showed that rows which fail to load
  raise before any savepoint, that swallowing `RunAlreadyTerminal` under the
  lock would hide a broken invariant, and that no poison row has ever been
  observed. A failing batch now fails the sweep visibly. Revisit only on
  evidence.
  Date/Author: 2026-12-11, planning agent, from design review.
- D10. Decision: name the operational owner in deployment configuration and
  make the chart refuse to render the schedule without one.
  Rationale: the roadmap requires an owner. A paragraph in a guide can be true
  of nobody; a required value cannot be forgotten. The role is "generation-run
  recovery owner". The value is free text (a team, rota, or address), rendered
  as an annotation and printed in every report. Who that is, and how alerts
  reach them, is the deploying environment's to settle.
  Date/Author: 2026-11-25, planning agent. Requires user confirmation.
- D11. Decision: findings do not change the exit status.
  Rationale: exit status reports whether the sweep ran. If findings failed the
  Job, a single long human review would raise a permanent alarm and hide a
  genuine outage.
  Date/Author: 2026-11-25, planning agent.
- D12. Decision: give the owner a command that fails one abandoned pending run.
  Rationale: review found that the runbook pointed at SQL that does not exist;
  the documented manual procedure requires a `running` row. A command that
  reuses the launcher's own claim-then-fail transaction is smaller and safer
  than new handwritten SQL, and it leaves an event.
  Date/Author: 2026-12-11, planning agent, from design review.

## Outcomes & retrospective

Not started. Complete this at each milestone and at closure.

## Context and orientation

Inspected revision: `bfa9cca4` on `main` (2026-12-11).

### How a run executes

`episodic/api/resources/generation_runs_scheduling.py` receives a committed
`pending` run and calls `launcher.launch(run.id)`.
`InProcessGenerationRunLauncher` in `episodic/generation/launcher.py` admits up
to four executing and sixteen waiting runs through `GenerationRunScheduler`
(`episodic/generation/launcher_scheduling.py`). A waiting run is still
`pending` and holds no lease.

Once a run holds an execution permit, `_execute_run` drives a compiled
LangGraph graph through `_LauncherRunSession`
(`episodic/generation/launcher_session.py`). The session's `initialize` calls
`GenerationRunClaimer` (`episodic/generation/launcher_claim.py`), which moves
the run to `running` by compare-and-set, stores `lease_expires_at` and a
`claim_token`, appends `run.started`, and commits. The lease is the claim
instant plus `lease_seconds`, whose default `DEFAULT_LEASE_SECONDS = 900` lives
in `episodic/generation/launcher_claim_defaults.py`. The graph then generates a
draft, optionally evaluates it, and persists the outcome. Any exception reaches
the `except Exception` branch of `_execute_run`, where `classify_failure`
(`episodic/generation/launcher_support_events.py`) maps it to a stable category
and `GenerationRunFailurePersistence.record_failure` writes the terminal state.

If the process stops gracefully, the launcher fails outstanding runs with
`launcher.shutdown`. If it does not, the run is orphaned.

### What guards a run's writes

Every mutating store path resolves the run through `_require_mutable_run`,
which takes `FOR UPDATE` on the run row and raises `RunAlreadyTerminal` if the
run has ended. A terminal status update must also carry the stored
`claim_token`, or `require_terminal_claim` raises `RunClaimMismatch`. Together
these are the _fence_: a worker that wakes after reclamation is refused, and
because its script write shares that transaction, the script is rolled back
too.

### Reclamation as it stands

`fail_expired_leases(now, limit)` is declared by
`GenerationRunLeaseReclamationPort` in
`episodic/canonical/generation_run_lease_ports.py` and implemented by
`GenerationRunLeaseReclamationMixin` in
`episodic/canonical/storage/generation_run_lease_reclamation.py`. It selects
`running` rows whose lease is at or before `now` and which have no checkpoint in
`created`, oldest expiry first, `FOR UPDATE`. It rechecks checkpoints once the
locks are held, appends `run.failed`, and applies the terminal status with the
stored claim token. The caller commits. A partial index on `lease_expires_at`
where `status = 'running'` already supports it.

### Deployment

The chart in `charts/episodic` deploys one API `Deployment` with one replica.
No worker, beat, `CronJob`, or alert rule exists in the repository. Application
metrics leave the process as structured log lines.
`tests/test_helm_chart_contract.py` shells out to `helm template` and asserts
the exact ordered tuple of kinds that the local values render.

### Testing landscape

`pytest`, `pytest-bdd` (`tests/features`, `tests/steps`), Hypothesis with
per-test settings, and Syrupy. SQL tests use py-pglite, which serves one
connection; fixtures are in `tests/fixtures/database.py`.
`tests/canonical_storage/_postgres_claim_race_support.py` runs two-connection
tests when `EPISODIC_TEST_POSTGRES_DSN` names a disposable server whose
database name ends in `_test`, and skips otherwise.
`tests/steps/vidaimock_harness.py` starts Vidai Mock, an offline OpenAI-compatible
server, with `--isolated`; local runs need `vidaimock` 0.2.8 or newer.
pytest-timeout is 180 seconds. Lease helpers are in
`tests/canonical_storage/_generation_run_lease_support.py`.

Other gates that bite: `interrogate` (docstring coverage at 100%), Skylos
(dead-code detection in strict mode; a symbol with no caller fails it), the
nose duplication gate, and Hecate.

### Headroom

Current line counts: `launcher_claim.py` 396, `launcher.py` 363,
`launcher_persistence.py` 361, `launcher_scheduling.py` 350,
`api/runtime.py` 350, `generation_run_ports.py` 344, `api/runtime_config.py`
330, `launcher_runtime_views.py` 310,
`storage/generation_run_lease_reclamation.py` 289. New behaviour must live in
new modules; `launcher.py` can take the few lines that wrap the graph run.

### Budget survey

| Plan  | Budget                | Outcome                                            |
| ----- | --------------------- | -------------------------------------------------- |
| 2-6-1 | 18 files, 1,400 lines | Within; property test trimmed at 400 lines.        |
| 2-6-2 | 32 files, 2,200 lines | Raised once to match the enumerated file count.    |
| 2-2-7 | 50 files, 3,200 lines | Split trigger passed and recorded; a module split. |
| 4-4-1 | 65 files, 3,500 lines | Exceeded: about 120 files and 13,000 lines (D17).  |

_Table 1: Size budgets and outcomes of comparable ExecPlans._

Two causes recur. Tests outweigh production code, by 2.9 to 1 in 4.4.1, and the
400-line limit turns additions into splits. The 4.4.1 overrun was accepted
scope growth, mostly review-driven ownership and cancellation work in the
launcher. This plan now touches the launcher in one place. The bottom-up
estimate is about 1,100 lines of production code, so about 4,300 lines with
tests at the measured ratio; 6,000 leaves 40% contingency.

### Documentation and skills to consult

- `docs/episodic-podcast-generation-system-design.md`: the orchestrator,
  hexagonal rules, and the source-to-script slice.
- `docs/episodic-tui-api-design.md`: run, event, and checkpoint contracts.
- `docs/developers-guide.md`: "Manual recovery of expired generation-run
  leases" and "Reclaiming expired leases through the port".
- ADR-0017, ADR-0024, ADR-0027, ADR-0029, ADR-0031, and ADR-0033.
- `docs/async-sqlalchemy-with-pg-and-falcon.md`,
  `docs/testing-sqlalchemy-with-pytest-and-py-pglite.md`, and
  `docs/testing-async-falcon-endpoints.md`.
- `docs/langgraph-and-celery-in-hexagonal-architecture.md` and section 9.1 of
  `docs/agentic-systems-with-langgraph-and-celery.md`, which describes the
  periodic "Sweeper" this plan implements.
- `docs/cost-management-in-langgraph-agentic-systems.md` (stuck-loop alerts),
  `docs/complexity-antipatterns-and-refactoring-strategies.md`,
  `docs/femtologging-users-guide.md`, and `docs/infrastructure-design.md`.
- `docs/tei-rapporteur-users-guide.md` matters only to the behavioural test's
  fixture script; this plan changes no Text Encoding Initiative handling.
- `docs/documentation-style-guide.md` and `docs/scripting-standards.md`.

Load these skills: `execplans`, `sdlc-implementation`, `hexagonal-architecture`,
`python-router` (then `python-concurrency`, `python-data-shapes`,
`python-errors-and-logging`, `python-testing`, and `hypothesis` as each
milestone needs), `vidai-mock`, `skylos`, `codegraph-mcp`,
`arch-decision-records`, `commit-message`, and `pr-creation`.

### Prior art

River's Rescuer marks jobs stuck after a configured duration (by default one
hour plus any explicit job timeout) and warns that a job still running past it
may be executed alongside its replacement. Oban's Lifeline plugin takes the
same threshold approach. Both show why the deadline must sit inside the lease.
Celery's documentation requires a single beat scheduler. Kubernetes documents
that a CronJob does not prevent duplicate or missed Jobs entirely and asks for
idempotent Jobs. PostgreSQL documents that, under Read Committed,
`SELECT FOR UPDATE` waits for a concurrent updater and then re-evaluates the
`WHERE` clause on the updated row. Kleppmann's argument on distributed locks is
the reason expiry is never trusted without a fence at the resource.

Sources: <https://riverqueue.com/docs/maintenance-services>,
<https://hexdocs.pm/oban/2.9.1/lifeline.html>,
<https://docs.celeryq.dev/en/stable/userguide/periodic-tasks.html>,
<https://kubernetes.io/docs/concepts/workloads/controllers/cron-jobs/>,
<https://www.postgresql.org/docs/current/transaction-iso.html>, and
<https://martin.kleppmann.com/2016/02/08/how-to-do-distributed-locking.html>.

## Conformance basis

There is no Terms of Reference for this item. Upstream artefacts, at revision
`bfa9cca4`:

- `docs/roadmap.md`, item `2.6.5`.
- `docs/episodic-podcast-generation-system-design.md`, "Hexagonal architecture
  enforcement", which names scheduler entry points as inbound adapters, and
  "Source-to-script vertical slice".
- ADR-0017, which defers automatic recovery; ADR-0024, which defers scheduling
  to this item; ADR-0027; ADR-0031; and ADR-0029, whose negative consequences
  record that reclamation must not act on a stale lease during evaluation.

Requirements derived from them:

- `REQ-schedule`: expired leases are reclaimed on a timer, without an operator.
- `REQ-once`: each expired run is failed at most once, with exactly one event.
- `REQ-stuck`: a run that is stuck, rather than expired, is detected.
- `REQ-owner`: resulting failures have a named operational owner.
- `REQ-hex`: policy, ports, and adapters stay separate.

Gaps:

- `GAP-unbounded`: a healthy run can outlive its lease.
- `GAP-no-timer`: nothing calls `fail_expired_leases`.
- `GAP-blocked-sweep`: one locked row blocks a whole batch.
- `GAP-pending`: unclaimed runs are invisible and have no remedy.
- `GAP-no-owner`: nobody is responsible for reclaimed or stuck runs.

Trace:

```plaintext
GAP-unbounded     -> D3        -> EP-M1 -> INV-BOUND
REQ-once          -> D4,D5     -> EP-M2 -> INV-ONCE, INV-FENCE
GAP-blocked-sweep -> D4        -> EP-M2 -> INV-SKIP
REQ-stuck         -> D6,D7,D8  -> EP-M3 -> INV-TOTAL, INV-READONLY
GAP-pending       -> D6,D12    -> EP-M3 -> scenario "a lost pending run"
REQ-schedule      -> D2,D11    -> EP-M3, EP-M4 -> end-to-end command test
GAP-no-timer      -> D2        -> EP-M4 -> Helm contract tests
REQ-owner         -> D10       -> EP-M4 -> Helm refusal test (routing open)
REQ-hex           -> D7        -> every milestone -> make lint (Hecate)
```

## Verification plan

### Abstract model

A run is a tuple of status, optional lease expiry, optional claim token, a set
of open checkpoints, and an append-only event list. The transitions are claim,
succeed, fail, open and resolve checkpoint, and sweep. Every transition that
changes the run row or its events first locks that row, so for a single run any
execution is equivalent to some sequential order of those transitions.
Resolving a checkpoint updates only the checkpoint; it is safe because the
sweep rechecks checkpoints after taking the run lock. Sweeps act on many runs
but affect each one independently.

A sweep takes one instant `now`. Preconditions are a timezone-aware `now`, a
positive batch size, and a positive batch count; violations raise `ValueError`
before any query. A missing or mistyped setting fails the command with status 2.

### Invariants and lemmas

- `INV-ONCE` (`REQ-once`): over any interleaving of sweeps, claims, and worker
  writes, a run has at most one terminal transition and at most one
  `run.failed` event.
- `INV-FENCE` (`REQ-once`): once a run is terminal, no later claim, event,
  status, or script write for that run commits.
- `INV-BOUND` (`GAP-unbounded`): the launcher requests cancellation of a run no
  later than `lease - margin` after it began executing, and the claim instant
  is never earlier than that beginning. So the request precedes lease expiry by
  at least the margin on the worker's clock.
- `INV-REVIEW`: a run with an open checkpoint is never reclaimed.
- `INV-SKIP` (`GAP-blocked-sweep`): a candidate whose row another transaction
  has locked does not delay or prevent reclamation of the other candidates.
- `INV-TOTAL` (`REQ-stuck`): every non-terminal observation maps to exactly one
  of healthy, reclaimable, or stuck with one reason, and no observation with
  missing optional fields raises.
- `INV-READONLY`: observing changes no row.
- `L-BOUND`: a sweep issues one observation query and at most `max_batches`
  reclamation transactions.
- `L-INSTANT`: every timestamp one sweep writes equals that sweep's `now`.
- `L-CONFIG`: start-up accepts a configuration only if
  `provider timeout x attempts <= lease - margin`.

### Axioms (trusted, not verified here)

- `AXIOM-PG`: PostgreSQL Read Committed re-evaluates the row predicate after a
  lock wait, and `SKIP LOCKED` skips locked rows. Source: PostgreSQL manual
  13.2. Boundary: the candidate query. Exercised by real-PostgreSQL tests.
- `AXIOM-PGLITE`: py-pglite serializes sessions, so it cannot exhibit
  contention.
- `AXIOM-CLOCK`: the sum of clock skew between pods, event-loop stall, and
  cancellation unwinding stays below the margin (60 seconds). The loop's
  monotonic clock advances at wall-clock rate; a suspended virtual machine
  breaks this. If the axiom fails, `INV-FENCE` still holds and only a worker's
  effort is lost.
- `AXIOM-TIMEOUT`: `asyncio.timeout` cancels the enclosing task at its
  deadline, converts only its own cancellation to `TimeoutError`, and leaves an
  external cancellation intact. Source: CPython documentation; probe A.
- `AXIOM-LANGGRAPH`: LangGraph propagates an external task cancellation as
  `CancelledError`, and reports a node's self-raised one as
  `NodeCancelledError`. Probe A, LangGraph 1.2.24.
- `AXIOM-CRON`: a CronJob may run a Job zero, one, or more times per tick.

### Methods per obligation

- Obligation: `INV-ONCE`, `INV-FENCE`, `INV-REVIEW`, `L-INSTANT`.
  Method: a Hypothesis property over operation sequences on py-pglite, plus
  real-PostgreSQL race tests. Rationale: sequences cover orderings; only a real
  server covers simultaneous lock holders. Domain: lists of up to 12 operations
  over three runs, drawn from claim, advance time, open and resolve checkpoint,
  succeed or fail with the right, a wrong, or no token, sweep with a limit
  below the eligible count, and a repeated sweep. Artefacts:
  `tests/canonical_storage/test_generation_run_recovery_sequences.py` and
  `tests/canonical_storage/test_generation_run_recovery_concurrency.py`.
  Oracle: an independent dictionary model in the test. Evidence: the property
  is a characterization test and passes from the start; it is proved by
  mutants, not by a red phase. The race tests are red before `EP-M2`.
  Non-vacuity: `hypothesis.event` must show sequences that reclaim, refuse a
  late write, and spare a reviewed run; an explicit example is pinned for each.
  Negative controls, each applied, observed to fail a named assertion, and
  reverted: remove the terminal guard in `_require_mutable_run`; remove the
  checkpoint predicate; write the status before the event. The real-server
  module adds one three-way race of worker failure, shutdown write, and sweep.
- Obligation: `INV-SKIP`. Method: a real-PostgreSQL test in which a second
  connection holds the oldest candidate's lock, and a compiled-SQL assertion,
  run everywhere, that the candidate statement ends in
  `FOR UPDATE SKIP LOCKED`. Evidence: other candidates are failed within the
  lock timeout and the held one is unchanged. Negative control: drop the
  clause; the first test must time out on the lock and the second must fail.
- Obligation: `INV-BOUND`, `L-CONFIG`. Method: unit tests of the deadline
  wrapper with a short real deadline, a parameterized table for the
  configuration rule, and a behavioural test with Vidai Mock latency. A fake
  clock cannot drive `asyncio.timeout`, so tests use deadlines of tens of
  milliseconds. Artefacts: `tests/test_generation_run_deadline.py` and
  `tests/test_runtime_config_lease.py`. Cases: work finishes in time; deadline
  fires (category `launcher.execution_timeout`, run failed, cost of a finished
  draft retained); shutdown cancellation arrives first (stays
  `launcher.shutdown`); inner `TimeoutError` from the work itself (not
  reclassified); deadline and shutdown coincide. Negative controls: convert on
  `scope.expired()` alone instead of on a caught `TimeoutError`; compute the
  deadline as the full lease.
- Obligation: `INV-TOTAL`. Method: Hypothesis over observations, policies, and
  instants, with a parameterized table for each boundary (one second below, at,
  and above each threshold) and for each nullable field. Artefact:
  `tests/test_generation_run_liveness.py`. Oracle: a handwritten decision
  table, not the function's own branches. Non-vacuity: `event` per reason, and
  a pinned witness per reason. Negative control: swap two precedence rules.
- Obligation: `INV-READONLY`, `L-BOUND`. Method: a unit test with recording
  ports, and a SQL test asserting equal table digests before and after
  observation. Artefacts: `tests/test_generation_run_recovery_service.py` and
  `tests/canonical_storage/test_generation_run_liveness_reader.py`.

### Formal verification decision

No model checker or prover is used. Per-run behaviour reduces to a small
sequential machine because every mutating transition holds the row lock, so
generated sequences plus a few real lock interleavings cover the risk. A TLA+
model would restate `AXIOM-PG` and leave the Python and SQL unverified.
CrossHair is not extended to the liveness policy, whose datetime arithmetic it
handles poorly.

### Suggested BDD features

`tests/features/generation_run_recovery.feature`, with steps in
`tests/steps/test_generation_run_recovery_steps.py`, run by `make test`. Vidai
Mock supplies every inference response.

```gherkin
Feature: Generation-run recovery

  Scenario: An abandoned run is failed exactly once
    Given a run claimed by a worker awaiting a slow inference response
    And that worker stops without shutting down
    When its lease lapses and the recovery sweep runs twice
    Then the run is failed with category "launcher.lease_expired"
    And its event log contains exactly one "run.failed" event

  Scenario: A worker that wakes after reclamation cannot finish its run
    Given a run whose worker has no execution deadline
    And the run was reclaimed while that worker was paused
    When that worker's inference response arrives
    Then the worker's write is refused because the run is terminal
    And no script is persisted for the episode

  Scenario: A run that exceeds its deadline stops itself
    Given an inference response slower than the execution deadline
    When the launcher executes the run
    Then the run is failed with category "launcher.execution_timeout"
    And the recovery report counts no reclaimed runs

  Scenario: A lost pending run is reported and left alone
    Given a pending run older than the pending threshold
    When the recovery sweep runs
    Then the report names it as "pending_unclaimed"
    And the run is still pending

  Scenario: The owner fails an abandoned pending run
    Given a pending run older than the pending threshold
    When the operator fails that run by identifier
    Then the run is failed with category "operator.abandoned"

  Scenario: A run awaiting review is never reclaimed
    Given a running run with an expired lease and an open checkpoint
    When the recovery sweep runs
    Then the run is still running

  Scenario: Observe-only mode changes nothing
    Given an abandoned run whose lease has lapsed
    When the recovery sweep runs in observe-only mode
    Then the report counts one reclaimable run
    And the run is still running
```

Trace: scenarios 1 and 2 to `REQ-once`; 3 to `GAP-unbounded`; 4 and 5 to
`GAP-pending`; 6 to the review guard; 7 to D6. All are completed in `EP-M4`.

## Plan of work

### `EP-M0` feasibility probes

Answer two questions with scratch code in a new directory under `/tmp`, run
with `python -I` and deleted afterwards. Record the transcripts in
`Artefacts and notes`.

1. Wrap `ContentGenerationGraph.run` (`episodic/orchestration/content_generation.py`)
   with fake step ports in `asyncio.timeout(0.05)` while a step sleeps. Expect
   `TimeoutError` at the wrapper, with the graph task and node tasks drained.
   Repeat with an external `task.cancel()`; expect `CancelledError`.
2. Start a py-pglite server as the fixtures do, then run a child Python process
   that connects to it and queries. Expect either success or a clear failure.
   Also emit one femtologging record from a child process that exits at once,
   and note whether it reaches standard error.

Go if (1) holds. If (1) fails, stop and escalate: D3 needs another mechanism.
If (2) fails, the end-to-end process test in `EP-M4` runs only against
`EPISODIC_TEST_POSTGRES_DSN`, and the in-process test of the command's `main`
function carries the default coverage.

### `EP-M1` a lease bounds the work it covers

Discharges `GAP-unbounded`. Red: write the deadline tests and configuration
tests first, marked `@pytest.mark.xfail(strict=True)`.

Add `episodic/generation/launcher_deadline.py` with `LeaseSettings`,
`GenerationExecutionTimeoutError`, and `run_within_lease`. The last awaits a
coroutine inside `asyncio.timeout(settings.execution_seconds)`. It converts a
caught `TimeoutError` to `GenerationExecutionTimeoutError` only when the
scope reports `expired()`; any other exception, including `CancelledError`,
passes through untouched.

In `_execute_run`, wrap only the `content_graph.run(...)` call. The existing
`except Exception` branch then records the failure with the session's claim.
Add the error to `_FAILURE_CATEGORIES` as `launcher.execution_timeout`; import
it from the new leaf module so that no import cycle forms. If the deadline
fires before the claim commits, the existing failure path claims the pending
run and fails it, exactly as it does for any other pre-claim fault.

Replace `lease_seconds: int` with `lease: LeaseSettings` on
`InProcessGenerationRunLauncher`, `ClaimerRuntime`, `ClaimerContext`
(`launcher_claim_context.py`), both views in `launcher_runtime_views.py`, and
the fixture in `tests/canonical_storage/_postgres_claim_race_support.py`. All
callers change in the same commit; this is an internal, pre-1.0 interface.

In `episodic/api/runtime_config.py`, read `GENERATION_RUN_LEASE_SECONDS`
(default 900) and `GENERATION_RUN_LEASE_MARGIN_SECONDS` (default 60), and
enforce `L-CONFIG` using the adapter's attempt count. Set
`GENERATION_RUN_LEASE_SECONDS: "2100"` in `charts/episodic/values.local.yaml`,
which the rule would otherwise reject. Record
`generation_run_execution_timeouts_total` when the deadline fires.

Green, then refactor. Run the gates. This milestone changes no scheduling and
is safe to deploy alone.

### `EP-M2` reclamation is safe to run unattended

Discharges `REQ-once` and `GAP-blocked-sweep`. In
`generation_run_lease_reclamation.py`, add `skip_locked=True` to the candidate
statement, replace the message with "Generation lease expired before the run
finished.", and move the summary log after the runs are failed so that it
counts what was done. The category is unchanged. Rewrite the docstring that
explains the absence of `SKIP LOCKED`, and update the port notes: a short or
empty batch can now also mean a locked candidate.

Tests are the sequence property, the compiled-SQL assertion, and the
concurrency module listed above. Run the concurrency module against PostgreSQL
17 (see `Concrete steps`) and record the transcript, because CI skips it.

### `EP-M3` one command sweeps, reports, and remedies

Discharges `REQ-stuck`, `GAP-pending`, and the application half of
`REQ-schedule`. Policy, reader, service, and command land together so that no
symbol is left without a caller.

Add `episodic/canonical/generation_run_liveness.py`, a pure module, and
`episodic/canonical/generation_run_liveness_ports.py`. Table 2 gives the rule;
the first matching row wins, and "at least" is inclusive.

| Order | Condition                                              | Verdict                    | Default    |
| ----- | ------------------------------------------------------ | -------------------------- | ---------- |
| 1     | `pending`, created at least this long ago              | stuck: `pending_unclaimed` | 4 hours    |
| 2     | `pending`                                              | healthy                    |            |
| 3     | open checkpoint, oldest opened at least this long ago  | stuck: `review_overdue`    | 72 hours   |
| 4     | open checkpoint                                        | healthy                    |            |
| 5     | no lease (including `paused`), at least this long      | stuck: `unleased`          | 15 minutes |
| 6     | no lease                                               | healthy                    |            |
| 7     | lease expired at least this long ago                   | stuck: `lease_unreclaimed` | 15 minutes |
| 8     | lease expired                                          | reclaimable                |            |
| 9     | lease live                                             | healthy                    |            |

_Table 2: Liveness rule for non-terminal runs._

Row 5 measures from `started_at`, falling back to `updated_at` and then
`created_at` when a field is null. The pending default is four hours because
sixteen waiting runs behind four slots can legitimately wait for four full
leases, which is one hour by default and over two with the local preview's
lease; four hours leaves headroom. Roadmap item 2.6.6 will replace row 3's
age threshold with the checkpoint's own deadline. A terminal observation
raises `ValueError`.

Implement the reader in
`episodic/canonical/storage/generation_run_liveness.py` over a session factory.
One read-only transaction selects non-terminal runs by `(created_at, id)` with
a correlated subquery for the oldest open checkpoint, limited to the bound,
plus the total count of non-terminal runs and the database's `now()`.

Add `episodic/generation/run_recovery.py` with `RunRecoveryService`:

- `sweep()` observes and classifies first. It then compares its clock with the
  database's; beyond 15 seconds of skew it skips reclamation and reports
  `outcome: "clock_skew"`. Otherwise, unless observing only, it calls
  `fail_expired_leases` in a fresh unit of work per batch and commits, until a
  batch comes back empty or `max_batches` is reached. It never treats a short
  batch as proof of exhaustion; the next tick continues. Metrics are recorded
  after each commit, so a crash loses a metric and never double-counts. If
  reclamation raises, the report built so far is still emitted before the
  error propagates.
- `fail_pending_run(run_id, minimum_age)` claims the run without a lease,
  appends `run.failed`, and applies the terminal status with the claim's
  token, in one transaction, as `GenerationRunClaimer.claim_for_failure`
  already does. It refuses a run that is not `pending` or is younger than
  `minimum_age`. The category is `operator.abandoned`.

Extract `_normalize_database_urls` and its helpers from `episodic/api/runtime.py`
to `episodic/canonical/storage/database_url.py` in a separate refactoring
commit first, so that two composition roots share it. Update the two imports in
`tests/test_env_runtime_wiring.py`.

Add the package `episodic/maintenance` with `run_recovery.py`, a composition
root built with Cyclopts, and the console script `episodic-run-recovery`:

- `episodic-run-recovery sweep [--observe-only] [--batch-size 100]
  [--max-batches 10] [--observe-limit 500]`
- `episodic-run-recovery fail-pending RUN_ID [--minimum-age-seconds 14400]`

It reads `DATABASE_URL`, `EPISODIC_LOG_LEVEL` (default `INFO`), and
`GENERATION_RUN_RECOVERY_OWNER` (optional; reported as `null` when unset). It
needs no provider or authorization secret. The whole sweep runs inside
`asyncio.timeout(120)`. It prints exactly one line of JSON to standard output
and exits 0 when the action completed, 1 when it failed, and 2 when arguments
or settings are invalid. Failures print `{"schema": 1, "outcome": "error",
"error_type": ...}` and never a credential.

Register every new module in its Hecate group, following the explicit map in
`tests/test_production_hecate_cost_config.py`: the liveness modules in
`domain_ports`, `episodic.maintenance` in `composition_root`.

Snapshot the report JSON with Syrupy for an empty, a reclaiming, an
observe-only, a fully stuck, a truncated, and a skewed sweep.

### `EP-M4` the sweep is scheduled and owned

Discharges `GAP-no-timer` and `REQ-owner`. Add
`charts/episodic/templates/run-recovery-cronjob.yaml`, with values and schema
under `runRecovery`:

```yaml
runRecovery:
  enabled: false
  observeOnly: true
  schedule: "*/5 * * * *"
  operationalOwner: ""
  resources: {}
```

The CronJob uses `concurrencyPolicy: Forbid`, `startingDeadlineSeconds: 120`,
`activeDeadlineSeconds: 240`, `backoffLimit: 0` (the next tick is the retry),
`restartPolicy: Never`, one retained success, and three retained failures. Its
name comes from a helper that truncates to 52 characters. It reuses the
Deployment's image, pull secrets, service account, and security contexts, and
mounts only `DATABASE_URL` from the Secret; rendering fails if
`secretEnvFromKeys.DATABASE_URL` is absent. Its pod carries
`app.kubernetes.io/name: <name>-run-recovery`, not the API selector labels.
`operationalOwner` is rendered through `required` into an annotation and into
`GENERATION_RUN_RECOVERY_OWNER`. The local preview leaves it disabled, because
the preview applies migrations by hand; the existing exact-kind assertion is
therefore unchanged, and new tests render with `--set`.

Write the behavioural feature and the end-to-end test. The latter seeds an
orphaned run, runs `episodic-run-recovery sweep` (in a subprocess where `EP-M0`
allows), and reads the result through `GET /v1/generation-runs/{run_id}` and
its events.

### `EP-M5` documentation and delivery closure

- Add ADR-0034 (take the next free number at the time), "Generation-run
  execution deadline and recovery sweep", recording D2 to D6 and D9 to D12.
  Index it in `docs/contents.md` and reference it from the system design
  document. For ADR-0017, ADR-0024, and ADR-0029, add an
  `Amended by ADR-0034 (date)` banner and an `## Amendments` section that
  preserves the original text, as the style guide requires.
- System design: replace the sentence that lease fields "support manual
  recovery until Celery assumes the launcher port".
- `docs/episodic-tui-api-design.md`: add the liveness port to the class diagram
  and the two new failure categories to the run contract.
- `docs/developers-guide.md`: rewrite the two lease-recovery sections. Document
  the deadline, the sweep, Table 2, the report schema, the metrics, the alert
  conditions with example queries, and a runbook entry (diagnosis, action,
  verification) for each stuck reason and for a failing sweep.
- `docs/users-guide.md`: the two new failure categories; the time within which
  an abandoned run fails; that a failed run keeps its idempotency key, so a new
  attempt needs a new key; that a run may stay pending until an operator acts;
  and the two new settings.
- `docs/infrastructure-design.md`: the CronJob, its owner, and alert routing as
  an open item. `charts/episodic/README.md`: the new values and rollout order.
- `docs/repository-layout.md` and
  `docs/testing-sqlalchemy-with-pytest-and-py-pglite.md`.
- `docs/roadmap.md`: mark `2.6.5` done with a one-line completion note, and add
  to 2.6.7 that it adopts the recovery concurrency module into its tier.

Find stale claims with the following, ignoring `docs/execplans`:

```bash
grep -rniE "no automatic reaper|nothing (schedules|renews)|failed manually" docs
```

## Milestones and plateaus

- `EP-M0`. Outcome: go or no-go. Recovery: delete scratch files. Remaining: all.
- `EP-M1`. Outcome: an expired lease implies an absent or broken worker.
  Requirements: `GAP-unbounded`. Evidence: deadline and configuration tests.
  Conformance: no port, HTTP, schema, or trust-boundary change; the ADR-0029
  constraint on stale leases is discharged. Recovery: revert. Remaining: no
  schedule. Compatibility: none.
- `EP-M2`. Outcome: reclamation tolerates contention. Requirements: `REQ-once`,
  `GAP-blocked-sweep`. Evidence: sequence property, SQL assertion, recorded
  real-server transcript. Conformance: review guard intact; the 2.6.2 decision
  on `SKIP LOCKED` is superseded by D4. Recovery: revert. Remaining: no
  schedule, no detection. Compatibility: the changed message affects only new
  rows; nothing parses it.
- `EP-M3`. Outcome: an operator can sweep, read a report, and fail a lost
  pending run by hand. Requirements: `REQ-stuck`, `GAP-pending`. Evidence:
  liveness property, reader tests, snapshots, command tests. Conformance: new
  port is domain-owned; CLI boundary untouched; one composition root added to
  Hecate's prefixes. Recovery: revert; nothing runs it automatically.
  Remaining: no schedule.
- `EP-M4`. Outcome: the item's behaviour is delivered. Requirements:
  `REQ-schedule`, `GAP-no-timer`, `REQ-owner`. Evidence: feature, end-to-end
  test, Helm contracts. Conformance: least-privilege Secret exposure; chart
  disabled and observe-only by default. Recovery: set
  `runRecovery.enabled=false`. Remaining: documents; alert routing.
- `EP-M5`. Outcome: documents match the system. Evidence: documentation gates.

At each boundary, answer the five conformance questions of the `execplans`
skill and record the answers in `Progress`.

## Concrete steps

Work from the repository root. Run gates one at a time, through the scrutineer
agent where possible, and keep logs. Enable `pipefail` so that `tee` cannot hide
a failure.

```bash
set -o pipefail
export UV_PYTHON=3.14
B=$(git branch --show-current); P=episodic
make fmt
make check-fmt 2>&1 | tee "/tmp/check-fmt-$P-$B.out"
make typecheck 2>&1 | tee "/tmp/typecheck-$P-$B.out"
make lint 2>&1 | tee "/tmp/lint-$P-$B.out"
make test 2>&1 | tee "/tmp/test-$P-$B.out"
make markdownlint 2>&1 | tee "/tmp/markdownlint-$P-$B.out"
make nixie 2>&1 | tee "/tmp/nixie-$P-$B.out"
```

Focused commands by milestone. Unless `Verification plan` says otherwise, each
fails before implementation (strict `xfail` first, then a genuine failure when
the marker is removed) and passes after it:

```bash
uv run pytest tests/test_generation_run_deadline.py \
  tests/test_runtime_config_lease.py                                # EP-M1
uv run pytest \
  tests/canonical_storage/test_generation_run_recovery_sequences.py # EP-M2
uv run pytest tests/test_generation_run_liveness.py \
  tests/canonical_storage/test_generation_run_liveness_reader.py \
  tests/test_generation_run_recovery_service.py \
  tests/test_run_recovery_command.py                                # EP-M3
uv run pytest tests/steps/test_generation_run_recovery_steps.py \
  tests/test_helm_chart_contract.py                                 # EP-M4
```

Real PostgreSQL, for `EP-M2` onwards:

```bash
podman run -d --rm --name episodic-265-pg -e POSTGRES_PASSWORD=test \
  -e POSTGRES_DB=episodic_test -p 127.0.0.1:55432:5432 \
  docker.io/library/postgres:17-alpine
export EPISODIC_TEST_POSTGRES_DSN=\
postgresql+psycopg://postgres:test@127.0.0.1:55432/episodic_test
uv run pytest tests/canonical_storage/test_generation_run_recovery_concurrency.py
podman rm -f episodic-265-pg
```

Timeouts above 180 seconds on the shared host are usually contention. Re-run
the affected suite alone before treating one as a regression.

## Validation and acceptance

Acceptance is behaviour, and each item is automated by the test named:

1. An orphaned run with a lapsed lease is failed once. Running
   `episodic-run-recovery sweep` prints a report with `"reclaimed": 1`; the run
   then reads `failed` with `launcher.lease_expired` through the API and its
   event log ends with a single `run.failed`. A second sweep prints
   `"reclaimed": 0` and changes nothing. (End-to-end test; scenario 1.)
2. A run slower than its deadline fails itself with
   `launcher.execution_timeout`, and no sweep reclaims it. (Scenario 3.)
3. `helm template charts/episodic --set runRecovery.enabled=true` fails and
   names `operationalOwner`. Adding
   `--set runRecovery.operationalOwner="Platform rota"` renders one `CronJob`.
4. `DATABASE_URL= episodic-run-recovery sweep` exits 2 and names the setting.

Done means: `make check-fmt`, `make typecheck`, `make lint`, `make test`,
`make markdownlint`, and `make nixie` pass; every obligation is discharged with
its negative control recorded; the concurrency transcript against PostgreSQL 17
is recorded; and the roadmap entry is marked done.

## Idempotence and recovery

Every step may be repeated. The sweep is idempotent by `INV-ONCE`. To stop
recovery at once, set `runRecovery.enabled=false` or run
`kubectl patch cronjob <name> -p '{"spec":{"suspend":true}}'`. A reclaimed run
cannot be revived; the client starts a new one. Roll out in this order: deploy
the first pull request to every API pod and wait one full lease; enable the
CronJob, which observes only by default; review a day of reports; set
`observeOnly: false`.

## Artefacts and notes

Planning probes, run on 2026-11-25. The scratch code was not retained; `EP-M0`
repeats probe A against the real graph.

Probe A, an `asyncio.timeout` scope around a LangGraph 1.2.24 graph, CPython
3.14:

```plaintext
-- deadline passes while a node awaits
node sees CancelledError; cancelling()= 1
TimeoutError expired= True cancelling after= 0
-- node raises CancelledError itself
NodeCancelledError (an Exception) expired= False
-- external task cancellation
CancelledError expired= False
```

Probe B, five expired runs on PostgreSQL 17, one held by a worker:

```plaintext
skip locked while worker holds row 1: [2, 3] 0.01 s
overlapping sweep gets: [4, 5]
plain FOR UPDATE: LockNotAvailable
sweep while checkpoint insert on 3 is in flight: [4, 5]
sweep after checkpoint on 3 commits: [4, 5]
```

The last pair matters: an uncommitted checkpoint insert holds a lock on its
parent run through the foreign key, so the sweep skips that run rather than
racing the reviewer.

Design-review probes (reviewer-run, PostgreSQL 17): a savepoint rollback keeps
the candidate's row lock and leaves the session usable; a one-second
`asyncio.timeout` around a query to a paused server took 11.0 seconds to exit.

## Interfaces and dependencies

No dependency is added, and no existing port changes.

In `episodic/generation/launcher_deadline.py` (Hecate group `application`):

```python
@dc.dataclass(frozen=True, slots=True)
class LeaseSettings:
    """Lease length and the margin kept between deadline and expiry."""

    lease_seconds: float = 900.0
    margin_seconds: float = 60.0

    @property
    def execution_seconds(self) -> float: ...  # lease_seconds - margin_seconds


class GenerationExecutionTimeoutError(RuntimeError): ...


async def run_within_lease[T](
    work: cabc.Awaitable[T], settings: LeaseSettings
) -> T: ...
```

`LeaseSettings` requires `0 < margin_seconds < lease_seconds`.

In `episodic/canonical/generation_run_liveness.py` (group `domain_ports`):

```python
class StuckReason(enum.StrEnum):
    PENDING_UNCLAIMED = "pending_unclaimed"
    REVIEW_OVERDUE = "review_overdue"
    UNLEASED = "unleased"
    LEASE_UNRECLAIMED = "lease_unreclaimed"


class LivenessState(enum.StrEnum):
    HEALTHY = "healthy"
    RECLAIMABLE = "reclaimable"
    STUCK = "stuck"


def classify_run_liveness(
    observation: RunObservation,
    policy: StuckRunPolicy,
    *,
    now: dt.datetime,
) -> RunLiveness: ...
```

`RunObservation` holds `run_id`, `status`, `created_at`, `updated_at`,
`started_at`, `lease_expires_at`, and `oldest_open_checkpoint_at`; the last
three may be `None`. `RunLiveness` holds a state, an optional reason, and the
instant the condition began. `StuckRunPolicy` holds four positive `timedelta`
thresholds with the defaults of Table 2; they are constants, not options.

In `episodic/canonical/generation_run_liveness_ports.py` (group `domain_ports`):

```python
@dc.dataclass(frozen=True, slots=True)
class RunObservationPage:
    observations: tuple[RunObservation, ...]
    total_non_terminal: int
    database_now: dt.datetime


class GenerationRunLivenessPort(typ.Protocol):
    async def observe_non_terminal_runs(
        self, *, limit: int
    ) -> RunObservationPage: ...
```

In `episodic/generation/run_recovery.py` (group `application`):

```python
class RunRecoveryService:
    async def sweep(self) -> RecoveryReport: ...
    async def fail_pending_run(
        self, run_id: uuid.UUID, *, minimum_age: dt.timedelta
    ) -> GenerationRun: ...
```

`RecoveryReport.as_json()` yields this object, whose keys are stable:

```json
{
  "schema": 1,
  "outcome": "completed",
  "mode": "reclaim",
  "owner": "Platform rota",
  "swept_at": "2026-12-11T10:00:00+00:00",
  "reclaimable": 1,
  "reclaimed": 1,
  "backlog_may_remain": false,
  "non_terminal": 3,
  "observed": 3,
  "stuck": {
    "pending_unclaimed": {"count": 1, "oldest_since": "2026-12-11T04:00:00+00:00"},
    "review_overdue": {"count": 0, "oldest_since": null},
    "unleased": {"count": 0, "oldest_since": null},
    "lease_unreclaimed": {"count": 0, "oldest_since": null}
  }
}
```

`outcome` is `completed`, `clock_skew`, or `error`; `mode` is `reclaim` or
`observe_only`. `observed < non_terminal` means the page was truncated. Every
reason is always present, so that an alert on it can clear.

In `episodic/canonical/storage/database_url.py` (group `outbound_adapter`):
`normalize_database_urls(database_url)` and `PsycopgConnectKwargs`, moved
unchanged from `episodic/api/runtime.py`.

`episodic/maintenance/run_recovery.py` joins the `composition_root` group and
exposes `main`.

Reuse `Clock` and `utc_now` from `episodic/runtime_providers.py`,
`ValueMetricsPort` from `episodic/observability`, `log_event` from
`episodic/logging`, and `GenerationRunClaimer.claim_for_failure`. Follow the
Cyclopts conventions of `episodic/cli/app.py` without importing from
`episodic.cli`, which the composition root may not do.

Reuse policy: `run_within_lease` belongs to launcher implementations; a future
Celery launcher must use it. `classify_run_liveness` is the only definition of
stuck; no query, dashboard, or endpoint may restate it. `RunRecoveryService` is
the only production caller of `fail_expired_leases`.

Metrics, none labelled with a run identifier:
`generation_run_execution_timeouts_total`,
`generation_run_recovery_sweeps_total{outcome,mode}`,
`generation_run_recovery_reclaimed_total`, and `generation_run_stuck{reason}`.

Alert conditions owed to the owner, to be expressed over the Job's status and
the report lines once routing exists: no successful sweep for 20 minutes
(`kube_cronjob_status_last_successful_time`); two failed sweeps in succession;
a stuck count that is new or rising across two sweeps; more than three
reclaimed runs in an hour; any `clock_skew` outcome.

## Revision note

- 2026-11-25: initial draft, from Wyvern reconnaissance, Firecrawl research,
  and two feasibility probes.
- 2026-12-11: revised after the four-reviewer design review and a rebase onto
  `main`, where #405 (4.4.1) and #425 (2.6.3) had merged. Lease renewal was
  replaced by a fixed execution deadline (D3) after a reviewer's probe showed
  renewal misreporting successful runs; this removed the renewal port, the
  keeper, and three invariants. Savepoint isolation was dropped (D9). The
  prerequisite on #405 was removed. Liveness reasons fell from five to four and
  the thresholds became constants. Detection, service, and command were merged
  into one milestone so that no symbol lacks a caller. Added: start-up
  validation of provider timeouts against the lease, a clock-skew guard, the
  `fail-pending` remedy (D12), the report schema, an owner annotation in place
  of a label, and corrected ADR amendment instructions. Budgets were recomputed
  with the measured test ratio. The remaining work is unchanged in outcome and
  smaller in size.
