# Schedule generation-run lease reclamation and stuck-run detection (2.6.5)

This ExecPlan (execution plan) is a living document. The sections `Constraints`,
`Tolerances`, `Risks`, `Progress`, `Surprises & discoveries`, `Decision log`,
`Outcomes & retrospective`, `Conformance basis`, and `Verification plan` must
be kept up to date as work proceeds.

Status: DRAFT (design review pending)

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
never claimed are worse off: they hold no lease, so even that primitive cannot
see them. An operator finds out only when somebody complains.

Simply putting the primitive on a timer would be wrong. The lease is a fixed
900 seconds written once at claim time, and nothing renews it. The shipped
local preview configuration sets a 600-second provider timeout and the provider
adapter makes up to three attempts, so a perfectly healthy run may take 1,800
seconds. A timer would fail that run while it was still doing paid work.

After this change:

- A healthy worker renews its lease while it works, and stops itself before its
  own lease can lapse. An expired lease therefore means that no correctly
  functioning worker still holds the run.
- A scheduled _recovery sweep_ fails every run whose lease has expired. Each
  such run receives exactly one `run.failed` event and one terminal transition,
  however many sweeps overlap, crash, or repeat.
- The same sweep reports every run that is stuck but not reclaimable, under one
  of five named reasons, and never alters those runs.
- Each deployment that enables the sweep must name the operational owner who
  receives its failures. The Helm chart refuses to render without one.

A client polling `GET /v1/generation-runs/{run_id}` for a run whose worker was
killed now observes `status: failed` with
`error_category: launcher.lease_expired` within about twelve minutes: five for
the lease, five for the schedule, and two for a late Job start. An operator can
run `episodic-run-recovery --observe-only` at any time and read a one-line JSON
report of what is stuck and why.

Existing behaviour is preserved except where stated. The default lease shortens
from 900 to 300 seconds because it is now renewed. The stored failure message
changes from "Generation lease expired; failed manually." to a statement that
is true of an automatic failure. One new failure category,
`launcher.lease_lost`, appears when a worker stops itself.

## Constraints

- **Prerequisite.** Implementation must not start until pull request
  [#405](https://github.com/leynos/episodic/pull/405) (roadmap item 4.4.1) has
  merged to `main`. It adds the `claim_token` column, the rule that a terminal
  write must name the stored claim, the `_LauncherRunSession` through which
  every run executes, and the opt-in real-PostgreSQL test harness. This plan
  builds on all four and must not reimplement any of them.
- **Dependency rule.** Domain policy and ports import no framework, storage, or
  adapter module. Application services depend on ports only. Hecate enforces
  this; its `allowed` lists must not be widened. Adding a new module to an
  existing group's `prefixes` is permitted, and is mandatory for every new
  module here, because Hecate does not check ungrouped modules.
- **CLI boundary.** The `episodic` command is a pure HTTP client
  ([ADR-0027](../adrs/adr-0027-cli-client-boundary.md)). It must gain no
  database access. The recovery command is a separate entry point.
- **Detection is read-only.** Only an expired, unguarded lease may cause an
  automatic status change. Every stuck-run finding is a report.
- **Review guard.** A run with a checkpoint in `created` is never reclaimed.
  Both the predicate and the post-lock recheck in
  `episodic/canonical/storage/generation_run_lease_reclamation.py` stay.
- **No schema change.** No Alembic revision, enum label, or column is added.
- **No new dependency.** Celery beat, APScheduler, and `pg_cron` are excluded.
- **Public HTTP surface.** No route, field, or status code changes. Lease
  fields stay out of the serialized run.
- **Renewal is invisible to clients.** A renewal must not change `updated_at`,
  which the API serializes, and must not append an event.
- **Out of scope.** Retrying or reassigning a reclaimed run; relaunching
  pending runs at start-up; checkpoint expiry (2.6.6); the general
  real-PostgreSQL test tier (2.6.7); deploying an alerting backend.
- **File size.** No code file may exceed 400 lines (Pylint `too-many-lines`).
  Functions take at most four arguments, positional or keyword.
- **Language.** Python 3.14. Unparenthesized `except A, B:` is valid here.
- **Historical documents.** Completed ExecPlans must not be edited.
- **Commits.** Each commit passes `make check-fmt`, `make typecheck`,
  `make lint`, and `make test`, run sequentially. Set `UV_PYTHON=3.14` when
  running gates, because a changed `pyproject.toml` can otherwise move the
  virtual environment to a free-threaded interpreter.
- Implementation begins only after the user approves this plan.

## Tolerances (exception triggers)

Compare against the merge base with `main` after #405 lands. ExecPlan files are
excluded from every count, and snapshot files (`*.ambr`) are excluded as
generated. All limits are net lines (additions minus deletions), counted with:

```bash
BASE=$(git merge-base origin/main HEAD)
git diff --numstat "$BASE" -- episodic tests scripts ':!*.ambr'   # code
git diff --numstat "$BASE" -- charts pyproject.toml uv.lock .github  # config
git diff --numstat "$BASE" -- docs charts/episodic/README.md \
  ':!docs/execplans'                                              # docs
```

`charts/episodic/README.md` counts as documentation and not configuration.
Executable logic has no place in the chart, so no hunk splitting is needed.

- **Files:** more than 85 non-ExecPlan files.
- **Code:** more than 6,000 net lines in total, or more than these by
  milestone: `EP-M1` 1,900; `EP-M2` 900; `EP-M3` 1,100; `EP-M4` 1,200; `EP-M5`
  900.
- **Configuration:** more than 350 net lines.
- **Documentation:** more than 800 net lines.
- **Interface:** any change to a port, or any new public symbol, beyond those
  in `Interfaces and dependencies`.
- **Dependencies:** any new package or version change.
- **Architecture:** any widened Hecate `allowed` list or reordered group.
- **Persistence:** any need for a migration.
- **Performance:** the observation query takes a sequential scan of
  `generation_events` on PostgreSQL 17, or the sweep exceeds five seconds with
  1,000 non-terminal and 100,000 terminal runs.
- **Iterations:** a milestone's gates still fail after three focused attempts.
- **Prerequisite drift:** #405 merges without the `claim_token` column, or
  without the terminal-claim gate.
- **Ambiguity:** an unsettled choice would change observable behaviour.

The basis for these numbers is in `Context and orientation`. Deliver as two
stacked pull requests: `EP-M0` to `EP-M2` (safe leases), then `EP-M3` to
`EP-M6` (recovery). Each is coherent on its own. If the first exceeds its
budget, stop before starting the second.

## Risks

- Risk: #405 changes shape before it merges, or does not merge.
  Severity: high. Likelihood: medium. Mitigation: `EP-M0` re-verifies every
  relied-upon symbol. If #405 stalls, escalate rather than fork its design.
- Risk: the sweep is enabled while API pods that do not renew leases are still
  running. Severity: high. Likelihood: medium. Mitigation: the two pull
  requests deploy in order; the chart defaults to disabled; the runbook
  requires an observe-only period after the rollout completes.
- Risk: lease renewal contends for database connections during an incident and
  worsens it. Severity: medium. Likelihood: low. Mitigation: at most four
  concurrent runs, one short statement each per minute, and a per-attempt
  timeout. SQLAlchemy's default pool holds fifteen connections.
- Risk: the event loop stalls (for example on a large synchronous parse), so
  neither renewal nor self-cancellation runs in time. Severity: medium.
  Likelihood: low. Mitigation: safety does not depend on it; the row lock,
  terminal guard, and claim token refuse late writes. Only accuracy degrades.
- Risk: clocks differ between the API pod and the sweep. Severity: medium.
  Likelihood: low. Mitigation: a 30-second safety margin between the worker's
  local deadline and its durable expiry. Cluster nodes keep time with NTP.
- Risk: the structured metrics sink is silent above `INFO`. Severity: medium.
  Likelihood: medium. Mitigation: the authoritative report is a line of JSON on
  standard output, independent of log level.
- Risk: femtologging delivers records asynchronously and a short-lived process
  exits before they are written. Severity: medium. Likelihood: medium.
  Mitigation: `EP-M0` probes it; standard output carries the report either way.
- Risk: a savepoint rollback expires ORM state, and a later synchronous
  attribute read raises `MissingGreenlet`. Severity: medium. Likelihood:
  medium. Mitigation: copy identifiers before the loop; `EP-M0` probes it.
- Risk: no alerting backend exists in this repository, so a named owner may
  still not be paged. Severity: high. Likelihood: medium. Mitigation: deliver
  the alert conditions as a written contract with queries, a Job that fails
  visibly, and an explicit open item against the infrastructure design. See D10.
- Risk: the in-memory adapter retains no lease, so a shared contract test could
  treat its emptiness as agreement. Severity: low. Likelihood: medium.
  Mitigation: keep lease-time assertions in SQL-only suites, as 2.6.2 does.

## Progress

- [x] (2026-11-25 15:05Z) Reconnaissance by three Wyvern agents: state machine
  and races; worker, deployment, and Hecate; tests and budget history.
- [x] (2026-11-25 15:10Z) Prior art gathered with Firecrawl.
- [x] (2026-11-25 15:20Z) Feasibility probes for the lease scope and for
  `SKIP LOCKED` run; results under `Artefacts and notes`.
- [x] (2026-11-25 15:40Z) First draft written.
- [ ] Community-of-experts design review applied.
- [ ] Plan approved by the user.
- [ ] `EP-M0` prerequisite gate and remaining probes.
- [ ] `EP-M1` leases are renewed and bound the work they cover.
- [ ] `EP-M2` reclamation is safe to run unattended.
- [ ] `EP-M3` every non-terminal run has a liveness verdict.
- [ ] `EP-M4` one command performs one recovery sweep.
- [ ] `EP-M5` the sweep is scheduled and owned.
- [ ] `EP-M6` documentation and delivery closure.

## Surprises & discoveries

- Observation: healthy runs can outlive the lease in a shipped configuration.
  Evidence: `charts/episodic/values.local.yaml` sets
  `OPENAI_TIMEOUT_SECONDS: "600"`; `episodic/llm/openai_api/adapter.py` defaults
  `max_attempts` to 3; `DEFAULT_LEASE_SECONDS` is 900. Impact: renewal is a
  precondition of scheduling, not an optional refinement (D3).
- Observation: the only non-reclaimable stuck state that production code can
  produce today is `pending`. Evidence: no production caller writes `paused` or
  creates a review checkpoint, and every claim writes a lease. Impact: the
  policy covers the remaining states for totality, but `pending_unclaimed` and
  `no_progress` are the ones expected to fire.
- Observation: a client cannot revive its own pending run. Evidence: within the
  24-hour idempotency window a retry replays the stored `202` or receives
  `409`; `launch` is not called again. Impact: pending runs lost at restart are
  invisible without this work.
- Observation: `updated_at` is declared with `onupdate=sa.func.now()`, so a
  naive renewal `UPDATE` would change an API-visible field every minute.
  Evidence: `episodic/canonical/storage/generation_run_models.py`. Impact:
  INV-QUIET.
- Observation: the API `Service` selects pods by the chart's `selectorLabels`.
  A CronJob pod carrying those labels would receive HTTP traffic. Evidence:
  `charts/episodic/templates/service.yaml` and `deployment.yaml`. Impact: the
  CronJob pod carries a different `app.kubernetes.io/name`, asserted by test.
- Observation: plain `FOR UPDATE` lets one stalled worker transaction block the
  whole sweep. Evidence: probe B below. Impact: D4.
- Observation: #405 budgeted 65 files and 3,500 lines and stands at 126 files
  and about 13,800 net lines. Impact: budgets here are set per milestone.

## Decision log

- D1. Decision: build on #405 rather than beside it.
  Rationale: its `claim_token` is the fencing proof renewal needs, its session
  is the seam every run passes through, and it edits the same files. The
  rejected alternative fences renewal on the previous `lease_expires_at` value;
  that works on `main` today but would be replaced within weeks.
  Date/Author: 2026-11-25, planning agent.
- D2. Decision: schedule with a Kubernetes `CronJob` that runs a one-shot
  command once every five minutes.
  Rationale: it adds no dependency, shares no process with the thing it
  recovers, is trivially testable as a process boundary, and produces failures
  Kubernetes already reports. The strongest alternative is an asyncio loop in
  the API process: it needs no chart work and runs everywhere. It was rejected
  because it dies with its patient, runs once per replica and per Granian
  worker, and needs lifecycle code that a CronJob gets for free. Celery beat
  was rejected because neither a worker nor a broker is deployed, tasks run
  under gevent with no async bridge, and beat itself requires exactly one
  scheduler. `pg_cron` was rejected because it moves domain transitions into
  SQL. The sweep is an application service, so a Celery task can call it
  unchanged once Celery owns execution.
  Date/Author: 2026-11-25, planning agent.
- D3. Decision: the launcher renews leases and bounds each run by its own lease.
  Rationale: see `Surprises`. The alternative of a fixed execution deadline
  below a longer lease is simpler, but it either caps healthy runs or delays
  crash detection by the longest conceivable run. Renewal gives short detection
  and unbounded healthy runs, and it makes "stuck" a different thing from
  "expired", which is what the roadmap asks for. It also discharges the 4.4.1
  residual gap that reclamation must not act on a stale lease while a run is at
  its `evaluate` node.
  Date/Author: 2026-11-25, planning agent.
- D4. Decision: add `SKIP LOCKED` to the candidate query.
  Rationale: a run row locked by somebody else is either being worked on or
  being reclaimed already; both mean "not mine". 2.6.2 omitted the clause
  because py-pglite could not demonstrate it. #405's harness can, and probe B
  did. Plain `FOR UPDATE` with `lock_timeout` was rejected: one locked row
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
- D6. Decision: stuck-run detection reports and never mutates.
  Rationale: an expired lease is proof under the stated axioms. Age is only
  suspicion. Failing an old pending run could destroy work that a queue, a
  replay (2.6.3), or a later claim would still perform.
  Date/Author: 2026-11-25, planning agent.
- D7. Decision: read liveness through a new, separate port.
  Rationale: `GenerationRunPort` already composes four sub-ports. Reporting is
  a query with its own shape (run, last event, oldest open checkpoint) and no
  place in a unit of work. Adding it to the composite would oblige the
  in-memory adapter to fake three joins.
  Date/Author: 2026-11-25, planning agent.
- D8. Decision: read all non-terminal runs, bounded and oldest first, and
  classify them in Python.
  Rationale: the set is small, the rule stays in one pure function, and there
  is no SQL prefilter whose completeness would need its own proof.
  Date/Author: 2026-11-25, planning agent.
- D9. Decision: isolate each reclaimed run in a savepoint.
  Rationale: unattended, one unreadable row must not starve the rows behind it.
  Connection-level failures still abort the batch.
  Date/Author: 2026-11-25, planning agent.
- D10. Decision: name the operational owner in deployment configuration and
  make the chart refuse to render the schedule without one.
  Rationale: the roadmap requires an owner. A paragraph in a guide can be true
  of nobody; a required value cannot be forgotten. The role is "generation-run
  recovery owner". The person or team is the deploying environment's to name.
  Date/Author: 2026-11-25, planning agent. Requires user confirmation.
- D11. Decision: findings do not change the exit status.
  Rationale: exit status reports whether the sweep ran. If findings failed the
  Job, a single long human review would raise a permanent alarm and hide a
  genuine outage.
  Date/Author: 2026-11-25, planning agent.

## Outcomes & retrospective

Not started. Complete this at each milestone and at closure.

## Context and orientation

Inspected revision: `0ef7e046` on `main`, with #405 at `7c438ae7`.

### How a run executes

`episodic/api/resources/generation_runs.py` commits a `pending` run and then
calls `launcher.launch(run.id)`. `InProcessGenerationRunLauncher` in
`episodic/generation/launcher.py` admits up to four executing and sixteen
waiting runs. A waiting run is still `pending` and holds no lease.
`GenerationRunClaimer` in `episodic/generation/launcher_claim.py` moves it to
`running` by compare-and-set, stores `lease_expires_at`, appends `run.started`,
and commits. It then hydrates sources, which may read object storage, and the
draft generator calls the provider. `GenerationRunPersistence` in
`episodic/generation/launcher_persistence.py` writes the script and the
terminal status in one transaction. If the process stops gracefully, the
launcher fails outstanding runs with `launcher.shutdown`. If it does not, the
run is orphaned.

After #405, `_execute_run` drives a compiled LangGraph graph through
`_LauncherRunSession` (`episodic/generation/launcher_session.py`).
`session.initialize` calls the claimer. A mutable `RunClaim` carries the claim
token; its `token` attribute is `None` until the claim commits. Terminal status
updates must carry that token, or the store raises `RunClaimMismatch`.

### What guards a run's writes

Every mutating store path resolves the run through `_require_mutable_run`,
which takes `FOR UPDATE` on the run row and raises `RunAlreadyTerminal` if the
run has ended. A worker that wakes after reclamation is therefore refused, and
because its script write shares that transaction, the script is rolled back
too. The provider cost of that attempt is not recorded; this is an existing
gap, and renewal makes it rarer.

### Reclamation as it stands

`fail_expired_leases(now, limit)` is declared by
`GenerationRunLeaseReclamationPort` in
`episodic/canonical/generation_run_lease_ports.py` and implemented by
`GenerationRunLeaseReclamationMixin` in
`episodic/canonical/storage/generation_run_lease_reclamation.py`. It selects
`running` rows whose lease is at or before `now` and which have no checkpoint in
`created`, oldest expiry first, `FOR UPDATE`. It rechecks checkpoints once the
locks are held, appends `run.failed`, and applies the terminal status. The
caller commits. A partial index on `lease_expires_at` where `status =
'running'` already supports it.

### Deployment

The chart in `charts/episodic` deploys one API `Deployment` with one replica.
No worker, beat, `CronJob`, or alert rule exists anywhere in the repository.
Metrics leave the process as structured log lines. `tests/test_helm_chart_contract.py`
asserts the exact ordered tuple of kinds that the local values render.

### Testing landscape

`pytest`, `pytest-bdd` (`tests/features`, `tests/steps`), Hypothesis with
per-test settings, and Syrupy. SQL tests use py-pglite, which serves one
connection; fixtures are in `tests/fixtures/database.py`. #405 adds
`tests/canonical_storage/_postgres_claim_race_support.py`, which runs two-connection
tests when `EPISODIC_TEST_POSTGRES_DSN` names a disposable server and skips
otherwise. `tests/steps/vidaimock_harness.py` starts Vidai Mock with
`--isolated`; local runs need `vidaimock` 0.2.8 or newer. pytest-timeout is 180
seconds. Lease helpers are in
`tests/canonical_storage/_generation_run_lease_support.py`.

Every implementer and double of the composite port must change together:
`SqlAlchemyGenerationRunPortAdapter`, `SqlAlchemyGenerationRunStore`,
`InMemoryGenerationRunStore`, `NoopGenerationRunPort` in
`tests/test_generation_run_port_contract_support.py`, and the duck-typed
`RecordingGenerationRuns` doubles in `tests/generation_run_claim_support.py`
and `tests/generation_run_persistence_support.py`.

Other gates that bite: `interrogate` at 100%, Skylos strict mode, the nose
duplication gate with `top = 0`, and Hecate.

### Headroom

Line counts with #405 applied: `adapters/generation_runs.py` 397,
`generation_run_ports.py` 393, `storage/generation_runs.py` 387,
`launcher_claim.py` 384, `launcher_scheduling.py` 384, `launcher.py` 343,
`launcher_runtime_views.py` 310, `storage/generation_run_lease_reclamation.py`
289. New behaviour must live in new modules. In particular, put the in-memory
`renew_lease` in `adapters/generation_run_claim_store.py` (98 lines) so that
`adapters/generation_runs.py` does not change.

### Budget survey

| Plan  | Budget                | Outcome                                             |
| ----- | --------------------- | --------------------------------------------------- |
| 2-6-1 | 18 files, 1,400 lines | Within; property test trimmed at 400 lines.         |
| 2-6-2 | 32 files, 2,200 lines | Raised once to match the enumerated file count.     |
| 2-2-7 | 50 files, 3,200 lines | Split trigger passed and recorded; a module split.  |
| 4-4-1 | 65 files, 3,500 lines | Exceeded: 126 files, about 13,800 lines (its D17).  |

_Table 1: Size budgets and outcomes of comparable ExecPlans._

Two causes recur. Tests outweigh production code by two or three to one, and
the 400-line limit turns additions into splits. The 4-4-1 overrun was mostly
review-driven ownership and cancellation work in the launcher, which is the
area `EP-M1` enters. The bottom-up estimate here is about 1,500 lines of
production code and 3,200 of tests. `EP-M1` carries 50% contingency for that
history, and the other milestones 25%.

### Documentation and skills to consult

- `docs/episodic-podcast-generation-system-design.md`: the orchestrator,
  hexagonal rules, and the source-to-script slice.
- `docs/episodic-tui-api-design.md`: run, event, and checkpoint contracts.
- `docs/developers-guide.md`: "Manual recovery of expired generation-run
  leases" and "Reclaiming expired leases through the port".
- ADR-0017, ADR-0024, ADR-0027, ADR-0031, and ADR-0029 from #405.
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
milestone needs), `vidai-mock`, `skylos`, `codegraph-mcp`, `arch-decision-records`,
`commit-message`, and `pr-creation`.

### Prior art

River's Rescuer marks jobs stuck after a configured duration (by default one
hour plus any explicit job timeout) and warns that a job still running past it
may be executed alongside its replacement. That is the failure D3 avoids.
Oban's Lifeline plugin takes the same threshold approach. Celery's
documentation requires a single beat scheduler. Kubernetes documents that a
CronJob does not prevent duplicate or missed Jobs entirely and asks for
idempotent Jobs. PostgreSQL documents that, under Read Committed,
`SELECT FOR UPDATE` waits for a concurrent updater and then re-evaluates the
`WHERE` clause on the updated row. Kleppmann's argument on distributed locks is
the reason expiry is never trusted without a fence at the resource.

Sources:
<https://riverqueue.com/docs/maintenance-services>,
<https://hexdocs.pm/oban/2.9.1/lifeline.html>,
<https://docs.celeryq.dev/en/stable/userguide/periodic-tasks.html>,
<https://kubernetes.io/docs/concepts/workloads/controllers/cron-jobs/>,
<https://www.postgresql.org/docs/current/transaction-iso.html>, and
<https://martin.kleppmann.com/2016/02/08/how-to-do-distributed-locking.html>.

## Conformance basis

There is no Terms of Reference for this item. Upstream artefacts, at revision
`0ef7e046` unless noted:

- `docs/roadmap.md`, item `2.6.5`.
- `docs/episodic-podcast-generation-system-design.md`, "Hexagonal architecture
  enforcement", which names scheduler entry points as inbound adapters, and
  "Source-to-script vertical slice".
- ADR-0017, which defers automatic recovery; ADR-0024, which defers scheduling
  to this item; ADR-0027; and ADR-0031.
- ADR-0029 at `7c438ae7`, whose negative consequences record that no lease
  renewal happens at `evaluate`.

Requirements derived from them:

- `REQ-schedule`: expired leases are reclaimed on a timer, without an operator.
- `REQ-once`: each expired run is failed at most once, with exactly one event.
- `REQ-stuck`: a run that is stuck, rather than expired, is detected.
- `REQ-owner`: resulting failures have a named operational owner.
- `REQ-hex`: policy, ports, and adapters stay separate.

Gaps:

- `GAP-no-renewal`: a healthy run can outlive its lease.
- `GAP-no-timer`: nothing calls `fail_expired_leases`.
- `GAP-blocked-sweep`: one locked or unreadable row blocks or aborts a batch.
- `GAP-pending`: unclaimed runs are invisible.
- `GAP-no-owner`: nobody is responsible for reclaimed or stuck runs.

Trace:

```plaintext
GAP-no-renewal    -> D1,D3     -> EP-M1 -> INV-ACCURATE, INV-FENCE, INV-QUIET
REQ-once          -> D4,D5     -> EP-M2 -> INV-ONCE
GAP-blocked-sweep -> D4,D9     -> EP-M2 -> INV-ISOLATE
REQ-stuck         -> D6,D7,D8  -> EP-M3 -> INV-TOTAL, INV-READONLY
GAP-pending       -> D6        -> EP-M3 -> scenario "a lost pending run"
REQ-schedule      -> D2,D11    -> EP-M4, EP-M5 -> end-to-end command test
GAP-no-timer      -> D2        -> EP-M5 -> Helm contract tests
REQ-owner         -> D10       -> EP-M5 -> Helm refusal test
REQ-hex           -> D7        -> every milestone -> make check-architecture
```

## Verification plan

### Abstract model

A run is a tuple of status, optional lease expiry, optional claim token, a set
of open checkpoints, and an append-only event list. Time is a monotonically
non-decreasing instant. The transitions are claim, renew, succeed, fail, open
and resolve checkpoint, and sweep. Each transition is one transaction that
locks the run row, so for a single run any execution is equivalent to some
sequential order of its transitions. Sweeps act on many runs but affect each
one independently.

A sweep takes one instant `now`. Preconditions are a timezone-aware `now`, a
positive batch size, and a positive batch count; violations raise `ValueError`
before any query. A missing or mistyped setting fails the command with status 2.

### Invariants and lemmas

- `INV-ONCE` (`REQ-once`): over any interleaving of sweeps, claims, renewals,
  and worker writes, a run has at most one terminal transition and at most one
  `run.failed` event.
- `INV-FENCE` (`REQ-once`): once a run is terminal, no later claim, renewal,
  event, status, or script write for that run commits.
- `INV-ACCURATE` (`GAP-no-renewal`): under AXIOM-CLOCK and AXIOM-LOOP, a run
  whose keeper's renewals succeed is never reclaimed.
- `INV-MONO`: a successful renewal strictly increases `lease_expires_at`, and
  an already expired lease is never renewed.
- `INV-QUIET`: renewal changes no column but `lease_expires_at` and appends no
  event.
- `INV-REVIEW`: a run with an open checkpoint is never reclaimed.
- `INV-ISOLATE` (`GAP-blocked-sweep`): a locked or unreadable candidate does not
  prevent any other eligible candidate in the same batch from being reclaimed.
- `INV-TOTAL` (`REQ-stuck`): every non-terminal observation maps to exactly one
  of healthy, reclaimable, or stuck with one reason. Passing time never turns a
  stuck run healthy while its other facts are unchanged.
- `INV-READONLY`: observing changes no row.
- `L-DEADLINE`: the keeper's local deadline, expressed on the wall clock, is at
  least the safety margin before the durable expiry it last established.
- `L-BOUND`: a sweep issues at most `max_batches` reclamation transactions and
  one observation query.
- `L-INSTANT`: every timestamp one sweep writes equals that sweep's `now`.

### Axioms (trusted, not verified here)

- `AXIOM-PG`: PostgreSQL Read Committed re-evaluates the row predicate after a
  lock wait, and `SKIP LOCKED` skips locked rows. Source: PostgreSQL manual
  13.2. Boundary: the candidate query. Exercised by real-PostgreSQL tests.
- `AXIOM-PGLITE`: py-pglite serializes sessions, so it cannot exhibit
  contention.
- `AXIOM-CLOCK`: clocks of pods that claim, renew, and sweep differ by less
  than the safety margin (30 seconds).
- `AXIOM-LOOP`: the event loop is not blocked for longer than the safety
  margin. If false, only `INV-ACCURATE` is lost.
- `AXIOM-TIMEOUT`: `asyncio.Timeout.reschedule` cancels the enclosing task,
  converts only its own cancellation to `TimeoutError`, and leaves an external
  cancellation intact. Source: CPython documentation; probe A.
- `AXIOM-LANGGRAPH`: LangGraph propagates an external task cancellation as
  `CancelledError`, and reports a node's self-raised one as
  `NodeCancelledError`. Probe A, LangGraph 1.2.24.
- `AXIOM-CRON`: a CronJob may run a Job zero, one, or more times per tick.

### Methods per obligation

- Obligation: `INV-ONCE`, `INV-FENCE`, `INV-MONO`, `INV-REVIEW`, `L-INSTANT`.
  Method: property test over operation sequences, plus real-PostgreSQL
  concurrency tests. Rationale: sequences cover orderings; only a real server
  covers simultaneous lock holders. Domain: lists of up to 12 operations over
  three runs, drawn from claim, renew, advance time, open and resolve
  checkpoint, succeed, fail, sweep, and a repeated sweep. Artefacts:
  `tests/canonical_storage/test_generation_run_recovery_sequences.py` and
  `tests/canonical_storage/test_generation_run_recovery_concurrency.py`.
  Oracle: an independent dictionary model in the test. Evidence: both fail
  before `EP-M2` and pass after. Non-vacuity: `hypothesis.event` must show
  sequences that reclaim, refuse a late write, renew, and spare a reviewed run;
  an explicit example is pinned for each. Negative controls: remove the
  `running` predicate; remove the terminal guard; change the renewal predicate
  to allow an expired lease. Each must be rejected by a named assertion and
  then reverted.
- Obligation: `INV-ISOLATE`. Method: real-PostgreSQL test for the locked row;
  py-pglite test for the unreadable row, seeded by forcing one candidate's
  append to raise `IntegrityError`. Artefacts: the concurrency module above and
  `tests/canonical_storage/test_generation_run_lease_isolation.py`. Evidence:
  other candidates are failed and the victim is unchanged. Non-vacuity: the
  victim is the oldest candidate. Negative controls: drop `SKIP LOCKED` (the
  test must time out on the lock) and drop the savepoint. A third case raises
  `OperationalError` and must abort the batch, which proves that the isolation
  does not hide an outage.
- Obligation: `INV-ACCURATE`, `L-DEADLINE`. Method: unit tests of the keeper
  with a fake clock and recording port, a property over renewal outcomes, and a
  behavioural test with Vidai Mock. Domain: sequences of renewed, error, hang,
  and lost. Artefacts: `tests/test_generation_run_lease_keeper.py` and
  `tests/test_generation_run_lease_keeper_properties.py`. Evidence: work
  survives if and only if a renewal lands before each deadline. Non-vacuity:
  cases on both sides of the deadline by one tick. Negative controls: sample
  the clock after the request instead of before it; omit the margin.
- Obligation: `INV-QUIET`. Method: py-pglite test comparing every other column
  before and after renewal, and the event count. Artefact:
  `tests/canonical_storage/test_generation_run_lease_renewal.py`. Negative
  control: omit the explicit `updated_at` assignment.
- Obligation: `INV-TOTAL`. Method: Hypothesis over observations, policies, and
  instants, with a parameterized table for each boundary (one second below, at,
  and above each threshold). Artefact: `tests/test_generation_run_liveness.py`.
  Oracle: a hand-written decision table, not the function's own branches.
  Non-vacuity: `event` per reason; a run that lacks any reason fails the test
  through `hypothesis.find` witnesses. Negative control: swap two precedence
  rules.
- Obligation: `INV-READONLY`, `L-BOUND`. Method: unit test with a recording
  unit of work, and a SQL test asserting equal table digests before and after
  observation. Artefacts: `tests/test_generation_run_recovery_service.py` and
  `tests/canonical_storage/test_generation_run_liveness_reader.py`.

### Formal verification decision

No model checker or prover is used. Per-run behaviour reduces to a small
sequential machine because every transition holds the row lock, so generated
sequences plus a few real lock interleavings cover the risk. A TLA+ model would
restate `AXIOM-PG` and leave the Python and SQL unverified. CrossHair is not
extended to the liveness policy, whose datetime arithmetic it handles poorly.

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
    Given a run that was reclaimed while its worker was paused
    When that worker's inference response arrives
    Then the run remains failed
    And no script is persisted for the episode

  Scenario: A slow but healthy run is not reclaimed
    Given an inference response that takes longer than one lease
    When the recovery sweep runs throughout the generation
    Then the run succeeds
    And the recovery report counts no reclaimed runs

  Scenario: A lost pending run is reported and left alone
    Given a pending run older than the pending threshold
    When the recovery sweep runs
    Then the report names it as "pending_unclaimed"
    And the run is still pending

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

Trace: scenarios 1 and 2 to `REQ-once` (`EP-M5`), 3 to `GAP-no-renewal`
(`EP-M1`, completed in `EP-M5`), 4 to `GAP-pending`, 5 to the review guard, and
6 to D6.

## Plan of work

### `EP-M0` prerequisite gate and probes

Confirm that #405 is merged and rebase this branch onto `main`. Verify by name
that these exist: `GenerationRunStatusUpdate.claim_token`,
`require_terminal_claim`, `RunClaim.token`, `_LauncherRunSession`, and
`tests/canonical_storage/_postgres_claim_race_support.py`. Then answer three
questions with scratch code under `/tmp`, deleted afterwards:

1. Does probe A still hold through the real content graph, including the node
   check on `asyncio.current_task().cancelling()`?
2. Does `AsyncSession.begin_nested()` roll back one run under py-pglite without
   expiring state that the loop still needs?
3. Can a subprocess reach the py-pglite server once the test's own engine is
   disposed, and do femtologging records reach standard error before exit? If
   the first answer is no, the end-to-end process test runs only against
   `EPISODIC_TEST_POSTGRES_DSN`.

Go if (1) and (2) hold. If (1) fails, escalate: D3 needs another mechanism.

### `EP-M1` leases are renewed and bound the work they cover

Discharges `GAP-no-renewal`. Red: write the keeper unit tests, the renewal SQL
tests, and the port contract additions, marked
`@pytest.mark.xfail(strict=True)`.

Add `LeaseRenewal` and `GenerationRunLeaseRenewalPort` to
`episodic/canonical/generation_run_lease_ports.py` and compose the port into
`GenerationRunPort`. Implement it as a mixin in the new
`episodic/canonical/storage/generation_run_lease_renewal.py`: one `UPDATE` that
requires the run's identifier, `running` status, the same claim token, an
expiry later than `renewed_at`, and an expiry earlier than the new one. It
assigns `updated_at` to itself so that `onupdate` does not fire, and returns
whether one row changed. Delegate from `SqlAlchemyGenerationRunPortAdapter`.
The in-memory version goes in `adapters/generation_run_claim_store.py` and
checks status and token only.

Add `episodic/generation/launcher_lease.py` with `LeaseSettings` and
`LeaseKeeper`. The keeper is an asynchronous context manager. On entry it opens
`asyncio.timeout_at` at the entry instant plus the lease less the margin and
starts one renewal task. Each interval the task does nothing if
`claim.token is None`; otherwise it samples the loop clock, issues the renewal
in its own unit of work under a per-attempt timeout, and on success reschedules
the scope to the sampled instant plus the lease less the margin. A refused
renewal reschedules the scope to now. Errors are counted and retried, so a long
outage simply lets the deadline arrive. On exit the task is cancelled and
awaited with a bound. If, and only if, `scope.expired()`, the resulting
`TimeoutError` becomes `GenerationLeaseLostError`.

Because the deadline is measured from before the claim is requested, a claim
that itself blocks for most of a lease can end in a spurious stop. That is
accepted: it is safe, and such a claim is already pathological.

Wrap the graph run in `_execute_run` with the keeper, inside the existing
handlers for cancellation and failure. Add `GenerationLeaseLostError` to
`classify_failure` as `launcher.lease_lost`. Replace the launcher's
`lease_seconds` field with `lease: LeaseSettings`, updating every caller in the
same commit. Record `generation_run_lease_renewals_total` with outcome
`renewed`, `lost`, or `error`.

Green, then refactor. Run the gates. This milestone changes no scheduling, and
is safe to deploy alone.

### `EP-M2` reclamation is safe to run unattended

Discharges `REQ-once` and `GAP-blocked-sweep`. In
`generation_run_lease_reclamation.py`, add `skip_locked=True`, run each
`_fail_run` in a savepoint, and replace the message with "Generation lease
expired before the run finished." The category is unchanged. Treat
`IntegrityError`, `DataError`, `ValueError`, and the errors in
`episodic.canonical.generation_run_errors` as faults of that run: log
`sql_generation_run_store.reclaim_run_failed` with the run identifier and error
type, and continue. Let every other error propagate. Rewrite the docstring that
explains the absence of `SKIP LOCKED`, and update the port notes: a short batch
can now also mean a locked or unreadable candidate.

Red tests are the sequence property, the isolation tests, and the concurrency
tests listed above. Run the concurrency module against PostgreSQL 17 (see
`Concrete steps`) and record the transcript, because CI skips it.

### `EP-M3` every non-terminal run has a liveness verdict

Discharges `REQ-stuck` and `GAP-pending`. Add
`episodic/canonical/generation_run_liveness.py`, a pure module, and
`episodic/canonical/generation_run_liveness_ports.py`. Table 2 gives the rule;
the first matching row wins.

| Order | Condition                                                  | Verdict                    | Default    |
| ----- | ---------------------------------------------------------- | -------------------------- | ---------- |
| 1     | `pending`, created at least this long ago                  | stuck: `pending_unclaimed` | 2 hours    |
| 2     | `pending`                                                  | healthy                    |            |
| 3     | open checkpoint or `paused`, at least this long            | stuck: `review_overdue`    | 72 hours   |
| 4     | open checkpoint or `paused`                                | healthy                    |            |
| 5     | `running`, no lease, started at least this long ago        | stuck: `running_unleased`  | 15 minutes |
| 6     | `running`, no lease                                        | healthy                    |            |
| 7     | lease expired at least this long ago                       | stuck: `lease_unreclaimed` | 15 minutes |
| 8     | lease expired                                              | reclaimable                |            |
| 9     | lease live, no event for at least this long                | stuck: `no_progress`       | 1 hour     |
| 10    | lease live                                                 | healthy                    |            |

_Table 2: Liveness rule. "At least" is inclusive at the boundary._

`pending_unclaimed` defaults to two hours because four concurrent runs of up to
half an hour each can legitimately hold sixteen waiting runs for that long.
`no_progress` must exceed the longest provider call plus retries. Terminal
observations raise `ValueError`.

Implement the reader in
`episodic/canonical/storage/generation_run_liveness.py` over a session factory.
It selects non-terminal runs by `(created_at, id)`, with correlated scalar
subqueries for the latest event's `created_at` (by descending `seq`) and the
oldest open checkpoint, limited to one more than the bound so that truncation
is detectable. It runs in a read-only transaction. Add an `EXPLAIN` assertion
in the real-PostgreSQL tier that no sequential scan of `generation_events`
occurs.

Register every new module in its Hecate group. Extend
`tests/test_architecture_hecate_config.py` so that a missing registration fails.

### `EP-M4` one command performs one recovery sweep

Discharges the application half of `REQ-schedule`. Add
`episodic/generation/run_recovery.py` with `RunRecoveryService.sweep()`. It
samples one instant, and unless observing only it calls `fail_expired_leases`
in a fresh unit of work per batch, commits, and then records
`generation_run_terminal_total` for each reclaimed run. It stops when a batch
is short or `max_batches` is reached. It then observes, classifies, records
metrics, logs a warning per non-zero reason, and returns a report.

Gauges are emitted for every reason, including zeros, so that an alert clears.
Metrics are recorded after commit: a crash in between loses a metric and never
double-counts, and the event log stays authoritative.

Extract `_normalize_database_urls` and its helpers from `episodic/api/runtime.py`
to `episodic/canonical/storage/database_url.py` in a separate refactoring
commit first, so the two composition roots share it.

Add `episodic/maintenance/__init__.py` and
`episodic/maintenance/run_recovery.py`, a composition root built with Cyclopts,
and the console script `episodic-run-recovery`. It reads `DATABASE_URL`,
`EPISODIC_LOG_LEVEL`, and `GENERATION_RUN_RECOVERY_OWNER`, accepts
`--observe-only`, `--batch-size`, `--max-batches`, and the five thresholds,
bounds the whole sweep with `asyncio.timeout(100)`, prints one JSON line, and
exits. Status 0 means the sweep completed, 1 that it failed, and 2 that it was
misconfigured. It must not require any provider or authorization secret.

Snapshot the report JSON with Syrupy for an empty, a reclaiming, an
observe-only, a fully stuck, and a truncated sweep.

### `EP-M5` the sweep is scheduled and owned

Discharges `GAP-no-timer` and `REQ-owner`. Add
`charts/episodic/templates/run-recovery-cronjob.yaml`, values, and schema under
`runRecovery`. The CronJob uses `concurrencyPolicy: Forbid`,
`startingDeadlineSeconds: 120`, `activeDeadlineSeconds: 120`,
`backoffLimit: 0` (the next tick is the retry), `restartPolicy: Never`, one
retained success, and three retained failures. It mounts only `DATABASE_URL`
from the Secret. Its pod carries
`app.kubernetes.io/name: <chart>-run-recovery`, not the API selector labels.
`runRecovery.enabled` defaults to `false`; `operationalOwner` is rendered
through `required` into a label and into `GENERATION_RUN_RECOVERY_OWNER`.
Enable it in `values.local.yaml` with owner `local-preview`, and update the
exact-kind assertion in `tests/test_helm_chart_contract.py`.

Write the behavioural feature and the end-to-end process test. The latter seeds
an orphaned run, runs the installed `episodic-run-recovery` in a subprocess,
and reads the result through `GET /v1/generation-runs/{run_id}` and its events.

### `EP-M6` documentation and delivery closure

- Add ADR-0033 (take the next free number at the time), "Generation-run lease
  renewal and recovery sweep", recording D2 to D6, D9, and D10. Index it in
  `docs/contents.md` and reference it from the system design document. Add
  "Amended by" banners to ADR-0017 and ADR-0024, and correct the consequence in
  ADR-0029 that says no renewal happens at `evaluate`.
- System design: replace the sentence that lease fields "support manual
  recovery until Celery assumes the launcher port".
- `docs/episodic-tui-api-design.md`: add the renewal and liveness ports to the
  class diagram, and regenerate the prose around it.
- `docs/developers-guide.md`: rewrite the two lease-recovery sections. Document
  the keeper, the sweep, the liveness table, the metrics, the alert conditions,
  and a runbook entry for each stuck reason. Keep the manual SQL for pending
  runs and for emergencies.
- `docs/users-guide.md`: describe the two failure categories, the time within
  which an abandoned run fails, that a failed run keeps its idempotency key so
  a new attempt needs a new key, and that a run may remain pending until an
  operator acts.
- `docs/infrastructure-design.md`: the CronJob, its owner, and alert routing as
  an open item. `charts/episodic/README.md`: the new values and roll-out order.
- `docs/repository-layout.md` and
  `docs/testing-sqlalchemy-with-pytest-and-py-pglite.md`.
- Mark `2.6.5` done in `docs/roadmap.md` with a one-line completion note.

Find stale claims with the following, ignoring `docs/execplans`:

```bash
grep -rniE "no automatic reaper|nothing (schedules|renews)|failed manually" docs
```

## Milestones and plateaus

- `EP-M0`. Outcome: go or no-go. Recovery: delete scratch files. Remaining: all.
- `EP-M1`. Outcome: leases mean something. Evidence: keeper and renewal tests.
  Conformance: composite port gains exactly one method; no HTTP, schema, or
  trust-boundary change; ADR-0029 constraint discharged. Recovery: revert; old
  leases simply expire unread. Remaining: no schedule. Compatibility: none; a
  pre-1.0 internal interface changes with all its callers.
- `EP-M2`. Outcome: reclamation tolerates contention and bad rows. Evidence:
  sequence, isolation, and concurrency tests. Conformance: review guard intact;
  2.6.2 decision on `SKIP LOCKED` superseded by D4 and recorded. Recovery:
  revert. Remaining: no schedule, no detection. Compatibility: the changed
  message affects only new rows; nothing parses it.
- `EP-M3`. Outcome: every open run can be classified. Evidence: liveness
  property and reader tests. Conformance: new port is domain-owned; modules
  registered with Hecate. Recovery: revert; nothing depends on it yet.
  Remaining: no caller.
- `EP-M4`. Outcome: an operator can sweep by hand. Evidence: snapshots and
  command tests. Conformance: CLI boundary untouched; new composition root
  added to Hecate's prefixes only. Recovery: revert. Remaining: no schedule.
- `EP-M5`. Outcome: the item's behaviour is delivered. Evidence: features, end
  to end, Helm contracts. Conformance: least-privilege Secret exposure; chart
  off by default. Recovery: set `runRecovery.enabled=false`. Remaining: docs.
- `EP-M6`. Outcome: documents match the system. Evidence: documentation gates.

At each boundary, run the conformance questions in `Conformance basis` and
record the answers in `Progress`.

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

Focused commands by milestone, each expected to fail before implementation
(strict `xfail` first, then a genuine failure when the marker is removed) and
to pass after it:

```bash
uv run pytest tests/test_generation_run_lease_keeper.py \
  tests/canonical_storage/test_generation_run_lease_renewal.py      # EP-M1
uv run pytest tests/canonical_storage/test_generation_run_recovery_sequences.py \
  tests/canonical_storage/test_generation_run_lease_isolation.py    # EP-M2
uv run pytest tests/test_generation_run_liveness.py \
  tests/canonical_storage/test_generation_run_liveness_reader.py    # EP-M3
uv run pytest tests/test_generation_run_recovery_service.py \
  tests/test_run_recovery_command.py                                # EP-M4
uv run pytest tests/steps/test_generation_run_recovery_steps.py \
  tests/test_helm_chart_contract.py                                 # EP-M5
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
the affected suite alone before treating one as a regression. The CI coverage
step is known to fail on every branch while parsing `coverage.xml`.

## Validation and acceptance

Acceptance is behaviour:

1. Start the API against PostgreSQL with Vidai Mock at high latency, create a
   run, and kill the API process with `SIGKILL`. After five minutes run
   `episodic-run-recovery`. The report shows `"reclaimed": 1`. After restarting
   the API, the run reads `failed` with `launcher.lease_expired` and its event
   log ends with a single `run.failed`. Running the command again reports
   `"reclaimed": 0` and changes nothing.
2. With a lease of two seconds and a provider latency of six, sweep once a
   second. The run succeeds and no sweep reclaims it.
3. `helm template charts/episodic --set runRecovery.enabled=true` fails and
   names `operationalOwner`. Supplying it renders one `CronJob`.
4. `DATABASE_URL= episodic-run-recovery` exits 2 and names the setting without
   printing a credential.

Done means: `make check-fmt`, `make typecheck`, `make lint`, `make test`,
`make markdownlint`, and `make nixie` pass; every obligation is discharged with
its negative control recorded; the concurrency transcript against PostgreSQL 17
is recorded; and the roadmap entry is marked done.

## Idempotence and recovery

Every step may be repeated. The sweep is idempotent by `INV-ONCE`. To stop
recovery at once, set `runRecovery.enabled=false` or run
`kubectl patch cronjob <name> -p '{"spec":{"suspend":true}}'`. A reclaimed run
cannot be revived; the client starts a new one. Roll out in this order: deploy
the renewing API to every pod; enable the CronJob with `observeOnly: true`;
review a day of reports; set `observeOnly: false`.

## Artefacts and notes

Planning probes, run on 2026-11-25. The scratch code is not retained.

Probe A, `asyncio.Timeout.reschedule` through LangGraph 1.2.24, CPython 3.14:

```plaintext
-- lease refused while a node awaits
node sees CancelledError; cancelling()= 1
TimeoutError expired= True cancelling after= 0
-- deadline passes after one renewal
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
renewal after reclaim rowcount: [0]
sweep during uncommitted renewal of 2: [3]
sweep after renewal of 2: [3, 4, 5]
sweep while checkpoint insert on 3 is in flight: [4, 5]
sweep after checkpoint on 3 commits: [4, 5]
```

The last pair matters: an uncommitted checkpoint insert holds a key-share lock
on its parent run, so the sweep skips that run rather than racing the reviewer.

## Interfaces and dependencies

No dependency is added. In
`episodic/canonical/generation_run_lease_ports.py` (group `domain_ports`):

```python
@dc.dataclass(frozen=True, slots=True)
class LeaseRenewal:
    """Extend a held lease, proving the claim that holds it."""

    claim_token: uuid.UUID
    renewed_at: dt.datetime
    lease_expires_at: dt.datetime


class GenerationRunLeaseRenewalPort(typ.Protocol):
    async def renew_lease(
        self, run_id: uuid.UUID, renewal: LeaseRenewal
    ) -> bool: ...
```

`renew_lease` returns `False` for an absent, terminal, unclaimed, foreign, or
expired run; it does not raise for any of them.

In `episodic/canonical/generation_run_liveness.py` (group `domain_ports`):

```python
class StuckReason(enum.StrEnum):
    PENDING_UNCLAIMED = "pending_unclaimed"
    REVIEW_OVERDUE = "review_overdue"
    RUNNING_UNLEASED = "running_unleased"
    LEASE_UNRECLAIMED = "lease_unreclaimed"
    NO_PROGRESS = "no_progress"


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
`started_at`, `lease_expires_at`, `last_event_at`, and
`oldest_open_checkpoint_at`. `RunLiveness` holds a state, an optional reason,
and the instant the condition began. `StuckRunPolicy` holds five positive
`timedelta` thresholds.

In `episodic/canonical/generation_run_liveness_ports.py`:

```python
class GenerationRunLivenessPort(typ.Protocol):
    async def observe_non_terminal_runs(
        self, *, limit: int
    ) -> RunObservationPage: ...
```

In `episodic/generation/launcher_lease.py` (group `application`):

```python
@dc.dataclass(frozen=True, slots=True)
class LeaseSettings:
    lease_seconds: float = 300.0
    renewal_interval_seconds: float = 60.0
    safety_margin_seconds: float = 30.0


class GenerationLeaseLostError(RuntimeError): ...


class LeaseKeeper:
    def hold(
        self, run_id: uuid.UUID, claim: RunClaim
    ) -> contextlib.AbstractAsyncContextManager[None]: ...
```

`LeaseSettings` requires a positive interval, a non-negative margin, and
`2 * interval + margin <= lease`, so that one failed renewal is survivable.

In `episodic/generation/run_recovery.py` (group `application`):

```python
class RunRecoveryService:
    async def sweep(self) -> RecoveryReport: ...
```

`episodic/maintenance/run_recovery.py` joins the `composition_root` group.

Reuse `Clock` from `episodic/runtime_providers.py`, `ValueMetricsPort`,
`TracerPort`, and `MonotonicClockPort` from `episodic/observability`, `log_event`
from `episodic/logging`, and the Cyclopts conventions in `episodic/cli`.

Reuse policy: `LeaseKeeper` belongs to launcher implementations; a future Celery
launcher must use it rather than renew by hand. `classify_run_liveness` is the
only definition of stuck; no query, dashboard, or endpoint may restate it.
`RunRecoveryService` is the only production caller of `fail_expired_leases`.

Metrics: `generation_run_lease_renewals_total{outcome}`,
`generation_run_recovery_sweeps_total{outcome,mode}`,
`generation_run_recovery_sweep_latency_ms{mode}`,
`generation_run_recovery_reclaimed`, `generation_run_stuck{reason}`, and
`generation_run_stuck_oldest_age_seconds{reason}`. No label carries a run
identifier.

Alert conditions owed to the owner: no completed sweep for 20 minutes; any
failed sweep twice in succession; any non-zero stuck reason for 30 minutes;
more than three reclaimed runs in an hour; any `lost` renewal.

## Revision note

- 2026-11-25: initial draft, from Wyvern reconnaissance, Firecrawl research,
  and two feasibility probes.
