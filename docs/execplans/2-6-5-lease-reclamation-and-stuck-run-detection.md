# Schedule generation-run lease reclamation and stuck-run detection (2.6.5)

This ExecPlan (execution plan) is a living document. The sections `Constraints`,
`Tolerances`, `Risks`, `Progress`, `Surprises & discoveries`, `Decision log`,
`Outcomes & retrospective`, `Conformance basis`, and `Verification plan` must
be kept up to date as work proceeds.

Status: COMPLETE (2026-12-20: all milestones delivered; documentation closure
and delivery gates are recorded below).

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

- Every run executes under a deadline that is shorter than its lease. The
  provider adapter reads that deadline itself and refuses to start a request
  that could not finish before it. So an expired lease means that no correctly
  functioning worker still holds the run, and even a worker that ignores
  cancellation cannot begin new paid work.
- A run that ends after its provider call returned keeps the cost of that
  call, whether the run then succeeds, fails, times out, is cancelled, or is
  reclaimed, except for the accepted storage-failure limit recorded below: if
  preservation and spool saves both keep failing until the hold lapses, and
  re-arms stop refreshing it, recovery may reclaim the run without its draft
  cost, whether the process then exits or stays alive.
- A scheduled _recovery sweep_ fails every run whose lease has expired. Each
  such run receives exactly one `run.failed` event and one terminal transition,
  however many sweeps overlap, crash, or repeat.
- The same sweep examines every non-terminal run, not a first page of them,
  and reports each one that is stuck but not reclaimable under one of three
  named reasons. It never alters those runs.
- One rule decides which runs are reclaimable. The report and the SQL that
  acts on it are tested against each other.
- The sweep publishes what it found as _operational findings_ through a
  provider-neutral alerting port, and marks each run of the schedule with a
  heartbeat. Sentry is the provisional first provider. A failure to deliver an
  alert never undoes or prevents a reclamation.
- Each deployment that enables the sweep must name the operational owner. To
  let the sweep change anything, it must also record the date on which that
  owner acknowledged a test alert.
- The owner has one audited remedy for the commonest stuck state: a command
  that fails a single abandoned pending run.
- An operator can stop a sweep that is already running, and a sweep that finds
  implausibly many expired leases refuses to act.

A client polling `GET /v1/generation-runs/{run_id}` for a run whose worker was
killed now observes `status: failed` with
`error_category: launcher.lease_expired`, typically within twenty minutes of
the claim: fifteen for the lease and up to five for the schedule. An operator
can run `episodic-run-recovery sweep --observe-only` at any time and read a
one-line JSON report of what is stuck and why.

Three limits are deliberate. A reclaimed run is failed, not retried; the client
starts a new one. A run that was never claimed stays `pending` and is reported,
not failed, until the owner acts. And a provider may go on generating, and
charging, after this system has closed the connection: no client can prevent
that, so the plan bounds it and counts it instead of claiming to stop it.

Existing behaviour is preserved except where stated. The stored failure message
changes from "Generation lease expired; failed manually." to a statement that
is true of an automatic failure. One new failure category,
`launcher.execution_timeout`, appears when a worker stops its own run or
declines a provider request that cannot fit. Start-up now rejects a
configuration whose provider timeout cannot fit inside the lease. Failures and
cancellations after a draft now write cost-ledger entries that were previously
omitted.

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
- **No new dependency.** Celery beat, APScheduler, `pg_cron`, and `sentry-sdk`
  are excluded. The Sentry adapter uses `httpx`, already a dependency (D17).
- **Observability contracts.** `MetricsPort`, `ValueMetricsPort`, `TracerPort`,
  the span attribute allow-list, and the logging port in `episodic/logging.py`
  keep their signatures and semantics. Alerting is a new, separate port; it is
  not a metrics sink, a log handler, or a span exporter, and none of those
  feeds it.
- **Alerting never gates recovery.** No reclamation, observation, or report
  depends on an alert or heartbeat being delivered.
- **Public HTTP surface.** No route, field, or status code changes. Lease
  fields stay out of the serialized run.
- **Out of scope.** Lease renewal; retrying or reassigning a reclaimed run;
  relaunching pending runs at start-up; checkpoint expiry (2.6.6); the general
  real-PostgreSQL test tier (2.6.7); provisioning a Sentry project, its alert
  rules, or its integrations; alerting from the API process; recording usage
  for evaluator calls, which no production evaluator yet makes; and the cluster
  alerts of roadmap items 6.3.2 and 6.3.4, which this plan specifies but does
  not build.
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

- **Files:** more than 95 non-ExecPlan files.
- **Code:** more than 8,800 net lines in total, or more than these by
  milestone: `EP-M1` 1,900; `EP-M2` 1,000; `EP-M3` 3,000; `EP-M4` 1,600;
  `EP-M5` 1,100.
- **Configuration:** more than 350 net lines.
- **Documentation:** more than 1,100 net lines.
- **Interface:** any change to a port, or any new public symbol, beyond those
  in `Interfaces and dependencies`.
- **Dependencies:** any new package or version change.
- **Architecture:** any widened Hecate `allowed` list or reordered group.
- **Persistence:** any need for a migration.
- **Performance:** the observation query takes a sequential scan of
  `generation_events` on PostgreSQL 17 with seeded, analysed tables, or the
  sweep exceeds five seconds with 1,000 non-terminal and 100,000 terminal runs.
  No index serves "non-terminal runs in key order" today; if one is needed,
  that is the persistence trigger above.
- **Cost wiring:** recording a reclaimed run's cost needs configuration beyond
  what `_cost_recorder` in `episodic/api/runtime.py` already reads. Fall back
  to reporting the count of unledgered drafts and escalate.
- **Provider protocol:** the Sentry envelope or check-in endpoint differs from
  the description in `Artefacts and notes` when `EP-M0` checks it.
- **Iterations:** a milestone's gates still fail after three focused attempts.
- **Ambiguity:** an unsettled choice would change observable behaviour.

The basis for these numbers is in `Context and orientation`. The approved
delivery shape was three stacked pull requests: `EP-M0` to `EP-M2` (leases that
mean something, costs that survive failure, and safe reclamation); `EP-M3` and
`EP-M4` (detection, command, and alerting); then `EP-M5` and `EP-M6` (schedule,
ownership, and documents). For PR #480 the user assigned the completed ExecPlan
as one reviewed pull request across `e35f94f7`; this disposition is recorded in
the assessment repair note, and the rollout order below still requires
deploying the deadline-bearing release before enabling the CronJob.

## Risks

- Risk: the sweep is enabled while API pods without the execution deadline are
  still running. Severity: high. Likelihood: medium. Mitigation: the pull
  requests deploy in order; the chart defaults to disabled and to observe-only;
  the runbook requires an observation period after the rollout completes.
- Risk: a provider keeps generating, and charging, after the client times out
  or disconnects. Severity: medium. Likelihood: high, and already true of every
  timeout today. Mitigation: none is possible at the client. D13 removes the
  one cause this plan would have added, a deadline that cuts a request short,
  by never starting a request that cannot finish. What remains is counted by
  the adapter's existing outcome telemetry and stated in the users' guide. See
  `AXIOM-PROVIDER`.
- Risk: cancellation at the deadline is slow or swallowed. A design-review
  probe showed a database call against a paused server taking eleven seconds to
  unwind, and the evaluator wrapper turns some cancellations into verdicts.
  Severity: medium. Likelihood: low. Mitigation: the deadline check inside the
  adapter does not depend on cancellation; the 60-second margin absorbs the
  unwinding; beyond that, the row lock, terminal guard, and claim token refuse
  the late write. Only the worker's effort is lost, never correctness.
- Risk: clocks differ between the API pod and the database. Severity: medium.
  Likelihood: low. Mitigation: the sweep decides on the database's clock alone,
  which removes its own pod from the question; the margin covers the API pod.
  The sweep reports its own offset as a finding, a proxy for node clock health.
  See `AXIOM-CLOCK`.
- Risk: one unreadable candidate row aborts every batch that selects it.
  Severity: medium. Likelihood: low. Mitigation: accepted; the Job fails
  visibly, observation still runs first, and the backlog is a finding. See D9.
- Risk: a named owner is never reached. Naming somebody does not route an
  alert to them, and the route from the provider to a person lives in the
  provider's configuration, which this repository cannot see. Severity: high.
  Likelihood: medium. Mitigation: D16 to D18. Findings and a heartbeat reach
  the provider; a test alert must be acknowledged, and the date recorded,
  before the chart will render a sweep that changes anything; and the plan
  lists the alerts that must be evaluated outside the provider. `REQ-owner` is
  discharged as far as the provider's acceptance of an event and no further.
- Risk: the alert provider is down, over quota, or misconfigured, and says
  nothing. Severity: high. Likelihood: medium. Sentry drops events over quota,
  deactivates unfunded monitors at a billing boundary, and suppresses
  missed-check-in issues during its own incidents. Mitigation: the sweep's exit
  status turns non-zero when delivery fails, so the Job fails on a channel that
  does not pass through the provider; the cluster alerts in
  `Independent infrastructure alerts` are stated as still owed.
- Risk: alert delivery delays or breaks the sweep. Severity: high. Likelihood:
  low. Mitigation: `INV-ALERT-ISOLATED`. Alerts are sent after every
  reclamation has committed, inside their own time budget, and the adapter
  returns a receipt instead of raising.
- Risk: an alert payload carries something it should not to a third party.
  Severity: high. Likelihood: low. Mitigation: `INV-ALERT-CLOSED`. A finding
  has no free-text field fed by data, and the adapter builds its payload from
  an allow-list. Using `httpx` directly means nothing is collected implicitly.
- Risk: the handwritten Sentry client drifts from the protocol. Severity:
  medium. Likelihood: low. Mitigation: two documented endpoints, a narrow
  payload, an `EP-M0` check against the published specification, and the
  `alert-test` command, which exercises the real service at every rollout.
- Risk: state findings repeat every five minutes and use provider quota, or
  train the owner to ignore them. Severity: medium. Likelihood: medium.
  Mitigation: one issue per identity through a fixed fingerprint; severities
  and throttling are set in the runbook; the catalogue is short.
- Risk: the mass-expiry guard refuses a legitimate backlog after a long
  outage. Severity: low. Likelihood: low. Mitigation: the refusal is a critical
  finding with a runbook entry, and the owner raises the limit by hand for one
  run.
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
- [x] (2026-12-18) Rebased onto `main` at `e35f94f7`. The user accepted D2,
  D3, and D10, raised six concerns, and asked for a provider-neutral alerting
  port with Sentry first. Reconnaissance and Firecrawl research repeated for
  cost recording, cancellation, eligibility, observability contracts, Sentry,
  and Kubernetes; plan revised (see `Revision note`).
- [x] (2026-12-18) Plan approved by the user.
- [x] (2026-12-18) `EP-M0` feasibility probes: all five hold; transcripts under
  `Artefacts and notes`.
- [x] (2026-12-19) `EP-M1` a lease bounds the work it covers, and costs survive
  failure. Delivered in three commits: outer deadline, provider start refusal,
  and draft cost retention with scenarios 3 to 5.
- [x] (2026-12-19) `EP-M2` reclamation is safe to run unattended. Reclamation
  skips locked candidates, uses the new lease-expiry message, and logs after
  failing; the sequence property, compiled-SQL assertion, and PostgreSQL 17
  concurrency transcript are recorded.
- [x] (2026-12-19) `EP-M3` one command sweeps, reports, and remedies. The
  liveness policy, SQL observation reader, recovery service, cost-on-reclaim,
  report snapshots, maintenance CLI, and pending-run remedy are implemented;
  negative controls and the PostgreSQL 17 `SIGTERM` transcript are under
  `Artefacts and notes`. Conformance check: the assigned requirements and gaps
  (`REQ-stuck`, `GAP-pending`, `GAP-hidden`, `GAP-disagree`, and the
  reclamation half of `GAP-cost`) are satisfied; the implementation follows the
  approved design, with pricing-directory resolution extracted to an internal
  helper shared by both composition roots; no upstream assumption was
  falsified; no existing port, dependency, trust boundary, schema, or public
  HTTP surface changed except the backward-compatible optional `run_ids`
  allow-list added to `fail_expired_leases` during assessment repair, and the
  new domain liveness port is the one planned; trace links and acceptance
  evidence are current.
- [x] (2026-12-20) `EP-M4` findings and a heartbeat reach an alert provider. The
  provider-neutral alerting ports, structured-log and fan-out adapters, Sentry
  check-in and envelope adapter, finding catalogue and pure recovery mapping,
  bounded fourth sweep phase, `alert-test` subcommand, and settings are
  implemented; the focused suite, snapshot tests, and negative controls are
  recorded under `Artefacts and notes`. Conformance check: `REQ-alert` and the
  deliverable part of `GAP-unrouted` are satisfied; the approved design is
  followed, with the alert-test delivery module merged into
  `run_recovery_alerting.py` during lint clean-up so the duplication gate stays
  at zero; no upstream assumption was falsified; no existing metric, tracing,
  logging, or schema contract changed (empty diff of `episodic/observability`
  and `episodic/logging.py` against `8df0c85b`), `episodic.alerting.sentry` is
  the package's only `httpx` importer, `episodic.generation` imports only
  `episodic.alerting.ports`, the new modules are registered in Hecate, and
  trace links and acceptance evidence are current.
- [x] (2026-12-20) `EP-M5` the sweep is scheduled, owned, and stoppable.
  The Helm chart renders a disabled, observe-only-by-default recovery CronJob
  with required owner and alert-route acknowledgement annotations, least-
  privilege secret references, non-API selector labels, the scheduled command
  arguments, and only the volume mounts covering the configured pricing
  snapshot directory. The Helm contract tests cover default-off, local-preview
  exclusion, pod and container parity, schedules and resources, name
  truncation, pricing-volume selection, and every validation refusal; all 12
  behavioural scenarios and the installed-command end-to-end test pass, with
  evidence in `Artefacts and notes`. Conformance check: `REQ-schedule`,
  `GAP-no-timer`, `REQ-owner`, the deployment half of `GAP-unrouted`, and
  `GAP-running-job` are satisfied; the implementation follows the approved
  design; no upstream assumption was falsified; no existing port, dependency,
  trust boundary, schema, or public HTTP surface changed; the chart remains
  disabled and observe-only by default, and only `SENTRY_DSN` is exposed when
  Sentry is selected; recovery is the documented two-step stop procedure; trace
  links and acceptance evidence are current. Remaining: documentation updates,
  the route from alert provider to a person, and the independent infrastructure
  alerts.
- [x] (2026-12-20) `EP-M6` documentation and delivery closure. Added ADR-0040
  and ADR-0036 and amended ADR-0017, ADR-0024, ADR-0029, and ADR-0032. Updated
  `docs/contents.md`, the system and TUI API designs, the developers' and
  users' guides, the infrastructure design, repository layout, SQLAlchemy test
  guide, roadmap, and chart README. Conformance check: the documentation now
  matches D2 to D20; no requirement, gap, or planned interface is left
  undocumented; the Sentry qualification and owner route are recorded as
  deployment acts rather than code claims; historical ADR text is preserved
  under `Amendments`; documentation gates pass; remaining external actions are
  the provider route acknowledgement and the independent alerts tracked by
  roadmap items 6.3.2 and 6.3.4.
- [x] (2026-12-28) Assessment repair round for
  `EP480-66e08baf-20261220T091900Z`. (1) Provider admission now reserves
  `PROVIDER_START_HEADROOM_SECONDS` and rechecks at the send boundary after
  instrumentation; start-up validation enforces the same headroom-inclusive
  budget. (2) A collaborator `TimeoutError` in observation or reclamation
  becomes an `error` report with `sweep.failed` alerting and a failed
  heartbeat, while only the sweep's own timeout is `interrupted`. (3) Sentry
  publishes all active envelopes concurrently; the alert phase reserves a
  heartbeat-finish budget and bounds each delivery call. (4) The CronJob
  includes pricing mounts below the configured directory, including `subPath`
  cards. Code, tests, ADRs, guides, chart README, and this plan were updated;
  deadline and cost negative controls are recorded in `Artefacts and notes`.
  Delivery disposition: all milestones are delivered in PR #480 rather than
  three stacked pull requests; this is a recorded deviation from the approved
  delivery shape. Size against `314d6d2e`: 153 non-ExecPlan/non-snapshot files,
  15,789 net code lines, and 1,370 net documentation lines (tolerances 95,
  8,800, and 1,100). Conformance check: the four assessment findings are
  addressed without a new milestone, dependency, or schema change; the recorded
  interface exceptions remain the optional `run_ids` allow-list and the new
  domain deadline constant.
- [x] (2026-12-28) Assessment repair round for
  `EP480-06fdf9f7-20261228T170234Z`. (1) Draft cost hand-off is protected: the
  event commit invokes a synchronous callback before unit-of-work cleanup, and
  failure/cancellation reconciliation scans committed `draft.generated` events,
  so a cancelled cleanup cannot leave a committed draft unbilled. (2) Delayed
  reclamation prices and bills the draft from the captured provider call start
  or event instant, through additive keyword-only `at`/`recorded_at` recorder
  arguments, while the terminal run and failure event keep the sweep instant.
  (3) The Helm CronJob canonicalizes configured and mount paths, rejects
  relative paths while enabled, and renders cleaned mount paths. Tests cover
  cleanup cancellation and event-only reconciliation, a rate change and month
  boundary, and equivalent non-canonical Helm paths. The CodeScene delta also
  flagged test duplication in `tests/test_cost_recorder_instants.py`; shared
  recorder/roll-up helpers and one parameterized naive-instant rejection case
  bring the module to 10.00 code health. Code, tests, ADRs, guides, chart
  README, values comments, design/migration docs, and this plan were updated.
  Conformance check: the three findings are addressed within the approved scope
  with no new milestone, dependency, or schema change; the additive recorder
  parameters and public helper are recorded interface exceptions.
- [x] (2026-12-29) Assessment repair rounds for
  `EP480-27e83b8a-20261229T000000Z` and `EP480-f8e478dd-20261229T000000Z`. The
  first round preserved the draft's pricing pin before source-card edits or
  removal and rejected `..` pricing and mount paths in the enabled recovery
  CronJob. The follow-up found that pinning in the same transaction as
  `draft.generated` could lose a paid draft when the card was missing or the
  pin was cancelled; `record_draft_generated` now commits `draft.generated` and
  runs the synchronous hand-off before pinning in a separate transaction,
  leaving the durable draft usage for terminal or recovery retry and rolling
  back a terminal write that cannot price it. Tests cover card removal and
  editing after the draft commit, a missing card, cancellation during the pin,
  and recovery retry after a failed pin; negative controls are recorded under
  `Artefacts and notes`. Code, tests, ADRs, guides, design and migration docs,
  chart docs, and this plan were updated. Conformance check: both findings are
  addressed within the approved scope with no new milestone, dependency, or
  schema change; the recorded interface exceptions are unchanged.
- [x] (2026-12-29) Assessment repair round for
  `EP480-49679d95-20261229T063100Z`. The finding was that a crash or pin
  failure between the `draft.generated` commit and the separate pin transaction
  left an event with no pin, so a later card edit or removal changed the cost
  or rolled back reclamation. `record_draft_generated` now resolves and embeds
  the immutable snapshot in the event payload before the event commits, and pin
  and recovery paths pin that embedded snapshot rather than resolving the
  catalogue; a present but invalid snapshot is counted as unledgered rather
  than repriced. Tests cover a stop between the two commits with the card
  removed or edited, and the codec round trip and tamper rejection. Code,
  tests, ADRs, guides, design/migration docs, and this plan were updated.
  Conformance check: the finding is addressed within the approved scope with no
  new milestone, dependency, or schema change; the recorded interface
  exceptions are unchanged.
- [x] (2026-12-29) Assessment repair round for
  `EP480-97e58eff-20261229T111500Z`. (1) The session records the billable draft
  and a provisional captured instant as soon as the provider returns, before
  `record_draft_generated` awaits the event write, so a cancellation or
  deadline while that write is blocked still costs the draft; the terminal
  `record_costs` path decodes committed `draft.generated` events strictly and
  costs the in-memory draft when no committed event carries its provider
  response identifier. (2) The events API strips the server-private
  `pricing_snapshot` key from the serialized payload while the stored event
  keeps it for recovery. (3) A committed draft event that cannot be decoded
  raises `DraftCostDecodeError` and rolls the terminal transaction back rather
  than committing a terminal state without its cost. Tests cover cancellation
  while the `draft.generated` append is blocked, the filtered event response,
  and a malformed embedded snapshot on in-process failure; negative controls
  are recorded under `Artefacts and notes`. Code, tests, ADRs, guides, design
  and migration docs, and this plan were updated. Conformance check: the three
  findings are addressed within the approved scope with no new milestone,
  dependency, or schema change; the recorded interface exceptions are unchanged.
- [x] (2026-12-29) Assessment repair round for
  `EP480-4e3a5c58-20261229T140300Z`. A terminal cost write that fails after a
  draft's event write was interrupted could roll back and leave the returned
  usage only in memory, so recovery could reclaim the run without recording or
  counting it. `GenerationRunFailurePersistence._write_failure` now preserves
  an in-memory `BillableDraft` when the terminal transaction fails: it commits
  a snapshotless `draft.generated` event carrying the provider response and
  usage in a separate best-effort transaction unless a committed event already
  names that response, then re-raises, leaving the run non-terminal for
  recovery to cost or count the draft. Test
  `test_failed_terminal_pricing_preserves_usage_for_recovery` in
  `tests/test_generation_run_draft_usage_preservation.py` blocks the draft
  event write, cancels the run, makes terminal pricing fail with an empty
  pricing directory, and runs a recovery sweep, asserting the usage is costed
  with `unledgered_drafts == 0`; the negative control removed this repair and
  the test failed with only `run.started`. Code, tests, ADRs, guides, design
  and migration docs, and this plan were updated. Conformance check: the
  finding is addressed within the approved scope with no new milestone,
  dependency, or schema change; the recorded interface exceptions are unchanged.
- [x] (2026-12-29) Assessment repair round for the two findings on
  `f3e2384f` (`EP480-f3e2384f-20261229T162000Z`). (1) A failed terminal
  transaction could roll back, be overtaken by an expired-lease sweep before a
  separate preservation append, and leave the sweep terminating the run without
  costing or counting the draft.
  `GenerationRunFailurePersistence._write_failure` now preserves the billable
  draft before attempting the terminal transaction (and retries after failure),
  guarded by the invoking claim, so the usage is durable before reclamation can
  terminate the run; a real-PostgreSQL test holds the worker after terminal
  rollback, runs the sweep, and asserts the draft event and cost survive. (2)
  Fallback preservation wrote a snapshotless event, so a card removed or edited
  after an interrupted write could reprice the draft. The session now retains
  the snapshot selected by `record_draft_generated` via `on_pricing_snapshot`,
  `BillableDraft` carries it, `DraftCostSource` and the terminal in-memory path
  honour it, and the preserved `draft.generated` payload embeds it; tests cover
  card removal and editing after fallback preservation. Code, tests, ADRs,
  guides, design and migration docs, and this plan were updated. Conformance
  check: both findings are addressed within the approved scope with no new
  milestone, dependency, or schema change; additive optional snapshot fields
  and callback parameters are recorded interface exceptions.
- [x] (2026-12-30) Assessment repair round for the two findings on `b4f5f1b5`
  (`EP480-b4f5f1b5-20261229T190441Z`). (1) A sweep could still overtake
  preservation when the original `draft.generated` transaction rolled back
  after lease expiry: the sweep acquired the row before the preservation
  transaction appended, saw no draft event, reclaimed the run, and the later
  append was refused. The worker now takes a `FOR KEY SHARE` row-lock hold on
  its run in a dedicated transaction immediately after the provider returns
  (`episodic/generation/usage_hold.py`), released once the usage is durable
  through the original event commit, the preservation commit, or the terminal
  write; the sweep's `FOR UPDATE SKIP LOCKED` query skips the held row, and the
  worker's own appends and status transitions lock `FOR NO KEY UPDATE` so they
  stay compatible with the hold. Holds are shared per session factory, bounded
  by an `idle_in_transaction_session_timeout` derived from the lease, disabled
  on single-connection (StaticPool or Unix-socket) databases, and best-effort:
  a hold failure is logged and never fails a paid draft. A new real-PostgreSQL
  test
  (`tests/canonical_storage/test_generation_run_recovery_usage_hold_race.py`)
  pauses after the original event rollback, runs a sweep while the hold is
  held, and asserts the sweep reclaims nothing; with the hold disabled the
  sweep reclaims the run and the test fails on the missing hold. Negative
  controls (2026-12-30): with `usage_hold_session_factory=None` the same sweep
  failed the run with no `draft.generated` event. (2) `preserve_draft_usage`
  trusted a cached claim token whose run identifier matched without comparing
  its proof, so a forged or stale proof could append usage under another claim.
  Preservation now locks the run with `lock_mutable_run`, a new
  `GenerationRunRepository` method, and compares the caller's proof with the
  stored claim under that lock; a mismatch logs
  `draft_usage_preservation_failed` and returns `False`, so the failure writer
  writes no terminal state. A new test
  (`test_matching_run_id_with_mismatched_proof_does_not_preserve` in
  `tests/test_generation_run_launcher_claim_authority.py`) claims the run,
  passes a matching run id with a foreign proof, and asserts no
  `draft.generated`, no `run.failed`, and a still-running run; the negative
  control restored the old guard and the test failed with `RunClaimMismatch` on
  the terminal path. Code, tests, ADRs, guides, design and migration docs, and
  this plan were updated. Conformance check: both findings are addressed within
  the approved scope with no new milestone, dependency, or schema change;
  additive interfaces are recorded under `Interfaces and dependencies`.
- [x] (2026-12-30) Assessment repair round for the three findings on
  `e707fb0e` (`EP480-e707fb0e-20261230T000000Z`). (1) The usage hold is now
  opened in `initialize` before the claim commits, closing the pre-acquisition
  window: a sweep that runs before the claim sees the held pending row and
  skips it, a sweep that already holds the row makes the guard wait and is
  refused after the sweep commits. New real-PostgreSQL test
  `test_sweep_after_provider_return_skips_the_held_run` in
  `tests/canonical_storage/test_generation_run_recovery_hold_acquisition_race.py`
  pauses the worker after the provider returns and before the draft event
  append, runs a sweep, and asserts the sweep reclaims nothing and the draft is
  costed after release; `test_sweep_after_claim_commit_skips_the_held_run` in
  the same module pauses immediately after the claim commit and asserts the
  same. (2) Preservation is retried three times with short backoff, and the
  hold stays open while retries run and after they exhaust; new real-PostgreSQL
  test `test_sweep_skips_run_after_failed_preservation_then_costs_retry` in
  `tests/canonical_storage/test_generation_run_recovery_failed_preservation_race.py`
  fails the original `draft.generated` append and every preservation attempt,
  asserts the sweep skips the held run, then lets preservation succeed and
  asserts a later sweep reclaims the run and costs the preserved draft.
  Negative control: releasing the hold before the first sweep reclaimed the run
  with only `run.started` and `run.failed`. (3) `_allows_concurrent_sessions`
  URL sniffing was replaced by `episodic/generation/usage_hold_concurrency.py`,
  which probes once per session factory whether a second session answers while
  the first is open; regular PostgreSQL Unix-socket servers are held, and
  serializing test backends are not. New real-PostgreSQL Unix-socket test
  `test_unix_socket_usage_hold_skips_the_sweep` in
  `tests/canonical_storage/test_generation_run_recovery_unix_socket_hold_race.py`
  connects with a `?host=<socket dir>` DSN, pauses after the draft rollback,
  and asserts the hold is taken and the sweep skips the run. Code, tests, ADRs,
  guides, design and migration docs, and this plan were updated. Conformance
  check: all three findings are addressed within the approved scope with no new
  milestone, dependency, or schema change; additive interfaces are recorded
  under `Interfaces and dependencies`.
- [x] (2026-12-30) Assessment repair round for the four findings on `32314437`
  (`EP480-32314437-20261230T000000Z`). (1) An exhausted preservation retry
  returned without a terminal write and forgot the in-memory draft, so a later
  sweep could reclaim the run without costing or counting its usage. The
  launcher now retains the real `BillableDraft` in
  `episodic/generation/retained_draft_usage.py` (`RetainedDraftUsage`) and
  retries preservation on a timer while the hold stays open, releasing the hold
  once a retry commits the usage; new real-PostgreSQL test
  `test_retained_draft_is_preserved_after_all_initial_attempts_fail` in
  `tests/canonical_storage/test_generation_run_recovery_failed_preservation_race.py`
  drives the production launcher through three initial failures, sweeps while
  held, clears the fault, and asserts the retained draft's usage is preserved
  and later costed without the test reconstructing the draft. (2) An invocation
  that ended before the provider returned a draft left its hold checked out.
  `GenerationRunFailurePersistence._write_failure` now releases the hold in a
  `finally` when `billable is None`, and `_execute_run` releases any hold the
  invocation still owns when it ends; new test
  `test_repeated_provider_failures_release_the_hold` in
  `tests/canonical_storage/test_generation_run_usage_hold_lifecycle_race.py`
  fails the provider three times through one launcher and asserts each hold is
  released without waiting for the timeout. (3) A duplicate invocation that
  lost the claim released the owner's hold. Holds now carry per-invocation
  `UsageHoldToken` ownership (`episodic/generation/usage_hold_token.py`), so a
  release naming another invocation's token is ignored; new real-PostgreSQL test
  `test_duplicate_invocation_exit_cannot_release_the_owners_hold` in the same
  module runs a duplicate launcher while the owner's draft write has rolled
  back with usage in memory, then a sweep, and asserts the sweep reclaims
  nothing and the owner's draft is costed. (4) A transient probe timeout
  disabled holds for the registry's life. `probe_session_concurrency` now
  returns `None` for a timeout and `RunUsageHolds` retries once at twice the
  deadline before caching a serializing answer; new real-PostgreSQL test
  `test_delayed_probe_on_concurrent_postgres_leaves_later_runs_guarded` delays
  the probe's second session past the first deadline, asserts the retry
  confirms concurrency, the held run skips a sweep, and a later run on the same
  registry is held too. Negative controls (2026-12-30): releasing the owner's
  hold before the sweep reclaimed the run with only `run.started` and
  `run.failed`; forcing a single timed-out probe to cache `False` left the run
  unheld. The failure and cancellation writers now receive the returned draft
  and the invocation's hold together as one `DraftFailure`
  (`episodic/generation/launcher_support_events.py`), replacing the separate
  `billable`/`hold` keywords so each writer keeps CodeScene's argument limit
  and the hold-release rule stays in one place. Code, tests, ADRs, guides, and
  this plan were updated. Conformance check: all four findings are addressed
  within the approved scope with no new milestone, dependency, or schema
  change; additive interfaces are recorded under `Interfaces and dependencies`.
- [x] (2026-12-30) Assessment repair round for the four findings on
  `5775ae14` (`EP480-5775ae14-20261230T150000Z`). (1) `RunUsageHolds.hold`
  returned an inert token after two inconclusive concurrency probes, so
  `initialize` claimed the run unheld; with a configured session factory it now
  probes three times at doubling deadlines and returns `None` when no hold can
  be established, and `_LauncherRunSession.acquire_usage_hold` raises
  `RunNotClaimedError`, leaving the run pending and unclaimed. Real-PostgreSQL
  test
  `test_repeated_probe_timeouts_defer_the_claim_until_a_hold_is_established` in
  `tests/canonical_storage/test_generation_run_usage_hold_lifecycle_race.py`
  drives a first run whose probes all time out through claim deferral, then a
  later run through claim, an interrupted `draft.generated` write, a skipping
  sweep, and a costed failure. (2) `RetainedDraftUsage._retry_loop` exited once
  its snapshot of retained drafts resolved, so a draft added during a
  successful round could go unretried; the loop now re-checks the live retained
  set after each round. Unit test
  `test_retry_loop_keeps_retrying_a_draft_added_during_a_round` in
  `tests/test_generation_run_retained_draft_usage.py` adds a second draft while
  the first round is blocked and asserts both are preserved. (3) A finite
  `idle_in_transaction_session_timeout` could release the hold while
  preservation still retried, leaving the run reclaimable without its usage. (4)
  `RetainedDraftUsage.close` dropped retained drafts when the final
  preservation attempt failed, and launcher shutdown then released the holds.
  Both now recover through a durable usage spool: the port
  `episodic/canonical/generation_usage_spool_ports.py` and the adapter
  `SqlAlchemyGenerationUsageSpool` in
  `episodic/canonical/storage/usage_spool.py` store each retained draft in the
  existing `workflow_checkpoints` table (no schema change) under a
  deterministic idempotency key, with the claim proof, captured instant, and the
  `draft.generated` payload including its pricing snapshot.
  `RetainedDraftUsage.retain` saves the draft to the spool before returning,
  background rounds re-offer it, durable preservation resolves the spool row,
  and `close` spools every still-retained draft after its final attempt before
  clearing memory. Reclamation replays suspended spool rows for the locked run
  inside the reclaiming transaction before appending `run.failed`, so a held
  row skipped by `FOR UPDATE SKIP LOCKED` is never replayed early and a
  reclaimed run is costed exactly once. Real-PostgreSQL tests
  `test_fault_beyond_the_hold_timeout_is_recovered_through_the_spool` (later
  replaced by
  `test_restored_storage_after_hold_expiry_cannot_overtake_the_retry` once the
  retry loop re-armed the hold) and
  `test_shutdown_while_preservation_fails_spools_usage_for_sweep` in
  `tests/canonical_storage/test_generation_run_usage_hold_retention_race.py`
  keep the fault live past the hold's server timeout and through shutdown, then
  assert the sweep reclaims once with no unledgered draft and one costed
  failure. Negative controls (2026-12-30): restoring the inert token after
  repeated probe timeouts made the deferred-claim test fail on the held
  assertion; restoring the snapshot loop left the mid-round draft unretried;
  disabling the spool on shutdown let the sweep reclaim with no draft event;
  and the first recovery-service pre-pass design replayed a held run's spool
  row before `fail_expired_leases` skipped it, which the reclamation-time
  replay avoids. Conformance check: all four findings are addressed within the
  approved scope with no new milestone, dependency, or schema change; additive
  interfaces are recorded under `Interfaces and dependencies`.
- [x] (2026-12-30) Assessment repair round for the four findings on
  `5fa940ff` (`EP480-5fa940ff-20261230T181500Z`). (1) A task cancelled after
  its draft write rolled back was terminalized by the scheduler's fallback
  cancellation write without its draft, even when the executor's own
  cancellation write had handed the draft to retention. `_drive_run` now
  records the executor's cancellation with the session's draft and sets
  `RunClaim.cancellation_recorded`; `record_failure` sets
  `RunClaim.usage_retained` when a write newly retained a draft; the scheduler
  keeps each task's `RunClaim` in `_run_claims`, and both its `CancelledError`
  handler and its shutdown fallback skip the write when
  `RunClaim.has_recorded_outcome` is set. `_release_hold` keeps the hold while
  a draft is retained, so a draft retained during a cancelled `retain` still
  has protection until its spool row is confirmed or shutdown releases it. New
  real-PostgreSQL test `test_shutdown_cancellation_keeps_the_retained_draft` in
  `tests/canonical_storage/test_generation_run_cancellation_preservation_race.py`
  cancels a task paused after its failed draft append and failed preservation
  lock, asserts the run stays `running` with only `run.started` at shutdown,
  and asserts a later sweep reclaims it with the draft costed from the spool.
  (2) A spool save was not guaranteed before shutdown cleared the draft or a
  sweep could reclaim the run: `save` now locks the run row `FOR KEY SHARE` and
  refuses a missing or terminal run, and raises when its transaction does not
  commit; `close` keeps a draft whose spool save fails (and does not drop it
  when shutdown cannot confirm the row), and launcher shutdown releases an
  owner's hold only when no draft is retained.
  `RetainedDraftUsage._offer_spool` checks the committed row after a failed
  save; `SqlAlchemyGenerationRunStore.update_run_status` refuses any terminal
  transition while a suspended spool row exists (`count_suspended_spool_rows`,
  `RunStatusConflict`), while the failure writer replays spooled usage
  (`PersistenceRuntime.replay_spooled_usage`) before its terminal write. New
  real-PostgreSQL tests `test_shutdown_keeps_the_draft_when_spool_save_fails`
  and `test_sweep_skips_a_run_while_a_spool_save_is_uncommitted` in
  `tests/canonical_storage/test_generation_run_usage_spool_recovery_race.py`
  fail every spool save at shutdown and hold a save's transaction open while a
  sweep runs, asserting the draft and hold survive and the sweep reclaims
  nothing until the save commits, after which it reclaims and costs the draft.
  (3) Duplicate invocations of one run on one launcher shared the launcher as
  hold owner, so the loser's release could drop the owner's hold.
  `episodic/generation/usage_hold.py` now creates a per-invocation
  `LauncherHoldOwner` that is the hold owner, and the launcher tracks its
  owners in a weak set; shutdown releases only owners whose run has no retained
  draft. New real-PostgreSQL test
  `test_duplicate_on_same_launcher_cannot_release_the_owners_hold` in
  `tests/canonical_storage/test_generation_run_usage_hold_same_launcher_race.py`
  runs two invocations on one launcher, lets the loser exit while the owner is
  paused and sweeps, and asserts the owner's hold survives. (4) `_drive_run`
  awaited `acquire_usage_hold` before the `try` that catches
  `RunNotClaimedError`, so a refused hold raised out of the task instead of
  producing `not_claimed`. Acquisition and the quality-mode read now sit inside
  that `try`; the test asserts the span reports `not_claimed` with no
  `failure_category` and that `on_task_done` released the run's offer so a
  retry can offer it again. Negative controls (2026-12-30): restoring the
  scheduler's unconditional cancellation write terminalized the cancelled run
  without its draft; removing the terminal guard let a run go terminal with a
  suspended spool row; restoring the shared launcher owner let the duplicate
  release the owner's hold; and moving acquisition outside the `try` raised out
  of the task. Conformance check: all four findings are addressed within the
  approved scope with no new milestone, dependency, or schema change; additive
  interfaces are recorded under `Interfaces and dependencies`.
- [x] (2026-12-30) Assessment repair round for the three findings on
  `cd93da8c` (`EP480-cd93da8c-20261230T203100Z`). (1) A cancellation write that
  outlived shutdown's wait for shielded writes could finish after
  `RetainedDraftUsage.close()` and call `retain`, which returned without
  keeping or spooling the draft. `retain` now keeps and offers the draft to the
  spool even after `close`, and marks it for a loop; `start_loops()` restarts a
  loop for every still-retained draft after shutdown stopped the earlier one.
  (2) `RetainedDraftUsage.close` awaited its final preservation and spool saves
  without a deadline. `close(deadline_seconds=...)` now wraps drain, final
  preservation and spool confirmation in `asyncio.timeout`, logs
  `generation_run_launcher.draft_usage_close_timeout` and re-raises
  `TimeoutError`; launcher shutdown suppresses that timeout, restarts retention
  loops through `start_loops()`, and releases an owner's hold only when no
  draft is retained. (3) If preservation and every spool save keep failing
  until the hold's server timeout lapses and the process exits, the in-memory
  draft dies with the process and no database write can make it durable; the
  sweep reclaims the run without it. ADR-0040 now records that storage-failure
  limit. ADR-0032's accepted limit also allows the hold to lapse while the
  process stays alive once re-arms stop refreshing it, which costs nothing
  while a spool save succeeds: a successful spool save makes the usage durable
  without keeping the hold's row lock alive, and the suspended spool row is
  replayed and costed when a reclaiming sweep or an authorized terminal
  transaction next processes the run (an observe-only sweep does not, and a
  reclaiming sweep skips a locked run). New real-PostgreSQL tests on 17:
  `test_cancellation_write_past_the_shutdown_wait_still_keeps_its_draft` and
  `test_shutdown_bounds_a_stalled_final_preservation` in
  `tests/canonical_storage/test_generation_run_cancellation_preservation_race.py`;
  `test_shutdown_bounds_a_stalled_spool_save` and the extended
  `test_shutdown_keeps_the_draft_when_spool_save_fails` (through simulated
  process termination and hold lapse) in
  `tests/canonical_storage/test_generation_run_usage_spool_recovery_race.py`.
  Unit tests `test_close_deadline_bounds_stalled_preservation`,
  `test_retain_after_close_keeps_and_spools_the_draft`, and
  `test_late_draft_gets_a_preservation_loop_after_bounded_close` in
  `tests/test_generation_run_retained_draft_usage.py`. Negative controls
  (2026-12-30): returning early from `retain` after `close` dropped the late
  draft and left the spool empty; removing the deadline from `close` let the
  stalled spool save block shutdown past its bound. Conformance check: all
  three findings are addressed within the approved scope with no new milestone,
  dependency, or schema change; additive interfaces are recorded under
  `Interfaces and dependencies`, and the storage-failure limit is recorded in
  ADR-0040.
- [x] (2026-12-30) Assessment repair round for the three findings on
  `77a69bbb` (`EP480-77a69bbb-20261230T211500Z`). (1) Shutdown released an
  owner's hold while a shielded cancellation write was still in flight before
  `retain`; `GenerationRunScheduler.active_run_ids` now reports unfinished and
  pending-write runs, and shutdown keeps such holds. (2) A late-retained draft
  whose first spool save failed had no retry loop; `retain` always calls
  `schedule_retry`, which starts a loop whenever drafts remain and no live loop
  runs. (3) `RetainedDraftUsage.close` caught `TimeoutError` inside
  `asyncio.timeout`, so the timeout log never fired; the handler is now outside
  the context manager. New and extended tests:
  `test_cancellation_write_past_the_shutdown_wait_still_keeps_its_draft` now
  sweeps while the write is still in flight and asserts the hold is kept;
  `test_late_draft_with_failed_spool_save_is_retried`; and the stalled-bound
  tests. Negative controls recorded under `EP-M1`. Conformance check: all three
  findings are addressed within the approved scope with no new milestone,
  dependency, or schema change.
- [x] (2026-12-31) Assessment repair round for the three findings on `a8cfd97e`
  (`EP480-a8cfd97e-20261231T194249Z`). (1) `refresh_guarded` now commits a
  dedicated pricing hand-off row (`GenerationUsageSpoolPort.save_handoff`,
  workflow type `generation_run_draft_pricing_handoff`) before the writer may
  append its `draft.generated` event, so the selected facts survive a process
  exit rather than only writer-task cancellation; recovery merges both spool
  workflow types and costs the preferred row once. (2) A hand-off that cannot
  commit raises and aborts the event write, keeping the retained draft and its
  hold, while the usage-row upgrade that follows is best effort. (3) A
  committed event drains outstanding detached spool offers
  (`SpoolOffers.has`/`spawn`/`drain`) and resolves the run's spool rows before
  the writer returns, so a late offer cannot leave a suspended row that blocks
  the success transition. New real-PostgreSQL tests
  `test_process_loss_before_upgrade_commits_recovers_selected_snapshot`,
  `test_failed_upgrade_with_confirmed_handoff_survives_interruption`,
  `test_failed_pricing_handoff_aborts_event_and_retains_draft`,
  `test_successful_event_write_resolves_the_refused_rearm_spool_row`, and
  `test_committed_event_drains_a_paused_offer_before_success` cover the three
  findings, with negative controls recorded under `EP-M1`; the earlier
  shield-only claim was corrected. Conformance check: all three findings are
  addressed within the approved scope with no new milestone, dependency, or
  schema change; interfaces, ADR-0032, ADR-0040, the developer guide, and the
  migration note were updated.
- [x] (2026-12-31) Assessment repair round for the two findings on `eb96ef7c`
  (`EP480-eb96ef7-20261231T182500Z`). (1) `refresh_guarded` now awaits a
  tracked refreshed spool offer before the writer appends its `draft.generated`
  event (`asyncio.shield`; later superseded by the dedicated hand-off row,
  since a shield covers writer-task cancellation only, not process exit); the
  guard update after commit is synchronous (`update_guarded`), and
  `complete_guarded_write` resolves or clears the refused-re-arm request once
  the event write ends. (2) A failed spool save is treated as a hand-off only
  when the committed row is resolved or its payload covers the offered facts:
  `is_spooled` accepts an optional `expected` record and `payload_covers`
  applies the merge policy, so `_offer_spool` and `_close_drafts` keep a draft
  and its hold when only a provisional row exists. New real-PostgreSQL tests
  `test_writer_loss_before_refreshed_handoff_commits_recovers_snapshot`
  (removed and edited cards),
  `test_successful_event_write_resolves_the_refused_rearm_spool_row`, and
  `test_failed_upgrade_saves_keep_draft_and_hold_across_shutdown` cover the
  hand-off and shutdown, with negative controls recorded under `EP-M1`.
  Conformance check: both findings are addressed within the approved scope with
  no new milestone, dependency, or schema change; interfaces, ADR-0032,
  ADR-0040, the developer guide, and the migration note were updated.
- [x] (2026-12-31) Assessment repair round for the finding on `c2649bb3`
  (`EP480-c2649bb-20261231T165036Z`). Pricing selected after a hold re-arm is
  refused now reaches the durable spool with the writer's event instant: the
  optional `on_pricing_snapshot` callback takes `(snapshot, occurred_at)` and
  `remember_snapshot` stores `BillableDraft(result, occurred_at, snapshot)`
  instead of the provisional provider-return instant; `refresh_guarded`
  re-offers a guarded draft whose refused-re-arm spool offer was already
  requested (`_spool_requested`); and the spool save, moved to
  `episodic/canonical/storage/usage_spool_save.py`, merges an existing
  suspended row so a snapshot-bearing payload upgrades a snapshot-less one and
  a later captured instant wins, while an older snapshot-less offer cannot
  downgrade the row (`_prefer_incoming`, `_payload_instant`). New
  real-PostgreSQL race
  `test_refused_rearm_spools_selected_snapshot_across_period_boundary` covers
  removed and edited June cards with a missing provider call start across the
  May/June billing boundary and has negative controls recorded under `EP-M1`.
  Conformance check: the finding is addressed within the approved scope with no
  new milestone, dependency, or schema change; interfaces, ADR-0032, ADR-0040,
  the developer guide, and the migration note were updated.
- [x] (2026-12-31) Assessment repair round for the finding on `5f28f80`
  (`EP480-5f28f80-20261231T144837Z`). The session's initial `draft.generated`
  event write and its cancellation cleanup now run under
  `RetainedDraftUsage.guard_hold` (`_LauncherRunSession._write_draft_event`),
  refreshed with the selected pricing snapshot (`refresh_guarded`), so a
  cancelled write whose unit-of-work cleanup stalls after rollback keeps its
  hold alive until the failure handler starts;
  `LeaseSettings.usage_hold_seconds` and ADR-0040 now state the same limit for
  a live worker versus a dead one. New real-PostgreSQL race
  `test_stalled_draft_write_cleanup_beyond_hold_lifetime_keeps_the_hold` with
  negative control recorded under `EP-M1`. Conformance check: the finding is
  addressed within the approved scope with no new milestone, dependency, or
  schema change; interfaces, ADR-0032, ADR-0040, the developer guide, and the
  migration note were updated.
- [x] (2026-12-31) Assessment repair round for the two findings on `5de2444`
  (`EP480-5de2444-20261231T134555Z`). (1) A cancellation during the failure
  writer's stalled first preservation now hands the draft and its hold to
  retention (`_hand_over_draft`) and flags `claim.usage_retained`, so the
  fallback cancellation write cannot terminalize the run without the usage. (2)
  Finished `HoldKeepalive` workers leave `_workers` through `_forget_worker`
  without removing a replacement. New real-PostgreSQL race
  `test_shutdown_during_stalled_first_preservation_keeps_usage` and unit test
  `test_finished_keepalive_workers_leave_the_registry`, with negative controls
  recorded under `EP-M1`. Conformance check: both findings are addressed within
  the approved scope with no new milestone, dependency, or schema change;
  interfaces, ADR-0032, ADR-0040, the developer guide, and the migration note
  were updated.
- [x] (2026-12-31) Assessment repair round for the two findings on `11749c1`
  (`EP480-11749c1-20261231T130122Z`). (1) A guard now withholds only its own
  draft from the persistent keepalive (`_retained_drafts` excludes guarded runs;
  `HoldKeepalive.suspend`/`resume` removed; each worker skips a withheld run),
  so another retained draft keeps being re-armed while a first preservation
  stalls under a guard. (2) `HeldRows.enter_rearm_lock` is an exclusive
  per-hold flag rechecked after each wake-up and released through
  `leave_rearm_lock`, so any number of queued re-arms of one hold never share
  its session. New real-PostgreSQL race
  `test_guard_does_not_stop_rearming_other_retained_drafts`, extended
  `test_concurrent_rearms_of_one_hold_are_serialized` (two queued re-arms), and
  unit test `test_guard_withholds_only_its_own_draft`, with negative controls
  recorded under `EP-M1`. Conformance check: both findings are addressed within
  the approved scope with no new milestone, dependency, or schema change;
  interfaces, ADR-0032, ADR-0040, the developer guide, and the migration note
  were updated.
- [x] (2026-12-31) Assessment repair round for the two findings on
  `d103eea1` (`EP480-d103eea1-20261231T111837Z`). (1)
  `HeldRows.enter_rearm_lock` serializes re-arms of one hold, and a guard is
  the draft's only re-armer while it runs (`GuardedDrafts`,
  `HoldKeepalive.suspend`/`resume`, `_retained_drafts` excluding guarded runs),
  so the persistent keepalive and a guard never drive one session concurrently.
  (2) Each retry worker waits only while its own run is retained and finished
  tasks are removed from `_retry_tasks` (`_forget_retry`). New real-PostgreSQL
  race `test_concurrent_rearms_of_one_hold_are_serialized` and unit tests
  `test_guard_is_the_only_rearmer_while_it_runs` and
  `test_retry_worker_exits_when_its_own_draft_leaves_retention`, with negative
  controls recorded under `EP-M1`. Conformance check: both findings are
  addressed within the approved scope with no new milestone, dependency, or
  schema change; interfaces, ADR-0032, ADR-0040, the developer guide, and the
  migration note were updated.
- [x] (2026-12-31) Assessment repair round for the three findings on
  `096fa350` (`EP480-096fa350-20261231T093548Z`). (1)
  `HoldKeepalive._supervise` stays alive until `stop()`, so a draft arriving
  after the retained set emptied is still re-armed. (2) Guarded drafts are
  exposed to the keepalive and the refused-re-arm spool offer (`_guards`,
  `guarded_hold`), so a refused re-arm during stalled first preservation still
  spools the draft. (3) Each retained draft has its own retry worker
  (`_retry_draft`), so a stalled retry of one draft does not delay another's,
  and `close` stops workers cooperatively (restarted by `resume`). New
  real-PostgreSQL tests `test_new_draft_is_guarded_after_run_a_empties_the_set`,
  `test_refused_rearm_during_first_preservation_spools_the_draft`, and
  `test_run_b_recovers_while_run_a_retry_stays_stalled`, with negative controls
  against `096fa350` recorded under `EP-M1`. Conformance check: all three
  findings are addressed within the approved scope with no new milestone,
  dependency, or schema change; interfaces, ADR-0032, ADR-0040, the developer
  guide, and the migration note were updated.
- [x] (2026-12-31) Assessment repair round for the three findings on
  `c0b9e015` (`EP480-c0b9e015-20261231T082200Z`). (1) Each retained draft now
  has its own keepalive worker (`HoldKeepalive._draft_loop`), so one draft's
  stalled re-arm no longer stops the others' re-arming. (2) The failure
  writer's first preservation attempt is wrapped in
  `RetainedDraftUsage.guard_hold`, so a first preservation stalled at its row
  lock past the hold lifetime keeps its hold. (3) `HeldRows` tracks re-arms in
  flight and refuses a replacement for a released owner, and releases wait for
  in-flight re-arms before committing. New real-PostgreSQL tests
  `test_stalled_rearm_of_one_draft_does_not_stop_the_other`,
  `test_stalled_first_preservation_beyond_hold_lifetime_keeps_the_hold`, and
  `test_release_during_a_paused_replacement_leaves_no_hold_or_session`, with
  negative controls against `c0b9e015` recorded under `EP-M1`. Conformance
  check: all three findings are addressed within the approved scope with no new
  milestone, dependency, or schema change; interfaces, ADR-0032, ADR-0040, the
  developer guide, and the migration note were updated.
- [x] (2026-12-31) Assessment repair round for the two findings on `4ca2ccc3`
  (`EP480-4ca2ccc3-20261231T073400Z`). (1) A stalled retry or spool call could
  stop hold re-arming because `_retry_loop` re-armed only between rounds and
  `retain` awaited the first spool offer first; hold re-arming is now a
  `HoldKeepalive` (`episodic/generation/retained_hold_keepalive.py`) in its own
  task, started before the first spool offer and restarted by `close` and
  `start_loops`. (2) A close deadline's cancellation could reach a re-arm's SQL
  after the first cancel; each re-arm is a detached task whose completion the
  keepalive awaits under `asyncio.shield`, absorbing repeated cancellations and
  re-raising one `CancelledError` only after the in-flight re-arms finish. New
  real-PostgreSQL tests
  `test_stalled_retry_beyond_hold_lifetime_keeps_the_hold` and
  `test_shutdown_deadline_does_not_cancel_a_stalled_rearm`
  (`tests/canonical_storage/test_generation_run_usage_hold_keepalive_race.py`),
  with negative controls against `4ca2ccc3` recorded under `EP-M1`; new unit
  tests `test_stalled_initial_spool_offer_does_not_delay_rearming`
  (`tests/test_generation_run_retained_draft_usage.py`) and
  `test_repeated_cancellation_waits_for_the_in_flight_rearm`
  (`tests/test_generation_run_retained_hold_keepalive.py`). Conformance check:
  both findings are addressed within the approved scope with no new milestone,
  dependency, or schema change; interfaces, ADR-0032, ADR-0040, the developer
  guide, and the migration note were updated.
- [x] (2026-12-31) Assessment repair round for the finding on `18d39e68`
  (`EP480-18d39e68-20261231T034600Z`). A sweep could overtake a retry after the
  usage hold's server-side timeout lapsed: preservation and spool saves could
  fail past the timeout, leaving the draft only in memory, and after storage
  recovered a sweep could lock the expired run before the next retry wrote,
  then fail it without costing or counting the usage.
  `RetainedDraftUsage._retry_loop` now waits (sliced and capped by the hold
  lifetime) and then re-arms each retained draft's hold before each round,
  shielded from cancellation, re-offers the spool when a re-arm fails or is
  refused, and does not re-arm at the loop's start where shutdown's
  cancellation can abort it; `_LauncherHoldHooks`
  (`episodic/generation/launcher_hold_hooks.py`) wires `keep_hold` to
  `RunUsageHolds.rearm` with the draft's claim proof. The spool helpers moved to
  `episodic/generation/retained_draft_spool.py`. New real-PostgreSQL test
  `test_restored_storage_after_hold_expiry_cannot_overtake_the_retry`
  (`tests/canonical_storage/test_generation_run_usage_hold_retry_race.py`),
  with the fourth retention test renamed
  `test_live_hold_survives_its_server_side_timeout_while_retrying`; unit tests
  `test_retry_loop_rearms_holds_and_caps_its_wait` and
  `test_failed_or_refused_rearm_reoffers_the_draft_to_the_spool` cover the
  hook, the capped wait, and the spool offer after a failed or refused re-arm;
  the negative control neutralized `_keep_holds` and the first sweep then
  reclaimed one run. Two wording corrections: the lifetime starts at the
  post-claim re-arm (the claim also hydrates the run), and `lock_timeout`
  bounds lock waits, not every stalled server response. Conformance check: the
  finding is addressed within the approved scope with no new milestone,
  dependency, or schema change; additive interfaces are recorded under
  `Interfaces and dependencies`.
- [x] (2027-01-01) Assessment repair round for the findings on `080c83ed`
  (`EP480-080c83ed-20270101T033824Z`). A process exit after snapshot selection
  but before the hand-off row commits can leave only the provisional
  snapshot-less row; `INV-COST`, ADR-0032, ADR-0040, the developer guide, and
  the migration note now state the narrower guarantee that the selected
  snapshot and event instant are durable from the hand-off commit, which the
  writer awaits before appending the event, while recovery replays earlier
  committed rows at their captured instant against the catalogue in force at
  recovery. New real-PostgreSQL test
  `test_process_loss_before_handoff_commit_replays_provisional_facts`
  (`tests/canonical_storage/test_generation_run_usage_hold_spool_pre_handoff_loss_race.py`)
  pauses the hand-off save, simulates process loss, edits the May card, and
  asserts recovery costs the provisional facts against the edited card. A
  transient `spool.resolve` failure after the draft event commits could leave a
  suspended spool row that rejected the success transition and failed a
  successful run; `persist_success` now replays suspended spooled usage in its
  own terminal transaction through `replay_transaction_usage`, backed by the new
  `SqlAlchemyGenerationRunPortAdapter.replay_suspended_usage` forwarding, and
  the failure writer replays the same way inside its authorized terminal
  transaction rather than in a separate pre-authority transaction (which let
  the fallback shutdown cancellation write replay a still-retained draft and
  let a replay transaction take the row lock before the failure claim). New
  real-PostgreSQL test `test_failed_spool_resolution_still_succeeds`
  (`tests/canonical_storage/test_generation_run_usage_spool_resolve_failure_race.py`)
  fails `spool.resolve` once after the draft event and asserts the run
  succeeds with the June ledger entries and pin and resumed spool rows.
  Conformance check: both findings are addressed within the approved scope with
  no new milestone, dependency, or schema change; additive interfaces are
  recorded under `Interfaces and dependencies`.
- [x] (2027-01-01) Pre-merge repair for the Unit Architecture visibility
  finding on `d0544b6` (pre-merge reply 8275686820). Terminal-transaction usage
  replay is now an explicit typed capability: the new
  `GenerationRunUsageReplayPort` protocol
  (`episodic/canonical/generation_run_usage_replay_ports.py`) declares
  `replay_suspended_usage(run_id)` and is mixed into `GenerationRunPort`;
  `replay_transaction_usage` calls the declared method directly, so a store
  lacking it raises `AttributeError` rather than silently returning zero, and
  no durable-spool configuration is silently treated as a successful replay.
  The in-memory reference adapter implements the explicit no-spool behaviour
  (requires a mutable run, then returns zero) and `NoopGenerationRunPort` raises
  `RunNotFound`. New unit tests in
  `tests/test_generation_run_replay_capability.py` pin both terminal paths'
  replay-before-event ordering, the absence of replay for an unauthorized
  failure, rollback of the replay with a lost run, and the loud failure for a
  store without the capability; new contract tests in
  `tests/test_generation_run_usage_replay_port_contract.py` and the shared
  scenario assert both adapters satisfy the sub-port. New real-PostgreSQL tests
  in `tests/canonical_storage/test_generation_run_terminal_replay_race.py`
  cover both terminal paths with a suspended spool row (replayed, costed, and
  resumed once), an unauthorized failure leaving the row suspended, and a
  refused terminal status rolling the replay back. Conformance check: the
  finding is addressed within the approved scope with no new milestone,
  dependency, or schema change; additive interfaces are recorded under
  `Interfaces and dependencies`.
- [x] (2027-01-01) Formal-review repair round for the 44 inline findings on
  `20bb857d` (review banners 6582838227 and 6582844187; pre-merge rows Testing
  (Overall) FAIL, Unit Architecture FAIL, Domain Architecture WARN). The five
  major findings are fixed: Sentry `begin` now carries `check_in_id` and
  `environment` in the start request JSON body; the recovery CronJob template
  gains `runRecovery.allowedVolumeMounts` for database-required mounts such as
  `~/.postgresql`, rejects a Secret-supplied `PRICING_SNAPSHOT_DIRECTORY` and
  copied `subPathExpr` mounts, and carries chart `nodeSelector`, `affinity` and
  `tolerations` into the recovery Pod; the retained-draft race support drops the
  `sorted((factory.first, run_id))` overlap bookkeeping that raised
  `TypeError`; and the failure-cost deadline scenario uses
  `BlockingQualityEvaluator`. The remaining 39 minor findings are fixed (Sentry
  invalid-port translation and ceiling minute rounding,
  interruption-on-alert-finish reporting, withheld observation-dependent clears
  when observation is incomplete, one captured instant for the abandonment
  claim and failure, non-negative aggregate token decoding, the concurrency
  probe started after the first transaction opens, invalid-port translation in
  recovery settings, public docstrings across the alerting, launcher and test
  support modules, tighter test contracts, and documentation corrections in the
  developer guide, users' guide, migration note and this plan). The Unit
  Architecture and Domain Architecture rows are addressed by moving the usage
  hold registry, row lock and concurrency probe behind the canonical
  `UsageHoldPort` and its `SqlAlchemyUsageHolds` outbound adapter. The Testing
  (Overall) row is addressed by new direct unit tests for
  `episodic/alerting/fanout.py` and the spool save policy. Conformance check:
  every finding is repaired within the approved scope with no new milestone,
  dependency, or schema change; additive interfaces are recorded under
  `Interfaces and dependencies`.
- [x] (2027-01-01) CodeScene repair round for the three findings on `4f05a370`
  (`CodeScene Code Health Review (main)` failure 53148341234, delta check): the
  four `InertUsageHolds` no-op methods no longer share one shape
  (`release_nowait` awaits `release`, and `is_held` derives its answer from
  `owners_of`), so module duplication is gone; `record_owned_failure` now takes
  one `OwnedFailure` dataclass (`run_id`, `failure`, `claim`, `draft`) instead
  of six arguments, and `shutdown_launcher` takes one `LauncherShutdown`
  dataclass (scheduler, retained usage, hold port, hold owners and timeout)
  instead of five. Both modules score 10.00 and `cs delta 314d6d2e` reports no
  issues. Conformance check: repaired within the approved scope with no new
  milestone, dependency, or schema change; the two additive dataclasses are
  recorded under `Interfaces and dependencies`.
- [x] (2027-01-01) Review-body and assessment repair on `6861a398`: the two
  remaining assessment findings (a failed concurrency probe cached as
  concurrent; multi-draft pricing conflicting with run-level pins) and the 22
  informal review-body findings were repaired within the approved scope. A
  probe that raises is now inconclusive and never cached (`None` until a probe
  proves concurrency), with real-PostgreSQL regression
  `test_failed_probe_is_inconclusive_until_the_backend_recovers`; a draft's
  captured snapshot is now authoritative for that draft's own provider call
  (`ProviderCallRecord.selected_snapshot`), with the same-month two-draft
  regression
  `test_two_drafts_across_a_same_month_card_change_keep_their_prices`; the
  keepalive supervisor now stops once no protected draft remains and a later
  retained draft restarts it (`RetainedDraftKeepalive` in
  `episodic/generation/retained_draft_keepalive.py`,
  `GuardedDrafts.has_exposed`, and the lifecycle tests in
  `tests/test_generation_run_keepalive_lifecycle.py`); the liveness doctests
  are self-contained; the Helm schema rejects impossible calendar dates
  including `2027-02-29` while accepting `2028-02-29`; the CronJob metadata
  carries recovery-only labels; the recovery findings use singular `lease` for
  a count of one; and the race tests release gates and tokens in finalizers
  (with `_CountingRearmSession` implementing the async session context manager,
  without which every probe under the delayed factory failed once probe
  exceptions became inconclusive). Conformance check: every finding is repaired
  with no new milestone, dependency, or schema change; additive interfaces are
  recorded under `Interfaces and dependencies`.
- [x] (2027-01-01) Reconciliation repair on `307a8459`: the three findings left
  open by the review-body reconciliation and assessment reply on `307a8459`
  were repaired within the approved scope. `HoldKeepalive.start` now replaces a
  supervisor that is already cancelling, and
  `RetainedDraftKeepalive.stop_if_idle` re-checks protection after the awaited
  stop and restarts the supervisor if a draft arrived meanwhile, covered by
  `tests/test_generation_run_keepalive_stop_race.py`; ADR-0032, the migration
  note and the system-design passage now qualify the live-process lapse and
  snapshot-less repricing statements consistently; and the Unix-socket race
  verifies the candidate reaches the configured server by system identifier and
  start epoch, with unit checks in
  `tests/canonical_storage/test_generation_run_recovery_socket_identity.py`.
  Conformance check: repaired with no new milestone, dependency, or schema
  change.
- [x] (2027-01-01) Six-thread repair on `624799e5`: six inline threads from the
  `20bb857d` formal review whose follow-up replies said the `4f05a370` repairs
  were incomplete were re-checked against source and all six were valid at
  `624799e5`. The `on_pricing_snapshot` docstring in
  `episodic/generation/launcher_session_steps.py` now states that the writer
  selects the snapshot first (at the provider call start when recorded, else at
  the event instant) and passes the selected snapshot with the event instant to
  the callback; the `_case_lifetime` teardown in
  `tests/canonical_storage/test_generation_run_usage_hold_retry_race.py` also
  sets `case.gate.release.set()`; the supervisor-race test captures A's re-arm
  baseline after the retention wait instead of before launching A, so only a
  later re-arm satisfies the wait; `_WrappedUnitOfWork` in
  `tests/generation_run_launcher_draft_gate_support.py` now owns the shared
  `__aenter__`/`__aexit__` docstrings (Returns and Parameters sections) and
  wrapping hook, with `DraftWriteGateUnitOfWork` and `FaultingUnitOfWork`
  supplying only their run-store wrapping, so the module stays at CodeScene
  health 10.00; `DraftExitFaultUnitOfWork` documents its inherited `__aexit__`
  parameters and the error and cancel close modes; and
  `RecordingCostRecorder.resolve_pricing_snapshot` documents the configured
  `resolve_error` it raises. Everything is documentation or test-harness
  correctness within the approved scope, with no new milestone, dependency, or
  schema change.
- [x] (2027-01-01) Follow-up on `707a744a`: CodeRabbit's reply on the
  `DraftExitFaultUnitOfWork` thread accepted the inherited parameters and both
  close modes but noted the docstring over-claimed that the fault runs only
  after a commit — the store proxy marks `appended` when `append_event`
  returns, before any commit, so a rolled-back draft write also triggers it. The
  `DraftExitFaultUnitOfWork` and `DraftExitFault` docstrings now state the
  fault fires after the append returned, including after a rollback; a focused
  rollback test, `test_draft_exit_fault_fires_after_a_rolled_back_draft_append`
  in `tests/test_generation_run_launcher_quality_ownership.py` (error and
  cancel modes), aborts the transaction after the append and asserts the fault
  fires once while the run stays `pending` with no events. Within the approved
  scope, with no new milestone, dependency, or schema change.
- [x] (2027-01-01) Assessment follow-up on `9578fb52`: the whole-plan
  assessment reply 8290312953 raised two findings, both repaired. `_b_arrives`
  in `tests/canonical_storage/test_generation_run_usage_hold_supervisor_race.py`
  now captures B's re-arm count after the retention wait and requires a later
  increment through the shared `_b_rearmed` helper (changed from an absolute
  count to a baseline comparison, matching `_rearmed_by` for A), so claim-time
  and preservation-guard re-arms cannot satisfy the wait. The
  `LeaseSettings.usage_hold_seconds` docstring in
  `episodic/generation/launcher_deadline.py` no longer claims reclamation
  requires the process to have exited; CodeRabbit's follow-up (8290458975)
  accepted B's baseline repair but asked the docstring to distinguish a hold
  lapse from loss of returned usage, so the final wording says a successful
  spool save makes the usage durable without keeping the hold's row lock alive,
  the suspended spool row is replayed and costed when a reclaiming sweep or an
  authorized terminal transaction next processes the run, and retains the
  ADR-0040 accepted limit that a run can become reclaimable while its process
  is still alive once re-arms stop refreshing the hold. The reply's note on the
  full-suite failure (`tests/test_api_request_correlation_properties.py`,
  Hypothesis example `supplied='0\x85'`) is dispositioned as pre-existing on
  `main`: the test file and the `episodic/_request_correlation_*.py` modules
  are byte-identical to `origin/main` `caedc1af` (introduced by `4b8bbd55` on
  main), the test model computes `supplied.strip()` in Python while the probe
  sends UTF-8 header bytes the ASGI server decodes as latin-1, and the same
  file passes with a fresh Hypothesis database (`2 passed in 1.39s`); the
  required hosted `lint-test` gate passed on `624799e5` and `707a744a`. Within
  the approved scope, with no new milestone, dependency, or schema change.
- [x] (2027-01-01) Outage docstring follow-up on `e9bf5205`: CodeRabbit's
  reply 8290458975 accepted the run B baseline repair and asked the
  `LeaseSettings.usage_hold_seconds` docstring to separate a hold lapse from
  loss of returned usage. The docstring now says a successful spool save makes
  the usage durable without keeping the hold's row lock alive, that the
  suspended spool row is replayed and costed when a reclaiming sweep or an
  authorized terminal transaction next processes the run, and retains the
  ADR-0040 accepted limit that a run can become reclaimable while its process
  is still alive once re-arms stop refreshing the hold. Documentation only,
  with no new milestone, dependency, or schema change.
- [x] (2027-01-01) Outage-limit documentation follow-up on `ca87e4f2`: the
  whole-plan assessment reply 8291414069 found one documentation inconsistency
  and no new implementation defect: the ExecPlan goal statement qualified cost
  preservation only when the hold lapses and the process exits, while
  ADR-0032's accepted limit also permits reclamation while the process remains
  alive if re-arms and spool saves keep failing. The goal statement now carries
  that limit, and the three later historical passages that repeated the
  process-exit wording (the `cd93da8c` progress bullet, the live-process
  outage-limit repair paragraph, and the `EP-M1` late-retained section) are
  qualified with the widened accepted limit and the spool-save distinction.
  Documentation only, with no new milestone, dependency, or schema change.
- [x] (2027-01-01) Replay-timing and protection follow-up on `b8a3d6f0`: the
  whole-plan assessment reply 8291524063 accepted the goal statement repair and
  found two related documentation inaccuracies. The
  `LeaseSettings.usage_hold_seconds` docstring and the plan passages that
  repeat it now state that the suspended spool row is replayed and costed when
  a reclaiming sweep or an authorized terminal transaction next processes the
  run (an observe-only sweep does not reclaim, and a reclaiming sweep skips a
  locked run). The `EP-M1` late-retained section now qualifies the
  retained-draft protection: the hold's row lock keeps the run skipped only
  while the hold remains effective, so if re-arms fail and the hold lapses
  before a spool save commits, a reclaiming sweep can fail the run while the
  draft exists only in memory, with no cost fabricated either way.
  Documentation only, with no new milestone, dependency, or schema change.
- [x] (2027-01-01) Rebase onto `main` at `3074657e`: `main` advanced ten
  commits since `c34cf2dd` (`66133bc6`, `40f4bbf6`, `c9ac0053`, `168348a4`,
  `f9d93720`, `7289debd`, `24acd154`, `caedc1af`, `3074657e`, plus the
  inherited pair). The branch was rebased onto `3074657e` with Git's built-in
  `zdiff3` text merge, bypassing the ambient Weave driver, with no conflicts in
  any of the 82 replayed commits; `range-diff` shows 81 identical commits and
  one commit (`Align recovery service with review architecture`, now
  `e69e52da`) whose `typos.toml`/`typos.local.toml` hunk simply sits beside
  main's ignore entry for the `NO_COLOR` and `FORCE_COLOR` names, keeping both.
  Main's conventions adopted: the branch's Makefile/CI/uv changes were already
  superseded by main's `uv_gate` helper, retired-action contract, and
  one-per-job df12 gates, so those files match main at the rebased head; the
  ExecPlan `Concrete steps` now runs `make prepare` and routes focused `pytest`
  through `python3 scripts/uv_gate.py run -- pytest`. `pyproject.toml`,
  `typos.toml`, `typos.local.toml` and `docs/developers-guide.md` keep both
  sides. Gates on the rebased tree: `check-fmt`, `typecheck`, `lint` (Ruff,
  Pylint 10.00/10 x3, df12, duplication 194 exceptions, Hecate, Skylos,
  ambrleaks, yamllint, actionlint), `markdownlint` 0/146, spelling,
  `cs delta 3074657e` clean, and `make test`
  (`4081 passed, 2 skipped, 1 failed, 106 snapshots` in 1019.46 s) with the
  sole failure
  `tests/test_api_request_correlation_properties.py::test_http_request_identifier_obeys_contract`
  (example `supplied='0\x85'`), whose file and
  `episodic/*request_correlation*` modules are byte-identical to `origin/main`
  `3074657e` and which passes with a fresh Hypothesis database; it is
  pre-existing on `main`, not this branch. No new milestone, dependency, or
  schema change.

- Observation: healthy runs can outlive the lease in a shipped configuration.
  Evidence: `charts/episodic/values.local.yaml` sets
  `OPENAI_TIMEOUT_SECONDS: "600"`; `episodic/llm/openai_api/adapter.py` defaults
  `max_attempts` to 3; `DEFAULT_LEASE_SECONDS` is 900. Impact: bounding
  execution is a precondition of scheduling (D3).
- Observation: lease renewal, the first draft's answer to that, is unsafe as
  drafted. Evidence: a reviewer's probe on PostgreSQL 17 forced a renewal to
  overlap a run's final transaction; in 12 of 40 trials a run that had committed
  `succeeded` was then reported as a lost lease, because the renewal waited on
  the row lock and found the run terminal. Impact: D3 was replaced.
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
- Observation: a failure after a draft writes no cost-ledger entry today.
  Evidence: `_execute_run` in `episodic/generation/launcher.py` calls
  `record_failure(run_id, failure, claim=claim)` with no draft, and
  `_write_failure` in `launcher_failure.py` records costs only when a draft is
  passed; only `escalate` passes one. The usage survives in the
  `draft.generated` event alone. Impact: the first revision's test case "cost
  of a finished draft retained" would have failed, and not only for timeouts.
  D14 fixes every path.
- Observation: no evaluator runs in production. Evidence:
  `episodic/api/runtime.py` builds `QualityEvaluatorSet(())`, and
  `QualityEvaluation` has no usage field. Impact: "evaluation times out" is
  reachable only in tests today; the deadline rule is written for the first
  real evaluator, and evaluator usage is out of scope.
- Observation: the provider adapter's timeout and retries are independent of
  the run. Evidence: `episodic/llm/openai_api/adapter.py` sets a per-request
  timeout (30 seconds by default) on a non-streaming `httpx` call and retries
  up to three times with tenacity; `LLMRequest` has no deadline field. Impact:
  a deadline imposed only from outside would cut a paid request short (D13).
- Observation: Table 2 and the SQL disagreed. Evidence: the candidate query
  requires `status = 'running'`, so a `paused` run with an expired lease was
  "reclaimable" in the table and invisible to the query; and the table called a
  lease expired for fifteen minutes "stuck" while the query went on to fail it.
  The table also took its instant from the sweep's clock and the query from the
  caller. Impact: D15.
- Observation: `kubectl` suspension does not stop a running Job. Evidence: the
  Kubernetes CronJob documentation: "This setting does _not_ affect Jobs that
  the CronJob has already started." Deleting the CronJob does remove its Jobs
  and Pods. Impact: D19.
- Observation: Sentry's Python SDK gives the caller no delivery receipt.
  Evidence: its transport queues envelopes in memory on a daemon thread, drops
  on a full queue or a flush timeout, and on HTTP 429 backs off and drops
  without retrying. Impact: the adapter calls the HTTP endpoints itself (D17).
- Observation: a Sentry DSN cannot resolve an issue. Evidence: resolution is a
  `PUT` to the issues API with a bearer token; auto-resolve works in whole
  hours. Monitor issues are the exception: Sentry resolves those itself after
  `recovery_threshold` good check-ins. Impact: recovery of state findings is
  delayed on Sentry and is stated as a limit.
- Observation: `main` gained ADR-0034 for source-intake cancellation. Impact:
  this plan's ADRs take 0035 and 0036, or the next free numbers.
- Observation: 4.4.1 budgeted 65 files and 3,500 lines and merged at roughly
  120 files and 13,000 net lines. Impact: budgets here are set per milestone
  with the measured test-to-production ratio.
- Observation: under D13, a slow provider answer is never in flight at the
  deadline. Evidence: the adapter refuses an attempt whose timeout exceeds the
  remaining execution time, and the evaluator node refuses an evaluator whose
  timeout does not fit; both raise `LLMDeadlineExceededError`, classified as
  `launcher.execution_timeout`. Impact: scenario 3 exercises the pre-attempt
  refusal against a real slow Vidai Mock response, and scenario 5's evaluator
  never returning is realized by a blocking test evaluator whose timeout
  exceeds the remaining deadline at admission. Scenario 4 uses a real
  four-second Vidai Mock latency with a forced first-request HTTP 500; the
  second attempt is refused after the first answer, so exactly one request
  reaches the provider. The outer `asyncio.timeout` backstop stays covered by
  `tests/test_generation_run_deadline.py`.
- Observation: scenario 3's final step reads the recovery report, which does
  not exist until `EP-M3`. Evidence: the step skips with a message naming
  `EP-M3`; the earlier assertions in the scenario still run and fail the test
  if broken. Impact: `EP-M3` replaces the skip with the report assertion as the
  plan's BDD note requires.
- Observation: Vidai Mock `--latency` applies to forced error responses too.
- Observation: the 400-line module limit forced small extraction refactors in
  `EP-M1`. Evidence: `LeaseSettings` environment parsing moved to
  `episodic/api/runtime_config_lease.py`, `OpenAICompatibleLLMConfig` to
  `episodic/llm/openai_api/config.py`, `ClaimerRuntime` to
  `episodic/generation/launcher_claim_context.py`, timeout-cause metric
  recording to `episodic/generation/launcher_observations.py`, and the live
  provider deadline tests to `tests/test_openai_adapter_deadline_live.py`.
  Impact: behaviour is unchanged; the import paths used by callers stay
  available through their existing modules. Evidence: probing 0.5.0,
  `X-Mock-Status: 500` with `--latency 1500` answered after about 1.57 seconds.
  Impact: scenario 4's failed first attempt consumes its configured latency
  before the retry is refused.
- Observation: the candidate query's checkpoint predicate and the post-lock
  recheck both matter only when a sweep's `limit` can be consumed. Evidence: an
  open checkpoint on the earlier-lease run plus another eligible run and a
  `limit` of one; removing `~open_checkpoint` selects the reviewed run, the
  recheck drops it, and the eligible run is not reclaimed. Impact: the pinned
  reviewed-run sequence asserts this ordering and records both
  `reviewed-run-spared` and `limit-below-eligible` events.
- Observation: `ambrleaks` rejects deterministic fixture UUIDs in Syrupy
  snapshots. Evidence: the three `sample_run_ids` entries in
  `test_generation_run_recovery_service.ambr` were reported as
  `[snapshot-uuid]` findings. Impact: snapshots pass through
  `tests.snapshot_redaction.redact_snapshot_uuids` while remaining otherwise
  unchanged.
- Observation: `episodic.api.runtime_config` belongs to Hecate's
  `inbound_adapter` group, so it cannot import an `outbound_adapter` helper.
  Evidence: Hecate rejected the shared pricing-directory resolver when it lived
  in `episodic.cost.pricing_catalogue`. Impact: the resolver lives in
  `episodic/generation/pricing_snapshot_settings.py` under the application
  group, which both composition roots may import.

## Decision log

- D1. Decision: build on the claim token, run session, and real-PostgreSQL
  harness that 4.4.1 delivered. Rationale: all three are on `main` as of
  2026-12-02. The token already fences terminal writes, so this plan adds no
  second fencing mechanism. Date/Author: 2026-11-25, planning agent; updated
  2026-12-11.
- D2. Decision: schedule with a Kubernetes `CronJob` that runs a one-shot
  command every five minutes. Rationale: it adds no dependency, runs with only
  the database credential, gives the operator the same command by hand, and
  produces failures that Kubernetes already reports. The strongest alternative
  is an asyncio loop in the API process. With one replica it would work, and
  at-most-once (D5) makes duplicates harmless. It was rejected because it needs
  start-up and shutdown lifecycle code, runs once per replica and per server
  worker, cannot be run by hand, and is silent when the API is down. Celery
  beat was rejected because neither a worker nor a broker is deployed and beat
  itself requires exactly one scheduler. `pg_cron` was rejected because it
  moves domain transitions into SQL. The sweep is an application service, so a
  Celery task can call it unchanged once Celery owns execution. Date/Author:
  2026-11-25, planning agent. Accepted by the user, 2026-12-18.
- D3. Decision: bound each run by a hard execution deadline derived from its
  lease; do not renew leases. Rationale: the deadline is `lease - margin`,
  enforced with `asyncio.timeout` around the run. The first draft chose renewal
  for faster crash detection. Review falsified it three ways: a renewal can
  race the run's own terminal commit (see `Surprises`); a hung run with a live
  event loop would renew for ever and hold one of four execution slots; and a
  database outage shorter than today's lease would cancel paid provider work
  that needs no database. A fixed deadline has none of these faults and needs
  no new port. Its cost is detection time of about one lease, and that a
  deployment with long provider timeouts must lengthen the lease. Renewal can
  be added later, with an absolute cap, if iterative redrafting (4.4.3) makes
  one lease too coarse. Date/Author: 2026-12-11, planning agent, from design
  review. Accepted by the user, 2026-12-18, with the concern that cancellation
  is only a request; D13 answers it.
- D4. Decision: add `SKIP LOCKED` to the candidate query.
  Rationale: a run row locked by somebody else is either being worked on or
  being reclaimed already; both mean "not mine". 2.6.2 omitted the clause
  because py-pglite could not demonstrate it. The 4.4.1 harness can, and probe
  B did. Plain `FOR UPDATE` with `lock_timeout` was rejected: one locked row
  aborts the batch, and because selection is oldest-first the same row aborts
  every later batch too. Date/Author: 2026-11-25, planning agent.
- D5. Decision: at-most-once is a property of the database effect, not of the
  schedule. Rationale: Kubernetes documents that a CronJob may start two Jobs
  or none and asks that Jobs be idempotent. The guarantee therefore rests on
  one transaction per batch, the row lock, the `running` predicate that
  PostgreSQL re-evaluates on the locked row version, and the terminal guard. No
  advisory lock or leader election is added; neither could strengthen a per-row
  guarantee that already holds. Date/Author: 2026-11-25, planning agent.
- D6. Decision: automatic detection reports and never mutates.
  Rationale: an expired lease is proof under the stated axioms. Age is only
  suspicion. Failing an old pending run automatically could destroy work that a
  queue, a re-offer, or a later claim would still perform. A human may decide
  otherwise, one run at a time (D12). Date/Author: 2026-11-25, planning agent.
- D7. Decision: read liveness through a new, separate port.
  Rationale: `GenerationRunPort` already composes four sub-ports. Reporting is
  a query with its own shape (run, oldest open checkpoint, database time) and
  no place in a unit of work. Adding it to the composite would oblige the
  in-memory adapter to fake a join. Date/Author: 2026-11-25, planning agent.
- D8. Decision: read every non-terminal run and classify it in Python.
  Rationale: the rule stays in one pure function, and there is no SQL prefilter
  whose completeness would need its own proof. The first two drafts read one
  bounded page, oldest first, and returned a total. The user pointed out that
  this conceals: five hundred old but healthy runs, such as long reviews, fill
  the page for as long as they exist, and a newer stuck run behind them is
  counted in the total and never classified. The reader now pages by key
  through the whole set inside one read-only snapshot, and the service keeps
  only counts, the oldest instant per reason, and a few sample identifiers, so
  memory does not grow with the set. A ceiling of 200 pages of 500 remains as a
  guard against a runaway table; reaching it makes the sweep `incomplete`,
  which is a finding at `error` severity and fails the heartbeat, not a quiet
  truncation. Date/Author: 2026-11-25, planning agent; revised 2026-12-18 on
  the user's review.
- D9. Decision: do not isolate candidates with savepoints.
  Rationale: the first draft did. Review showed that rows which fail to load
  raise before any savepoint, that swallowing `RunAlreadyTerminal` under the
  lock would hide a broken invariant, and that no poison row has ever been
  observed. A failing batch now fails the sweep visibly. Revisit only on
  evidence. Date/Author: 2026-12-11, planning agent, from design review.
- D10. Decision: name the operational owner in deployment configuration and
  make the chart refuse to render the schedule without one. Rationale: the
  roadmap requires an owner. A paragraph in a guide can be true of nobody; a
  required value cannot be forgotten. The role is "generation-run recovery
  owner". The value is free text (a team, rota, or address), rendered as an
  annotation and printed in every report. Who that is, and how alerts reach
  them, is the deploying environment's to settle. Date/Author: 2026-11-25,
  planning agent. Accepted by the user, 2026-12-18, with the concern that a
  name does not prove an alert arrives; D16 to D18 and D20 answer it.
- D11. Decision: findings do not change the exit status.
  Rationale: exit status reports whether the sweep ran. If findings failed the
  Job, a single long human review would raise a permanent alarm and hide a
  genuine outage. A failure to deliver alerts is different: it is a fault in
  the sweep's own machinery, and D18 gives it an exit status of its own.
  Date/Author: 2026-11-25, planning agent; amended 2026-12-18.
- D12. Decision: give the owner a command that fails one abandoned pending run.
  Rationale: review found that the runbook pointed at SQL that does not exist;
  the documented manual procedure requires a `running` row. A command that
  reuses the launcher's own claim-then-fail transaction is smaller and safer
  than new handwritten SQL, and it leaves an event. Date/Author: 2026-12-11,
  planning agent, from design review.
- D13. Decision: carry the run's deadline to the provider adapter, and start a
  provider attempt only if its whole timeout fits before that deadline.
  Rationale: the user's concern is exact. `asyncio.timeout` asks a task to
  stop; it cannot make it stop, and it cannot stop a provider. Two things
  follow. First, the control that matters must not depend on cancellation, so
  it sits where requests are sent: the adapter compares the remaining time with
  its own per-attempt timeout before each attempt and raises
  `LLMDeadlineExceededError` if the attempt would not fit. A task that swallows
  every cancellation still cannot begin a paid request after the deadline.
  Second, with that rule a deadline never interrupts a request in flight: each
  attempt runs under a total `asyncio.timeout(timeout_seconds)` in addition to
  HTTPX's per-operation timeouts, so it ends, by answer or by that attempt
  timeout, before the deadline. The outer `asyncio.timeout` of D3 stays as the
  backstop for everything that is not a provider call. Capping a late attempt's
  timeout to the time remaining was rejected: it starts paid work that is
  likely to be cut off. What no client can do is stop a provider that continues
  after the connection closes. That exists today at every timeout; this plan
  adds no new instance of it, counts it, and says so. The same rule applies to
  evaluators: one starts only if its timeout fits. Date/Author: 2026-12-18,
  planning agent, on the user's review. Addendum 2026-12-19: implemented in
  `EP-M1`; the behavioural scenarios realize the refusal paths described under
  `Surprises`.
- D14. Decision: record a draft's cost in the transaction that ends its run,
  on every path. Rationale: the ledger is written today only on success and on
  escalation. A session remembers the draft and its captured event instant
  through a synchronous post-commit hand-off when `draft.generated` becomes
  durable, before validation and before unit-of-work cleanup can be cancelled.
  The failure and cancellation writers reconcile committed `draft.generated`
  events inside their terminal transaction, so a committed draft is billed even
  when the in-memory hand-off is missing. The draft's selected immutable
  pricing snapshot is resolved and embedded in the `draft.generated` payload
  before that event commits, and its pricing pin is committed in a separate
  transaction immediately after `draft.generated`, using the embedded snapshot
  instead of resolving the catalogue again; a process stop between the two
  commits, a pin failure or cancellation, or a later rate card edit or removal
  therefore cannot change the draft's cost, while the committed event's durable
  usage stays intact for terminal or recovery retry, and terminal paths reuse
  an existing pin. A terminal write that cannot price a committed draft rolls
  back rather than committing a terminal state that loses the cost. The session
  hands the billable draft to the terminal writers as soon as the provider
  returns, before the `draft.generated` write can be interrupted by a
  cancellation or deadline, so the terminal transaction costs the in-memory
  draft when its event never committed; a committed event that cannot be
  decoded raises and rolls the terminal write back rather than omitting its
  cost. Before attempting a terminal transaction while holding an in-memory
  billable draft, the failure writer commits a `draft.generated` event carrying
  the provider response, usage, and any pricing snapshot selected before an
  interrupted event write, in a separate best-effort transaction guarded by the
  invoking claim under the run's row lock, so the usage is durable before an
  expired-lease sweep can terminate the run; a failed preservation is retried a
  bounded number of times with the worker's usage hold kept open. The worker
  opens that hold on the run row in `initialize` before it claims the run, so a
  sweep cannot overtake the window before hold acquisition; the hold is
  released once the usage is durable, and whether a session factory can serve
  two concurrent sessions is probed rather than inferred from the connection
  URL. A reclaimed run has no session, so the sweep reads the usage back from
  the run's `draft.generated` events and records it in the reclaiming
  transaction. Pricing and billing use the captured call start when the
  provider recorded one and the event's `occurred_at` otherwise; only the
  terminal run and event transition uses the reclaiming sweep's instant.
  `pinned_at` remains the wall-clock time the pin row was created. The event
  payload stores the provider call's detailed usage as `provider_call_usage`
  (metrics such as cached and audio tokens, source, completeness, start
  instant, and latency), so a reclaimed draft is priced from the same facts as
  an in-process path. Events written before that field fall back to the
  aggregate `usage` tokens; a malformed usage object is counted as unledgered
  rather than guessed. Each path is atomic with the one terminal transition a
  run can have, so the cost is recorded exactly once. Writing the ledger
  immediately after the provider call was rejected: it would split cost from
  outcome across two transactions and need its own idempotency. Date/Author:
  2026-12-18, planning agent, on the user's review; amended 2026-12-28 after
  assessment `EP480-06fdf9f7-20261228T170234Z`; amended 2026-12-29 after
  assessments `EP480-27e83b8a-20261229T000000Z`,
  `EP480-f8e478dd-20261229T000000Z`, `EP480-49679d95-20261229T063100Z`,
  `EP480-97e58eff-20261229T111500Z`, `EP480-4e3a5c58-20261229T140300Z`, the two
  findings on `f3e2384f`, and (recorded under the revision note) the
  assessments on `e707fb0e` through `cd93da8c`.
- D15. Decision: define reclaimability once, in the domain, and test the SQL
  against it. Rationale: two statements of one rule had already drifted (see
  `Surprises`). `is_reclaimable` states the rule: status `running`, a lease
  that is not null and is at or before the instant, and no checkpoint in
  `created`. The classifier calls it; a property test requires the SQL
  candidate query to select exactly the runs it accepts. Both take the same
  instant, the database's `now()` read in the observation snapshot, so the
  sweep's own clock decides nothing. How long a lease has been expired no
  longer changes a run's verdict: it is reclaimable either way. A reclaimable
  run that the sweep did not reclaim is a finding about the sweep,
  `reclaim.backlog`, and is computed after reclamation from the identifiers
  actually failed. The sweep also passes the observed reclaimable identifiers
  as the optional `run_ids` allow-list to `fail_expired_leases`, so a run that
  becomes reclaimable between observation and action waits for the next sweep:
  the refusal count, report, and terminal writes share one candidate set.
  Date/Author: 2026-12-18, planning agent, on the user's review; addendum
  2026-12-20 recorded the observed-candidate binding after assessment.
- D16. Decision: add an operational alerting port whose unit is the finding.
  Rationale: the user asked for a provider-neutral contract. A finding is a
  condition somebody must act on, identified independently of any run and of
  any provider. The contract is level-triggered: each sweep publishes one
  snapshot that says, for every condition in a fixed catalogue, whether it is
  active or clear. A stateless process cannot remember what it sent, and it
  does not need to: a lost snapshot is repaired by the next, a repeated one is
  the same statement, and a condition that clears is stated as clear, not
  inferred from silence. Things that happen once, such as a reclamation, are
  occurrences with their own identifier, so that a retry does not duplicate
  them. A heartbeat is a second, separate port, because "the sweep did not run"
  is the one finding the sweep cannot publish. Delivery returns a receipt and
  does not raise. Alerting is kept apart from metrics, logs, and spans, which
  stay exactly as they are; the default adapter writes findings through the
  existing logging port. The full contract is in `Interfaces and dependencies`.
  Date/Author: 2026-12-18, planning agent, on the user's instruction.
- D17. Decision: Sentry is the provisional first provider, reached over HTTP
  with `httpx`, not through `sentry-sdk`. Rationale: the port's contract needs
  a receipt for each delivery, and the SDK cannot give one (see `Surprises`). A
  short-lived Job is the SDK's worst case: whatever is still queued at exit is
  lost unless a flush wins a race. Two documented endpoints suffice: the cron
  check-in URL and the envelope endpoint. Calling them directly yields an HTTP
  status per request, a payload that contains only what the adapter wrote, and
  no new dependency. The cost is a small handwritten client, which `EP-M0`
  checks against the published protocol. Adopt the SDK instead if the
  application later takes Sentry for error tracking generally. Sentry's
  suitability is qualified in `Sentry qualification`; in short, it fits the
  heartbeat well, notifies adequately on a new finding, and is weak on recovery
  and on assured delivery. "Provisional" means that the port, the catalogue,
  and the log adapter are the commitment, and the Sentry adapter is replaceable
  without touching them. Date/Author: 2026-12-18, planning agent.
- D18. Decision: make reachability a recorded act, and make delivery failure
  visible outside the provider. Rationale: no code in this repository can
  observe whether a person was notified. Three measures narrow the gap. The
  command `episodic-run-recovery alert-test` sends a marked test finding and
  heartbeat through the configured provider and reports the receipt. The chart
  refuses to render a sweep that reclaims unless `alertRouteVerifiedOn` holds
  the date on which the owner acknowledged such a test; it is an attestation,
  deliberately awkward to supply without doing the test. And a sweep whose
  alerts were not delivered exits with status 3 after reporting, so the Job
  fails where kube-state-metrics, not Sentry, can see it. Date/Author:
  2026-12-18, planning agent, on the user's review.
- D19. Decision: give the sweep a real stop, and a refusal to act on
  implausible input. Rationale: suspension stops the next Job, not the current
  one. The stop procedure therefore deletes the running Jobs as well, and the
  command handles `SIGTERM` by cancelling the sweep: the open batch rolls back,
  committed batches stand, and a report with outcome `interrupted` is printed.
  Because each batch is one transaction, a kill at any instant leaves no
  half-reclaimed run. Separately, one API pod can orphan at most four runs per
  crash, so a sweep that finds more than twenty expired leases is more likely
  looking at a clock fault or a bad release than at five dead pods. It refuses
  to reclaim any of them, raises a critical finding, and leaves the decision to
  the owner, who can rerun by hand with a higher `--max-reclaim`. A reclamation
  that has committed cannot be undone, and the runbook says so. Date/Author:
  2026-12-18, planning agent, on the user's review.
- D20. Decision: state which alerts must still be evaluated independently, and
  hand them to the infrastructure roadmap. Rationale: an alert path cannot
  report its own failure, and several faults occur where this process is not
  running. `Independent infrastructure alerts` lists them. Roadmap items 6.3.2
  and 6.3.4 gain a line each that names this list. Date/Author: 2026-12-18,
  planning agent.

## Outcomes & retrospective

Completed 2026-12-20; assessment repairs completed 2026-12-28. All milestones,
EP-M0 to EP-M6, delivered the behaviour described in the purpose: runs execute
under a lease-derived deadline enforced at the provider and evaluator boundary;
expired leases are reclaimed once per run by the scheduled command; every
non-terminal run is observed and stuck states are reported without mutation;
draft costs survive every terminal path; findings and heartbeats reach the log
and optional Sentry provider with receipts; and the Helm chart requires an
owner before enabling the CronJob and an acknowledgement date before
reclaiming. The first 2026-12-28 assessment repairs added a one-second provider
start headroom with a send-boundary recheck shared with start-up validation;
made a collaborator `TimeoutError` an error report while preserving
`interrupted` for the sweep's own timeout; made Sentry envelope delivery
concurrent and reserved a heartbeat-finish share of the alert phase; and
included descendant and `subPath` pricing mounts in the CronJob. The follow-up
assessment repairs protected the draft cost hand-off with a synchronous
post-commit callback and committed-event reconciliation, preserved the captured
call or event instant for pricing and billing during delayed reclamation while
keeping the sweep instant for the terminal transition, and normalized and
validated Helm pricing paths so equivalent non-canonical paths mount the same
directory and relative paths are rejected. The 2026-12-29 repairs pinned a
draft's pricing snapshot immediately after its event, split that pin into its
own transaction so a pin failure or cancellation cannot roll back the committed
draft usage, and rejected `..` pricing and mount paths in the enabled recovery
CronJob. The latest 2026-12-29 repair records the billable draft before the
`draft.generated` event write can be interrupted, strips the embedded pricing
snapshot from public event responses, and refuses an in-process terminal write
whose committed draft event cannot be decoded. The follow-up repair preserves
an in-memory billable draft's provider response and usage in a
`draft.generated` event before the terminal transaction can fail, carrying any
selected pricing snapshot so recovery still costs or counts it at the original
rates. Lessons: admission before instrumentation needs a send-boundary recheck
and explicit headroom; separate findings and heartbeat-finish phase budgets
keep one slow delivery path from starving the other; cost chronology must
follow the captured call instant, not the delayed terminal transaction; a side
effect that must not lose an already-paid event belongs in a separate
transaction after that event commits; when a terminal transaction that prices
an in-memory draft can fail, make that draft's usage and selected pricing
snapshot durable in event state first so an expired-lease sweep can never
overtake it.

What went well: one eligibility rule is shared between Python and SQL and
checked by a property test; transactional batch reclamation kept stop and
partial-failure semantics simple; and alerting isolation meant provider
failures never affected reclamation. Lessons: pytest-bdd evaluates step
annotations, so the shared context needs a runtime import in the step plugin;
full-suite logging tests need level preservation and cannot reset the shared
femtologging manager; and the duplication gate drove shared production and test
helpers. Remaining limits: a reclaimed run is failed rather than retried;
pending runs still need an operator; provider route acknowledgement and the
independent alerts of D20 remain deployment or roadmap work; and checkpoint
expiry is roadmap item 2.6.6.

## Context and orientation

Inspected revision: `e35f94f7` on `main` (2026-12-18).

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

The provider call is made by `OpenAICompatibleLLMAdapter` in
`episodic/llm/openai_api/adapter.py`: a non-streaming `httpx` request with a
total per-attempt timeout in addition to HTTPX's per-operation timeouts,
retried by tenacity on transport and transient provider errors. The session
then commits a `draft.generated` event whose payload holds the model and token
usage (`draft_generated_payload` in `launcher_support_events.py`). Cost-ledger
entries are written by `record_costs` in `launcher_persistence.py`, inside the
terminal transaction; the failure and cancellation writers reconcile committed
draft events and use the captured call or event instant for pricing and billing.

If the process stops gracefully, the launcher fails outstanding runs with
`launcher.shutdown`. If it does not, the run is orphaned.

### What guards a run's writes

Every mutating store path resolves the run through `_require_mutable_run`,
which takes `FOR UPDATE` on the run row and raises `RunAlreadyTerminal` if the
run has ended. A terminal status update must also carry the stored
`claim_token`, or `require_terminal_claim` raises `RunClaimMismatch`. Together
these are the _fence_: a worker that wakes after reclamation is refused, and
because its script write shares that transaction, the script is rolled back too.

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
where `status = 'running'` already supports it. During implementation the port
gained an optional `run_ids` allow-list defaulting to `None` (no filter), so
the recovery service can bind reclamation to its observed candidate set without
changing existing callers; see D15 and the 2026-12-20 revision note.

### Deployment

The chart in `charts/episodic` deploys one API `Deployment` with one replica.
No worker, beat, `CronJob`, or alert rule exists in the repository.

### Observability as it stands

`episodic/observability` defines `MetricsPort`, `ValueMetricsPort`, and
`TracerPort`, with no-op defaults and structured-log implementations chosen by
`configure_structured_observability` from `EPISODIC_LOG_LEVEL`. Metrics and
spans leave the process as JSON log lines through the logging port
([ADR-0025](../adrs/adr-0025-central-logging-port.md)); span attributes pass
an allow-list that excludes run identifiers. There is no metrics or tracing
backend, no OpenTelemetry, and no alerting code. The developers' guide states
alert conditions for uploads in prose; roadmap section 6.3 holds the cluster
work (Loki, Prometheus, Tempo, alert routing), all open.
`tests/test_helm_chart_contract.py` shells out to `helm template` and asserts
the exact ordered tuple of kinds that the local values render.

### Testing landscape

`pytest`, `pytest-bdd` (`tests/features`, `tests/steps`), Hypothesis with
per-test settings, and Syrupy. SQL tests use py-pglite, which serves one
connection; fixtures are in `tests/fixtures/database.py`.
`tests/canonical_storage/_postgres_claim_race_support.py` runs two-connection
tests when `EPISODIC_TEST_POSTGRES_DSN` names a disposable server whose
database name ends in `_test`, and skips otherwise.
`tests/steps/vidaimock_harness.py` starts Vidai Mock, an offline
OpenAI-compatible server, with `--isolated`; local runs need `vidaimock` 0.2.8
or newer. pytest-timeout is 180 seconds. Lease helpers are in
`tests/canonical_storage/_generation_run_lease_support.py`.

Other gates that bite: `interrogate` (docstring coverage at 100%), Skylos
(dead-code detection in strict mode; a symbol with no caller fails it), the
nose duplication gate, and Hecate.

### Headroom

Current line counts: `launcher_claim.py` 396, `launcher.py` 363,
`launcher_persistence.py` 361, `launcher_scheduling.py` 350, `api/runtime.py`
350, `generation_run_ports.py` 344, `api/runtime_config.py` 330,
`launcher_runtime_views.py` 310, `storage/generation_run_lease_reclamation.py`
289. New behaviour must live in new modules; `launcher.py` can take the few
lines that wrap the graph run.

### Budget survey

| Plan  | Budget                | Outcome                                               |
| ----- | --------------------- | ----------------------------------------------------- |
| 2-6-1 | 18 files, 1,400 lines | Within; property test trimmed at 400 lines.           |
| 2-6-2 | 32 files, 2,200 lines | Raised once to match the enumerated file count.       |
| 2-2-7 | 50 files, 3,200 lines | Split trigger passed and recorded; a module split.    |
| 4-4-1 | 65 files, 3,500 lines | Exceeded: about 120 files and 13,000 lines (its D17). |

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
- ADR-0017, ADR-0024, ADR-0027, ADR-0029, ADR-0031, and ADR-0033; ADR-0025
  (logging port) and ADR-0032 (cost accounting ports) for `EP-M1` and `EP-M4`.
- `docs/developers-guide.md`: "Observability port abstractions", "Structured
  orchestration metrics", and "Logging".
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

Research for the second revision is summarized under `Sentry qualification` and
`Artefacts and notes`, with its sources.

Sources: <https://riverqueue.com/docs/maintenance-services>,
<https://hexdocs.pm/oban/2.9.1/lifeline.html>,
<https://docs.celeryq.dev/en/stable/userguide/periodic-tasks.html>,
<https://kubernetes.io/docs/concepts/workloads/controllers/cron-jobs/>,
<https://www.postgresql.org/docs/current/transaction-iso.html>, and
<https://martin.kleppmann.com/2016/02/08/how-to-do-distributed-locking.html>.

## Conformance basis

There is no Terms of Reference for this item. Upstream artefacts, at revision
`e35f94f7`:

- `docs/roadmap.md`, item `2.6.5`.
- `docs/episodic-podcast-generation-system-design.md`, "Hexagonal architecture
  enforcement", which names scheduler entry points as inbound adapters, and
  "Source-to-script vertical slice".
- ADR-0017, which defers automatic recovery; ADR-0024, which defers scheduling
  to this item; ADR-0027; ADR-0031; ADR-0032; and ADR-0029, whose negative
  consequences record that reclamation must not act on a stale lease during
  evaluation.
- The user's review of 2026-12-18, which is the source of `REQ-alert` and of
  the six gaps marked "review" below.

Requirements derived from them:

- `REQ-schedule`: expired leases are reclaimed on a timer, without an operator.
- `REQ-once`: each expired run is failed at most once, with exactly one event.
- `REQ-stuck`: a run that is stuck, rather than expired, is detected.
- `REQ-owner`: resulting failures have a named operational owner.
- `REQ-hex`: policy, ports, and adapters stay separate.
- `REQ-alert`: findings reach an alert provider through a provider-neutral
  port, with Sentry first; logging, metrics, and tracing contracts are
  preserved; delivery cannot compromise reclamation or detection.

Gaps:

- `GAP-unbounded`: a healthy run can outlive its lease.
- `GAP-no-timer`: nothing calls `fail_expired_leases`.
- `GAP-blocked-sweep`: one locked row blocks a whole batch.
- `GAP-pending`: unclaimed runs are invisible and have no remedy.
- `GAP-no-owner`: nobody is responsible for reclaimed or stuck runs.
- `GAP-paid-overrun` (review): cancellation does not guarantee that paid work
  stops before the lease expires.
- `GAP-cost` (review): a draft's cost is lost when its run fails later.
- `GAP-hidden` (review): a bounded page can conceal newer stuck runs.
- `GAP-disagree` (review): classification and SQL selection differ.
- `GAP-unrouted` (review): naming an owner does not show alerts reach them.
- `GAP-running-job` (review): suspension does not stop a running Job.

Trace:

```plaintext
GAP-unbounded     -> D3,D13     -> EP-M1 -> INV-BOUND
GAP-paid-overrun  -> D13        -> EP-M1 -> INV-NOSTART (residue: AXIOM-PROVIDER)
GAP-cost          -> D14        -> EP-M1, EP-M3 -> INV-COST
REQ-once          -> D4,D5      -> EP-M2 -> INV-ONCE, INV-FENCE
GAP-blocked-sweep -> D4         -> EP-M2 -> INV-SKIP
REQ-stuck         -> D6,D7,D8   -> EP-M3 -> INV-TOTAL, INV-READONLY
GAP-hidden        -> D8         -> EP-M3 -> INV-COMPLETE
GAP-disagree      -> D15        -> EP-M3 -> INV-AGREE
GAP-pending       -> D6,D12     -> EP-M3 -> scenario "a lost pending run"
REQ-alert         -> D16,D17    -> EP-M4 -> INV-ALERT-ISOLATED, INV-ALERT-CLOSED,
                                            INV-SNAPSHOT
REQ-schedule      -> D2,D11     -> EP-M3, EP-M5 -> end-to-end command test
GAP-no-timer      -> D2         -> EP-M5 -> Helm contract tests
REQ-owner         -> D10        -> EP-M5 -> Helm refusal test
GAP-unrouted      -> D16,D18,D20 -> EP-M4, EP-M5 -> alert-test, attestation test
                                            (route beyond the provider: open)
GAP-running-job   -> D19        -> EP-M3, EP-M5 -> INV-STOP, mass-expiry test
REQ-hex           -> D7,D16     -> every milestone -> make lint (Hecate)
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

A sweep takes one instant `now`: the database's clock, read in the observation
snapshot. Preconditions are a positive batch size and a positive reclaim limit;
violations raise `ValueError` before any query. A missing or mistyped setting
fails the command with status 2.

A sweep then has four phases in a fixed order: observe, reclaim, report, and
alert. Each phase can fail without undoing an earlier one.

### Invariants and lemmas

- `INV-ONCE` (`REQ-once`): over any interleaving of sweeps, claims, and worker
  writes, a run has at most one terminal transition and at most one
  `run.failed` event.
- `INV-FENCE` (`REQ-once`): once a run is terminal, no later claim, event,
  status, or script write for that run commits.
- `INV-BOUND` (`GAP-unbounded`): the launcher requests cancellation of a run no
  later than `lease - margin` after it began executing, and the claim instant
  is never earlier than that beginning. So the request precedes lease expiry by
  at least the margin on the worker's clock. This bounds a request to stop, not
  the stopping.
- `INV-NOSTART` (`GAP-paid-overrun`): for a request that carries a deadline,
  the adapter begins an HTTP attempt only if the time remaining is at least its
  per-attempt timeout plus the one-second provider start headroom. Admission is
  checked before retry scheduling and again at the send boundary after
  instrumentation starts, so delay between admission and the POST cannot make
  the enclosing deadline interrupt an admitted request. Each attempt is bounded
  in total by that timeout, so no attempt begins after the deadline and none is
  still awaited at it, whether or not any task honours cancellation.
- `INV-COST` (`GAP-cost`): for each `draft.generated` event of a run that has
  reached a terminal status, the cost ledger holds exactly one set of entries,
  committed in the transaction that made the run terminal. This holds for
  success, escalation, failure, deadline, cancellation, and reclamation. The
  draft's selected immutable pricing snapshot is embedded in the
  `draft.generated` payload before that event commits, and its pricing pin is
  committed in a separate transaction immediately after the event, so a process
  stop between the commits and later card edits or removal cannot change what
  the draft resolves to, while a pin failure or cancellation leaves the
  committed event's usage durable for terminal or recovery retry; pinning and
  recovery reuse the embedded snapshot, a terminal path reuses that pin when
  present, and it rolls back rather than committing a terminal state without
  the cost. The session records the billable draft as soon as the provider
  returns, before the `draft.generated` write can be interrupted, and the
  terminal transaction costs that in-memory draft when no committed event
  carries its provider response identifier; the initial `draft.generated` event
  write and any cancelled cleanup of its unit of work run under the same hold
  guard as the first preservation attempt, refreshed with the selected pricing
  snapshot, so a stalled cleanup cannot let the hold lapse before the failure
  handler starts; a committed draft event that cannot be decoded refuses the
  terminal write so the run stays non-terminal for recovery to count and alert.
  Before the terminal transaction is attempted while the session holds an
  in-memory draft, a `draft.generated` event carrying its provider response,
  usage, and any pricing snapshot selected before the interrupted write is
  committed in a separate best-effort transaction guarded by the invoking claim
  (unless a committed event already names that response), so the usage is
  durable before an expired-lease sweep can reclaim the run; a failed terminal
  transaction retries that preservation before propagating, and recovery costs
  the preserved snapshot rather than a changed catalogue. When preservation
  keeps failing, the launcher retains the draft in `RetainedDraftUsage` and
  spools it as a suspended `workflow_checkpoints` row with its claim proof and
  pricing snapshot, so usage that outlives the process's hold or the process
  itself is replayed into the reclaiming transaction before `run.failed` and
  costed exactly once. The public event response omits the embedded
  `pricing_snapshot` while the stored event keeps it, and the durable spool
  hand-off carries the selected snapshot and the event's pricing instant even
  when a spool offer made before selection is still in flight or already
  committed: a refused-re-arm offer that was requested causes the guard refresh
  to commit a dedicated pricing hand-off row carrying the selected snapshot and
  event instant before the writer may append its event, so the selected
  snapshot and event instant are durable from that commit onward, which the
  writer awaits before appending the event; if the process exits after
  selection but before the hand-off row commits, only earlier committed facts
  survive and recovery costs them against the catalogue in force at recovery
  (an offer made before selection carries no snapshot and is replayed at its
  captured provisional instant). A hand-off row that cannot commit aborts the
  event write and keeps the retained draft and its hold. A committed draft
  event drains outstanding spool offers and resolves the run's rows before the
  writer returns, and the terminal success transaction replays any row still
  suspended in that same transaction before it applies the terminal status, and
  the failure writer's authorized terminal transaction replays through the same
  typed `GenerationRunUsageReplayPort` capability before its terminal write, so
  a transient resolution failure cannot turn a successful run into a failed
  one; recovery costs the preferred row of either spool workflow type once and
  resumes every grouped row, and a save merges an existing suspended row by
  preferring a snapshot-bearing payload and then the later captured instant, so
  an older offer cannot downgrade the row. A failed spool save counts as a
  hand-off only when a committed row of either workflow type is resolved or its
  payload is identical to or dominates the offered record
  (`is_spooled(…, expected=…)` and `payload_covers`), so a provisional row
  cannot let shutdown drop the retained draft and its hold. The entries'
  pricing card selection, billing period, and `recorded_at` values use the
  captured call start instant when the provider recorded one and the event's
  `occurred_at` otherwise; the billing period is that instant's UTC calendar
  month. A delayed reclamation therefore does not reprice an old draft with a
  later card or billing month.
- `INV-REVIEW`: a run with an open checkpoint is never reclaimed.
- `INV-SKIP` (`GAP-blocked-sweep`): a candidate whose row another transaction
  has locked does not delay or prevent reclamation of the other candidates.
- `INV-TOTAL` (`REQ-stuck`): every non-terminal observation maps to exactly one
  of healthy, reclaimable, or stuck with one reason, and no observation with
  missing optional fields raises.
- `INV-AGREE` (`GAP-disagree`): for any set of runs and any instant, with no
  row locked, the runs that `fail_expired_leases` fails are exactly those that
  `is_reclaimable` accepts.
- `INV-COMPLETE` (`GAP-hidden`): a sweep whose report says
  `"observation_complete": true` classified every run that was non-terminal in
  its snapshot. Otherwise the outcome is `incomplete` and says so.
- `INV-READONLY`: observing changes no row.
- `INV-SNAPSHOT` (`REQ-alert`): a published snapshot names every state
  condition in the catalogue exactly once, as active or clear, and is a pure
  function of the sweep's report.
- `INV-ALERT-ISOLATED` (`REQ-alert`): the rows a sweep commits, and the report
  it prints, are the same whether the alert and heartbeat adapters succeed,
  fail, raise, or hang. Alerting takes at most its time budget. The findings
  and heartbeat-finish delivery calls use separate reserved budgets within that
  phase, and all active Sentry envelopes are dispatched concurrently so one
  slow finding cannot starve a later occurrence or the heartbeat finish.
- `INV-ALERT-CLOSED` (`REQ-alert`): a provider payload contains only keys from
  the adapter's allow-list and values drawn from the catalogue, from counts,
  from instants, or from deployment configuration. No run, episode, or tenant
  identifier, no stored text, and no exception message can appear in one.
- `INV-STOP` (`GAP-running-job`): a sweep interrupted at any await leaves each
  run either reclaimed in full, with its event and cost, or untouched.
- `L-BOUND`: a sweep issues at most 200 observation queries, reclaims at most
  `max_reclaim` runs, and reclaims none if more than that are reclaimable.
- `L-INSTANT`: every terminal run and event timestamp one sweep writes equals
  that sweep's `now`. Cost-ledger, provider-call, and roll-up timestamps and
  pricing-card selection and billing period use the draft's captured call or
  event instant instead; a pin row's `pinned_at` remains wall-clock
  pin-creation metadata rather than a pricing instant. The draft's selected
  immutable pricing snapshot is embedded in `draft.generated` and its pricing
  pin is committed in a separate transaction immediately after that event, so a
  process stop between the commits and a later card edit or removal cannot
  change the selected card and a pin failure cannot roll back the draft event.
- `L-CONFIG`: start-up accepts a configuration only if one provider attempt
  plus its start headroom fits: `provider timeout + 1s <= lease - margin`. It
  logs a warning when the full retry schedule (each attempt plus headroom) does
  not fit, because `INV-NOSTART` will then decline a retry.

### Axioms (trusted, not verified here)

- `AXIOM-PG`: PostgreSQL Read Committed re-evaluates the row predicate after a
  lock wait, and `SKIP LOCKED` skips locked rows. Source: PostgreSQL manual
  13.2. Boundary: the candidate query. Exercised by real-PostgreSQL tests.
- `AXIOM-PGLITE`: py-pglite serializes sessions, so it cannot exhibit
  contention.
- `AXIOM-CLOCK`: the sum of clock skew between an API pod and the database,
  event-loop stall, and cancellation unwinding stays below the margin (60
  seconds). The sweep's pod is not part of it. The loop's monotonic clock
  advances at wall-clock rate; a suspended virtual machine breaks this. If the
  axiom fails, `INV-FENCE` still holds and only a worker's effort is lost.
- `AXIOM-TIMEOUT`: `asyncio.timeout` cancels the enclosing task at its
  deadline, converts only its own cancellation to `TimeoutError`, and leaves an
  external cancellation intact. Source: CPython documentation; probe A.
- `AXIOM-LANGGRAPH`: LangGraph propagates an external task cancellation as
  `CancelledError`, and reports a node's self-raised one as
  `NodeCancelledError`. Probe A, LangGraph 1.2.24.
- `AXIOM-CRON`: a CronJob may run a Job zero, one, or more times per tick.
- `AXIOM-HTTPX`: HTTPX's configured `timeout` bounds individual connect, read,
  write, and pool operations rather than a request's total elapsed time. The
  adapter adds a total `asyncio.timeout(timeout_seconds)` around each attempt
  and converts expiry of that scope to `httpx.ReadTimeout`; HTTPX's own
  timeouts still propagate. Boundary: the adapter's `_post_with_total_timeout`.
  If it fails, `INV-BOUND` closes the connection at the deadline.
- `AXIOM-PROVIDER`: a provider may complete and charge for a request after the
  client has timed out or disconnected, and a non-streaming client then learns
  no usage. Nothing here verifies or prevents it. Its extent is bounded by
  `INV-NOSTART` to requests that were started in time and then exceeded their
  own timeout, and it is counted by the adapter's outcome telemetry.
- `AXIOM-KUBE`: deleting a Job terminates its Pods with `SIGTERM`, a grace
  period, and then `SIGKILL`; suspending a CronJob does not affect a Job that
  has started. Source: Kubernetes documentation.
- `AXIOM-SENTRY`: Sentry accepts the check-in and envelope requests described
  in `Artefacts and notes`, groups events that share a fingerprint, and raises
  and resolves monitor issues by its thresholds. Checked once in `EP-M0` and at
  each rollout by `alert-test`; not exercised in CI.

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
  `L-INSTANT` is also checked by
  `tests/canonical_storage/test_generation_run_recovery_cost_instants.py`,
  which asserts the terminal run and failure event carry the sweep instant
  while captured-instant cost rows carry the draft's call or event instant.
- Obligation: `INV-SKIP`. Method: a real-PostgreSQL test in which a second
  connection holds the oldest candidate's lock, and a compiled-SQL assertion,
  run everywhere, that the candidate statement ends in
  `FOR UPDATE SKIP LOCKED`. Evidence: other candidates are failed within the
  lock timeout and the held one is unchanged. Negative control: drop the
  clause; the first test must time out on the lock and the second must fail.
- Obligation: `INV-BOUND`, `L-CONFIG`. Method: unit tests of the deadline
  wrapper with a short real deadline, a parameterized table for the
  configuration rule (including the one-second provider start headroom), and a
  behavioural test with Vidai Mock latency. A fake clock cannot drive
  `asyncio.timeout`, so tests use deadlines of tens of milliseconds. Artefacts:
  `tests/test_generation_run_deadline.py` and
  `tests/test_runtime_config_lease.py`. Cases: work finishes in time; deadline
  fires (category `launcher.execution_timeout`, run failed); shutdown
  cancellation arrives first (stays `launcher.shutdown`); inner `TimeoutError`
  from the work itself (not reclassified); deadline and shutdown coincide.
  Negative controls: convert every caught `TimeoutError` without the
  `scope.expired()` guard; compute the deadline as the full lease. Both
  controls were run and their failing assertions are recorded in the 2026-12-28
  assessment repair note.
- Obligation: `INV-NOSTART`. Method: unit tests of the adapter with an
  `httpx.MockTransport` that counts requests and a fake monotonic clock, plus a
  Hypothesis property over timeout, attempt count, and time already spent, and
  one behavioural scenario with Vidai Mock. Artefacts:
  `tests/test_openai_adapter_deadline.py`, the Hypothesis and Vidai Mock cases
  in `tests/test_openai_adapter_deadline_live.py`, and the
  instrumentation-delay send-boundary case in
  `tests/test_openai_adapter_send_boundary.py`. Oracle: the number of requests
  the transport saw must equal the number of attempts whose start time satisfies
  `remaining >= timeout + headroom`, and the send-boundary test must make zero
  requests when instrumentation consumes the headroom. Cases: no deadline
  (behaviour unchanged, the characterization case); first attempt does not fit
  (zero requests); a retry does not fit (one request, then
  `LLMDeadlineExceededError` chained from the transient error); a slow stream
  whose per-chunk progress never trips HTTPX's inactivity timeout but exceeds
  the total attempt timeout (failed as a transient timeout after one request);
  the decisive case, a caller that catches and ignores `CancelledError` and
  calls again after the deadline (zero further requests). Negative controls:
  compare against zero instead of the timeout plus headroom; check once before
  the retry loop instead of before each attempt. Both controls were run and
  their failing assertions are recorded in the 2026-12-28 assessment repair
  note.
- Obligation: `INV-COST`. Method: a parameterized test over the six ways a run
  can end after a draft, each asserting the ledger rows for the run and that
  they share a transaction with the terminal status, by failing the status
  write and observing no ledger row. Artefacts:
  `tests/test_generation_run_failure_costs.py` and, for reclamation,
  `tests/canonical_storage/test_generation_run_recovery_costs.py`. The cases
  for failure, deadline, and cancellation are red on `main` today, which is the
  evidence that the gap is real. Also: an invalid-TEI draft is still costed; a
  run with no draft writes no entry; a second failure write after escalation
  writes nothing more; a reclaimed draft with cached and audio usage metrics is
  priced from the persisted `provider_call_usage` details. Additional
  assessment-repair coverage:
  `tests/test_generation_run_launcher_quality_ownership.py` cancels or fails
  the unit of work after the draft commit and still observes the cost;
  `tests/test_generation_run_failure_reconciliation.py` verifies that a
  terminal failure reconciles a committed `draft.generated` event when no
  in-memory draft is supplied; `tests/test_cost_recorder_instants.py` verifies
  the recorder's explicit pricing and roll-up instants;
  `tests/canonical_storage/test_generation_run_recovery_cost_instants.py`
  exercises a rate change and month boundary during delayed reclamation;
  `tests/test_generation_run_draft_usage_preservation.py` blocks the draft
  event write, cancels the run, fails terminal pricing, and runs recovery,
  verifying the paid usage is costed rather than lost; its fallback cases
  remove or edit the pricing card after preservation and assert the selected
  snapshot still prices recovery.
  `tests/canonical_storage/test_generation_run_recovery_preservation_race.py`
  holds a worker after its failed terminal transaction rolls back on real
  PostgreSQL, lets a recovery sweep run between rollback and preservation, and
  asserts the draft event and cost survive. The usage-hold race tests in
  `tests/canonical_storage/test_generation_run_recovery_usage_hold_race.py`,
  `test_generation_run_recovery_hold_acquisition_race.py`,
  `test_generation_run_recovery_failed_preservation_race.py`, and
  `test_generation_run_recovery_unix_socket_hold_race.py` hold a worker across
  the post-claim, post-provider-return, post-rollback, and Unix-socket windows
  and assert a sweep skips the held run; the failed-preservation case then lets
  a later attempt preserve and a later sweep cost the draft. Negative control:
  pass `session.draft` (set after validation) instead of the billable draft,
  place preservation after the terminal transaction, or drop the embedded
  snapshot; the mutations were run and their failing assertions are recorded in
  the assessment repair notes.
- Obligation: `INV-TOTAL`. Method: Hypothesis over observations, policies, and
  instants, with a parameterized table for each boundary (one second below, at,
  and above each threshold) and for each nullable field. Artefact:
  `tests/test_generation_run_liveness.py`. Oracle: a handwritten decision
  table, not the function's own branches. Non-vacuity: `event` per reason, and
  a pinned witness per reason. Negative control: swap two precedence rules.
- Obligation: `INV-AGREE`. Method: a Hypothesis property on py-pglite. Generate
  up to eight runs over every status, a lease that is null, before, equal to,
  or after the instant, and checkpoints in every checkpoint status; classify
  each from the reader's observation, then call `fail_expired_leases` with the
  same instant and a limit above the count. The two sets of identifiers must be
  equal. One connection suffices, because the claim excludes locked rows.
  Artefact:
  `tests/canonical_storage/test_generation_run_eligibility_agreement.py`. A
  service test in `tests/test_generation_run_recovery_observation.py` also
  makes a second run eligible after observation and asserts that the sweep
  leaves it for the next pass, keeping the observed-candidate allow-list
  aligned with the guard and report. Non-vacuity: `event` must show non-empty
  agreement and each excluded shape (`paused` with an expired lease, lease
  equal to the instant, open checkpoint). Negative controls: change `<=` to `<`
  in the predicate; drop the status test from `is_reclaimable`.
- Obligation: `INV-COMPLETE`. Method: a reader test that seeds more runs than
  one page with the only stuck run last in key order and a page size of two,
  and asserts that it is reported; a service test in which the ceiling is
  reached and the outcome is `incomplete`. Artefact:
  `tests/canonical_storage/test_generation_run_liveness_reader.py`. Negative
  control: stop after the first page.
- Obligation: `INV-SNAPSHOT`, `INV-ALERT-CLOSED`. Method: Hypothesis over
  reports, asserting that the snapshot names each catalogue condition once and
  that the Sentry adapter's request bodies, captured by `httpx.MockTransport`,
  contain only allow-listed keys and no string matching a UUID, the seeded
  owner, the database URL, or the seeded exception text. Syrupy snapshots pin
  one envelope and one check-in. Artefacts:
  `tests/test_operational_findings.py`, `tests/test_sentry_alert_adapter.py`,
  and `tests/test_sentry_envelope_batching.py`, which asserts one envelope
  request per active finding with one event item in each and dispatches active
  envelopes concurrently, including occurrence findings. Negative control: add
  the sample run identifiers to the finding's attributes.
- Obligation: `INV-ALERT-ISOLATED`. Method: a service test parameterized over
  alert and heartbeat adapters that succeed, return a failed receipt, raise,
  and never return. In every case the recording ports must show the same
  reclamation calls and commits, the report must be printed, and elapsed time
  must stay within the budget; the exit status is 0 only in the first.
  Artefacts: `tests/test_generation_run_recovery_service.py` and
  `tests/test_generation_run_recovery_alerting.py`, which also covers starving
  or hanging findings while the reserved heartbeat-finish call completes.
  Negative control: publish before the reclamation commits.
- Obligation: `INV-STOP`. Method: an in-process test that cancels the sweep at
  each await of a recording unit of work and asserts no commit of a partial
  batch, and a subprocess test that sends `SIGTERM` during a batch held open by
  a second connection, on real PostgreSQL. Artefact:
  `tests/test_run_recovery_command.py`.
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

  Scenario: A retry that cannot finish in time is never sent
    Given a provider that fails once and then answers slowly
    And an execution deadline shorter than two provider timeouts
    When the launcher executes the run
    Then the provider received exactly one request
    And the run is failed with category "launcher.execution_timeout"

  Scenario: A draft's cost survives a later failure
    Given a run whose draft is generated and whose evaluation never returns
    When the execution deadline passes
    Then the run is failed with category "launcher.execution_timeout"
    And the cost ledger holds the draft's provider call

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

  Scenario: A stuck run behind many healthy ones is still reported
    Given more healthy non-terminal runs than one observation page holds
    And a newer pending run older than the pending threshold
    When the recovery sweep runs
    Then the report names it as "pending_unclaimed"

  Scenario: An unreachable alert provider does not stop reclamation
    Given an abandoned run whose lease has lapsed
    And an alert provider that refuses every request
    When the recovery sweep runs
    Then the run is failed with category "launcher.lease_expired"
    And the report records that alert delivery failed
    And the command exits with status 3

  Scenario: Implausibly many expired leases are left alone
    Given more abandoned runs than the reclaim limit
    When the recovery sweep runs
    Then every one of those runs is still running
    And the finding "reclaim.refused_mass_expiry" is active
```

Trace: scenarios 1 and 2 to `REQ-once`; 3 to `GAP-unbounded`; 4 to
`GAP-paid-overrun`; 5 to `GAP-cost`; 6 and 7 to `GAP-pending`; 8 to the review
guard; 9 to D6; 10 to `GAP-hidden`; 11 to `REQ-alert`; 12 to `GAP-running-job`.
Scenarios 3 to 5 are written in `EP-M1`, where the step that reads a report is
pending until `EP-M3`; the rest are completed by `EP-M5`. Scenario 5 uses a
test evaluator, because production wires none; scenario 11 uses a loopback HTTP
server in place of Sentry.

## Plan of work

### `EP-M0` feasibility probes

Answer five questions with scratch code in a new directory under `/tmp`, run
with `python -I` and deleted afterwards. Record the transcripts in
`Artefacts and notes`.

1. Wrap `ContentGenerationGraph.run`
   (`episodic/orchestration/content_generation.py`) with fake step ports in
   `asyncio.timeout(0.05)` while a step sleeps. Expect `TimeoutError` at the
   wrapper, with the graph task and node tasks drained. Repeat with an external
   `task.cancel()`; expect `CancelledError`.
2. Start a py-pglite server as the fixtures do, then run a child Python process
   that connects to it and queries. Expect either success or a clear failure.
   Also emit one femtologging record from a child process that exits at once,
   and note whether it reaches standard error.
3. Read the Sentry envelope specification and the HTTP check-in page (sources
   in `Artefacts and notes`). Confirm the URL shapes, the authentication
   header, and the minimal event item. Send both requests with `httpx` to a
   loopback `http.server` and keep the captured bytes as the first test
   fixtures. Do not contact Sentry from the build.
4. On PostgreSQL 17 with 1,000 non-terminal and 100,000 terminal runs,
   analysed, run `EXPLAIN (ANALYZE)` on the observation page query. Record the
   plan and the time for a full pass.
5. Read how `_cost_recorder` in `episodic/api/runtime.py` is built and confirm
   that a second composition root can build the same recorder from the database
   session alone.

Go if (1) holds. If (1) fails, stop and escalate: D3 needs another mechanism.
If (2) fails, the end-to-end process test in `EP-M5` runs only against
`EPISODIC_TEST_POSTGRES_DSN`, and the in-process test of the command's `main`
function carries the default coverage. If (3), (4), or (5) contradicts the
plan, the matching tolerance applies.

### `EP-M1` a lease bounds the work it covers, and costs survive failure

Discharges `GAP-unbounded`, `GAP-paid-overrun`, and the in-process half of
`GAP-cost`. Three commits, each red first with
`@pytest.mark.xfail(strict=True)`.

**The outer deadline.** Add `episodic/generation/launcher_deadline.py` with
`LeaseSettings`, `GenerationExecutionTimeoutError`, and `run_within_lease`. The
last awaits a coroutine inside `asyncio.timeout(settings.execution_seconds)`.
It converts a caught `TimeoutError` to `GenerationExecutionTimeoutError` only
when the scope reports `expired()`; any other exception, including
`CancelledError`, passes through untouched.

In `_drive_run`, wrap `_attempt_run` (hold acquisition, the quality-mode read,
and the `content_graph.run(...)` call) in one `run_within_lease` call passing
the invocation's `ExecutionDeadline`, so the whole invocation shares one
absolute deadline (amended 2026-12-31; originally only the graph call was
wrapped). The existing `except Exception` branch then records the failure with
the session's claim. Add the error to `_FAILURE_CATEGORIES` as
`launcher.execution_timeout`; import it from the new leaf module so that no
import cycle forms. If the deadline fires before the claim commits, the
existing failure path claims the pending run and fails it, exactly as it does
for any other pre-claim fault.

Replace `lease_seconds: int` with `lease: LeaseSettings` on
`InProcessGenerationRunLauncher`, `ClaimerRuntime`, `ClaimerContext`
(`launcher_claim_context.py`), both views in `launcher_runtime_views.py`, and
the fixture in `tests/canonical_storage/_postgres_claim_race_support.py`. All
callers change in the same commit; this is an internal, pre-1.0 interface.

**The deadline at the provider (D13).** Add
`episodic/canonical/execution_deadline.py` with `ExecutionDeadline`, a frozen
value holding an expiry reading and the `MonotonicClockPort` it was read from.
`_execute_run` creates one when execution begins, from the same
`execution_seconds`, and hands it to the session and to
`ContentGenerationRequest`. Three consumers honour it:

- `LLMRequest` gains an optional `deadline`. The claimer sets it on the draft
  request. In the adapter, a request with a deadline that does not admit
  `timeout_seconds + PROVIDER_START_HEADROOM_SECONDS` raises
  `LLMDeadlineExceededError`, chained from the previous attempt's error if
  there was one. Admission is checked before each retry attempt and rechecked
  at the send boundary after request instrumentation starts; the one-second
  headroom (`PROVIDER_START_HEADROOM_SECONDS` in
  `episodic/canonical/execution_deadline.py`) prevents instrumentation between
  admission and the POST from letting the outer deadline interrupt an admitted
  request. Tenacity must not retry that error. A request without a deadline
  behaves exactly as today.
- `_invoke_evaluator` in `episodic/orchestration/_content_graph_nodes.py`
  starts an evaluator only if the deadline admits that evaluator's timeout;
  otherwise it raises the same error instead of returning a verdict.
  `EvaluationSubject` carries the deadline, so that the first real evaluator
  must pass it to its own provider requests.
- `classify_failure` maps `LLMDeadlineExceededError` to
  `launcher.execution_timeout`.

In `episodic/api/runtime_config.py`, read `GENERATION_RUN_LEASE_SECONDS`
(default 900) and `GENERATION_RUN_LEASE_MARGIN_SECONDS` (default 60), and
enforce `L-CONFIG`: `OPENAI_TIMEOUT_SECONDS` plus
`PROVIDER_START_HEADROOM_SECONDS` must fit inside the execution window, and a
retry schedule whose attempts plus headroom exceed the window logs a warning.
Set `GENERATION_RUN_LEASE_SECONDS: "2100"` in
`charts/episodic/values.local.yaml`, so that the preview's three 600-second
attempts still fit and its retries are not declined. Record
`generation_run_execution_timeouts_total{cause}` with `cause` of `deadline` or
`provider_start_refused`.

**Costs on every in-process path (D14).** In
`episodic/generation/launcher_session.py`, keep `billable` (a `BillableDraft`)
set as soon as the provider returns and updated by a synchronous post-commit
hand-off from `record_draft_generated`, before the event write can be
interrupted and before unit-of-work cleanup can be cancelled and before TEI
validation; `draft` keeps its present meaning. The terminal writers cost the
in-memory draft when no committed `draft.generated` event carries it, and a
committed draft event that cannot be decoded refuses the terminal write. Add
`provider_name`, `provider_operation`, the provider call's detailed
`provider_call_usage` facts, and the selected immutable `pricing_snapshot` to
`draft_generated_payload`, so that the event alone is enough to reconstruct the
call's pricing inputs later. Commit `draft.generated` first, run the
synchronous hand-off, and persist the draft's pricing pin in a separate
transaction immediately afterwards, pinning the embedded snapshot instead of
resolving the catalogue again, so a process stop between the commits, a later
card edit or removal, or a pin failure or cancellation cannot invalidate a
delayed terminal or reclamation path while the committed draft usage stays
durable. The failure and cancellation writers reconcile committed
`draft.generated` events in their terminal transaction, so a draft is billed
even if the hand-off was lost, and a terminal write that cannot price a
committed draft rolls back rather than committing a terminal state without its
cost. Before attempting a terminal failure write while holding an in-memory
billable draft, the failure writer commits a `draft.generated` event carrying
that draft's provider response, usage, and any snapshot selected before an
interrupted event write in a separate best-effort transaction guarded by the
invoking claim (unless a committed event already names it), so the usage is
durable before reclamation can terminate the run; a failed terminal transaction
retries preservation before propagating, and recovery costs or counts the
preserved draft. The public events API omits the embedded `pricing_snapshot`
from its serialized payload while the stored event keeps it for recovery.
Record the cost at the captured call start, falling back to the event instant,
and use the terminal sweep's instant only for the run and event transition.
`_write_failure` already refuses to write twice for one run, so a failure
raised after an escalation adds nothing.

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

Discharges `REQ-stuck`, `GAP-pending`, `GAP-hidden`, `GAP-disagree`, the
reclamation half of `GAP-cost`, and the application half of `REQ-schedule`.
Policy, reader, service, and command land together so that no symbol is left
without a caller.

Add `episodic/canonical/generation_run_liveness.py`, a pure module, and
`episodic/canonical/generation_run_liveness_ports.py`. The module defines
`is_reclaimable`, the single statement of eligibility (D15), and the
classifier. Table 2 gives the rule; the first matching row wins, "at least" is
inclusive, and "open checkpoint" means a checkpoint in `created`, as in the SQL.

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

Rows 7 and 8 cover a `running` run with no lease and any `paused` run, whatever
its lease; no production code writes either today. Row 7 measures from
`started_at`, falling back to `updated_at` and then `created_at` when a field
is null. A reclaimable verdict also records whether the lease expired at least
fifteen minutes ago; that marks it overdue for the backlog finding and does not
change the verdict. The pending default is four hours because sixteen waiting
runs behind four slots can legitimately wait for four full leases, which is one
hour by default and over two with the local preview's lease; four hours leaves
headroom. Roadmap item 2.6.6 will replace row 3's age threshold with the
checkpoint's own deadline. A terminal observation raises `ValueError`.

Implement the reader in `episodic/canonical/storage/generation_run_liveness.py`
over a session factory. It opens one read-only, repeatable-read transaction,
reads the database's `now()`, and yields pages of non-terminal runs in `id`
order, each fetched by `id > :after` with a correlated subquery for the oldest
open checkpoint. Order carries no meaning; it only makes the pass resumable and
complete (D8).

Add `episodic/generation/run_recovery.py` with `RunRecoveryService`:

- `sweep()` runs the four phases.
  1. Observe. Consume every page, classify with `now` set to the database's
     instant, and keep counts, the oldest instant per reason, up to five sample
     identifiers per reason, and the identifiers of reclaimable runs. Stop at
     the ceiling with outcome `incomplete`.
  2. Reclaim, unless observing only, incomplete, or refusing. If more runs are
     reclaimable than `max_reclaim`, reclaim none and set outcome `refused`.
     Otherwise call `fail_expired_leases(now, batch_size,
     run_ids=observed_reclaimable_ids)` in a fresh unit of work per batch, and
     skip the call entirely when observing no reclaimable candidates. Before
     each commit, for every run the batch failed, read its `draft.generated`
     events and record their costs through the shared recorder (D14); an event
     without provider fields, written before `EP-M1`, is counted as
     `unledgered_drafts` instead, and a malformed provider usage object is
     also counted rather than guessed. Repeat until a batch is empty or
     `max_reclaim` runs are done. Metrics are recorded after each commit, so a
     crash loses a metric and never double-counts.
  3. Report. Compute the backlog as reclaimable identifiers minus those
     failed. Build the report; if reclamation raised, build it from what
     committed, with outcome `error`. An ordinary observation exception,
     including a `TimeoutError` raised by an observation or reclamation
     collaborator, is logged as `generation_run_recovery.sweep_failed` and sets
     outcome `error`, so the coordinator still publishes the `sweep.failed`
     finding and finishes the heartbeat as failed; only expiry of the sweep's
     own operation timeout sets `interrupted`.
  4. Alert, described in `EP-M4`. In this milestone the phase is a call to a
     port whose only adapter logs.
- `fail_pending_run(run_id, minimum_age)` claims the run without a lease,
  appends `run.failed`, and applies the terminal status with the claim's token,
  in one transaction, as `GenerationRunClaimer.claim_for_failure` already does.
  It refuses a run that is not `pending` or is younger than `minimum_age`. The
  category is `operator.abandoned`. During implementation this remedy moved out
  of `RunRecoveryService` into `PendingRunFailer.fail` in
  `episodic/generation/run_recovery_pending.py`, sharing the narrow
  `claim_run_for_failure` helper with the claimer; see the 2026-12-20 revision
  note.

To share cost recording between launcher and sweep, move the body of
`record_costs` into `episodic/generation/draft_cost_recording.py` as a function
of a recorder and a small value (run, model, usage, provider name and
operation, provider call usage details, instant), in a refactoring commit of
its own.

Extract `_normalize_database_urls` and its helpers from
`episodic/api/runtime.py` to `episodic/canonical/storage/database_url.py` in a
separate refactoring commit first, so that two composition roots share it.
Update the two imports in `tests/test_env_runtime_wiring.py`.

Add the package `episodic/maintenance` with `run_recovery.py`, a composition
root built with Cyclopts, and the console script `episodic-run-recovery`:

- `episodic-run-recovery sweep [--observe-only] [--batch-size 20]
  [--max-reclaim 20]`
- `episodic-run-recovery fail-pending RUN_ID [--minimum-age-seconds 14400]`

It reads `DATABASE_URL`, `EPISODIC_LOG_LEVEL` (default `INFO`), and
`GENERATION_RUN_RECOVERY_OWNER` (optional; reported as `null` when unset). It
needs no provider or authorization secret. Observation and reclamation run
inside `asyncio.timeout(120)`. A handler for `SIGTERM` and `SIGINT` cancels the
sweep task; the open unit of work rolls back and the report phase still runs,
with outcome `interrupted` (D19). The command prints exactly one line of JSON
to standard output, in a `finally` block, and exits:

- 0 when the sweep completed, whatever it found, including a refusal;
- 1 when it did not complete (`error`, `incomplete`, `interrupted`);
- 2 when arguments or settings are invalid;
- 3 when it completed but alerts or the heartbeat were not delivered.

Failures print `{"schema": 1, "outcome": "error", "error_type": …}` and never a
message or a credential.

Register every new module in its Hecate group, following the explicit map in
`tests/test_production_hecate_cost_config.py`: the liveness modules and
`execution_deadline` in `domain_ports`, `episodic.maintenance` in
`composition_root`.

Snapshot the report JSON with Syrupy for an empty, a reclaiming, an
observe-only, a fully stuck, an incomplete, a refused, an interrupted, and a
backlogged sweep.

### `EP-M4` findings and a heartbeat reach an alert provider

Discharges `REQ-alert` and the deliverable part of `GAP-unrouted`. The contract
is in `Interfaces and dependencies`; this section says how it is built.

Add the package `episodic/alerting`:

- `ports.py` (group `domain_ports`): `OperationalFinding`, `FindingIdentity`,
  `FindingSeverity`, `FindingSnapshot`, `DeliveryReceipt`,
  `OperationalAlertPort`, and `HeartbeatPort`.
- `structured_log.py` (group `domain_ports`, beside the structured metrics
  sink it resembles): adapters for both ports that write `alert_finding` and
  `alert_heartbeat` events through `log_event`. This is the default and is
  always installed, so a finding is in the logs whatever else happens.
- `sentry.py` (group `outbound_adapter`): adapters for both ports over an
  injected `httpx.AsyncClient`.
- `fanout.py` (group `domain_ports`): publishes to several adapters and
  combines their receipts, so that the log adapter and a provider both receive
  every snapshot.

Add `episodic/generation/run_recovery_findings.py` (group `application`): the
pure function from a `RecoveryReport` to a `FindingSnapshot`, and Table 3, the
catalogue, as data. Nothing else may construct a recovery finding.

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
sweep that never starts publishes nothing; the heartbeat covers that.

Wire the fourth phase of `sweep()`. The command sends the heartbeat's start
before observing, with a five-second budget. After the report is built, the
service publishes the snapshot and finishes the heartbeat inside one 20-second
alert phase budget split into a findings publication budget and a reserved
heartbeat-finish budget; the finish receives the smaller of ten seconds or half
the phase budget, and each delivery call runs under its own `asyncio.timeout`.
Adapters catch their own transport errors and return a failed receipt; the
service also catches anything an adapter raises and any timeout, and records it
as a failed receipt. The report gains an `alerting` object and is then printed.
Nothing in phases one to three reads a receipt.

The Sentry adapter:

- Heartbeat: one check-in per phase to the cron check-in URL for monitor
  `generation-run-recovery`, `in_progress` then `ok` or `error`, linked by
  `check_in_id`. The first carries the monitor configuration, so the monitor is
  created and kept in step from deployment configuration: the crontab from
  `GENERATION_RUN_RECOVERY_SCHEDULE`, `checkin_margin` 2 minutes, `max_runtime`
  5 minutes, `failure_issue_threshold` 2, `recovery_threshold` 1, and time zone
  UTC. `ok` means outcome `completed` or `refused`.
- Findings: one envelope request per active finding, each carrying one event
  item, because Sentry permits at most one `event` item per envelope. Each
  event has `fingerprint` set to the identity alone, `level` from the severity,
  the summary from the catalogue, and tags from the allow-list. An occurrence
  uses its occurrence identifier as the event identifier, so that a retried
  request is not a second event. The adapter dispatches all active envelopes
  concurrently before inspecting receipts, so a slow request cannot starve
  later occurrence findings such as `cost.unledgered_drafts`; `delivered` means
  every request was acknowledged. Clear conditions send nothing, because a DSN
  cannot resolve an issue; see `Sentry qualification`.
- Delivery: a five-second timeout per request and at most two attempts, with
  a second attempt only on a transport error or a 5xx status. A 429 or other
  4xx is a failed receipt at once. The receipt records the status code and
  nothing from the response body. The DSN is read from `SENTRY_DSN`, parsed
  once, and never logged.

Select adapters in the composition root from `EPISODIC_ALERT_PROVIDER` (`log`,
the default, or `sentry`) and `EPISODIC_ALERT_ENVIRONMENT`. An unknown value or
a missing DSN exits with status 2.

Add the third subcommand, `episodic-run-recovery alert-test`. It needs no
database. It sends a complete heartbeat to the monitor
`generation-run-recovery-test` and one `alerting.delivery_test` occurrence,
prints the receipts, and exits 0 or 3 (D18).

Register `httpx` use and the new modules with Hecate;
`episodic.alerting.sentry` is the only module in the package allowed to import
`httpx`, and `episodic.generation` may import only `episodic.alerting.ports`.

### `EP-M5` the sweep is scheduled, owned, and stoppable

Discharges `GAP-no-timer`, `REQ-owner`, and the deployment parts of
`GAP-unrouted` and `GAP-running-job`. Add
`charts/episodic/templates/run-recovery-cronjob.yaml`, with values and schema
under `runRecovery`:

```yaml
runRecovery:
  enabled: false
  observeOnly: true
  schedule: "*/5 * * * *"
  operationalOwner: ""
  alertRouteVerifiedOn: ""
  maxReclaim: 20
  alerting:
    provider: log
    environment: ""
  resources: {}
```

The CronJob uses `concurrencyPolicy: Forbid`, `startingDeadlineSeconds: 120`,
`activeDeadlineSeconds: 240`, `backoffLimit: 0` (the next tick is the retry),
`restartPolicy: Never`, `terminationGracePeriodSeconds: 30`, one retained
success, and three retained failures. Its name comes from a helper that
truncates to 52 characters. It reuses the Deployment's image, pull secrets,
service account, and security contexts. It mounts `DATABASE_URL` from the
Secret, and `SENTRY_DSN` only when the provider is `sentry`; rendering fails if
a key it needs is absent from `secretEnvFromKeys`. Both the Job template and
the Pod template carry `app.kubernetes.io/name: <name>-run-recovery`, not the
API selector labels, so that one label selects every running Job for deletion.

Rendering rules, each asserted by a Helm contract test:

- `enabled: true` requires `operationalOwner`, rendered through `required`
  into an annotation and into `GENERATION_RUN_RECOVERY_OWNER`.
- `observeOnly: false` also requires `alertRouteVerifiedOn`, an ISO date
  checked by the values schema and rendered as an annotation (D18).
- `alerting.provider` accepts only `log` or `sentry`. `log` is a statement
  that the deployment's log pipeline carries the alerts.
- `schedule` is passed to the container as well, so that the heartbeat's
  monitor matches it.
- The CronJob mounts only the chart `volumeMounts` entries whose `mountPath`
  equals, is a parent of, or lies below the configured
  `config.PRICING_SNAPSHOT_DIRECTORY` (default
  `/app/config/pricing-snapshots`), including a child `subPath` pricing-card
  file, along with the `volumes` entries they reference. Unrelated volumes such
  as a `/tmp` workspace stay off the CronJob pod. Paths are normalized with
  Helm's canonical path cleaning before comparison and rendering; an enabled
  CronJob rejects a relative configured directory or relative `mountPath`, and
  also rejects any `..` path segment in either while enabled because lexical
  cleaning can differ from runtime filesystem resolution across symlinks, and
  emits both the environment value and each selected `mountPath` in canonical
  form so equivalent paths such as `/srv/./pricing/` and `/srv/pricing` cannot
  diverge.

The local preview leaves the sweep disabled, because the preview applies
migrations by hand; the existing exact-kind assertion is therefore unchanged,
and new tests render with `--set`.

Write the behavioural feature and the end-to-end test. The latter seeds an
orphaned run, runs `episodic-run-recovery sweep` (in a subprocess where `EP-M0`
allows), and reads the result through `GET /v1/generation-runs/{run_id}` and
its events.

### `EP-M6` documentation and delivery closure

- Add two ADRs, taking the next free numbers at the time (0035 and 0036 as of
  `e35f94f7`). "Generation-run execution deadline and recovery sweep" records
  D2 to D6, D8, D9, D11 to D15, and D19. "Operational alerting port and
  provisional Sentry adapter" records D10, D16 to D18, and D20, with the
  qualification and the list of independent alerts. Index both in
  `docs/contents.md` and reference them from the system design document. For
  ADR-0017, ADR-0024, and ADR-0029, add an `Amended by` banner and an
  `## Amendments` section that preserves the original text, as the style guide
  requires. ADR-0032 gains an amendment recording that failure, cancellation,
  and reclamation now write ledger entries.
- System design: replace the sentence that lease fields "support manual
  recovery until Celery assumes the launcher port"; add the alerting port to
  "Observability and Operations Platform", beside and distinct from metrics,
  logs, and traces.
- `docs/episodic-tui-api-design.md`: add the liveness port to the class diagram
  and the two new failure categories to the run contract.
- `docs/developers-guide.md`: rewrite the two lease-recovery sections. Document
  the deadline and the rule that every provider request made for a run carries
  it; cost recording on each terminal path; the sweep and its phases; Table 2;
  the report schema; the metrics; a new section, "Operational alerting port",
  with the contract, Table 3, the payload allow-list, and how to add a
  provider; and a runbook entry (diagnosis, action, verification) for each
  finding, for a failing sweep, for the emergency stop, and for the rollout
  test alert.
- `docs/users-guide.md`: the two new failure categories; the time within which
  an abandoned run fails; that a failed run keeps its idempotency key, so a new
  attempt needs a new key; that a run may stay pending until an operator acts;
  the new settings; and that a provider may charge for a request this system
  timed out, which the ledger cannot show.
- `docs/infrastructure-design.md`: the CronJob, its owner, the alert provider
  and its egress, and the independent alerts as owed work.
  `charts/episodic/README.md`: the new values, the rollout order, and the stop
  procedure.
- `docs/repository-layout.md` and
  `docs/testing-sqlalchemy-with-pytest-and-py-pglite.md`.
- `docs/roadmap.md`: mark `2.6.5` done with a one-line completion note; add to
  2.6.7 that it adopts the recovery concurrency module into its tier; and add
  to 6.3.2 and 6.3.4 one line each naming the independent alerts (D20).

Find stale claims with the following, ignoring `docs/execplans`:

```bash
grep -rniE "no automatic reaper|nothing (schedules|renews)|failed manually" docs
```

## Milestones and plateaus

- `EP-M0`. Outcome: go or no-go. Recovery: delete scratch files. Remaining: all.
- `EP-M1`. Outcome: an expired lease implies an absent or broken worker; no
  provider request starts that cannot finish; a draft's cost is kept on every
  in-process ending. Requirements: `GAP-unbounded`, `GAP-paid-overrun`,
  `GAP-cost`. Evidence: deadline, adapter, configuration, and cost tests;
  scenarios 3 to 5. Conformance: `LLMRequest`, `ContentGenerationRequest`, and
  `EvaluationSubject` gain one optional field each, and one event payload gains
  two keys; the cost recorder port gains additive keyword-only `at` and
  `recorded_at` instants and `draft_captured_instant` is a public helper; no
  HTTP, schema, or trust-boundary change; the ADR-0029 constraint on stale
  leases is discharged. Recovery: revert. Remaining: no schedule.
  Compatibility: additive; ledger entries appear where none did.
- `EP-M2`. Outcome: reclamation tolerates contention. Requirements: `REQ-once`,
  `GAP-blocked-sweep`. Evidence: sequence property, SQL assertion, recorded
  real-server transcript. Conformance: review guard intact; the 2.6.2 decision
  on `SKIP LOCKED` is superseded by D4. Recovery: revert. Remaining: no
  schedule, no detection. Compatibility: the changed message affects only new
  rows; nothing parses it.
- `EP-M3`. Outcome: an operator can sweep, read a complete report, and fail a
  lost pending run by hand. Requirements: `REQ-stuck`, `GAP-pending`,
  `GAP-hidden`, `GAP-disagree`, `GAP-cost`. Evidence: liveness and agreement
  properties, reader tests, snapshots, command tests. Conformance: new port is
  domain-owned; CLI boundary untouched; one composition root added to Hecate's
  prefixes. Recovery: revert; nothing runs it automatically. Remaining: no
  schedule; findings only in logs.
- `EP-M4`. Outcome: findings and a heartbeat reach a provider, and a failure
  to deliver is visible and harmless. Requirements: `REQ-alert`. Evidence:
  isolation, snapshot, and payload tests; `alert-test` against a loopback
  server. Conformance: metrics, tracing, and logging ports unchanged, shown by
  an empty diff of `episodic/observability` and `episodic/logging.py`; one
  outbound adapter added. Recovery: set the provider to `log`. Remaining: no
  schedule.
- `EP-M5`. Outcome: the item's behaviour is delivered. Requirements:
  `REQ-schedule`, `GAP-no-timer`, `REQ-owner`, `GAP-unrouted`,
  `GAP-running-job`. Evidence: feature, end-to-end test, Helm contracts.
  Conformance: least-privilege Secret exposure; chart disabled and observe-only
  by default; pricing paths normalized and validated as absolute, without `..`
  segments, for the recovery CronJob. Recovery: the stop procedure in
  `Idempotence and recovery`. Remaining: documents; the route from provider to
  person; the independent alerts.
- `EP-M6`. Outcome: documents match the system. Evidence: documentation gates.

At each boundary, answer the five conformance questions of the `execplans`
skill and record the answers in `Progress`.

## Concrete steps

Work from the repository root. Run gates one at a time, through the scrutineer
agent where possible, and keep logs. Enable `pipefail` so that `tee` cannot
hide a failure. Every `uv` call in the Makefile goes through the vendored
`scripts/uv_gate.py` helper, which cleans the environment and uses the global
uv cache, so `make prepare` installs the locked environment once before the
gates below.

```bash
set -o pipefail
export UV_PYTHON=3.14
B=$(git branch --show-current); P=episodic
make prepare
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
run_uv() { python3 scripts/uv_gate.py run -- "$@"; }
run_uv pytest tests/test_generation_run_deadline.py \
  tests/test_runtime_config_lease.py \
  tests/test_openai_adapter_deadline.py \
  tests/test_generation_run_failure_costs.py \
  tests/test_generation_run_failure_reconciliation.py \
  tests/test_cost_recorder_instants.py \
  tests/steps/test_generation_run_recovery_steps.py                # EP-M1
run_uv pytest \
  tests/canonical_storage/test_generation_run_recovery_sequences.py # EP-M2
run_uv pytest tests/test_generation_run_liveness.py \
  tests/canonical_storage/test_generation_run_liveness_reader.py \
  tests/canonical_storage/test_generation_run_eligibility_agreement.py \
  tests/canonical_storage/test_generation_run_recovery_costs.py \
  tests/canonical_storage/test_generation_run_recovery_cost_instants.py \
  tests/test_generation_run_recovery_service.py \
  tests/test_run_recovery_command.py                                # EP-M3
run_uv pytest tests/test_operational_findings.py \
  tests/test_sentry_alert_adapter.py                                # EP-M4
run_uv pytest tests/steps/test_generation_run_recovery_steps.py \
  tests/test_helm_chart_contract.py \
  tests/test_helm_run_recovery_path_contract.py                     # EP-M5
```

Real PostgreSQL, for `EP-M2` onwards:

```bash
podman run -d --rm --name episodic-265-pg -e POSTGRES_PASSWORD=test \
  -e POSTGRES_DB=episodic_test -p 127.0.0.1:55432:5432 \
  docker.io/library/postgres:17-alpine
export EPISODIC_TEST_POSTGRES_DSN=\
postgresql+psycopg://postgres:test@127.0.0.1:55432/episodic_test
run_uv() { python3 scripts/uv_gate.py run -- "$@"; }
run_uv pytest tests/canonical_storage/test_generation_run_recovery_concurrency.py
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
3. A provider that fails once and then answers slowly receives one request,
   not two, when a second could not finish in time. (Scenario 4.)
4. A run that fails after its draft was generated has that draft's provider
   call in the cost ledger. (Scenario 5.)
5. With an alert provider that refuses every request, the sweep still fails
   the orphaned run, prints `"alerting": {"delivered": false, …}`, and exits 3.
   (Scenario 11.)
6. `helm template charts/episodic --set runRecovery.enabled=true` fails and
   names `operationalOwner`. Adding
   `--set runRecovery.operationalOwner="Platform rota"` renders one `CronJob`
   that observes only. Adding `--set runRecovery.observeOnly=false` fails and
   names `alertRouteVerifiedOn`.
7. `DATABASE_URL= episodic-run-recovery sweep` exits 2 and names the setting.
8. `episodic-run-recovery alert-test`, pointed at a loopback server, sends two
   check-ins and one event and exits 0; with the server stopped it exits 3.

Done means: `make check-fmt`, `make typecheck`, `make lint`, `make test`,
`make markdownlint`, and `make nixie` pass; every obligation is discharged with
its negative control recorded; the concurrency transcript against PostgreSQL 17
is recorded; and the roadmap entry is marked done.

Not automated, and recorded in `Outcomes & retrospective` by whoever first
deploys with Sentry: `alert-test` against the real service, and the owner's
acknowledgement of it.

## Idempotence and recovery

Every step may be repeated. The sweep is idempotent by `INV-ONCE`.

Roll out in this order. Deploy the first pull request to every API pod and wait
one full lease. Enable the CronJob, which observes only by default. Configure
the provider's route to the owner, run `episodic-run-recovery alert-test`, and
have the owner acknowledge the alert. Review a day of reports. Then set
`alertRouteVerifiedOn` to the date of the acknowledgement and
`observeOnly: false`. Repeat the test alert whenever the route, the provider,
or the owner changes.

To stop recovery at once, do both of these, in this order (D19):

```bash
kubectl patch cronjob <name>-run-recovery -p '{"spec":{"suspend":true}}'
kubectl delete jobs -l app.kubernetes.io/name=<name>-run-recovery
```

The first prevents the next Job; the second ends the current one. Suspension
alone leaves a running sweep running. The deleted Pod receives `SIGTERM`, rolls
back its open batch, prints a report with outcome `interrupted`, and exits
within the 30-second grace period; if it is killed instead, the database rolls
the batch back. `helm upgrade --set runRecovery.enabled=false` has the same
effect in one step, because deleting a CronJob deletes its Jobs and Pods, but
takes longer to apply. Batches that committed before the stop stand. A
reclaimed run cannot be revived; the client starts a new one.

A sweep that reports `refused` has changed nothing. Find the cause first: a
clock fault, or a release without the execution deadline. Only then run
`episodic-run-recovery sweep --max-reclaim <n>` once by hand.

## Artefacts and notes

### `EP-M0` feasibility probes (2026-12-18)

Run with the repository virtualenv's CPython 3.14.7, from a scratch directory
under `/tmp`; scratch files were deleted afterwards.

1. `asyncio.timeout(0.05)` around
   `LangGraphContentGenerationGraph.run` with a step port sleeping for one
   second: `TimeoutError expired= True`, the sleeping step recorded
   `generate_draft-cancelled`, and `asyncio.all_tasks()` held no graph or node
   task afterwards. External `task.cancel()` produced `CancelledError` with the
   same drain. Go.
2. A child CPython process connected to a running py-pglite Unix-socket server
   and returned `select 1` as `1` (exit 0). A child that calls
   `configure_logging("INFO")`, logs one line, and exits immediately wrote the
   record to standard error (48 bytes). Both the subprocess test in `EP-M5` and
   the logging assumption hold.
3. Sentry HTTP protocol confirmed against the published documentation
   (checked 2026-12-18):
   - Check-in: `POST <base>/api/<project id>/cron/<monitor slug>/<public key>/`
     with query parameters `status`, `check_in_id`, and `environment`; a JSON
     body may carry `monitor_config` and `status` for upsert. `checkin_margin`
     and `max_runtime` are in minutes; the schedule is `crontab` with a value.
   - Envelope: `POST <base>/api/<project id>/envelope/`, content type
     `application/x-sentry-envelope`, `X-Sentry-Auth: Sentry sentry_version=7,
     sentry_client=<name>/<version>, sentry_key=<public key>`. The body is
     newline-delimited: envelope header JSON (`event_id`, `sent_at`), item
     header JSON (`type: event`, `length`, `content_type`), then the event JSON.
   - Both requests were sent with `httpx` to a loopback `http.server`, which
     answered 200 and echoed the exact bytes captured for the test fixtures.
     The plan's description matches; no tolerance applies.
4. PostgreSQL 17 (`docker.io/library/postgres:17-alpine`), schema from the
   current Alembic head, seeded with 1,000 non-terminal runs (500 pending, 300
   running with future leases, 200 running with expired leases) and 100,000
   terminal runs, `ANALYZE`d. The observation page query
   (`status IN ('pending','running','paused')`, `id > :after`, ordered by `id`,
   with a correlated `min(created_at)` over open review checkpoints) planned as
   an index scan on `ix_generation_runs_status` (filter on `id`), a sort on
   `id`, and a per-row aggregate subplan over `review_checkpoints`; no
   sequential scan of `generation_events`. A full pass over all non-terminal
   runs took 23 ms in 3 pages of 500 (including the empty last page), well
   within the five-second tolerance. No index is needed.
5. `_cost_recorder` in `episodic/api/runtime.py` constructs `CostRecorder` from
   `uow.cost_ledger`, `uow.pricing_snapshots`, a `FilePricingCatalogue` over
   `PRICING_SNAPSHOT_DIRECTORY`, and `PricingEngine()`. A second composition
   root holding the same session factory and `UnitOfWorkRuntime` can build the
   identical recorder; no API-process state is involved.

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

Research for the second revision, read on 2026-12-18. Nothing here was probed
against a live Sentry; `EP-M0` item 3 and `alert-test` do that.

- Check-in URL, from Sentry's HTTP check-in page:
  `https://<ingest host>/api/<project id>/cron/<monitor slug>/<public key>/`
  with `?status=in_progress`, `ok`, or `error`, and optional `check_in_id` and
  `environment`. A `POST` of `{"monitor_config": {…}, "status": …}` to the same
  URL creates or updates the monitor.
- Envelope endpoint, from the SDK development documentation and to be
  confirmed in `EP-M0`: `POST https://<ingest host>/api/<project id>/envelope/`
  with an `X-Sentry-Auth` header naming the public key, and a body of
  newline-delimited JSON: an envelope header, an item header of type `event`,
  and the event.
- Check-ins are limited to six per minute for each monitor environment. The
  sweep sends two per run.
- Kubernetes: suspension "does _not_ affect Jobs that the CronJob has already
  started"; "Deleting the cron job removes all the jobs and pods it created"; a
  Job past `activeDeadlineSeconds` has its Pods terminated and fails with reason
  `DeadlineExceeded`.

Sources: <https://docs.sentry.io/product/crons/getting-started/http/>,
<https://develop.sentry.dev/sdk/telemetry/check-ins/>,
<https://docs.sentry.io/product/monitors-and-alerts/monitors/crons/job-monitoring/>,
<https://docs.sentry.io/product/crons/troubleshooting/>,
<https://docs.sentry.io/platforms/python/configuration/draining/>,
<https://docs.sentry.io/platforms/python/configuration/options/>,
<https://github.com/getsentry/sentry-python/blob/master/sentry_sdk/transport.py>,
<https://docs.sentry.io/api/events/update-an-issue/>,
<https://docs.sentry.io/product/issues/states-triage/>,
<https://docs.sentry.io/product/monitors-and-alerts/alerts/create-alerts/>,
<https://docs.sentry.io/pricing/quotas/manage-cron-monitors/>,
<https://docs.sentry.io/product/relay/operating-guidelines/>,
<https://github.com/getsentry/sentry-kubernetes>,
<https://kubernetes.io/docs/concepts/workloads/controllers/cron-jobs/>,
<https://kubernetes.io/docs/tasks/job/automated-tasks-with-cron-jobs/>,
<https://kubernetes.io/docs/concepts/workloads/controllers/job/>,
<https://kubernetes.io/docs/concepts/workloads/pods/pod-lifecycle/>, and
<https://github.com/kubernetes/kube-state-metrics/tree/main/docs/metrics/workload>.

### `EP-M1` deadline, provider admission, and cost retention (2026-12-28)

Implementation artefacts are `episodic/canonical/execution_deadline.py`,
`episodic/generation/launcher_deadline.py`,
`episodic/llm/openai_api/attempt.py`, the deadline admission in
`episodic/llm/openai_api/adapter.py` and `telemetry.py`,
`episodic/api/runtime_config.py`, and the billable-draft cost paths in
`episodic/generation/launcher.py` and `launcher_session.py`. Focused deadline
and configuration evidence after the start-headroom alignment:

```text
$ UV_PYTHON=3.14 uv run pytest -q tests/test_runtime_config_lease.py \
  tests/test_openai_adapter_deadline.py tests/test_openai_adapter_deadline_live.py \
  tests/test_openai_adapter_send_boundary.py
23 passed, 1 warning in 2.70s
```

Negative controls, each applied, observed to fail named assertions, and
reverted (all files verified restored):

1. `L-CONFIG` deadline length: `LeaseSettings.execution_seconds` returned
   `lease_seconds` (the full lease). Running
   `tests/test_generation_run_deadline.py` and
   `tests/test_runtime_config_lease.py` reported `5 failed, 20 passed`, naming
   `test_lease_settings_execution_window_excludes_margin`,
   `test_configured_lease_settings_are_loaded`,
   `test_invalid_lease_configuration_is_rejected[provider-attempt-exceeds-window]`,
   `test_invalid_lease_configuration_is_rejected[provider-attempt-leaves-no-headroom]`,
   and `test_retry_schedule_that_does_not_fit_warns`.
2. `INV-BOUND`: `run_within_lease` converted every caught `TimeoutError`
   without checking `scope.expired()`. `tests/test_generation_run_deadline.py`
   reported `2 failed, 9 passed`, naming
   `test_run_within_lease_preserves_inner_timeout` and
   `test_launcher_does_not_reclassify_inner_timeout`.
3. `INV-NOSTART` timeout threshold: `_require_attempt_fits` compared remaining
   time against zero instead of
   `timeout_seconds + PROVIDER_START_HEADROOM_SECONDS`. Running the deadline,
   property, and send-boundary suites reported `6 failed, 3 passed`, naming
   `test_first_attempt_that_does_not_fit_sends_no_request`,
   `test_retry_that_does_not_fit_is_refused_and_chained`,
   `test_ignored_cancellation_does_not_restart_after_deadline`,
   `test_adapter_sends_exactly_the_admitted_attempts`,
   `test_adapter_deadline_against_vidai_mock_latency`, and
   `test_delay_between_admission_and_send_refuses_before_post`.
4. `INV-NOSTART` per-attempt check: admission ran once before the retry loop,
   and the send-boundary recheck was removed. The same suites reported
   `3 failed, 6 passed`, naming
   `test_retry_that_does_not_fit_is_refused_and_chained`,
   `test_adapter_sends_exactly_the_admitted_attempts`, and
   `test_delay_between_admission_and_send_refuses_before_post`.
5. `INV-COST`: the two `draft=session.billable_draft` call sites in
   `episodic/generation/launcher.py` passed the post-validation `session.draft`
   instead. `tests/test_generation_run_failure_costs.py` reported
   `1 failed, 13 passed`, naming
   `test_run_ending_after_draft_costs_the_provider_call[invalid-tei]` with
   `AssertionError: ('invalid-tei', [])`.

### `EP-M1` and `EP-M3` captured-instant cost and hand-off repair (2026-12-28)

The follow-up assessment `EP480-06fdf9f7-20261228T170234Z` found two cost gaps.
(1) `launcher_session.py` now passes a synchronous `on_committed` callback to
`record_draft_generated`; the callback stores `billable_draft` and the captured
event instant before unit-of-work cleanup awaits, and `persist_success`/
`record_costs` propagate that captured instant. Failure and cancellation
reconciliation now calls `record_costs(uow, run_id, None)` and scans committed
`draft.generated` events, billing a draft even when the in-memory hand-off was
lost. The cancellation-after-commit cases live in
`tests/test_generation_run_launcher_quality_ownership.py`
(`test_draft_exit_fault_still_costs_the_committed_draft`); event-only failure
reconciliation is covered in
`tests/test_generation_run_failure_reconciliation.py`. (2)
`CostRecorderPort.pin_run_pricing` accepts a keyword-only `at` instant and
`finalize_run` accepts `recorded_at`; `CostRecorder` validates both as aware
datetimes, selects the pricing card and billing period at the captured instant,
and keeps `pinned_at` as pin-creation metadata. `billing_period_key_for` in
`episodic/cost/primitives.py` converts the captured instant to UTC before
deriving its `YYYY-MM` key, so an instant supplied with a non-UTC offset cannot
shift its billing month; the roll-up, planning, and draft paths all use this
helper. `draft_captured_instant` chooses the provider call's `started_at` when
present and otherwise the `draft.generated` event instant; reclamation no
longer passes the sweep instant into pricing, while the terminal run and
`run.failed` event keep the sweep instant (`L-INSTANT` narrowed accordingly).
Recorder-level tests are in `tests/test_cost_recorder_instants.py`, including
offset-instant UTC month cases and a draft-cost path check; the rate-change and
month-boundary storage tests, including explicit provider-start preference and
event-instant fallback, are in
`tests/canonical_storage/test_generation_run_recovery_cost_instants.py`. The
combined focused suite reported `64 passed, 9 snapshots passed` on 2026-12-28.
Negative controls, each applied and reverted: reverting the failure writer to
accept only the in-memory draft made
`test_record_failure_reconciles_committed_draft_event_cost` fail with empty
pins; recording reclaimed costs at the current wall clock instead of the
captured instant made
`test_reclamation_uses_captured_event_instant_across_rate_and_month_boundary`
fail; ignoring provider `started_at` made
`test_reclamation_prefers_provider_started_at_over_event_instant` fail; and
formatting the captured offset instant without converting it to UTC made
`test_billing_period_key_uses_utc_month_for_offset_instants` and
`test_record_draft_cost_uses_utc_month_for_offset_instant` fail.

### `EP-M1` early pricing-pin preservation (2026-12-29)

The follow-up assessment `EP480-27e83b8a-20261229T000000Z` found that a delayed
reclamation still depended on the old pricing card remaining in the catalogue:
`record_draft_generated` committed the draft without a pin, so a later card
edit or removal could reprice it or fail the reclamation batch.
`record_draft_generated` began by persisting the draft's pricing pin and
immutable snapshot in the same transaction as `draft.generated`, using the
captured call start or event instant for card selection and the UTC billing
month; the later `EP480-f8e478dd` repair split that pin into its own
transaction so a pin failure cannot roll back the committed draft event.
Terminal paths reuse the existing pin; real `CostRecorder.pin_run_pricing`
skips catalogue resolution when a pin is already present, and legacy events
without an early pin still pin during reclamation. The draft payload decoder
moved to `episodic/generation/draft_cost_payload.py` so the shared card/pin
helpers stay within the 400-line module ceiling. New tests:
`test_record_draft_generated_pins_pricing_at_captured_instant` in
`tests/test_generation_run_persistence.py`, and both removal and edit cases in
`tests/canonical_storage/test_generation_run_recovery_pricing_pin.py`, which
assert the pin exists after the draft commit and that reclamation still
produces the captured 80-minor-unit cost after the May card is removed or
repriced. `tests/test_generation_run_failure_costs.py` now asserts that a
failed terminal write rolls ledger rows back while the committed draft pin
remains. Negative control: disabling the early pin made both new storage cases
fail (`2 failed`) — removal left zero reclaimed runs and editing repriced the
call. `L-INSTANT` is reconciled to state that `pinned_at` is wall-clock
pin-creation metadata, while card selection, billing period, and
provider-call/roll-up timestamps use the captured instant. The pin transaction
boundary was later split so a pin failure cannot roll back the draft event; see
`EP-M1` split-transaction pricing-pin repair (2026-12-29). Full sequential
gates on this repair passed (`3471 passed, 19 skipped, 105 snapshots`; logs
under
`/tmp/{check-fmt,typecheck,lint,test,markdownlint,nixie}-episodic-2-6-5-lease-reclamation-and-stuck-run-detection.out`,
with documentation rechecked after final wrapping in `-final` logs;
`cs delta 314d6d2e` reported no issues). Real-PostgreSQL confirmation on this
repair: PostgreSQL 17 (`postgres:17-alpine`) on `127.0.0.1:55432` reported
`3 passed` for recovery concurrency and `1 passed` for the SIGTERM held-batch
rollback test (logs
`/tmp/pg-episodic-2-6-5-lease-reclamation-and-stuck-run-detection-recovery-concurrency-repair.out`
and
`/tmp/pg-episodic-2-6-5-lease-reclamation-and-stuck-run-detection-sigterm-repair.out`);
the container was removed afterwards.

### `EP-M1` split-transaction pricing-pin repair (2026-12-29)

The follow-up assessment `EP480-f8e478dd-20261229T000000Z` found that pinning
the draft's pricing snapshot in the `draft.generated` transaction could lose a
paid draft: when the provider returned a draft whose pricing card was missing,
or when cancellation landed during the pin, the unit of work rolled back before
the event committed and the synchronous hand-off ran, so the session had no
billable draft and the failure writer could not reconcile one.

`record_draft_generated` now commits `draft.generated` in its first transaction
and runs `on_committed` synchronously before cleanup awaits. When a cost
recorder is configured, it then opens a second unit of work, pins the draft's
pricing snapshot at the captured call start or event instant, and commits the
pin. A pin failure or cancellation therefore leaves the committed draft event
and its usage durable; the terminal failure/cancellation writer reconciles the
event and rolls back rather than committing a terminal state without its cost
when pricing still fails, and the recovery sweep retries a committed event once
a card is available. The pricing pin remains committed before any later
rate-card edit or removal, and terminal paths reuse it.

New tests: `test_record_draft_generated_commits_event_before_pin_failure` and
the updated `test_record_draft_generated_pins_pricing_at_captured_instant` in
`tests/test_generation_run_persistence.py`;
`test_missing_pricing_card_preserves_committed_draft_usage` and
`test_cancellation_during_draft_pricing_pin_records_cost` in
`tests/test_generation_run_launcher_pricing.py`; and
`test_failed_draft_pin_keeps_committed_event_for_reclamation` in
`tests/canonical_storage/test_generation_run_recovery_pricing_pin.py`. Negative
control: restoring the single-transaction pin made all four fail (`4 failed`;
log `/tmp/pin-split-negative-control.out`): the draft event did not commit
before the failure, the missing-card launch ended `failed` with no draft event,
cancellation omitted `draft.generated`, and the failed-pin recovery seed left
no events.

### `EP-M1` embedded pricing-snapshot repair (2026-12-29)

The follow-up assessment `EP480-49679d95-20261229T063100Z` found that a crash
or pin failure between the `draft.generated` commit and the separate pricing
pin transaction left a durable event with no pin. If the card was then edited
or removed, recovery re-resolved the captured instant against the current
catalogue: a removed card rolled back the reclamation batch, and an edited card
changed the cost. The card-change test only edited the card after confirming a
pin existed.

`GenerationRunPersistence.record_draft_generated` now resolves the draft's
immutable snapshot with `CostRecorder.resolve_pricing_snapshot` before the
event commits (using the active event unit of work, and tolerating a resolution
failure so it cannot block the event), embeds it in the `draft.generated`
payload through `episodic.cost.pricing_snapshot_payload`, then pins it from the
embedded snapshot in the second transaction. `CostProviderOperation` carries an
optional `selected_snapshot` validated to price the operation's own subject, and
`CostRecorder.pin_run_pricing` pins that snapshot directly instead of
resolving the catalogue. `draft_cost_payload.parse_draft_cost_payload` decodes
the embedded snapshot strictly: an event without a `pricing_snapshot` key is
legacy and still resolves the catalogue at its captured instant, while a
present but malformed, hash-mismatched, or mismatched-subject snapshot is
counted as unledgered rather than repriced. `draft_provider_operation` and
`draft_cost_from_event` carry the embedded snapshot through every terminal and
recovery path, and
`CostProviderOperation`/`CostRecorderPort`/`ProviderCallRecord` moved to
`episodic.cost.recorder_types` (application group) and
`PersistenceRuntime`/`PersistenceContext` to
`episodic.generation.launcher_persistence_runtime` to stay within the 400-line
module ceiling; the new payload codec module is grouped as `domain_ports`.

New tests: `test_stop_between_event_and_pin_keeps_embedded_snapshot` (`removed`
and `edited` variants) in
`tests/canonical_storage/test_generation_run_recovery_pricing_pin.py`, which
fails the pin transaction after the event commits, asserts the embedded
snapshot, changes or removes the card, and asserts reclamation still produces
the captured 80-minor-unit cost; `test_cost_pricing_snapshot_payload.py` for
the codec round trip and tamper rejection; updated persistence and recorder
tests for the embedded payload, resolution failure fallback, and direct pinning
from `selected_snapshot`. Negative control (2026-12-29): with
`_embedded_pricing_snapshot` in `draft_cost_payload.py` temporarily reduced to
returning no snapshot while the rest of the repair stayed in place, both new
storage cases failed — `[removed]` at `report.reclaimed == 1` (observed `0`,
the draft was left un-reclaimed once the card was gone) and `[edited]` at
`rows[0].computed_cost_minor == 80` (observed `5000`, the edited rate).

### `EP-M1` pre-commit hand-off, public payload, and strict decode repair (2026-12-29)

The follow-up assessment `EP480-97e58eff-20261229T111500Z` found three gaps. (1)
`record_draft_generated` awaited the `draft.generated` event write before
calling `on_committed`, so a cancellation or deadline that interrupted the
write rolled the transaction back with no billable draft handed to the session,
and the failure writer reconciled only committed events. The session now sets
`billable = BillableDraft(result, clock())` immediately after the provider
returns and updates it with the committed event instant through the post-commit
hand-off; `record_failure` and the cancellation recorder accept that
`BillableDraft`, and `record_run_draft_costs` in
`episodic/generation/draft_cost_reconciliation.py` decodes committed
`draft.generated` events strictly and costs the in-memory draft in the terminal
transaction when no committed event carries its provider response identifier.
(2) `serialize_generation_event` in `episodic/api/generation_serializers.py`
returned the stored payload verbatim, exposing the embedded pricing snapshot's
rates, metadata, and source document. The serializer now copies the payload
without the server-private `pricing_snapshot` key while the stored event keeps
it for recovery. (3) `record_costs` skipped committed draft events whose
payload could not be decoded, letting an in-process failure commit a terminal
state without that cost or the reclamation path's unledgered count and alert.
`record_run_draft_costs` now decodes every committed event with
`draft_cost_from_committed_event`, raising `DraftCostDecodeError` before any
cost is recorded so the failure transaction rolls back and the run stays
non-terminal for recovery to count and alert.

New tests: `test_cancellation_during_blocked_draft_event_write_records_cost` in
`tests/test_generation_run_launcher_pricing.py` (with `DraftWriteGate` and
`DraftWriteGateUnitOfWork` in
`tests/generation_run_launcher_read_fault_support.py`) asserts a cancellation
while the draft event append is blocked leaves the run failed with no
`draft.generated` event and two ledger rows plus one pin;
`tests/test_generation_run_api_event_payload.py` asserts the events API omits
`pricing_snapshot` while storage retains it; and
`test_in_process_failure_refuses_malformed_embedded_snapshot` in
`tests/test_generation_run_failure_reconciliation.py`, together with
`test_malformed_embedded_snapshot_refuses_failure_terminal_write` in
`tests/test_generation_run_launcher_pricing.py`, asserts a malformed embedded
snapshot refuses the terminal write and leaves the run non-terminal. Negative
controls in an isolated copy (2026-12-29): removing the pre-commit session
hand-off made the blocked-write cancellation test fail with empty ledger rows;
unfiltering the serialized payload made the API test fail on the exposed
snapshot; and reverting strict decoding to skip undecodable events made the two
malformed-snapshot tests fail (`2 failed`).

### `EP-M1` failed-terminal-cost-write usage preservation repair (2026-12-29)

The follow-up assessment `EP480-4e3a5c58-20261229T140300Z` found one remaining
cost-retention gap: when cancellation interrupted `draft.generated` before
commit, the terminal transaction priced the in-memory `BillableDraft`, and if
that pricing failed (for example a missing card) the transaction rolled back
with no committed draft event or ledger entry; a later recovery sweep read only
committed draft events and could reclaim the run without recording or counting
the paid usage.

`GenerationRunFailurePersistence._write_failure` now wraps its terminal
transaction via `episodic/generation/draft_usage_preservation.py`: when it
raises while a `BillableDraft` is held, it commits a snapshotless
`draft.generated` event carrying the provider response and usage in a separate
best-effort transaction unless a committed event already names that response
identifier, then re-raises so the run remains non-terminal. The best-effort
write lives in `episodic/generation/draft_usage_preservation.py`
(`preserve_draft_usage`) so the failure writer keeps its original code
complexity within CodeScene's file limit. A later sweep costs that event (or
counts it as unledgered) instead of losing the returned usage; a failure while
preserving is logged as
`generation_run_launcher.draft_usage_preservation_failed` without masking the
terminal failure.

New test `test_failed_terminal_pricing_preserves_usage_for_recovery` in
`tests/test_generation_run_draft_usage_preservation.py` blocks the
`draft.generated` append with `DraftWriteGate`, cancels the run, makes terminal
pricing fail with an empty pricing directory, and runs a recovery sweep,
asserting the run is reclaimed with two ledger rows, one pricing pin, and
`unledgered_drafts == 0`. Negative control (2026-12-29): reverting
`launcher_failure.py` to the pre-repair version made the test fail with
`AssertionError: ['run.started']` (no preserved draft event).

### `EP-M1` concurrent hold reconciliation, bounded hold release, and pre-graph deadline repair (2026-12-31)

The assessment on `13182350` found three remaining gaps. (1) Two invocations
that both found no registered hold before awaiting `_RowLockHold.open` could
both open compatible `FOR KEY SHARE` locks, and the later registration replaced
the first hold and its owner; if the later invocation lost the claim and
released its hold, the claimant's hold was no longer tracked.
`RunUsageHolds.hold` now re-checks `_holds` after opening, joins the registered
hold under its own owner, and releases its redundant transaction instead of
replacing it. A follow-up assessment on `ecd9720a` found that the joining
invocation ran `set_timeout` on the owner's shared `AsyncSession`, which
cancellation could invalidate (dropping the owner's row lock) and which
SQLAlchemy does not support concurrently; joining now only registers ownership
in the registry, never touches the hold session, and `set_timeout` is removed.
A further assessment on `47548b3b` found that a joining invocation inherited
the first holder's remaining lifetime, so a later claimant could own the run
while the shared hold lapsed, and that a stale hold's failed commit revisited
the owner's session. Each invocation now opens its own row-lock transaction
under its own lifetime (`HeldRows` in
`episodic/generation/usage_hold_registry.py` tracks each `(run, owner)` row),
so a later claimant is protected for its own full lease plus margin; a join
never shares the earlier holder's connection, and the registry never runs SQL
on another owner's session. A commit that fails on a lapsed transaction is
logged and its connection discarded. The PostgreSQL tests
`test_concurrent_first_acquisitions_keep_both_owners` (both paused first
acquisitions stay owned),
`test_cancelled_and_concurrent_joins_keep_the_owners_lock` (cancelled and
concurrent joins leave the owner's row lock held) in
`tests/canonical_storage/test_generation_run_usage_hold_concurrent_acquisition_race.py`,
and `test_later_claimants_hold_lasts_past_the_first_owners_lapse` (a later
claimant's own hold outlives the first owner's lapse and a sweep still skips
the row until that hold releases). (2) Launcher shutdown awaited
`release_owned` outside the retention-close bound, and `release_owned` awaited
every hold commit without a timeout. `RunUsageHolds.release_owned` takes
`deadline_seconds`, schedules each owner's releases concurrently, and
`drain(deadline_seconds=...)` waits with `asyncio.wait` without cancelling a
stalled commit, logging `generation_run_launcher.usage_hold_release_timeout`;
launcher shutdown passes the remaining cancellation-write budget. The
PostgreSQL test `test_shutdown_bounds_a_stalled_hold_release_commit` in
`tests/canonical_storage/test_generation_run_usage_hold_shutdown_commit_race.py`
stalls the hold commit, asserts shutdown returns bounded and a sweep cannot
reclaim the protected row, then releases the commit and sweeps successfully. (3)
`_drive_run` started a fresh full-duration timeout only after hold acquisition
and the quality-mode read, so pre-graph work was unbounded and a delayed read
let the graph run past the previously calculated deadline contrary to
`INV-BOUND`. `_drive_run` now wraps `_attempt_run` (hold acquisition,
quality-mode read, and graph) in one `run_within_lease` call bounded by the
invocation's `ExecutionDeadline`; `run_within_lease` accepts an optional
`deadline` and uses its remaining time. New tests
`test_blocked_pre_claim_read_fails_with_the_execution_deadline` and
`test_delayed_read_shortens_the_graphs_remaining_deadline` in
`tests/test_generation_run_deadline_pre_graph.py` cover a blocked pre-claim
read and a delayed read followed by graph work. Negative controls (2026-12-31):
the delayed-read test would pass with a fresh graph window; a paused pre-claim
read without the shared scope stayed pending until released; and restoring the
joiner's `set_timeout` call on the owner's session made
`test_cancelled_and_concurrent_joins_never_touch_the_owners_session` fail with
`AssertionError: joins must not touch the owner session`, reverted afterwards
(`2 passed`). No schema migration was added.

A further assessment on `32daf909` found that an invocation's own hold could
expire before its lease: the hold opened before the quality-mode read and
before the claim, while the lease starts at claim time, so a slow pre-claim
step left the hold's idle timeout expiring before the lease it was meant to
cover. An assessment on `63060a7a` found three gaps in the first repair: a
delay between re-arming and the claim could still leave the hold shorter than
the lease, the delayed-claim test did not inject the delay it claimed to, and a
replacement hold did not close the session it replaced.
`_RowLockHold.set_timeout` is restored for the owner's own session only.
`RunUsageHolds.rearm(token, ttl_seconds=None, *, claim_proof=None)` now runs
right after `claimer.claim` returns, from
`_LauncherRunSession._rearm_hold_at_claim` (raising `RuntimeError` when the
hold cannot cover the claim), so the server-side idle timeout starts at that
re-arm; the claim also hydrates the run before it returns, so the re-arm is not
exactly at the claim instant. A hold whose transaction already lapsed is
replaced through `_RowLockHold.open(..., claim_proof=...)`, whose guard accepts
the invocation's own `running` row while the stored claim proof and an
unexpired lease match; the replaced session is rolled back and closed through
`_RowLockHold.discard` and `_discard_tracked` so it is never left checked out
retaining its lock. A joining invocation still never touches another owner's
session. The real-PostgreSQL test
`test_delayed_pre_claim_read_keeps_the_hold_past_the_lease` in
`tests/canonical_storage/test_generation_run_usage_hold_claim_lifetime_race.py`
delays the quality-mode read by 1.5 s against a 3 s lease on a wall clock,
measures that the claim started after the delay, and sweeps after `now()` passes
`lease_expires_at` but before the re-armed hold's deadline, with the returned
usage still uncommitted, asserting the sweep skips the hold and the retained
draft is later costed; `test_rearm_replaces_a_lapsed_hold_on_the_claimed_row`
and `test_replaced_lapsed_hold_is_discarded_after_rearm_failure` in
`tests/canonical_storage/test_generation_run_usage_hold_concurrent_acquisition_race.py`
cover the post-claim replacement and the cleanup of a non-disconnect re-arm
failure. Negative controls: disabling the re-arm after the claim made the
delayed-claim test fail with
`AssertionError: the re-armed hold still protects the row`; disabling
`_discard_tracked` made the replacement test fail with
`AssertionError: the replaced session is closed`. No schema migration was added.

A further assessment on `18d39e68` found that a sweep could overtake a retry
once the hold lapsed: preservation and spool saves could fail past the hold's
server-side timeout, leaving the draft only in memory, and after storage
recovered a sweep could lock the expired run before the next retry wrote, then
fail the run without costing or counting the usage. `RetainedDraftUsage` now
takes optional `keep_hold` and `hold_lifetime_seconds`; `_retry_loop` waits
(sliced at a sixth of the hold lifetime, capped at a third) and then re-arms
every retained draft's hold before each round; the re-arm runs shielded from
cancellation so a stopped loop never cancels in-flight SQL and drops the row
lock, and it is not run at the loop's start before its first wait, where
shutdown's cancellation could abort it; when a re-arm raises or is refused, the
draft is offered to the spool again. `_LauncherHoldHooks` (new module
`episodic/generation/launcher_hold_hooks.py`) is the launcher's live view for
the release, release-owned, and keep hooks (keep calling
`shared_holds(...).rearm(hold, lease.usage_hold_seconds, claim_proof=proof)`),
so `launcher.py` stays within the module length limit; the spool helpers moved
to `episodic/generation/retained_draft_spool.py`. The real-PostgreSQL test
`test_restored_storage_after_hold_expiry_cannot_overtake_the_retry` (new module
`tests/canonical_storage/test_generation_run_usage_hold_retry_race.py`) keeps
preservation and the spool save failing past a 3 s hold's timeout, restores
both, pauses the next retry at its preservation lock, sweeps, and asserts the
sweep reclaimed nothing while the row stays `running` with only `run.started`;
once the paused retry preserves the draft and releases the hold, a sweep
reclaims one run with the draft costed. The fourth test in
`test_generation_run_usage_hold_retention_race.py` (renamed
`test_live_hold_survives_its_server_side_timeout_while_retrying`, replacing
`test_fault_beyond_the_hold_timeout_is_recovered_through_the_spool`) now keeps
the fault live past the 1.5 s hold timeout and asserts the hold is still held
and the sweep reclaims nothing, then clears the fault and verifies recovery.
Negative control (2026-12-31): neutralizing `_keep_holds` made the overtaking
test fail with `assert 1 == 0` on the first sweep's `report.reclaimed`,
reverted afterwards. During the full-gate run two existing real-PostgreSQL tests
(`test_shutdown_bounds_a_stalled_hold_release_commit` and
`test_shutdown_keeps_the_draft_when_spool_save_fails`) failed because the
loop's first re-arm ran immediately at loop start, before its first wait, where
shutdown's cancellation could abort the in-flight SQL and drop the lock;
removing that re-arm (the post-wait re-arm before each round remains, now
shielded with `asyncio.shield` so a cancelled loop lets an in-flight re-arm
finish) restored both tests, and the 56 related usage-hold, spool, recovery,
and retained-draft tests pass. Two wording corrections: the hold lifetime
starts at the post-claim re-arm (the claim also hydrates the run before it
returns), and `usage_hold_row_lock._RowLockHold` documents that `lock_timeout`
bounds lock waits, not every stalled server response. Unit tests
`test_retry_loop_rearms_holds_and_caps_its_wait` and
`test_failed_or_refused_rearm_reoffers_the_draft_to_the_spool` in
`tests/test_generation_run_retained_draft_usage.py` check the re-arm, the
capped wait, and the spool offer after a failed or refused re-arm. No schema
migration was added.

### `EP-M1` pre-hand-off process loss and failed-resolution success repair (2027-01-01)

The assessment on `080c83ed` (request `EP480-080c83ed-20270101T033824Z`, reply
8272297069) found two gaps in the spooled-snapshot hand-off and resolution
paths. (1) Process loss after snapshot selection but before the hand-off row
commits can still leave only the earlier provisional, snapshot-less spool row
durable. A selected snapshot held only in memory cannot survive process exit;
the guarantee is the narrower one that the hand-off row's commit is the point
from which the selected snapshot and event instant are durable, awaited by the
writer before it appends its draft event, and that recovery never treats the
provisional row as selected: it replays that row at its captured provisional
instant against the catalogue in force at recovery. `refresh_guarded` still
commits the hand-off row before the event; `INV-COST`, ADR-0032, ADR-0040, the
developer guide, and the migration note now state this boundary, and a
real-PostgreSQL test stops the writer while the hand-off save is paused before
its commit, simulates process loss, edits the May card, and asserts the sweep
costs the provisional facts from the edited May card (5000 minor units in period
`2026-05` at the provisional instant, the May pin, `draft.generated` at the
provisional instant, run failed, every spool row resumed, and no hand-off row
committed). (2) A transient `spool.resolve` failure after the draft event
commits could leave the run's spool row suspended, so the terminal success
update rejected it and the launcher recorded a generation failure for a
successful run. `persist_success` now calls the new
`replay_transaction_usage(uow, run_id)` helper in
`episodic.generation.launcher_persistence_runtime` at the start of its own unit
of work; the helper calls the declared
`uow.generation_runs.replay_suspended_usage(run_id)` on the composite port
(declared by `GenerationRunUsageReplayPort` and mixed into `GenerationRunPort`
by the later pre-merge repair below), and `SqlAlchemyGenerationRunPortAdapter`
now forwards `replay_suspended_usage` to the store. The failure writer's old
pre-terminal replay (`PersistenceRuntime.replay_spooled_usage`) ran in a
separate transaction before its authority was checked; it was a silent no-op in
production only because the adapter forwarding was missing, and restoring the
forwarding exposed that a fresh fallback cancellation write (no draft, no
claim) could replay a still-held, still-retained draft's spool row and that a
pre-terminal replay transaction took the run's row lock before the failure
claim; the protocol method, its implementations, and the
`replay_suspended_usage` module helper are removed, and the failure writer now
calls `replay_transaction_usage(uow, run_id)` inside `_commit_failure` after
`_failure_authority` returns a token. The replay locks the run row and replays
or retires the suspended rows inside the terminal transaction, deduplicating
against the committed `draft.generated` event, so both terminal writers commit
with the usage already counted and resumed. Covered by the real-PostgreSQL test
`test_failed_spool_resolution_still_succeeds` in
`tests/canonical_storage/test_generation_run_usage_spool_resolve_failure_race.py`:
`spool.resolve` is made to fail once after the draft event commits, and the
test asserts the run succeeds with one `draft.generated` and `run.succeeded`, no
`run.failed`, the usage row resumed with the June snapshot, the hand-off row
resumed, and the expected June ledger entries and pin. Negative controls
(2027-01-01): removing the `replay_transaction_usage` call from
`persist_success` fails the resolution test with the run status `failed`, and
letting the pre-hand-off test commit the hand-off row or skip pausing it fails
its preconditions. No schema migration was added.

### `EP-M1` multi-draft roll-up finalization repair (2027-01-01)

Codex review 6582530476 on head `c4ce140e` (inline finding 5115877271 on
`episodic/generation/draft_cost_recording.py`) found that `record_draft_cost`
called `recorder.finalize_run` for every draft. Both `record_run_draft_costs`
and recovery's `_record_run_costs` call that helper once per draft, so a run
with more than one `draft.generated` response finalized its roll-up after the
first draft and the ledger's `ON CONFLICT DO NOTHING` idempotency key
(`run:{id}:rollup`) kept that smaller total. `record_draft_cost` now records
only the pricing pin and provider call. The new
`finalize_run_rollup(recorder, run_id, records)` in
`episodic/generation/draft_cost_recording.py` finalizes a run once after every
draft is recorded, using the latest draft's captured instant for the roll-up
timestamp and billing month, and refuses an empty record list.
`record_run_draft_costs` collects every committed event record and any
uncommitted in-memory source, records them all, then finalizes the roll-up once
only when at least one draft was costed. Recovery's `_record_run_costs` does
the same after its event loop. A run with no costed draft still writes no
roll-up. Covered by the real-PostgreSQL tests in
`tests/canonical_storage/test_generation_run_draft_rollup.py` (reclamation of
two drafts, terminal reconciliation of two drafts, reconciliation with an
uncommitted source, and the success transaction with two committed drafts),
unit tests for the recovery service
(`test_reclaiming_sweep_rolls_up_every_draft_once` in
`tests/test_generation_run_recovery_rollup.py` and
`test_record_failure_rolls_up_two_committed_drafts_once` in
`tests/test_generation_run_failure_reconciliation.py`), and the updated
`tests/test_cost_recorder_instants.py` and
`tests/canonical_storage/test_generation_run_recovery_costs.py` now finalizing
explicitly. Negative control (2027-01-01): restoring the per-draft
`finalize_run` inside `record_draft_cost` failed 8 of 19 focused tests (the
stored roll-up total was 300 instead of 1000 for two drafts); removing the
per-draft call restored all 33 focused tests. No schema migration was added.

### `EP-M1` formal-review repair for the 44 inline findings on `20bb857d` (2027-01-01)

The formal review on `20bb857d` (review banners 6582838227 and 6582844187)
reported 44 inline findings plus pre-merge rows Testing (Overall) FAIL, Unit
Architecture FAIL and Domain Architecture WARN. `episodic/alerting/sentry.py`
now places `check_in_id` and `environment` in the start transition's JSON body
as well as the query string, because Sentry Relay selects one or the other
rather than merging them. `episodic/alerting/sentry_protocol.py` translates an
out-of-range deferred `parsed.port` `ValueError` into a redacted
`SentryConfigurationError` and rounds fractional minute durations upward with
`max(1, math.ceil(seconds / 60))`. `run_recovery_coordinator.py` reports
`INTERRUPTED` and exit status 1 when cancellation arrives during final alert
delivery; `run_recovery_findings.py` withholds observation-dependent clear
emissions when observation is incomplete; `run_recovery_pending.py` uses one
captured instant for the abandonment claim and failure; `draft_cost_payload.py`
rejects negative aggregate token counts through `_non_negative_int`;
`usage_hold_concurrency.py` starts the concurrency probe after the first
transaction opens; and `run_recovery_settings.py` translates an invalid port
`ValueError` into `RecoverySettingsError`. The recovery CronJob template gains
`runRecovery.allowedVolumeMounts` so database-required mounts such as
`/app/.postgresql` are carried with their volumes, rejects a conflicting
`secretEnvFromKeys.PRICING_SNAPSHOT_DIRECTORY` and copied `subPathExpr` mounts,
and carries the chart's `nodeSelector`, `affinity` and `tolerations` into the
recovery Pod. The retained-draft race support drops the unused
`sorted((factory.first, run_id))` overlap bookkeeping that raised `TypeError`
on the first overlap, and the retained-draft, supervisor and stalled-retry race
tests wait on post-retention re-arm counts, restore spool failure before
launching run B, count reclamations across both sweeps, and protect their
launcher lifetimes with teardown that releases gates and awaits bounded
shutdown. The failure-cost deadline scenario uses `BlockingQualityEvaluator`,
the recovery alerting test uses the production structured-log adapters, and the
remaining test-contract and docstring findings are addressed across the
alerting, launcher and test-support modules. The Unit Architecture and Domain
Architecture findings are addressed by moving the process-wide hold registry
into the canonical `UsageHoldPort`
(`episodic/canonical/generation_usage_hold_ports.py`) with its outbound adapter
`SqlAlchemyUsageHolds` (`episodic/canonical/storage/usage_hold.py`) and moved
registry, row-lock and concurrency modules, so `episodic.generation` no longer
imports SQLAlchemy; a guard test (`tests/test_generation_import_purity.py`)
keeps the application package free of storage drivers. The Testing (Overall)
row is addressed by new direct unit tests for `episodic/alerting/fanout.py`
(`tests/test_alerting_fanout.py`) and the spool save merge policy
(`tests/test_usage_spool_save.py`). The row's negative controls were run on
`a37e4a8c`, each mutation applied alone, observed to fail a named assertion and
reverted: in `episodic/alerting/fanout.py`, re-raising in
`FanoutAlertAdapter.publish` failed
`test_fanout_alert_delivers_later_adapters_after_a_raising_child` with
`RuntimeError: provider outage`, re-raising in `FanoutHeartbeatAdapter.begin`
failed `test_fanout_heartbeat_begin_and_finish_survive_raising_children` with
`RuntimeError: begin refused`, re-raising in `FanoutHeartbeatAdapter.finish`
failed the same test with `RuntimeError: finish refused`, collapsing
`_combine_receipts`'s failure code to `delivery_failed` failed three tests
(`test_fanout_alert_preserves_the_first_failure_code[fixed-code]` among them),
removing the adapter check in `_validate_fanout` failed
`test_fanout_rejects_no_adapters`, and removing the provider check failed
`test_fanout_rejects_an_empty_provider_label`; in
`episodic/canonical/storage/usage_spool_save.py`, inverting or dropping the
snapshot preference failed
`test_select_preferred_prefers_a_selected_snapshot_over_none` and the
`payload_covers` test, making the instant comparison strict failed
`test_select_preferred_prefers_the_incoming_record_on_an_equal_instant`,
reversing it failed
`test_select_preferred_prefers_the_later_instant_without_snapshot_change`,
making `payload_covers` always false or equality-only failed
`test_payload_covers_is_true_only_when_the_existing_row_dominates`, and making
`select_preferred` always return the incoming or always the existing record
each failed two or three `select_preferred` tests. Documentation was corrected
in `docs/developers-guide.md`, `docs/users-guide.md`, `docs/migration-0.2.0.md`
and this plan, including removing retired interfaces from the current
inventory. No schema migration was added.

### `EP-M1` CodeScene repair for the three findings on `4f05a370` (2027-01-01)

The hosted `CodeScene Code Health Review (main)` check on `4f05a370` failed its
new-code health gate with three findings. In
`episodic/canonical/generation_usage_hold_ports.py`, the four `InertUsageHolds`
no-op methods shared one `_ = parameter` shape and tripped Code Duplication
(9.39); `release_nowait` now awaits `release`, and `is_held` derives its answer
from `owners_of` instead of returning a literal, which removes the shared shape
while keeping the inert semantics. In
`episodic/generation/launcher_failure_records.py`, `record_owned_failure` took
six arguments (max four, 9.69); it now takes one `OwnedFailure` dataclass
holding `run_id`, `failure`, `claim` and `draft`, with the `FailureSteps`,
`RetainedDraftUsage` and caller-owned claim/retention behaviour unchanged. In
`episodic/generation/launcher_shutdown.py`, `shutdown_launcher` took five
arguments (max four, 9.69); it now takes one `LauncherShutdown` dataclass
holding the scheduler, retained usage, hold port, hold owners and timeout.
`InProcessGenerationRunLauncher.shutdown`, `_record_failure` and
`_record_cancellation`, and `_LauncherRunSession.record_escalation` pass the
dataclasses. All three modules score 10.00 and `cs delta 314d6d2e` reports no
issues. No schema migration was added.

### `EP-M1` review-body and assessment repair on `6861a398` (2027-01-01)

The assessment reply 8283722587 on `6861a398` raised two remaining findings and
the informal review body 6582838227 raised 22 more; all were repaired in one
commit on top of the documentation-only commit `6861a398`.

1. **A failed concurrency probe was cached as concurrency.** The probe's
   exception branch returned `True`, so a transient connection failure on a
   serializing backend would establish holds without proof that another session
   could proceed. `probe_session_concurrency` now returns `None` for a timeout
   or any other probe exception, and `_sessions_are_concurrent` caches `True`
   only after such a conclusive answer; three inconclusive probes refuse the
   acquisition without caching. Regression:
   `tests/canonical_storage/test_generation_run_usage_hold_probe_failure_race.py`
   (`test_failed_probe_is_inconclusive_until_the_backend_recovers`) fails
   probe sessions, asserts the acquisition is refused after six probe openings,
   then clears the failure and acquires. The `_DelayedSession` probe support
   gained `failing_indexes` for this.

2. **Multi-draft pricing versus run-level pins.** Two drafts in one billing
   month across a same-month card change could both be priced from the first
   draft's pin. The captured snapshot is now authoritative per call:
   `ProviderCallRecord` gains `selected_snapshot` (validated to price the
   record's own subject), `record_provider_call` persists and uses that
   snapshot through `CostRecorder._call_snapshot` rather than reusing a
   run-level pin, and `record_draft_cost` forwards `record.pricing_snapshot`. A
   call without a selected snapshot (a planning call) still reuses the pin or
   resolves at its recorded instant, and a run-level pin row is still written
   once per run. Regression:
   `test_two_drafts_across_a_same_month_card_change_keep_their_prices` in
   `tests/canonical_storage/test_generation_run_draft_rollup.py` writes a card
   at 10 for June 1 and at 20 for June 20, costs one draft captured June 10 and
   a second captured June 24, and asserts provider costs 300 and 600, a roll-up
   of 900, and one pin row; `tests/test_cost_recorder.py` adds
   `test_call_selected_snapshot_overrides_a_run_pin` and
   `test_call_record_rejects_a_snapshot_for_another_subject`. ADR-0032,
   `docs/episodic-podcast-generation-system-design.md` and
   `docs/migration-0.2.0.md` were aligned (the snapshot is durable only when
   the hand-off commits).

3. **Keepalive supervisor lifetime.** `HoldKeepalive._supervise` stayed alive
   until `stop()`, leaking a task for any launcher that ever retained a draft,
   and `resume()` unconditionally restarted it. The supervisor now lives in
   `RetainedDraftKeepalive`
   (`episodic/generation/retained_draft_keepalive.py`), starting only when a
   protected draft exists and stopping once `GuardedDrafts.has_exposed()` and
   the retained set are both empty; a later retained draft restarts it.
   `RetainedDraftUsage.resume()` re-schedules only when a draft still needs
   protection. Covered by `_supervisor_stopped`,
   `test_keepalive_restarts_for_a_draft_retained_after_drain` and
   `test_finished_keepalive_workers_leave_the_registry` in
   `tests/test_generation_run_retained_draft_keepalive.py` and the new
   `tests/test_generation_run_keepalive_lifecycle.py`. ADR-0032 and ADR-0040
   now record that the supervisor stops once no protected draft remains, and
   qualify the storage-outage limit: re-arms and spool saves that both keep
   failing can make a live run reclaimable.

4. **Documentation and contract corrections.** The liveness doctests in
   `episodic/canonical/generation_run_liveness.py` are self-contained and pass
   under `doctest.testmod` (10 attempted). The Helm schema's
   `alertRouteVerifiedOn` pattern now rejects impossible calendar dates
   (`2027-02-29`) and accepts `2028-02-29`;
   `tests/test_helm_run_recovery_validation_contract.py` covers both. The
   recovery CronJob metadata carries recovery-only labels
   (`app.kubernetes.io/name: episodic-run-recovery`) rather than the API
   selector labels, with `tests/test_helm_run_recovery_contract.py` and
   `charts/episodic/README.md` updated. The recovery finding templates use
   `{lease_word}` so a count of one reads `1 expired lease` (snapshot
   `tests/__snapshots__/test_sentry_alert_adapter.ambr` updated, and
   `tests/test_operational_findings.py` formats the same placeholder). The
   developer guide's sweep-failed runbook now names the observation-exception
   log `generation_run_recovery.sweep_failed` beside `reclaim_failed`; the
   users' guide records `SIGTERM`/`SIGINT` interruption; the developer guide
   and ADRs use the initial-probe-plus-two-retries wording; and the plan goal
   qualifies the storage-failure limit.

5. **Race-test hygiene.** The recovery race tests assert sorted ledger scopes
   and provider-call usage by scope rather than positional row order, the
   Unix-socket candidate check probes the real socket path for the DSN's port,
   the keepalive and guard-scope tests release gates and tokens in a `finally`
   or finalizer, `_hold_after_delayed_probe` releases its token after its
   assertions, and the vidaimock latency fixture guards `terminate` on a
   missing process. `_CountingRearmSession` in
   `tests/canonical_storage/_retained_draft_race_support.py` now implements
   `__aenter__`/`__aexit__`: without them the proxy delegated the context
   manager to the real session and every probe under the delayed factory
   raised, which the old `True` branch had masked.

Negative controls were run on each new guard alone on top of the repair: with
the probe exception branch restored to `is_concurrent = True`,
`test_generation_run_usage_hold_probe_failure_race.py` fails
(`a failed probe must not establish a hold`); with `selected_snapshot` dropped
from `record_draft_cost`,
`test_two_drafts_across_a_same_month_card_change_keep_their_prices` fails; with
`stop_if_idle` disabled,
`test_close_stops_the_supervisor_and_resume_leaves_it_stopped` times out; with
`_CountingRearmSession.__aenter__` removed,
`test_guard_does_not_stop_rearming_other_retained_drafts` times out; and with a
loose date pattern, `test_alert_route_date_is_schema_checked_and_annotated`
fails on `2027-02-29`. The targeted real-PostgreSQL race suite passed (24
passed, one Unix-socket skip). No schema migration was added.

### `EP-M1` reconciliation repair on `307a8459` (2027-01-01)

The review-body reconciliation (reply 8286146843) and the assessment reply
8286174556 on `307a8459` accepted both earlier assessment findings and left
three further items, all repaired in one commit on top of `307a8459`.

1. **Keepalive stop/restart race.** `RetainedDraftKeepalive.stop_if_idle`
   awaited `HoldKeepalive.stop()`, which cancels the supervisor and awaits it.
   A draft retained after that cancellation but before the supervisor task
   finished left `HoldKeepalive.start()` seeing a not-done task and doing
   nothing, so the old supervisor exited with the new draft unprotected.
   `HoldKeepalive.start()` now starts a replacement supervisor while the
   previous one is still cancelling
   (`not task.done() and not task.cancelling()`), `is_running` reports a
   supervisor as alive until its task is done, and `stop_if_idle` re-checks the
   protected predicate after the awaited stop and starts the supervisor again
   when a draft arrived. Covered by
   `tests/test_generation_run_keepalive_stop_race.py`, whose tests were later
   strengthened and renamed:
   `test_draft_retained_during_the_awaited_stop_is_re_armed` and
   `test_start_replaces_a_cancelling_supervisor_and_re_arms` (plus
   `test_stop_if_idle_restarts_when_protection_arrives_during_the_stop`). The
   earlier controls ran on the first versions,
   `test_stop_if_idle_restarts_when_a_draft_is_retained_during_the_stop` and
   `test_start_replaces_a_supervisor_that_is_still_cancelling`: restoring the
   old `stop_if_idle` failed the first and restoring the old `start` check
   failed the second. On the strengthened tests, restoring the old
   `stop_if_idle` fails
   `test_stop_if_idle_restarts_when_protection_arrives_during_the_stop` and
   restoring the old `start` check fails
   `test_start_replaces_a_cancelling_supervisor_and_re_arms`.

2. **Conflicting recovery and pricing documentation.** ADR-0032's passage no
   longer says a stalled operation never lets a hold lapse without the
   re-arms-continue qualification, and now states that the live-process lapse
   belongs to the same accepted outage gap as process exit; the migration note
   and system design qualify the preserved-draft repricing claim to a draft
   carrying a selected snapshot (a snapshot-less preserved draft resolves the
   catalogue at its captured instant) and the migration note qualifies the
   live-process hold keepalive the same way.

3. **Unix-socket candidate identity.** `_socket_dsn` now reads the configured
   server's system identifier and postmaster start epoch, and
   `_reaches_same_server` accepts a candidate only when it connects over a Unix
   socket _and_ reports the same pair, so another PostgreSQL server sharing the
   port in a different socket directory is rejected. Unit checks in
   `tests/canonical_storage/test_generation_run_recovery_socket_identity.py`
   cover a TCP candidate, a different server first on the same port, and only a
   different server answering (which skips). Negative control: removing the
   identity comparison fails all three.

No schema migration was added.

### `EP-M1` six-thread review repair on `624799e5` (2027-01-01)

Six inline threads from the `20bb857d` formal review still carried CodeRabbit
follow-up replies saying the earlier `4f05a370` repairs were incomplete, and
the ledger had not recorded those replies. Each was re-checked against the
source at `624799e5`; all six were still valid.

1. **Pricing-snapshot callback contract.** The `record_draft_generated`
   docstring described `on_pricing_snapshot` as selecting the snapshot. The
   writer selects it first, at the provider call start when one was recorded
   and otherwise at the event instant, then awaits the callback with the
   selected snapshot and the event instant before the event is appended. The
   docstring now states that order.
2. **Retry-race teardown.** `_case_lifetime` in
   `tests/canonical_storage/test_generation_run_usage_hold_retry_race.py`
   released `round_gate` on teardown but not `gate`, so a launcher waiting on
   the gate could hang shutdown. The finalizer now sets both.
3. **Supervisor-race re-arm baseline.** `_a_empties_the_set` in
   `tests/canonical_storage/test_generation_run_usage_hold_supervisor_race.py`
   captured A's re-arm count before launching A, so the claim-time re-arm could
   satisfy the wait. The baseline is now captured after the retention wait and
   the wait requires a later count, removing the `a_rearms_at_retention` field.
4. **Faulting unit-of-work docstrings.**
   `tests/generation_run_launcher_draft_gate_support.py` documents the
   `__aenter__` return value and the `__aexit__` parameters. Giving both
   classes prose now raised a CodeScene Code Duplication finding on the module,
   so the shared `__aenter__`/`__aexit__` moved to a private
   `_WrappedUnitOfWork` base whose `__aexit__` documents its parameters;
   `DraftWriteGateUnitOfWork` and `FaultingUnitOfWork` supply only their
   run-store wrapping, and the module scores 10.00 with `cs delta 314d6d2e`
   clean.
5. **Draft-exit fault documentation.** `DraftExitFaultUnitOfWork` in
   `tests/generation_run_launcher_read_fault_support.py` documents its inherited
   `__aexit__` parameters and the error and cancel close modes. CodeRabbit's
   reply on the thread accepted the interface and modes but objected that the
   docstring claimed the fault runs only after a commit, while
   `DraftExitFaultStore` marks `appended` when `append_event` returns — before
   any commit — so a rolled-back draft write also triggers the fault. The
   docstrings now say the fault fires after the append returned, including
   after a rollback, and
   `test_draft_exit_fault_fires_after_a_rolled_back_draft_append` in
   `tests/test_generation_run_launcher_quality_ownership.py` aborts the
   transaction after the append and asserts the fault fires once in both modes
   while the run stays `pending` with no recorded events.
6. **Fake recorder exception contract.**
   `RecordingCostRecorder.resolve_pricing_snapshot` in
   `tests/generation_run_persistence_support.py` documents in its `Raises`
   section that the configured `resolve_error` is raised unchanged before
   snapshot selection.

A whole-plan assessment reply on `9578fb52` (Assessment-ID
`EP480-9578fb52-20270101T203000Z`, reply 8290312953) then raised two further
findings, both repaired on top of it:

1. **Run B's re-arm baseline.** `_b_arrives` in
   `tests/canonical_storage/test_generation_run_usage_hold_supervisor_race.py`
   waited for an absolute count of three re-arms for B, which claim-time and
   preservation-guard re-arms could satisfy. It now captures B's count after
   the retention wait and passes it as a baseline to the shared `_b_rearmed`
   helper, whose predicate changed from `count >= times` to `count > baseline`
   (so `_retained_draft_race_support._b_rearmed` is still used only by this
   test and keeps its "still retained" clause).
2. **Live-process outage limit.** `LeaseSettings.usage_hold_seconds` in
   `episodic/generation/launcher_deadline.py` said reclamation requires the
   process to have exited, contradicting ADR-0040's accepted limit that a run
   can become reclaimable while its process is alive once re-arms stop
   refreshing the hold. CodeRabbit's follow-up reply (8290458975) accepted the
   point but drew the distinction the first wording still missed: a hold lapse
   and loss of returned usage are different, because a successful spool save
   makes the usage durable without keeping the hold's row lock alive; the
   suspended spool row is replayed and costed when a reclaiming sweep or an
   authorized terminal transaction next processes the run. The docstring now
   states that distinction and retains the accepted ADR-0040 limit.

The same reply asked for the full-suite failure
`tests/test_api_request_correlation_properties.py::test_http_request_identifier_obeys_contract`
(Hypothesis example `supplied='0\x85'`) to be reproduced or dispositioned. It
is pre-existing on `main`: the test file and
`episodic/_request_correlation_*.py` are byte-identical to `origin/main`
(`caedc1af`; the file entered via `4b8bbd55` on main, not via this branch), the
test model computes `supplied.strip()` on the Python string while the probe
sends UTF-8 header bytes that the ASGI server decodes as latin-1, and the same
file passes with a fresh Hypothesis database (`2 passed in 1.39s`). The
required hosted `lint-test` gate passed on `624799e5` and `707a744a`.

No schema migration was added.

### `EP-M1` keepalive decoupling and stale-claim sweep repair (2026-12-31)

The assessment on `4ca2ccc3` (request `EP480-4ca2ccc3-20261231T073400Z`, reply
8247777860) found two remaining gaps. (1) A retry loop that awaited every
preservation attempt in a round before re-arming any hold let a stalled attempt
or spool call expire the holds, and `retain` awaited the initial spool offer
before starting the loop. Hold re-arming is now a `HoldKeepalive`
(`episodic/generation/retained_hold_keepalive.py`) in its own task, started
before `retain` awaits the spool offer and restarted by `close` and
`start_loops`; it re-arms every held draft every third of the hold lifetime
without waiting for the retry loop. (2) The retry loop awaited a re-arm task
without a shield after its first cancellation, so shutdown's deadline could
cancel the re-arm SQL, invalidate its connection, and release the row lock.
Each re-arm is now a detached task whose completion the keepalive awaits under
`asyncio.shield`, absorbing any number of cancellations and re-raising one
`CancelledError` only after the in-flight re-arms finish. Covered by
real-PostgreSQL tests `test_stalled_retry_beyond_hold_lifetime_keeps_the_hold`
and `test_shutdown_deadline_does_not_cancel_a_stalled_rearm` (both fail against
`4ca2ccc3`, which fails to re-arm the hold while the retry is paused; the
second test's final `report.reclaimed == 1` assertion failed against
`4ca2ccc3`) and unit tests `test_retry_loop_rearms_holds_and_caps_its_wait`,
`test_failed_or_refused_rearm_reoffers_the_draft_to_the_spool`,
`test_stalled_initial_spool_offer_does_not_delay_rearming`, and
`test_repeated_cancellation_waits_for_the_in_flight_rearm` (the last fails
against an unshielded wait, which cancels the in-flight re-arm). No schema
migration was added.

### `EP-M1` process-loss hand-off, failed-hand-off propagation, and late-offer drain repair (2026-12-31)

The assessment on `a8cfd97e` (request `EP480-a8cfd97e-20261231T194249Z`, reply
8263838922) found three gaps in the spooled-snapshot hand-off. (1) A process
exit after snapshot selection but before the usage upgrade committed could
still leave the provisional row: `refresh_guarded` shielded an in-process task
from writer cancellation, which does not survive process exit, and the
rewritten hand-off test released the shielded save before recovery. The writer's
`on_pricing_snapshot` callback now awaits `refresh_guarded`, which first
commits a dedicated hand-off row through the new
`GenerationUsageSpoolPort.save_handoff` (workflow type
`generation_run_draft_pricing_handoff`, step `draft.pricing_handoff`, key
`generation-draft-pricing-handoff:{run}:{sha256(response)}`) carrying the
selected pricing snapshot and event instant before the writer may append its
draft event. The usage-row upgrade remains a best-effort follow-up: a failed
upgrade is harmless once the hand-off row covers the facts, and `spool_offer`
confirms a failed save with `spool_row_covers`, which checks rows of both
workflow types. Recovery (`replay_spooled_usage`) groups suspended rows of both
workflow types by `provider_response_id`, selects the preferred payload with
`select_preferred` (snapshot-bearing before snapshot-less, then later
`captured_at`, with equal payloads resolved by `_prefer_incoming`), appends one
`draft.generated` from the winner at its captured instant, and marks every
grouped row resumed; `resolve`, `is_spooled` and `count_suspended_spool_rows`
cover both workflow types. Covered by the real-PostgreSQL tests
`test_process_loss_before_upgrade_commits_recovers_selected_snapshot` and
`test_failed_upgrade_with_confirmed_handoff_survives_interruption` (each
parametrized over `removed` and `edited`) in
`tests/canonical_storage/test_generation_run_usage_hold_spool_handoff_race.py`:
the snapshot upgrade is stalled or failed, the hand-off row commits the June
snapshot at the June instant while the usage row stays provisional and
snapshot-less, the test simulates loss of the writer process (cancels the
scheduled writer, stops the keepalive, cancels the stalled snapshot task and
lapses the hold) or interrupts the event with the fault live, removes or edits
the June card, and asserts the sweep costs 300 minor units in period `2026-06`
at the June instant with the June snapshot and both rows resumed;
`test_successful_event_write_resolves_the_refused_rearm_spool_row` proves a
successful event write resolves both rows instead of blocking the terminal
transition. (2) A failed snapshot hand-off was ignored: `_offer_spool` returns
`False` when the save fails and no row covers the selected facts, but
`refresh_guarded` discarded that result, so the writer could append its event
without a confirmed hand-off. `refresh_guarded` now raises `RuntimeError` when
the hand-off row cannot commit, aborting `record_draft_generated` before
`append_event`, retaining the draft and its hold. Covered by
`test_failed_pricing_handoff_aborts_event_and_retains_draft`: the hand-off and
snapshot saves fail, no draft event appends, the run stays RUNNING with only
`run.started`, the provisional usage row stays suspended and snapshot-less, the
retained draft keeps its hold and a sweep reclaims nothing; clearing the faults
then lets the event commit and the June snapshot survive recovery. (3) A late
spool offer could block a successful run: a refused re-arm starts a detached
spool offer that can insert a suspended row after the event commits while the
run is still running, and the terminal status update rejects it. `SpoolOffers`
in `retained_draft_spool.py` tracks detached offers per run (`has`, `spawn`,
`drain`, and the done callback `_consume`), and `complete_guarded_write` now
drains every outstanding offer for the run and resolves its spool row after the
event commits, before the writer returns from `_write_draft_event`, so the
success transition sees no suspended rows. Covered by the real-PostgreSQL race
`test_committed_event_drains_a_paused_offer_before_success` in
`tests/canonical_storage/test_generation_run_usage_late_spool_offer_race.py`: a
refused re-arm's provisional offer is paused before insertion, snapshot
resolution returns no snapshot, the draft event commits, and the paused offer
is released before the success gate; the test asserts the writer waits for the
offer, resolves the row, and the run succeeds with the expected ledger and June
pin. Negative controls (2026-12-31): restoring the `a8cfd97e` production files
fails all seven new tests with the expected assertions
(`the pricing hand-off row must commit first`, an empty hand-off-row list,
`the writer must not append its event without a confirmed hand-off`,
`the hand-off must commit before the event`, and
`a suspended spool row must not reach the success transition`). No schema
migration was added.

### `EP-M1` durable spooled-snapshot hand-off and row-confirmation repair (2026-12-31)

The assessment on `eb96ef7c` (request `EP480-eb96ef7-20261231T182500Z`, reply
8262240272) found two remaining `INV-COST` gaps. (1) `refresh_guarded`
scheduled the refreshed spool offer as a detached task and did not wait for it:
if a provisional snapshot-less row had committed and the writer selected a
snapshot, a process exit before the refreshed offer or draft event committed
left recovery resolving a changed catalogue or the provisional instant. The
writer's `on_pricing_snapshot` callback is now awaitable and
`remember_snapshot` awaits `refresh_guarded`, which starts the refreshed offer
as a tracked task and awaits it under `asyncio.shield` so losing the writer
does not abort that in-task save. Shielding protects only writer-task
cancellation, not a process exit; the durable guarantee demonstrated after the
`a8cfd97e` assessment is the separately committed hand-off row described in the
EP-M1 repair below, which `refresh_guarded` commits before the writer may
append its draft event. `update_guarded` keeps the guarded draft current after
commit, and `complete_guarded_write` resolves a row the refused re-arm left
once the event commits (or clears the request after a failed write). Covered by
the real-PostgreSQL tests in
`tests/canonical_storage/test_generation_run_usage_hold_spool_handoff_race.py`
(rewritten by the `a8cfd97e` repair above, which replaced the writer-loss and
failed-upgrade tests with process-loss and propagation coverage). (2) A failed
spool save was treated as a hand-off whenever any row existed: `is_spooled`
checked neither payload nor status, so with an existing provisional row and
failed snapshot saves `_close_drafts` could drop the retained draft, shutdown
could release its hold, and a later sweep replayed the stale row at the changed
catalogue. `is_spooled` now takes an optional `expected` record, accepts a
resolved row or a suspended row whose payload covers the offered facts under
the merge policy (`payload_covers`), and `spool_row_covers` uses it after a
failed save, so `_offer_spool` keeps the draft and hold when only a provisional
row exists. Covered by
`test_failed_upgrade_saves_keep_draft_and_hold_across_shutdown` (later
rewritten by the `a8cfd97e` repair): a provisional May row commits, every
snapshot upgrade save fails, the event write fails and retains the draft,
shutdown keeps the retained draft and its hold, and a sweep reclaims nothing.
Negative controls recorded when that repair landed: restoring the detached
refresh failed the writer-wait assertion
(`the writer must wait for the refreshed spool hand-off`); replacing payload
confirmation with row presence failed the failed upgrade shutdown test
(`a provisional row must not confirm the failed upgrade`). The `a8cfd97e`
repair above replaces the in-task shield guarantee with the separately
committed hand-off row and adds process-loss coverage. No schema migration was
added.

### `EP-M1` spooled-snapshot hand-off and off-instant repair (2026-12-31)

The assessment on `c2649bb3` (request `EP480-c2649bb-20261231T165036Z`, reply
8260158212) found that the draft-event guard starts before the pricing snapshot
is selected, so a refused re-arm can spool a snapshot-less draft while the
writer is still choosing a card and the later save reuses that older row
without updating its payload; recovery after a card change can then resolve the
changed catalogue again. The same hand-off retained the provisional
provider-return instant when the writer's selected snapshot was chosen at its
own event instant, so a missing provider call start across a billing-period
boundary could pair the snapshot with the wrong timestamp. The writer now
passes the selected snapshot and its event `occurred_at` through the optional
`on_pricing_snapshot` callback; `_LauncherRunSession`'s `remember_snapshot`
stores both on `BillableDraft`; `RetainedDraftUsage.refresh_guarded` re-offers
the refreshed guarded draft when a refused-re-arm spool offer was already
requested (`_spool_requested`, added on spawn and cleared when the guard hides
without retention or the draft is removed); and the SQL spool save, moved to
`episodic/canonical/storage/usage_spool_save.py` to keep `usage_spool.py`
within the size limit, locks the existing row and merges a suspended row: a
snapshot-bearing payload beats one without a snapshot, and equal presence keeps
the later captured instant (`_prefer_incoming`, `_payload_instant`), so an
older in-flight or already-committed snapshot-less offer cannot downgrade the
row. Covered by the real-PostgreSQL race
`test_refused_rearm_spools_selected_snapshot_across_period_boundary` in
`tests/canonical_storage/test_generation_run_usage_hold_spool_snapshot_race.py`:
the guard's re-arm is refused while the pricing resolution is paused, the
first spool save stalls and a second offer commits a snapshot-less May row, the
resolution returns the June snapshot and the refreshed offer updates the row,
releasing the stalled save leaves the June snapshot intact, the event write is
then interrupted, shutdown with the fault live releases the hold, the June card
is removed or edited, and the sweep costs the draft at 300 minor units in period
`2026-06` with `recorded_at` at the June event instant and the June pinned
snapshot. Negative controls: reverting `remember_snapshot` to the provisional
captured instant fails the spool-row assertion; removing the `refresh_guarded`
re-offer and disabling the merge update each time out waiting for the
snapshot-bearing row; and allowing the older stalled offer to overwrite the row
fails the post-release snapshot assertion. No schema migration was added.

### `EP-M1` draft-write cleanup guard and hold-limit reconciliation repair (2026-12-31)

The assessment on `5f28f80` (request `EP480-5f28f80-20261231T144837Z`, reply
8257251315) found one cost-retention gap and two inconsistent statements of the
hold limit. (1) After the provider returned, `generate_draft` held the billable
draft in memory and awaited the `draft.generated` write while the hold
keepalive started only later in the failure writer's `guard_hold`. If the
execution deadline cancelled that write and its unit-of-work cleanup stalled
after rollback, the failure handler had not started and no event or spool row
held the usage, so a hold reaching its server-side idle timeout let a sweep
reclaim the run without the draft or its cost while the process stayed alive.
The session now wraps the event write and its cancellation cleanup in
`RetainedDraftUsage.guard_hold` (`_LauncherRunSession._write_draft_event` and
`_draft_event_guard`, wired with `retained_usage` and `persistence_runtime` from
`InProcessGenerationRunLauncher._execute_run`), so the guard's own keepalive
re-arms the hold through a stalled cleanup and a refused re-arm spools the
guarded draft; the guarded draft is refreshed with the pricing snapshot the
write selects (`RetainedDraftUsage.refresh_guarded` and
`GuardedDrafts.update_draft`), so a refused re-arm mid-write spools the same
immutable price, and `HoldGuard` reads its draft through `self.draft` so the
refresh reaches the guard's view. To keep the session module within the size
limit the step protocols moved to
`episodic/generation/launcher_session_steps.py`. (2)
`LeaseSettings.usage_hold_seconds` now describes the lifetime one hold covers
before its server-side timeout and notes that a live worker is re-armed and the
spool covers a refused re-arm, so the limit applies only once every database
write path fails for a whole lifetime and the process is not kept alive by a
successful spool save; ADR-0040's Negative section and cost paragraph match,
and the accepted limit allows reclamation while the process stays alive.
Covered by the real-PostgreSQL race
`test_stalled_draft_write_cleanup_beyond_hold_lifetime_keeps_the_hold`
(`tests/canonical_storage/test_generation_run_usage_hold_draft_write_cleanup_race.py`):
the draft event write is cancelled by a short lease, its unit of work rolls
back and stalls in cleanup, the test waits past one hold lifetime by the
database clock, sweeps and asserts `reclaimed == 0` with the run RUNNING and no
draft event, then releases cleanup and asserts the failure path costs the
draft. Negative control: returning `None` from `_draft_event_guard` (guard
disabled) makes the sweep reclaim the run (`report.reclaimed == 1`) and the
test fail. No schema migration was added.

### `EP-M1` cancellation hand-over and keepalive worker cleanup repair (2026-12-31)

The assessment on `5de2444` (request `EP480-5de2444-20261231T134555Z`, reply
8255724966) found one cost-retention defect and one resource leak. (1) A
cancellation during the failure writer's first preservation attempt could lose
the draft: shutdown cancelling the task while `_preserve_draft_usage` stalled
interrupted `_write_failure` before `retain` ran or `claim.usage_retained` was
set, so the scheduler's fallback cancellation write terminalized the run
without the returned usage. `GenerationRunFailurePersistence._write_failure`
now catches an interruption of the first preservation and hands the draft and
its hold to retention through `_hand_over_draft` (which sets
`claim.usage_retained` before awaiting `retain`, which records the draft
synchronously), and `record_failure` refreshes `claim.usage_retained` when the
write raises, so no fallback cancellation write runs ahead of a retained draft.
(2) `HoldKeepalive._ensure_worker` never removed a worker whose `_draft_loop`
exited, so the persistent supervisor accumulated finished task and run-ID
references. A done callback `_forget_worker` now drops the finished task from
`_workers` only when it is still the registered worker for that run. Covered by
the real-PostgreSQL race
`test_shutdown_during_stalled_first_preservation_keeps_usage`
(`tests/canonical_storage/test_generation_run_usage_hold_failed_write_cancellation_race.py`):
the draft event write fails, the first preservation stalls at its row lock,
shutdown cancels it, and the test checks the run is still RUNNING with draft
retained, then after release that the retry preserves it and a sweep reclaims
one run with `unledgered_drafts == 0` and a costed failed run; and by the unit
test `test_finished_keepalive_workers_leave_the_registry`
(`tests/test_generation_run_retained_draft_keepalive.py`), which retains three
held drafts, resolves them, and checks `_workers` is empty while the watchdog
supervisor is still alive. Negative controls: without `_hand_over_draft` the
PostgreSQL test fails with `run.failed` and `GenerationRunStatus.FAILED`
(terminalized without the draft); without the `_forget_worker` callback the
unit test fails (`_workers` keeps a finished task). No schema migration was
added.

### `EP-M1` guard-scoped withholding and exclusive re-arm lock repair (2026-12-31)

The assessment on `11749c1` (request `EP480-11749c1-20261231T130122Z`, reply
8254734692) found two more hold-management defects. (1) One guarded draft
suspended the persistent keepalive for every retained draft:
`GuardedDrafts.take_over` called `HoldKeepalive.suspend()`, so a guard on run A
stopped run B's hold from being re-armed and a sweep could reclaim B without
its usage while A's first preservation stalled. The keepalive now withholds
only the guarded run: `HoldKeepalive.suspend`/`resume` are gone, `_drafts`
already excludes guarded runs (`RetainedDraftUsage._retained_drafts`), each
per-draft worker skips a run the view withholds and resumes when the guard
hides it, and `GuardedDrafts.toggle` exposes or hides the guard. (2) Three
concurrent re-arms could share one session: `HeldRows.enter_rearm_lock` waited
once and then entered without rechecking, while `leave_rearm` woke every
waiter, so a second and third queued re-arm could both proceed. The lock is now
an exclusive per-hold flag: `enter_rearm_lock` claims it atomically only when
no other re-arm of the token holds it or is in flight, rechecking after each
wake-up (`_wait_rearm`), and `leave_rearm_lock` releases it and wakes the
queued re-arms. Covered by the real-PostgreSQL race
`test_guard_does_not_stop_rearming_other_retained_drafts`
(`tests/canonical_storage/test_generation_run_usage_hold_guard_scope_race.py`),
which retains run B with storage failing, launches run A so its first
preservation stalls under the guard, waits for one hold lifetime since A's
claim while checking that the persistent keepalive re-armed B during the guard,
sweeps, and checks that both runs stay RUNNING; and by the extended
`test_concurrent_rearms_of_one_hold_are_serialized`, which now runs one active
re-arm with two queued re-arms and checks that all three complete without any
SQL overlap (`overlapped`). The unit test
`test_guard_withholds_only_its_own_draft`
(`tests/test_generation_run_retained_draft_guard.py`) checks that B's own
worker re-arms B while A's guard is stalled. Negative controls: making
`_retained_drafts` return no drafts whenever any guard is exposed (the old
global suspension) makes the guard-scope PostgreSQL test time out waiting for
B's re-arm while A's guard is active, and makes
`test_guard_withholds_only_its_own_draft` time out; changing the
`enter_rearm_lock` loop to a single check before claiming the lock makes the
serialization race fail (`assert [True, True, False] == [True, True, True]`, a
queued re-arm failing on the shared session). No schema migration was added.

### `EP-M1` re-arm serialization, guard-exclusive keepalive, and per-draft worker exit repair (2026-12-31)

The assessment on `d103eea1` (request `EP480-d103eea1-20261231T111837Z`, reply
8252530161) found two more retention gaps. (1) Two keepalives could re-arm one
hold session at the same time: the persistent `HoldKeepalive` and a `HoldGuard`
started by `guard_hold` for a draft added by `schedule_retry` both re-armed the
same draft, and `HeldRows.enter_rearm` counted re-arms without serializing
them, so the same `AsyncSession` could be driven concurrently. `HeldRows` now
waits for an in-flight re-arm of the same token before entering
(`enter_rearm_lock`, awaited by `RunUsageHolds.rearm`), so one hold's re-arms
are serialized; each guard yields the draft from the persistent keepalive while
it is exposed (`GuardedDrafts` in `episodic/generation/retained_hold_guards.py`,
`HoldKeepalive.suspend`/`resume`, and `RetainedDraftUsage._retained_drafts`
excluding guarded runs), and `_ExposingGuard` re-arms the run on entry and
exit, so the guard is the draft's only re-armer for its lifetime. (2) A
resolved draft could leave its retry worker running: `_wait_before_retry`
continued while any draft remained retained, and finished tasks stayed in
`_retry_tasks`. Each worker now waits only while its own run is retained
(`retained_draft_spool.wait_while_retained`) and a done callback
(`_forget_retry`) removes finished tasks, so draft A's worker exits once A is
preserved while draft B remains retained. Covered by the real-PostgreSQL race
`test_concurrent_rearms_of_one_hold_are_serialized`
(`tests/canonical_storage/test_generation_run_usage_hold_rearm_serialization_race.py`),
which opens a hold, stalls its re-arms, starts two concurrent `rearm` calls,
and asserts only one re-arm is in flight and the sweep reclaims nothing; the
counting proxy now records per-run overlap (`overlapped`) and the stalled retry
and supervisor races assert no overlap either. Unit tests
`test_guard_is_the_only_rearmer_while_it_runs` and
`test_retry_worker_exits_when_its_own_draft_leaves_retention`
(`tests/test_generation_run_retained_draft_guard.py`) cover the guard-exclusive
re-arming and the per-draft worker exit. Negative controls: with `rearm` calling
`enter_rearm` instead of `enter_rearm_lock` the serialization race fails
(`assert 2 == 1`); with `suspend`/`resume` neutralized and `_retained_drafts`
returning every retained draft the guard unit test fails (`assert 12 == 1`). No
schema migration was added.

### `EP-M1` supervisor lifetime, guarded-draft spooling, and per-draft retry repair (2026-12-31)

The assessment on `096fa350` (request `EP480-096fa350-20261231T093548Z`, reply
8250347119) found three more retention gaps. (1) A new draft could miss the
keepalive supervisor: `HoldKeepalive._supervise` exited when it saw an empty
retained set, so a draft arriving after the set emptied (draft A preserved and
removed while its retry stalled in spool resolve) found no supervisor and,
because a retry worker was still running, `schedule_retry` did not restart one.
The supervisor now runs until `stop()`, so a later draft is picked up and
re-armed. (2) A refused guard re-arm could not spool its draft during initial
preservation: the guarded draft lived only inside `HoldGuard`, while
`_spawn_spool_offer` looked only at the retained set. `RetainedDraftUsage` now
keeps a `_guards` view exposed by `guarded_hold` for exactly the guard's
lifetime, and the refused-re-arm callback offers guarded drafts as well, so a
lost hold connection during stalled first preservation still places the draft
in the durable spool. (3) A stalled retry round could prevent other drafts from
retrying: `_retry_loop` awaited every draft in a round. Each retained draft now
has its own `_retry_draft` worker (`schedule_retry` starts one per draft through
`_ensure_retry`, and `resume` restarts them after a bounded close), so a
stalled retry of one draft never delays another's. `close` now signals the
workers cooperatively (they wake from `_wait_before_retry` and drain instead of
being cancelled) and `start_loops` was replaced by `resume`. The spool lookup
and resolve helpers moved to `retained_draft_spool.py` (`spool_row_present`,
`spool_resolve`). Covered by real-PostgreSQL tests
`test_new_draft_is_guarded_after_run_a_empties_the_set`,
`test_refused_rearm_during_first_preservation_spools_the_draft`, and
`test_run_b_recovers_while_run_a_retry_stays_stalled`, with unit tests
`test_keepalive_keeps_running_after_the_last_draft_is_released`,
`test_guarded_draft_is_spooled_when_its_rearm_is_refused`, and
`test_stalled_retry_of_one_draft_does_not_stop_another_retrying`. Negative
controls against `096fa350`: with the old exit-on-empty supervisor and old
`schedule_retry` guard the supervisor test times out waiting for run B's
re-arm; with `_spawn_spool_offer` limited to retained drafts the refused-re-arm
test times out waiting for the spool row; with `_retry_draft` awaiting a
snapshot round the stalled-retry test times out waiting for run B's
preservation. No schema migration was added.

### `EP-M1` per-draft keepalive, initial-preservation guard, and release coordination repair (2026-12-31)

The assessment on `c0b9e015` (request `EP480-c0b9e015-20261231T082200Z`, reply
8248750828) found three remaining gaps. (1) A single keepalive loop awaited
every re-arm in a cycle before starting the next, so one draft's stalled re-arm
stopped the others' re-arming. `HoldKeepalive` now gives each draft its own
`_draft_loop` worker, each awaiting its own `asyncio.shield`-ed detached
re-arm, so one stalled re-arm cannot delay another draft's hold. (2) The first
preservation attempt in `_write_failure` was awaited before `retain`, with no
hold keepalive. `GenerationRunFailurePersistence._preserve_draft_usage` now
wraps that attempt in `RetainedDraftUsage.guard_hold`, a `HoldGuard` that runs
a keepalive for the one draft until the attempt finishes or hands over to
`retain`. (3) An in-flight re-arm's replacement could re-insert a row after the
owner was released. `HeldRows` now tracks re-arms in flight (`enter_rearm`,
`leave_rearm`, `wait_idle`), `replace` refuses an owner that is no longer
registered (the caller discards the replacement), and `release`,
`release_nowait`, and `release_owned` wait for in-flight re-arms before
committing or closing the hold. `CommittedFailure` and
`notify_committed_failure` moved to
`episodic/generation/launcher_failure_notify.py` to keep `launcher_failure.py`
under 400 lines. Covered by real-PostgreSQL tests
`test_stalled_rearm_of_one_draft_does_not_stop_the_other`,
`test_stalled_first_preservation_beyond_hold_lifetime_keeps_the_hold`, and
`test_release_during_a_paused_replacement_leaves_no_hold_or_session` (all three
fail against `c0b9e015`: the first times out because the other draft is never
re-armed, the second's sweep reclaims one run, and the third sees the release
not wait for the in-flight re-arm). No schema migration was added.

### `EP-M1` cancellation retention, spool hand-off, and per-invocation hold repair (2026-12-30)

The assessment on `5fa940ff` found four remaining gaps. (1) The scheduler's
`CancelledError` handler and shutdown fallback wrote a second cancellation after
`_drive_run` had already recorded one with the draft, and that second write
passed no draft: when the executor's write had retained the draft, the fallback
terminalized the run without it. `RunClaim` now carries `cancellation_recorded`,
`usage_retained`, and `has_recorded_outcome`; `_drive_run` sets the first
before its own write, and `GenerationRunFailurePersistence.record_failure` sets
the second when a failed write newly retained a draft. The scheduler stores
each task's claim in `_run_claims`, removes it when the task finishes, and
skips both its handler write and its shutdown fallback when the claim already
has a recorded outcome. `_release_hold` does not release a hold while a draft
is retained, so a draft retained by a cancelled `retain` keeps its protection
until the retention confirms the spool row or shutdown decides from the
retained drafts. `RetainedDraftUsage` gained `has_draft`, `start_loops` (which
restarts a retry loop for drafts retained across shutdown), a `_covered` set,
and a bounded `close(deadline_seconds=...)`, and `spool_retained_draft` returns
whether the save committed. (2) The spool save was best effort: shutdown
cleared retained drafts even after a failed save, and a delayed save could
commit against a run a sweep had already reclaimed.
`SqlAlchemyGenerationUsageSpool.save` now locks the run `FOR KEY SHARE` and
refuses a missing or terminal run, wrapping its transaction so a save that does
not commit raises; the port gained `is_spooled`, and retention reconciles a
failed save against the committed row. `close` keeps drafts it could not spool
and launcher shutdown releases an owner's hold only when that run has no
retained draft. `SqlAlchemyGenerationRunStore.update_run_status` refuses a
terminal transition while a suspended spool row exists (`RunStatusConflict`),
the failure writer replays spooled usage before its terminal transaction
through the new `PersistenceRuntime.replay_spooled_usage` hook (implemented by
`PersistenceContext` and `_LauncherPersistenceRuntime` over
`SqlAlchemyGenerationRunStore.replay_suspended_usage`), and the reclamation
path keeps its in-transaction replay. (3) Duplicate invocations on one launcher
shared the launcher as hold owner, so the loser's exit could discard the
owner's ownership. `LauncherHoldOwner` in `episodic/generation/usage_hold.py`
is now created per invocation and used as the hold owner; the launcher keeps
its owners in a weak set and shutdown releases each owner only when its run has
no retained draft, while `release_owned` still releases every hold that owner
owns. (4) `_drive_run` awaited `acquire_usage_hold()` before its `try`, so a
refused hold escaped the task as an exception instead of becoming
`ExecutionOutcome(outcome="not_claimed")`. Acquisition and the quality-mode
read now sit inside the `try` that catches `RunNotClaimedError`.

New real-PostgreSQL tests:
`test_shutdown_cancellation_keeps_the_retained_draft` in
`tests/canonical_storage/test_generation_run_cancellation_preservation_race.py`
pauses the failed draft append and every preservation lock, starts shutdown,
waits for the cancelled executor to spool the draft, releases the rollback
gate, asserts the run stays `running` with only `run.started` and keeps its
hold, and asserts a later sweep reclaims it with the draft costed.
`test_shutdown_keeps_the_draft_when_spool_save_fails` and
`test_sweep_skips_a_run_while_a_spool_save_is_uncommitted` in
`tests/canonical_storage/test_generation_run_usage_spool_recovery_race.py` fail
every spool save at shutdown and hold a spool save's flush open past the hold
timeout while a sweep runs, asserting the draft and hold survive and the sweep
reclaims nothing until the save is released, after which a sweep reclaims and
costs it. `test_duplicate_on_same_launcher_cannot_release_the_owners_hold` in
`tests/canonical_storage/test_generation_run_usage_hold_same_launcher_race.py`
runs a duplicate invocation on the owner's launcher while the owner is paused
after its draft rollback, waits for the duplicate task to exit, sweeps, and
asserts the owner's hold still skips the run.
`test_probe_timeouts_defer_the_claim_until_a_hold_is_established` in
`tests/canonical_storage/test_generation_run_usage_hold_lifecycle_race.py`
asserts the deferred run's span reports `not_claimed` with no
`failure_category` and that `on_task_done` released the offer so the run can be
offered again. Negative controls (2026-12-30): restoring the unconditional
scheduler write terminalized the cancelled run without its draft event;
removing the store's suspended-usage guard let a run go terminal while its
spool row was suspended; restoring the launcher-as-owner let the duplicate
release the owner's hold; and moving acquisition outside the `try` raised out
of the task. No schema migration was added; the spool reuses
`workflow_checkpoints`.

### `EP-M1` late-retained drafts, bounded close, and the storage-failure limit repair (2026-12-30)

The assessment on `cd93da8c` found three remaining gaps. (1) A cancellation
write that outlived shutdown's wait for shielded writes could finish after
shutdown had called `RetainedDraftUsage.close()`, and `retain` then returned
without keeping or spooling the draft. `retain` now keeps and offers the draft
to the spool even after `close`, and marks it for a loop; `start_loops()`
restarts a loop for every still-retained draft (including one retained while
`close` ran) after shutdown stopped the earlier one. (2) Retention cleanup in
shutdown was unbounded: `RetainedDraftUsage.close` awaited its final
preservation and spool saves without a deadline. `close(deadline_seconds=...)`
now wraps drain, final preservation and spool confirmation in
`asyncio.timeout`, logs `generation_run_launcher.draft_usage_close_timeout` and
re-raises `TimeoutError`; launcher shutdown suppresses that timeout, restarts
retention loops through `start_loops()`, and releases an owner's hold only when
no draft is retained. (3) If preservation and every spool save keep failing
until both the hold's server timeout lapses and the process exits, the
in-memory draft dies with the process: with every database write path failing
there is no durable hand-off, and the sweep reclaims the run without it. (The
accepted limit later widened to cover a live process too: a successful spool
save makes the usage durable without keeping the hold's row lock alive, so a
lapse there costs nothing.) This is recorded as a deliberate limit: the spool
row is only durable once a save can commit, and until then the hold's row lock
keeps the run skipped only while the hold remains effective: if re-arms fail
and the hold lapses before a spool save commits, a reclaiming sweep can fail
the run while the draft still exists only in memory. No cost is fabricated
either way.

New tests, all on real PostgreSQL 17:
`test_cancellation_write_past_the_shutdown_wait_still_keeps_its_draft` in
`tests/canonical_storage/test_generation_run_cancellation_preservation_race.py`
pauses a cancelled task's rollback beyond a short cancellation-write timeout,
lets shutdown return while the shielded write is still blocked, releases the
gate so the write exhausts preservation after `close`, and asserts the draft is
still retained and spooled and a later sweep costs it;
`test_shutdown_keeps_the_draft_when_spool_save_fails` in
`tests/canonical_storage/test_generation_run_usage_spool_recovery_race.py` now
continues through simulated process termination (retained drafts cleared) and
hold lapse (the hold is released), asserting the sweep reclaims the run with no
draft event and no cost ledger rows;
`test_shutdown_bounds_a_stalled_spool_save` in the same module stalls the spool
save reached by shutdown's final pass, asserts shutdown returns within its
bound with the draft and hold kept, then clears the fault and releases the
save, asserting the restarted loop preserves the draft and a later sweep costs
it; and `test_shutdown_bounds_a_stalled_final_preservation` in
`tests/canonical_storage/test_generation_run_cancellation_preservation_race.py`
stalls the next preservation once the fault clears, asserts shutdown reaches
that preservation, returns within its bound with the draft spooled and the hold
released, and a later sweep costs it. Unit tests
`test_close_deadline_bounds_stalled_preservation`,
`test_retain_after_close_keeps_and_spools_the_draft`, and
`test_late_draft_gets_a_preservation_loop_after_bounded_close` in
`tests/test_generation_run_retained_draft_usage.py` cover the close deadline,
the late retain, and the restarted loop. Negative controls (2026-12-30):
returning early from `retain` after `close` dropped the late draft and left the
spool empty; removing the deadline from `close` let the stalled spool save
block shutdown past its bound. No schema migration was added.

### `EP-M1` in-flight cancellation hold, late-draft retry, and close-timeout log repair (2026-12-30)

The assessment on `77a69bbb` found three remaining gaps. (1) Launcher shutdown
released an owner's hold as soon as `has_draft` was false, but a shielded
cancellation write could still be in flight before it called `retain`, so a
sweep immediately after shutdown could reclaim the run and let the write's late
draft die with no hold protecting it. `GenerationRunScheduler` now exposes
`active_run_ids` (run ids of unfinished tasks plus
`CancellationWrites.pending_run_ids`), and shutdown releases an owner's hold
only when its run is not active and has no retained draft. (2) A draft retained
after `close` by such a write was kept and offered to the spool, but if its
first spool save failed there was no retry loop because `start_loops` had
already run. `retain` now always calls `schedule_retry`, which starts a
retention loop whenever drafts remain and no non-cancelled loop is running;
`start_loops()` remains for drafts that survive a bounded `close`. (3)
`RetainedDraftUsage.close` caught `TimeoutError` inside `asyncio.timeout`, but
the context manager converts the cancellation into `TimeoutError` on exit, so
the handler never ran and the timeout was never logged. The `try`/`except` is
now outside the `async with`, so the timeout is logged before it is re-raised.
The stalled-final-preservation test now genuinely stalls its patched
preservation call instead of having it return `"exhausted"`.

Extended and new real-PostgreSQL tests:
`test_cancellation_write_past_the_shutdown_wait_still_keeps_its_draft` in
`tests/canonical_storage/test_generation_run_cancellation_preservation_race.py`
now sweeps while the blocked cancellation write is still in flight after
shutdown returns and asserts the hold is kept (`reclaimed == 0`), then releases
the write, lets the spool commit, lapses the hold, and asserts the sweep
reclaims the run with the draft costed;
`test_late_draft_with_failed_spool_save_is_retried` in the same module fails
the late draft's first spool save, asserts a retry loop persists the draft
after storage recovers without another `start_loops` call, and costs it;
`test_shutdown_bounds_a_stalled_final_preservation` now waits on a stall event
and asserts the `generation_run_launcher.draft_usage_close_timeout` log is
emitted, then releases the stall and verifies the restarted loop preserves the
draft and the sweep costs it. Unit tests
`test_close_deadline_bounds_stalled_preservation`,
`test_late_draft_gets_a_preservation_loop_after_bounded_close`, and
`test_late_draft_retries_a_failed_spool_save` in
`tests/test_generation_run_retained_draft_usage.py` cover the log emission, the
late loop without an explicit `start_loops`, and retry of a failed late spool
save. Negative controls (2026-12-30): without the active-run guard, shutdown
released the hold while the write was blocked and the sweep reclaimed the run;
without the retry schedule in `retain`, the failed late spool save stayed
unspooled; and moving the timeout handler back inside `asyncio.timeout` dropped
the log. No schema migration was added.

### `EP-M1` pre-acquisition hold, preservation retry, and Unix-socket repair (2026-12-30)

The assessment on `e707fb0e` found three remaining gaps. (1) The usage hold was
acquired after the provider returned, so a sweep that locked the run during
that interval could commit a terminal state before the hold existed. The hold
is now opened in `initialize` before the claim commits; while the row is
`pending` the guard takes `FOR KEY SHARE`, and the claim's later `UPDATE` stays
compatible with it, so the claim commits under the guard and every later sweep
skips the held row. A row already claimed or reclaimed refuses the hold, so
that worker stops before claiming. (2) A failed preservation attempt returned
without a retry, so a transient database fault could discard the only copy of
the usage once the hold's server-side timeout or launcher shutdown ended the
hold. The preservation transaction now retries a bounded three attempts with
short backoff; the hold stays open while the attempts run and after they
exhaust, so a sweep skips the run until a later attempt preserves the usage or
the hold expires. (3) `_allows_concurrent_sessions` treated every Unix-socket
bind as a single-session backend, so a regular PostgreSQL server reached over a
Unix socket silently lost the hold. The URL sniffing is replaced by a one-time
capability probe in `episodic/generation/usage_hold_concurrency.py`: a second
session must answer while the first is open. Regular PostgreSQL over a Unix
socket is held; a serializing test backend such as py-pglite is not.

New tests, all on real PostgreSQL 17:
`test_sweep_after_provider_return_skips_the_held_run` and
`test_sweep_after_claim_commit_skips_the_held_run` in
`tests/canonical_storage/test_generation_run_recovery_hold_acquisition_race.py`
pause the worker at the pre-append point and immediately after the claim commit
respectively, run a sweep, and assert it reclaims nothing and the hold is
released after the draft is costed;
`test_sweep_skips_run_after_failed_preservation_then_costs_retry` in
`tests/canonical_storage/test_generation_run_recovery_failed_preservation_race.py`
fails the original append and every preservation attempt, asserts the sweep
skips the held run, then lets preservation succeed and asserts a later sweep
reclaims the run and costs the preserved draft;
`test_unix_socket_usage_hold_skips_the_sweep` in
`tests/canonical_storage/test_generation_run_recovery_unix_socket_hold_race.py`
connects with a `?host=<socket dir>` DSN and asserts the hold is taken and the
sweep skips the run. Negative controls (2026-12-30): releasing the hold after
the failed preservation made the sweep reclaim the run with only `run.started`
and `run.failed`; forcing the concurrency probe false on the Unix-socket
connection made the Unix-socket test fail at the hold assertion.

### `EP-M1` shutdown scope, retention retry, and repeated-probe repair (2026-12-30)

The assessment on `26b622f3` found three remaining gaps. (1)
`preserve_draft_usage` returned one boolean for retry exhaustion and for a
terminal or foreign claim, so a background retry that kept failing deleted the
retained draft and lost the only copy of the usage; `RetainedDraftUsage.close`
also dropped retained drafts without a final attempt. The outcome is now a
`PreservationResult` (`"preserved"`, `"already-committed"`, `"refused"`,
`"terminal"`, `"missing"`, `"exhausted"`), and `_try_preserve` keeps the draft
and its hold while the outcome is `"exhausted"`, releasing them only once the
usage is durable or no later retry can write. The background loop retries while
any draft remains (delay doubling to a five-second cap), and `close` makes one
final attempt before clearing drafts that still cannot be preserved. (2)
`_sessions_are_concurrent` cached `False` after two timeouts, so pool
contention or a slow query that outlasted both deadlines disabled holds for the
registry's life. Repeated timeouts are now inconclusive: only a conclusive
`True` is cached and the next hold probes again. (3) Launchers sharing a
session factory share one registry, and `shutdown` called `release_all`, so a
duplicate launcher's shutdown released the owner's hold. A launcher's hold
tokens now carry the launcher itself as their owner, and shutdown calls
`release_owned` to release only its own holds; the shared registry is keyed by
session factory in a weak-keyed mapping so a disposed factory's holds do not
leak into a later registry and `close` no longer retires the shared registry
for other launchers. The duplicate-invocation test now shuts the duplicate
launcher down while the owner stays paused before sweeping.

New real-PostgreSQL tests:
`test_failed_background_rounds_keep_the_draft_for_a_later_retry` and
`test_shutdown_preserves_a_retained_draft_after_the_fault_clears` in
`tests/canonical_storage/test_generation_run_usage_hold_retention_race.py`
drive the production launcher through two whole background retry rounds before
clearing the fault, and clear the fault immediately before shutdown, asserting
the draft is preserved and later costed; and
`test_repeated_probe_timeouts_do_not_disable_later_holds` in
`tests/canonical_storage/test_generation_run_usage_hold_lifecycle_race.py`
delays both the first probe and its retry past their deadlines and asserts a
later run is still held. Negative controls (2026-12-30): caching `False` after
repeated probe timeouts failed
`test_repeated_probe_timeouts_do_not_disable_later_holds`; dropping the
retained draft on an exhausted retry failed both retention tests; releasing
every owner's holds at shutdown failed
`test_duplicate_invocation_exit_cannot_release_the_owners_hold` at the shutdown
assertion.

### `EP-M1` durable usage spool and deferred-claim repair (2026-12-30)

The assessment on `5775ae14` found four remaining gaps. (1)
`RunUsageHolds.hold` returned an inert `UsageHoldToken` after two inconclusive
concurrency probes, so `launcher_session.initialize` accepted it and claimed
the run unheld; an interrupted draft write could then let a sweep reclaim the
run without cost. With a configured session factory, `hold` now probes up to
three times at doubling deadlines (2 s, 4 s, 8 s) and returns `None` when no
hold is established; `_LauncherRunSession.acquire_usage_hold` raises
`RunNotClaimedError`, which `_drive_run` maps to `not_claimed` without claiming
the run or calling the provider, leaving the run `pending`. Only a registry
with no session factory (in-memory and no-hold tests) still returns the inert
token. (2) `RetainedDraftUsage._retry_loop` exited once its snapshot of
retained drafts resolved, so a draft added during a successful retry round was
never retried. The loop now re-checks the live retained set after each round
and exits only when it is empty or the usage is closed. (3) A finite
`idle_in_transaction_session_timeout` can release the hold's server-side row
lock one second after the hold's own timeout while retention still retries,
after which a sweep could reclaim the run without costing or counting the
draft. (4) `RetainedDraftUsage.close` made one final preservation attempt and
dropped retained drafts that still failed, and launcher shutdown released the
holds. Usage that outlives the hold or the process now has a durable path:
`RetainedDraftUsage` is given the optional `GenerationUsageSpoolPort`
(`episodic/canonical/generation_usage_spool_ports.py`), and
`SqlAlchemyGenerationUsageSpool` (`episodic/canonical/storage/usage_spool.py`)
stores each retained draft as a suspended `workflow_checkpoints` row keyed by
`generation-draft-usage:{run_id}:{sha256(provider_response_id)}` with the run
id, provider response identifier, claim proof, captured instant, and the
`draft.generated` payload including its pricing snapshot; no schema or
migration change is needed. `RetainedDraftUsage.retain` is now `async` and
saves the draft to the spool before returning; a failed spool save is logged as
`generation_run_launcher.draft_usage_spool_failed` and leaves the in-memory
retention intact. Each exhausted background round re-offers the draft to the
spool, a durable preservation or a non-refused terminal outcome resolves the
spool row, and `close` spools every still-retained draft after its final
attempt before clearing memory. Lease reclamation replays suspended spool rows
for the run it has locked `FOR UPDATE` inside `_fail_run`, before appending
`run.failed`, deduplicating against committed `draft.generated` events by
`provider_response_id` and ignoring rows whose claim proof does not match the
reclaimed claim; rows whose run is still held are never selected by the sweep's
`FOR UPDATE SKIP LOCKED` query and so are never replayed early.

New real-PostgreSQL tests:
`test_repeated_probe_timeouts_defer_the_claim_until_a_hold_is_established` in
`tests/canonical_storage/test_generation_run_usage_hold_lifecycle_race.py`
delays every probe of a first run past its deadline (2 s, 4 s, 6 s), asserts
the launcher opens six sessions and leaves the run `pending` with no events and
no hold, then runs a gated launcher whose draft write fails and rolls back,
sweeps while held, releases, shuts down, and asserts the owner costs the draft;
`test_fault_beyond_the_hold_timeout_is_recovered_through_the_spool` (later
replaced by
`test_restored_storage_after_hold_expiry_cannot_overtake_the_retry`) and
`test_shutdown_while_preservation_fails_spools_usage_for_sweep` in
`tests/canonical_storage/test_generation_run_usage_hold_retention_race.py` keep
the preservation fault live past the short lease's hold timeout (1.5 s) and
through shutdown, assert the suspended spool row, release the process's hold,
and assert a sweep reclaims one run with no unledgered draft, one costed
failure, and the spool row resumed. Unit test
`test_retry_loop_keeps_retrying_a_draft_added_during_a_round` in
`tests/test_generation_run_retained_draft_usage.py` blocks the first retry
round, retains a second draft, releases the round, and asserts both drafts are
preserved and the retained count is zero. Negative controls (2026-12-30):
restoring the inert token after two timeouts left the deferred run claimed and
unheld; restoring the snapshot loop cleared the retained set after the first
round while the second draft was still pending; disabling the spool on shutdown
let the sweep reclaim with no `draft.generated` event; and a recovery-service
pre-pass that replayed spool rows before reclamation touched a held run's row,
which the reclamation-time replay avoids. No schema migration was added; the
spool reuses `workflow_checkpoints`.

### `EP-M1` hold ownership, retention, and probe repair (2026-12-30)

The assessment on `32314437` found four remaining gaps. (1) When the bounded
initial preservation retries all failed, the failure writer returned without a
terminal write and the invocation forgot its `BillableDraft`; once the hold
expired or shutdown released it, a sweep could reclaim the run without costing
or counting the usage. The launcher now retains the real draft in
`RetainedDraftUsage` (`episodic/generation/retained_draft_usage.py`) and retries
`preserve_draft_usage` on a timer while the hold stays open; a retry that
commits the usage releases the hold, and a whole failed round leaves the draft
and its hold for the next trigger. (2) An invocation whose provider raised
before returning a draft had `billable is None`, so the failure writer never
released its hold; repeated failures retained row-lock sessions and could
exhaust the pool. `_write_failure` now releases the hold in a `finally` when
there is no returned usage to preserve, and `_execute_run` releases any hold
its session still owns when it ends. (3) `RunUsageHolds.hold` treated an
existing hold for a run as the caller's own, so a duplicate invocation that
lost the claim released the shared hold and let a sweep overtake the owner's
uncommitted draft. Holds are now owned per invocation through `UsageHoldToken`
(`episodic/generation/usage_hold_token.py`): `hold` joins an existing hold
under the caller's own owner, and `release`/`release_nowait` drop only that
owner's share, releasing the row lock when no owner remains. (4)
`probe_session_concurrency` treated a one-second timeout as proof of a
serializing backend and cached it for the registry's life, so pool contention
or a slow query on a concurrent PostgreSQL server could leave later runs
unheld. A timeout now returns `None`, `RunUsageHolds` retries once at twice the
deadline, and only a second timeout caches a serializing answer.

New real-PostgreSQL tests:
`test_retained_draft_is_preserved_after_all_initial_attempts_fail` in
`tests/canonical_storage/test_generation_run_recovery_failed_preservation_race.py`
drives the production launcher through three initial preservation failures,
sweeps while held, clears the fault, and asserts the retained draft is
preserved and costed; `test_repeated_provider_failures_release_the_hold`,
`test_duplicate_invocation_exit_cannot_release_the_owners_hold`, and
`test_delayed_probe_on_concurrent_postgres_leaves_later_runs_guarded` in
`tests/canonical_storage/test_generation_run_usage_hold_lifecycle_race.py`
cover hold release, owner-only release, and the inconclusive probe. Negative
controls (2026-12-30): releasing the owner's hold after the duplicate exited
let the sweep reclaim the run with only `run.started` and `run.failed`; a
single timed-out probe caching `False` left the run unheld. The terminal and
cancellation writers take one `DraftFailure(billable, hold)` value rather than
two separate keywords, so the hold is handed over exactly when a returned draft
is, and the duplication allowlist gained `launcher_support_events.py` plus the
two storage modules now sharing its annotation-only import block.

### `EP-M1` usage-hold and claim-proof repair (2026-12-30)

The assessment on `b4f5f1b5` found two remaining gaps. (1) Preservation ran
before the terminal transaction, but a sweep could still overtake it when the
original `draft.generated` transaction rolled back after lease expiry: the
sweep acquired the row between the rollback and the preservation append, saw no
draft event, and reclaimed the run. The worker now takes a `FOR KEY SHARE` lock
on its run row in a dedicated transaction immediately after the provider
returns, through `episodic/generation/usage_hold.py`; the sweep's
`FOR UPDATE SKIP LOCKED` skips the held row. The worker's own appends and
status transitions lock the row `FOR NO KEY UPDATE`, which remains compatible
with `FOR KEY SHARE` and still excludes the sweep and other writers. The hold
is released once usage is durable (the original event commit, the preserved
usage signal after the preservation commit, or the terminal write), and by
heavy shutdown. Holds are shared per session factory, bounded by an
`idle_in_transaction_session_timeout` derived from the lease, skipped on
single-connection (StaticPool or Unix-socket) databases, and best-effort. (2)
`preserve_draft_usage` accepted a cached token whose run id matched without
comparing its proof. It now locks the run through the new
`GenerationRunRepository.lock_mutable_run` method and compares the proof with
the stored claim under that lock; a mismatch refuses preservation and leaves
the run non-terminal.

New tests: `test_sweep_cannot_overtake_usage_held_in_memory` in
`tests/canonical_storage/test_generation_run_recovery_usage_hold_race.py` (run
on real PostgreSQL 17) pauses after the original `draft.generated` rollback,
runs a sweep while the hold is held, and asserts the sweep reclaims nothing and
the run stays running; after release the run fails with one costed draft event,
two ledger rows, and one pin.
`test_matching_run_id_with_mismatched_proof_does_not_preserve` in
`tests/test_generation_run_launcher_claim_authority.py` claims the run and
passes a token with the same run id and a foreign proof, asserting no
`draft.generated`, no `run.failed`, and the run still running. Negative
controls (2026-12-30): disabling the hold made the sweep in the same window
reclaim the run with no `draft.generated` event, and restoring the old
token-run-id guard made the mismatched-proof test fail with `RunClaimMismatch`
on the terminal path.

### `EP-M1` reclamation-race and fallback-snapshot repair (2026-12-29)

The follow-up assessment on `f3e2384f` found two remaining gaps. (1)
`GenerationRunFailurePersistence._write_failure` preserved an in-memory draft
only after the terminal transaction failed, so an expired-lease sweep could
commit between the terminal rollback and the separate preservation append; the
sweep saw no `draft.generated` event, terminated the run, and the later append
was refused as terminal. `_write_failure` now preserves the billable draft
before attempting the terminal transaction (and retries after failure), guarded
by the invoking claim so a foreign invocation writes nothing. (2) The fallback
wrote a snapshotless `draft.generated` event, so a card removed or edited after
an interrupted event write could reprice the draft at recovery.
`record_draft_generated` now reports the selected snapshot through an optional
`on_pricing_snapshot` callback, the session retains it on `BillableDraft`,
`DraftCostSource` carries it for the terminal in-memory path, and
`preserve_draft_usage` embeds `billable.pricing_snapshot` in the preserved
payload.

New tests: `test_sweep_cannot_overtake_usage_preservation` in
`tests/canonical_storage/test_generation_run_recovery_preservation_race.py`
(run on real PostgreSQL 17) holds a worker after its failed terminal
transaction rolls back, runs a recovery sweep before releasing it, and asserts
the run is reclaimed with the draft event and both ledger rows;
`test_fallback_preservation_keeps_selected_snapshot` in
`tests/test_generation_run_draft_usage_preservation.py` parameterizes card
removal and editing, asserting the preserved payload embeds the selected
snapshot and recovery keeps its rates. Negative controls (2026-12-29): moving
preservation back after the terminal transaction made the race test fail with
only `['run.failed']` persisted; dropping the embedded snapshot made both
fallback cases fail with `KeyError: 'pricing_snapshot'`.

### `EP-M5` normalized and dot-dot-free pricing paths (2026-12-29)

The earlier repair normalized `/srv/./pricing` and `/srv/pricing` and rejected
relative paths. The follow-up assessment found that lexical Helm `clean` can
differ from runtime filesystem `Path.resolve()` when a path contains a symlink
followed by `..` (for example `/srv/link/../pricing`). The CronJob template now
also rejects any `..` path segment in the configured directory or a `mountPath`
while recovery is enabled, in addition to normalizing with `clean`, requiring
absolute paths, and rendering canonical selected mounts. The new contract cases
in `tests/test_helm_run_recovery_path_contract.py` cover both the
configured-directory and mount-path refusals; the runtime resolver's existing
relative-path and symlink resolution is unchanged. Negative control: before the
template change, both `..` renders succeeded (`rc=0`); the configured case
emitted the raw `..` environment value with the cleaned mount, and the mount
case emitted the raw `..` mount path. After the change, both fail with the
field-specific diagnostics.

### `EP-M2` reclamation contention (2026-12-19)

Real-PostgreSQL transcript, run with CPython 3.14.7 against
`docker.io/library/postgres:17-alpine` on `127.0.0.1:55432` (container removed
afterwards):

```text
$ EPISODIC_TEST_POSTGRES_DSN=postgresql+psycopg://postgres:test@127.0.0.1:55432/episodic_test \
  UV_PYTHON=3.14 uv run pytest tests/canonical_storage/test_generation_run_recovery_concurrency.py -q
...                                                                      [100%]
3 passed, 1 warning in 24.68s
```

The three tests are the compiled-SQL `FOR UPDATE SKIP LOCKED` assertion, the
locked-oldest-candidate skip test, and the worker-failure/shutdown-write/sweep
race. A `--hypothesis-show-statistics` run of the sequence property reported
`reclaimed` 35.48%, `late-write-refused` 32.26%, `reviewed-run-spared` 19.35%,
and `limit-below-eligible` 16.13% across 30 generated examples; the three
pinned examples cover the same scenarios directly. The focused suite passed:
`21 passed, 9 skipped` (the nine skips are the PostgreSQL-only race tests
without a DSN plus existing conditional skips).

Negative controls, each applied, observed and reverted:

1. Remove the terminal guard in `_require_mutable_run`: the sequence property
   failed at `operation 2 (EndRun(...))` with
   `expected 'already_terminal', got 'updated'`.
2. Remove `~open_checkpoint` from `expired_lease_candidates`: the sequence
   property failed at `operation 5 (Sweep(limit=1, repeat=False))`, where the
   reviewed run consumed the limit slot and the eligible run was spared.
3. Write the status before the event in `_fail_run`: the sequence property
   failed at `operation 3 (Sweep(limit=1, repeat=True))` with
   `expected ((UUID(...)),), got 'already_terminal'`.
4. Drop `skip_locked=True` from `with_for_update`: the compiled-SQL assertion
   failed, the locked-candidate test failed with a lock-timeout failure naming
   the held candidate, and the three-way race test failed by timing out on the
   held lock.

### `EP-M3` command, liveness, and real-PostgreSQL stop (2026-12-19)

Implementation artefacts are `episodic/canonical/generation_run_liveness.py`,
`episodic/canonical/generation_run_liveness_ports.py`,
`episodic/canonical/storage/generation_run_liveness.py`,
`episodic/generation/run_recovery.py` with its report, state, event, alert, and
cost modules, and the `episodic/maintenance` command package. The focused suite
covering liveness, the reader, eligibility agreement, recovery costs, service
behaviour, the command, settings, runtime configuration, and BDD scenario 3
reported:

```text
93 passed, 1 skipped, 8 snapshots passed
```

The skipped test was the real-PostgreSQL stop test before a DSN was supplied.
Its PostgreSQL 17 transcript, with `docker.io/library/postgres:17-alpine` on
`127.0.0.1:55433` and the container removed afterwards:

```text
$ EPISODIC_TEST_POSTGRES_DSN=postgresql+psycopg://postgres:test@127.0.0.1:55433/episodic_test \
  UV_PYTHON=3.14 uv run pytest -q -s \
  tests/test_run_recovery_command.py::test_sigterm_during_held_batch_rolls_back_real_postgres
.
1 passed, 1 warning in 4.01s
```

Negative controls, each applied, observed to fail a named assertion, and
reverted:

1. `INV-TOTAL`: swap the pending and review precedence rules in
   `classify_run_liveness`. `test_pending_rule_precedes_open_checkpoint_rule`
   failed with `pending must take precedence over review`, and the Hypothesis
   property failed with `REVIEW_OVERDUE` where `HEALTHY` was expected
   (`2 failed, 20 passed`).
2. `INV-AGREE`: change `lease_expires_at <= now` to `<` in
   `expired_lease_candidates`. Both agreement tests failed:
   `test_sql_reclamation_selects_exactly_domain_reclaimable_runs` and
   `test_excluded_shapes_are_not_reclaimed` (`2 failed`).
3. `INV-AGREE`: drop the running-status test from `is_reclaimable`. The two
   agreement tests and three liveness tests failed, including
   `test_is_reclaimable_matches_eligibility_rule[paused-...]` with actual value
   `True` and the paused unleased witness classified `RECLAIMABLE`
   (`5 failed, 18 passed`).
4. `INV-COMPLETE`: stop the reader after the first page. Three reader tests
   failed: the ordered-pages and exact-multiple tests observed `[2]` pages, and
   `test_stuck_run_last_in_key_order_is_observed_across_pages` lost the final
   stuck run (`3 failed, 4 passed`).
5. `INV-ALERT-ISOLATED` (ordering control): publish the preliminary report
   before reclamation commits. `test_alert_failure_is_isolated` failed at
   `commits_at_publish == [1]` with `[0, 1]`; the empty and error sweeps also
   failed because a preliminary report had been published
   (`3 failed, 7 passed`).

### `EP-M4` findings, heartbeat, and Sentry adapter (2026-12-20)

Implementation artefacts are `episodic/alerting/ports.py`,
`episodic/alerting/structured_log.py`, `episodic/alerting/fanout.py`,
`episodic/alerting/sentry.py`, `episodic/alerting/sentry_protocol.py`,
`episodic/generation/run_recovery_finding_catalogue.py`,
`episodic/generation/run_recovery_findings.py`,
`episodic/generation/run_recovery_alert_delivery.py`, and
`episodic/generation/run_recovery_alerting.py`, which carries both
`RecoveryAlerting` and the `alert-test` result and delivery logic. The fourth
alerting phase is wired through `episodic/generation/run_recovery.py` and
`episodic/generation/run_recovery_report.py`; the command's alerting
composition, execution, request, and settings modules live under
`episodic/maintenance/`. The focused suite covering findings, the Sentry wire
contract, alerting isolation, delivery tests, settings, the service, the
command, BDD, and recovery costs reported:

```text
82 passed, 1 skipped, 10 snapshots passed
```

The skipped test was the real-PostgreSQL stop test before a DSN was supplied.
The separate `run_recovery_alert_test.py` module was merged into
`run_recovery_alerting.py` while clearing the duplication gate: the two files
had copied the same alerting-defence import block, and the merged module keeps
the module count lower without changing the public names. The Sentry payload
encoder now reuses `canonical_json_bytes`, `DeliveryReceipt.as_json` uses
`dataclasses.asdict`, and reasoned duplication exceptions cover the alerting
adapter import preambles and the two parallel `urlsplit` guards.

Negative controls, each applied, observed to fail named assertions, and
reverted:

1. `INV-ALERT-CLOSED`: put the sample run identifiers into the allowed
   `reclaimable` attribute of the active `reclaim.refused_mass_expiry` finding.
   `test_snapshot_names_each_condition_once_and_only_allowlisted_data` failed
   with a sample UUID in the snapshot repr, the envelope snapshot failed, and
   `test_request_bodies_match_closed_allow_list` failed with
   `0f3c7a52-5d0e-4c58-9d36-6f0c1f1f6c11` in the request body
   (`3 failed, 11 passed`).
2. `INV-ALERT-ISOLATED`: publish a preliminary report before reclamation
   commits. `test_alert_failure_is_isolated` failed at
   `commits_at_publish == [1]` with `[0, 1]`; the empty and error sweeps also
   failed because a preliminary snapshot had been published
   (`3 failed, 7 passed`).
3. `INV-ALERT-ISOLATED` (2026-12-28): the phase budget gave all 20 seconds to
   findings and none to the heartbeat finish, and Sentry sent envelopes
   serially. `test_slow_findings_timeout_reserves_heartbeat_finish` and
   `test_hanging_findings_delivery_still_finishes_heartbeat` failed because
   `heartbeat` stayed false; `test_slow_envelopes_are_dispatched_concurrently`
   timed out waiting for all active envelopes. These controls are covered by
   the repair tests in `tests/test_generation_run_recovery_alerting.py` and
   `tests/test_sentry_envelope_batching.py`; the production code was restored
   after each mutation.

Test-isolation repairs found by the full suite: in-process command tests set
`EPISODIC_LOG_LEVEL=ERROR` for the process-wide logging configuration, so
`preserve_logging_levels` in `tests/log_record_support.py` now snapshots and
restores the root, tracked named-logger, and registry levels around
`test_run_recovery_command.py` and `test_run_recovery_alert_test.py`. The
focused reproduction (command tests followed by the lease-warning test) then
reported `4 passed`. A full `make test` still failed
`test_runtime_config_lease.py::test_retry_schedule_that_does_not_fit_warns`
because the `isolated_femtologging` fixtures in `tests/test_logging.py` and
`tests/test_logging_integration.py` called `femtologging.reset_manager()`,
discarding logger handles cached at module import. The tests removed those
manager resets and pin their own unique loggers to `INFO`; the reproduction of
`test_logging.py`, `test_logging_integration.py`, and
`test_runtime_config_lease.py` reported `25 passed`. Adding the restore fixture
pushed `tests/test_run_recovery_command.py` four lines over the 400-line cap;
the seeding and state-loading helpers moved to
`tests/test_run_recovery_command_support.py`, leaving the test module at 369
lines and its focused suite at `15 passed, 1 skipped`. The next full
`make test` passed every logging test and failed once in
`test_worker_startup_logging.py::test_worker_entrypoint_delivers_startup_events_in_fresh_process[INFO]`
with empty subprocess stderr, while the sibling `[DEBUG]` case passed and the
module passed in isolation (`15 passed`). The fresh-process probe now flushes
the `root` and named femtologging handlers before the child exits, so the
assertion cannot race the asynchronous handler worker; its focused suite still
reports `15 passed`.

### `EP-M5` schedule, owner, and stop procedure (2026-12-20)

The 2026-12-28 assessment repair extended the pricing-mount contract: a
`volumeMount` whose `mountPath` lies below `config.PRICING_SNAPSHOT_DIRECTORY`,
including a `subPath` file card, is now copied with its referenced volume while
unrelated volumes remain excluded. Follow-up repair canonicalizes both the
configured directory and every `mountPath` with Helm `clean`, rejects relative
paths while the CronJob is enabled, and emits the normalized `mountPath` for
each selected mount alongside the normalized environment value.
`tests/test_helm_run_recovery_contract.py` and the Syrupy contract snapshot
cover the child mount; `tests/test_helm_run_recovery_path_contract.py` covers
equivalent non-canonical configured and mount paths, relative-path refusal, and
`..`-segment refusal for both configured and mount paths.

Chart artefacts are `charts/episodic/templates/run-recovery-cronjob.yaml`, the
`episodic.runRecoveryName` helper in `charts/episodic/templates/_helpers.tpl`,
the `runRecovery` values block in `charts/episodic/values.yaml`, and its schema
in `charts/episodic/values.schema.json`. Helm contract tests live in
`tests/test_helm_run_recovery_contract.py` and
`tests/test_helm_run_recovery_validation_contract.py`, which share `run_helm`
and `rendered_resources` from `tests/test_helm_chart_contract.py` with the
existing chart and ExternalSecret contract tests. They cover
disabled-by-default rendering, the local preview remaining unchanged,
observe-only pod and container parity with the API Deployment, schedule,
reclaim limit, and resources, 52-character name truncation, required owner and
alert-route acknowledgement, date-schema validation, Sentry DSN wiring,
rejected providers, and missing or overridden database secret keys.

The behavioural scenarios bind all 12 scenarios of
`tests/features/generation_run_recovery.feature`; the sweep-specific steps live
in `tests/steps/generation_run_recovery_sweep_steps.py` (registered as a pytest
plugin in `tests/conftest.py`), with database, stale-write, and command helpers
in `tests/steps/generation_run_recovery_control_support.py`. The loopback
Sentry server shared by the alert command tests and the refusal scenario lives
in `tests/sentry_loopback_support.py`.

The end-to-end test `tests/test_generation_run_recovery_e2e.py` seeds an
orphaned run, runs the installed `episodic-run-recovery sweep` in a subprocess
against the migrated py-pglite database, reads the report JSON, then reads the
run and its events through `GET /v1/generation-runs/{run_id}` and
`GET /v1/generation-runs/{run_id}/events`; a second sweep reclaims nothing and
leaves the run and events unchanged.

Focused evidence on 2026-12-20 (after fixing the pytest-bdd step module to
import its context annotation at runtime, as pytest-bdd evaluates step
annotations):

```text
tests/steps/test_generation_run_recovery_steps.py: 12 passed in 14.41s
tests/test_generation_run_recovery_e2e.py: 1 passed in 8.35s
tests/test_run_recovery_alert_test.py: 5 passed in 6.16s
Helm contract modules plus the above: 38 passed, 1 snapshot passed in 24.90s
```

The Helm chart's stop procedure, rollout order, and new values are recorded in
`Idempotence and recovery` above and in `charts/episodic/README.md`.

### `EP-M6` documentation and delivery closure (2026-12-20)

New artefacts are
`docs/adrs/adr-0040-generation-run-execution-deadline-and-recovery-sweep.md` and
`docs/adrs/adr-0036-operational-alerting-port-and-provisional-sentry-adapter.md`,
with amendment sections in ADR-0017, ADR-0024, ADR-0029, and ADR-0032. Index
and cross-references are in `docs/contents.md`, the system design, and the TUI
API design; the developers' guide now carries the deadline, cost, sweep,
report, metrics, alerting contract, payload allow-list, provider guide, and
runbook entries; the users' guide carries the new failure categories, timing,
pending remedy, settings, and billing limit; the infrastructure design,
repository layout, SQLAlchemy test guide, and roadmap are updated;
`charts/episodic/README.md` carries the values, rollout order, and stop
procedure.

Documentation gates on 2026-12-20:

```text
make check-fmt: 1191 files already formatted; 141 files left unchanged
make markdownlint: 0 issues in 141 files; typos.toml current
make nixie: all diagrams validated successfully
```

The stale-claim search from `EP-M6` now matches only historical ADR text
preserved before its `Amendments` section and the amendment that explicitly
supersedes it. The real Sentry `alert-test`, its owner acknowledgement, and the
recording of `alertRouteVerifiedOn` are deployment acts and were not performed
against a live Sentry in this work; the loopback protocol tests and the chart
refusal tests cover the code contract. The independent alerts listed under D20
remain owed to roadmap items 6.3.2 and 6.3.4, as recorded in the roadmap and
ADR-0036.

## Interfaces and dependencies

No dependency is added. Three existing request types gain one optional field
each, and one event payload gains two keys. Additional additive interfaces from
the assessment repairs: `CostRecorderPort.pin_run_pricing` and
`CostRecorderPort.finalize_run` gain optional keyword-only `at`/`recorded_at`
instants so pricing card selection and billing use the captured draft instant,
`draft_captured_instant`, `finalize_run_rollup`, `pin_draft_pricing`, and
`draft_cost_record_for_result` are public helpers in
`episodic/generation/draft_cost_recording.py`, the draft payload decoder lives
in `episodic/generation/draft_cost_payload.py`, `billing_period_key_for` is a
public helper in `episodic/cost/primitives.py`, and the recovery CronJob
rejects relative and `..` pricing paths when enabled. Additional additive
interfaces from the embedded-snapshot repair: `CostProviderOperation` gains an
optional `selected_snapshot` field, `CostRecorder.resolve_pricing_snapshot`
returns a `ResolvedProviderPricing` pairing an operation with its selected
snapshot, `episodic.cost.pricing_snapshot_payload` exports
`pricing_snapshot_payload` and `pricing_snapshot_from_payload`, the
`draft.generated` payload gains an optional `pricing_snapshot` key, and
`draft_provider_operation` is a public helper in
`episodic/generation/draft_cost_recording.py`. Additional interfaces from the
pre-commit hand-off repair:
`episodic.generation.launcher_support.BillableDraft` pairs a draft with its
captured instant for terminal writers, `FailureSteps.record_failure` and
`GenerationRunFailurePersistence.record_failure` take `draft=` — a
`DraftFailure(billable, hold)` pairing the returned draft with its usage hold
(`CancellationRecorder` takes `(run_id, claim, draft)`; `NO_DRAFT` is the empty
default) — `episodic.generation.draft_cost_reconciliation` exports
`DraftCostSource`, `DraftCostDecodeError`, `draft_cost_from_committed_event`,
and `record_run_draft_costs`, and `serialize_generation_event` omits the
server-private `pricing_snapshot` key from its payload. The failed-terminal
usage-preservation repair adds no public interface: it changes only the failure
writer's internal fallback, which writes an existing `draft.generated` payload
shape through the internal `episodic.generation.draft_usage_preservation`
module. The follow-up race and snapshot repair adds optional additive fields
and callbacks: `BillableDraft`,
`episodic.generation.draft_cost_reconciliation.DraftCostSource`, and
`DraftCostRecord` accept `pricing_snapshot`; the reconciliation module exports
`draft_cost_record_for_source`; `record_draft_generated` and
`SessionPersistenceSteps.record_draft_generated` accept an optional
`on_pricing_snapshot`; and `preserve_draft_usage` takes the invoking
`RunClaim`. The usage-hold and claim-proof repair adds:
`GenerationRunRepository.lock_mutable_run(run_id)` (implemented by the SQL
store, in-memory store, port adapter, and test fakes; raises `RunNotFound` or
`RunAlreadyTerminal` and locks the row `FOR NO KEY UPDATE`);
`preserve_draft_usage` returns `bool`; `GenerationRunFailurePersistence`
accepts an optional `on_hold_release(run_id, token)` hook awaited once the hold
has nothing left to protect; `GenerationRunPersistence` gains
`claim_token_for(run_id)`; `LeaseSettings` gains `usage_hold_seconds`;
`InProcessGenerationRunLauncher` gains `usage_hold_session_factory`;
`_LauncherRunSession` gains `usage_hold_session_factory`,
`usage_hold_ttl_seconds`, `usage_hold_owner`, `acquire_usage_hold`,
`take_usage_hold`, and `release_usage_hold`;
`episodic.generation.launcher_support` exports `log_launcher_failure` and
`drain_tasks`; and `episodic.generation.usage_hold` exports `RunUsageHolds`,
`UsageHoldToken`, and `shared_holds`. The concurrent-hold, bounded-release, and
pre-graph deadline repair adds
`RunUsageHolds.release_owned(owner, *, deadline_seconds=None)`,
`RunUsageHolds.drain(*, deadline_seconds=None)`, and `log_info` emission of
`generation_run_launcher.usage_hold_release_timeout`;
`run_within_lease(work, settings, *, deadline=None)`; and
`InProcessGenerationRunLauncher._attempt_run`; it removed
`_RowLockHold.set_timeout` because joining holds no longer touch the owner's
session, and the post-claim re-arm restores it for the owner's own session only
alongside `RunUsageHolds.rearm(token, ttl_seconds=None, *, claim_proof=None)`
and `_RowLockHold.discard` for a replaced session, with
`_LauncherRunSession._rearm_hold_at_claim` calling the re-arm after the claim
commits. The per-owner hold repair adds
`episodic.generation.usage_hold_registry.HeldRows` (per-`(run, owner)` row
bookkeeping behind `RunUsageHolds.rows`), and gives `RunUsageHolds.hold` a
per-invocation row-lock transaction under each owner's own lifetime. The
pre-acquisition, retry, and Unix-socket repair adds
`episodic.generation.usage_hold_concurrency.probe_session_concurrency`
(returning `True`, or `None` for an inconclusive timeout) and
`next_probe_seconds`, and gives `RunUsageHolds.hold` an optional `ttl_seconds`
and an `owner`, refusing a missing, terminal, or no-longer-pending row. The
ownership and retention repair makes `RunUsageHolds.hold` return a
`UsageHoldToken | None` (`episodic/generation/usage_hold_token.py`); `release`,
`release_nowait`, and `release_all` take tokens, and a release naming another
invocation's token is ignored. The shutdown-scope, retention, and probe repair
replaces `release_all` and `close` with `release_owned(owner)`, giving each
launcher's invocations that launcher as their hold owner so its shutdown
releases only its own holds; keys the shared registry by session factory in a
weak-keyed mapping; makes `preserve_draft_usage` return `PreservationResult`
(`"preserved"`, `"already-committed"`, `"refused"`, `"terminal"`, `"missing"`,
`"exhausted"`), with `is_durable_preservation` deciding durable outcomes; and
leaves repeated probe timeouts inconclusive instead of caching a serializing
answer. It also extracts `_RowLockHold` into
`episodic/generation/usage_hold_row_lock.py`, adds `RetainedDraft` and
`RetainedDraftUsage` in `episodic/generation/retained_draft_usage.py`, and gives
`GenerationRunFailurePersistence` an optional `retained_usage`. The
deferred-claim and durable-spool repair adds
`episodic.canonical.generation_usage_spool_ports` (`USAGE_SPOOL_WORKFLOW_TYPE`,
`USAGE_SPOOL_STEP_NAME`, `UsageSpoolRecord`, and the `GenerationUsageSpoolPort`
protocol with `save` and `resolve`), the outbound adapter
`episodic.canonical.storage.usage_spool.SqlAlchemyGenerationUsageSpool`
(exported from `episodic.canonical.storage`) and the module-level
`replay_spooled_usage(session, run_id, *, claim_token, append_event)` called by
`SqlAlchemyGenerationRunStore._fail_run`; it gives
`InProcessGenerationRunLauncher` an optional `usage_spool` port,
`RetainedDraftUsage` an optional `spool` port and an asynchronous `retain`,
`RunUsageHolds.hold` a refusal (`None`) after three inconclusive probes when a
session factory is configured, and `_LauncherRunSession.acquire_usage_hold` a
raise of `RunNotClaimedError` when no hold can be established. The
bounded-argument cleanup in the same repair replaces the separate `billable` and
`hold` keywords of `record_failure`, `FailureSteps.record_failure`,
`record_cancellation_owned`, `CancellationWrites.record_owned`, and
`CancellationRecorder` with one `DraftFailure` value (`billable`, `hold`), so
every caller passes `draft=DraftFailure(...)` or omits it; the
`launcher_support` module re-exports `DraftFailure` and `NO_DRAFT`. The
cancellation-retention and spool hand-off repair adds: per-invocation
`LauncherHoldOwner(run_id)` in `episodic/generation/usage_hold.py` (the
launcher keeps its owners in a weak set and shutdown releases each owner's
holds through `release_owned` only while its run has no retained draft);
`RunClaim.cancellation_recorded`, `RunClaim.usage_retained`, and
`RunClaim.has_recorded_outcome` (`episodic/generation/launcher_support.py`);
`GenerationUsageSpoolPort.is_spooled(run_id, provider_response_id, *, expected=None)`
and a `RuntimeError` from `SqlAlchemyGenerationUsageSpool.save` when the run
is missing or terminal or the save does not commit;
`episodic.canonical.storage.usage_spool.count_suspended_spool_rows`;
`SqlAlchemyGenerationRunStore.replay_suspended_usage(run_id)` and its terminal
`RunStatusConflict` guard in `update_run_status`;
`PersistenceRuntime.usage_spool` and `claim_token_for(run_id)` on
`PersistenceRuntime`, `PersistenceContext`, and `_LauncherPersistenceRuntime`,
with replay now performed inside the terminal transaction by
`replay_transaction_usage(uow, run_id)` in
`episodic.generation.launcher_persistence_runtime` through
`GenerationRunUsageReplayPort` (the pre-authority `replay_spooled_usage` method
was removed by the `080c83ed` repair); and
`RetainedDraftUsage.has_draft(run_id)`, `resume()`, `schedule_retry()`,
`close(deadline_seconds: float | None = None)`, the
`GenerationRunScheduler.active_run_ids` property (run ids of unfinished tasks
plus pending cancellation writes, so shutdown keeps their holds), and the
`spool_retained_draft(runtime, retained) -> bool` helper. The review repair adds
`RetainedDraftUsage.retry_scheduler`, `stop_background_work()`,
`retained_run_ids`, `timeout_factory`, and the `RetainedDraftScheduler`
(`episodic/generation/retained_draft_retry.py`) that replaced the removed
`_retry_draft`, `_ensure_retry`, `_forget_retry`, `_wait_before_retry` and
`_retry_tasks` internals. The hold-keepalive repair adds
`RetainedDraftUsage.keep_hold` (a
`KeepHoldHook = Callable[[RetainedDraft], Awaitable[bool]]`, wired by
`InProcessGenerationRunLauncher` through
`launcher_hold_hooks._LauncherHoldHooks` to
`RunUsageHolds.rearm(hold, lease.usage_hold_seconds, claim_proof=proof)`) and
`hold_lifetime_seconds`, and `ReleaseHoldHook` accepts a `None` token; the
spool helpers move to `episodic/generation/retained_draft_spool.py`
(`spool_retained_draft`, `spool_call`). The keepalive repair adds
`HoldKeepalive` in `episodic/generation/retained_hold_keepalive.py` (`start()`,
with re-arms spawned and awaited under a shield) and removes the private
`_keep_holds`, `_keep_hold`, and `_wait_between_rounds` methods from
`RetainedDraftUsage`; `retain` starts the retry loop before awaiting the spool
offer. The c0b9e015 repair adds `HoldKeepalive`'s per-draft workers and
`stop()`, `HoldGuard`/`hold_guard`, `RetainedDraftUsage.guard_hold`,
`HeldRows.wait_idle` (its in-flight tracking then `enter_rearm`/`leave_rearm`,
later the exclusive `enter_rearm_lock`/`leave_rearm_lock`), and moves
`CommittedFailure` and `notify_committed_failure` to
`episodic/generation/launcher_failure_notify.py` (re-exported by
`launcher_failure`). The 096fa350 repair adds `guarded_hold` and
`_ExposingGuard` to `retained_hold_keepalive`, `RetainedDraftUsage._guards`,
`_retry_draft`, `_wait_before_retry`, `resume`, `_held_drafts`,
`_ensure_retry`, and the guard exposure helpers; replaces `_retry_loop`,
`_bounded_delay`, and `start_loops`; and adds `spool_row_present` (later
replaced by `spool_row_covers`) and `spool_resolve` to `retained_draft_spool`.
The d103eea1 repair adds `GenerationRunFailurePersistence._hand_over_draft` and
`HoldKeepalive._forget_worker`, `HeldRows.enter_rearm_lock` (awaited by
`RunUsageHolds.rearm`), with `leave_rearm_lock` and `_wait_rearm` for its
exclusive per-hold flag (which replaced `enter_rearm`/`leave_rearm` and keeps
`wait_idle` working), `GuardedDrafts` in
`episodic/generation/retained_hold_guards.py` (`guarded_draft`, `exposed`,
`context`, `expose`, `hide`, `toggle`), `GuardExposure` and `GuardHooks` (the
guard context's update callbacks, re-arm hook and refusal callback),
`keepalive_refusal`, and the spool helpers `spool_offer`,
`offer_spool_detached` (later replaced by `start_spool_task`), and
`wait_while_retained`; `RetainedDraftUsage._held_drafts`, `_expose_guard`,
`_is_guarded`, and `_hide_guard` are replaced by `_retained_drafts`,
`_toggle_rearm`, `_spool_unrearmed`, and `_forget_retry`; `KeepHoldHook` stays
one-argument (`Callable[[RetainedDraft], Awaitable[bool]]`). The draft-write
cleanup repair moves `ClaimerSteps`, `FailureSteps`, and
`SessionPersistenceSteps` into `episodic/generation/launcher_session_steps.py`
(imported by `launcher_session` under `TYPE_CHECKING`), adds `retained_usage`
and `persistence_runtime` optional fields to `_LauncherRunSession`,
`_LauncherRunSession._write_draft_event` and `_draft_event_guard`,
`RetainedDraftUsage.refresh_guarded(run_id, billable)`, and
`GuardedDrafts.update_draft(run_id, draft)`; `HoldGuard` reads its draft through
`self.draft` so a refresh reaches its keepalive view; and
`LeaseSettings.usage_hold_seconds` is documented as the server-side hold
lifetime rather than a deadline for a live worker. The spool-snapshot hand-off
repair changes the optional `on_pricing_snapshot` callback to
`Callable[[PricingSnapshot, datetime.datetime], Awaitable[None]]` so the writer
awaits it with the event instant and selected snapshot before appending the
event, stores that instant on `BillableDraft` in `_LauncherRunSession`, and adds
`RetainedDraftUsage._spool_requested` so `refresh_guarded` re-offers a guarded
draft when a refused re-arm was already requested. The hand-off completion
repair makes `refresh_guarded` await a tracked spool task (later `SpoolOffers`
in `episodic/generation/retained_draft_spool.py`), adds `update_guarded` and
`complete_guarded_write(run_id, provider_response_id, *, committed)`, adds
`payload_covers(existing, record)` to the spool save module with
`spool_row_covers(spool, record)`, `is_spooled(..., expected=record)`'s payload
and status confirmation, and moves the SQL spool's save/merge policy to
`episodic/canonical/storage/usage_spool_save.py` with public
`idempotency_key(run_id, provider_response_id)` and
`save_locked(session, record, key)`. The `a8cfd97e` hand-off repair adds
`USAGE_HANDOFF_WORKFLOW_TYPE` and `USAGE_HANDOFF_STEP_NAME` with
`GenerationUsageSpoolPort.save_handoff(record)` (key prefix
`generation-draft-pricing-handoff`), `idempotency_key(..., handoff=False)`,
`save_locked(..., handoff=False)` and `select_preferred(existing, incoming)` in
the spool save module, `spool_handoff(spool, retained)` and `SpoolOffers`
(`has`, `spawn`, `drain`, `_consume`) in `retained_draft_spool.py` (replacing
`start_spool_task` and `_consume_spool_result`),
`RetainedDraftUsage._spool_closed` beside `_spool_offers`, and extends
`SqlAlchemyGenerationUsageSpool.resolve`, `is_spooled` and
`count_suspended_spool_rows`, plus `replay_spooled_usage`'s grouping by
response, to both spool workflow types. The `080c83ed` repair adds
`SqlAlchemyGenerationRunPortAdapter.replay_suspended_usage(run_id)` (forwarding
to `SqlAlchemyGenerationRunStore.replay_suspended_usage`) and
`replay_transaction_usage(uow, run_id)` in
`episodic.generation.launcher_persistence_runtime`, called by `persist_success`
at the start of its terminal unit of work and by the failure writer's
`_commit_failure` after the failure authority is established; it removes the
`PersistenceRuntime.replay_spooled_usage` protocol method, its
`PersistenceContext` and `_LauncherPersistenceRuntime` implementations, and the
`replay_suspended_usage` module helper, because the separate pre-authority
replay was both wrong for an unauthorized cancellation writer and a row-lock
race before the failure claim. The pre-merge repair declares the capability as
`GenerationRunUsageReplayPort`
(`episodic.canonical.generation_run_usage_replay_ports`), mixed into
`GenerationRunPort`, so `replay_transaction_usage` calls
`uow.generation_runs.replay_suspended_usage(run_id)` through the typed protocol
and a store without the method raises instead of being read as a zero-row
replay; the in-memory reference adapter implements the port as its explicit
no-spool behaviour (validates the run is mutable, then returns zero) and
`NoopGenerationRunPort` implements it by raising `RunNotFound`. The `080c83ed`
repair also narrows the documented hand-off guarantee in `INV-COST`: the
selected snapshot and event instant are durable from the hand-off row's commit,
which the writer awaits before appending its event, and recovery replays
earlier committed rows at their captured instant against the catalogue in force
at recovery. The review repair replaces the process-wide hold registry with the
domain port `episodic.canonical.generation_usage_hold_ports` (`UsageHoldPort`,
`UsageHoldToken`, `owner_key`, `InertUsageHolds`), the outbound adapter
`episodic.canonical.storage.usage_hold.SqlAlchemyUsageHolds`, and the moved
modules `episodic/canonical/storage/usage_hold_registry.py`,
`usage_hold_row_lock.py` and `usage_hold_concurrency.py` (removing
`episodic/generation/usage_hold.py`, `usage_hold_token.py`,
`usage_hold_registry.py`, `usage_hold_row_lock.py` and
`usage_hold_concurrency.py`, and the `shared_holds` registry);
`InProcessGenerationRunLauncher`, `_LauncherRunSession` and
`_LauncherHoldHooks` take the port as `usage_holds`; `record_failure` returns
`FailureWriteResult(written, token, usage_retained)` without mutating
`RunClaim`, the failure authority lookup is named
`resolve_or_claim_failure_authority`, and `record_owned_failure` /
`send_committed_notification` in
`episodic/generation/launcher_failure_records.py` move the committed
notification to the caller; `RunContext` moves to
`episodic/maintenance/run_recovery_context.py` with a `clock` field and typed
`SweepContext`, `FailPendingContext` and `AlertTestContext`;
`RecoverySweepCoordinator` takes a `report_observer` and
`RecoveryMetrics.observe` is the default observer; `RetainedDraftScheduler`
moves retry timing to `episodic/generation/retained_draft_retry.py`; session
hold methods move to `episodic/generation/launcher_session_holds.py` (
`_SessionHoldsMixin`, `RunNotClaimedError`), shutdown to
`episodic/generation/launcher_shutdown.py`, and the launcher protocol to
`episodic/generation/launcher_protocol.py`; `HoldKeepalive.suspend()`,
`RetainedDraftUsage.stop_background_work()`, `retained_run_ids` and
`timeout_factory` are added, and `retained_draft_spool.wait_while_retained` is
removed; the chart adds `runRecovery.allowedVolumeMounts`, rejects a
Secret-based `PRICING_SNAPSHOT_DIRECTORY` and copied `subPathExpr` mounts, and
carries `nodeSelector`, `affinity` and `tolerations` into the recovery Pod. The
review-body and assessment repair adds `ProviderCallRecord.selected_snapshot`
(validated to price the record's own subject, with a `subject` property) and
`CostRecorder._call_snapshot`, makes a draft's captured snapshot authoritative
for its provider call, adds `RetainedDraftKeepalive` in
`episodic/generation/retained_draft_keepalive.py` (`start`, `stop_if_idle`,
`suspend`, `is_running`, `worker_run_ids`) — now held by `RetainedDraftUsage`
in place of a bare `HoldKeepalive` — `HoldKeepalive.is_running` and
`worker_run_ids`, and `GuardedDrafts.has_exposed()`;
`probe_session_concurrency` returns `None` for any failed probe; and the
recovery CronJob's metadata labels use `episodic.runRecoveryName` rather than
the API selector labels.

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
    work: cabc.Awaitable[T],
    settings: LeaseSettings,
    *,
    deadline: ExecutionDeadline | None = None,
) -> T: ...
```

`LeaseSettings` requires `0 < margin_seconds < lease_seconds`.

In `episodic/canonical/execution_deadline.py` (group `domain_ports`):

```python
PROVIDER_START_HEADROOM_SECONDS = 1.0


@dc.dataclass(frozen=True, slots=True)
class ExecutionDeadline:
    """The instant by which work done for one run must have ended."""

    expires_at: float  # a reading of `clock`
    clock: MonotonicClockPort

    def remaining(self) -> float: ...
    def admits(self, seconds: float) -> bool: ...  # remaining() >= seconds
```

`LLMRequest`, `ContentGenerationRequest`, and `EvaluationSubject` each gain
`deadline: ExecutionDeadline | None = None`. `episodic/llm/ports.py` gains
`LLMDeadlineExceededError(LLMError)`, which no adapter may retry.

In `episodic/canonical/generation_run_liveness.py` (group `domain_ports`):

```python
class StuckReason(enum.StrEnum):
    PENDING_UNCLAIMED = "pending_unclaimed"
    REVIEW_OVERDUE = "review_overdue"
    UNLEASED = "unleased"


class LivenessState(enum.StrEnum):
    HEALTHY = "healthy"
    RECLAIMABLE = "reclaimable"
    STUCK = "stuck"


def is_reclaimable(observation: RunObservation, *, now: dt.datetime) -> bool: ...


def classify_run_liveness(
    observation: RunObservation,
    policy: StuckRunPolicy,
    *,
    now: dt.datetime,
) -> RunLiveness: ...
```

`RunObservation` holds `run_id`, `status`, `created_at`, `updated_at`,
`started_at`, `lease_expires_at`, and `oldest_open_checkpoint_at`; the last
three may be `None`. `RunLiveness` holds a state, an optional reason, the
instant the condition began, and whether a reclaimable run is overdue.
`StuckRunPolicy` holds four positive `timedelta` thresholds with the defaults
of Table 2 and the overdue interval; they are constants, not options.

In `episodic/canonical/generation_run_liveness_ports.py` (group `domain_ports`):

```python
@dc.dataclass(frozen=True, slots=True)
class RunObservationPage:
    observations: tuple[RunObservation, ...]
    database_now: dt.datetime


class GenerationRunLivenessPort(typ.Protocol):
    def observe_non_terminal_runs(
        self, *, page_size: int
    ) -> cabc.AsyncIterator[RunObservationPage]: ...
```

Every page of one iteration carries the same `database_now`, and an iteration
over no runs yields one empty page, so that the instant is always available.

In `episodic/generation/run_recovery.py` (group `application`):

```python
class RunRecoveryService:
    async def observe_and_reclaim(
        self, state: SweepState, *, on_reclaimed: ...
    ) -> None: ...


class RecoverySweepCoordinator:
    async def sweep(self) -> RecoveryReport: ...


class PendingRunFailer:
    async def fail(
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
`mode` is `reclaim` or `observe_only`. `swept_at` is the database's instant.
Every reason is always present. Sample identifiers appear here, where the
operator needs them for `fail-pending`, and nowhere in an alert.

In `episodic/canonical/storage/database_url.py` (group `outbound_adapter`):
`normalize_database_urls(database_url)` and `PsycopgConnectKwargs`, moved
unchanged from `episodic/api/runtime.py`.

`episodic/maintenance/run_recovery.py` joins the `composition_root` group and
exposes `main`.

Reuse `Clock` and `utc_now` from `episodic/runtime_providers.py`,
`ValueMetricsPort` and `MonotonicClockPort` from `episodic/observability`,
`log_event` from `episodic/logging`, and
`GenerationRunClaimer.claim_for_failure`. Follow the Cyclopts conventions of
`episodic/cli/app.py` without importing from `episodic.cli`, which the
composition root may not do.

Reuse policy: `run_within_lease` belongs to launcher implementations; a future
Celery launcher must use it. Every provider request made on behalf of a run
must carry that run's `ExecutionDeadline`. `is_reclaimable` is the only
definition of eligibility and `classify_run_liveness` the only definition of
stuck; no query, dashboard, or endpoint may restate either, and the SQL
candidate query is held to the first by test. `RunRecoveryService` is the only
production caller of `fail_expired_leases`. Recovery findings are built only by
`run_recovery_findings`.

Metrics, none labelled with a run identifier, all through the existing
`ValueMetricsPort`: `generation_run_execution_timeouts_total{cause}`,
`generation_run_recovery_sweeps_total{outcome,mode}`,
`generation_run_recovery_reclaimed_total`, `generation_run_stuck{reason}`, and
`operational_alert_deliveries_total{provider,outcome}`. Metrics and findings
are separate statements of related facts. Neither is derived from the other,
and removing the alert adapters leaves every metric and log line as it was.

### Operational alerting contract

In `episodic/alerting/ports.py` (group `domain_ports`):

```python
class FindingSeverity(enum.StrEnum):
    INFO = "info"
    WARNING = "warning"
    ERROR = "error"
    CRITICAL = "critical"


class FindingKind(enum.StrEnum):
    STATE = "state"
    OCCURRENCE = "occurrence"


@dc.dataclass(frozen=True, slots=True)
class FindingIdentity:
    source: str  # the emitting capability, "generation-run-recovery"
    condition: str  # a catalogue key, "stuck.pending_unclaimed"
    scope: str  # the deployment environment


@dc.dataclass(frozen=True, slots=True)
class OperationalFinding:
    identity: FindingIdentity
    kind: FindingKind
    severity: FindingSeverity
    is_active: bool
    summary: str
    runbook: str
    observed_at: dt.datetime
    since: dt.datetime | None = None
    count: int | None = None
    occurrence_id: uuid.UUID | None = None
    attributes: cabc.Mapping[str, str | int | float | bool] = ...


@dc.dataclass(frozen=True, slots=True)
class FindingSnapshot:
    source: str
    scope: str
    evaluated_at: dt.datetime
    findings: tuple[OperationalFinding, ...]


@dc.dataclass(frozen=True, slots=True)
class DeliveryReceipt:
    provider: str
    delivered: bool
    failure: str | None = None  # a fixed code, never a provider message


class OperationalAlertPort(typ.Protocol):
    async def publish(self, snapshot: FindingSnapshot) -> DeliveryReceipt: ...


class HeartbeatPort(typ.Protocol):
    async def begin(self, check: HeartbeatCheck) -> HeartbeatToken: ...
    async def finish(
        self, token: HeartbeatToken, *, succeeded: bool
    ) -> DeliveryReceipt: ...
```

`HeartbeatCheck` holds a name, the scope, the expected schedule as a crontab
string, the grace period, and the maximum runtime. The terms of the contract:

- **Actionable finding.** A finding states a condition that an owner should
  act on, in the system's own vocabulary. It names no provider concept: no
  issue, monitor, incident, or route. Its `runbook` is an anchor in the
  developers' guide, so every finding arrives with its remedy.
- **Identity.** `source`, `condition`, and `scope` identify a finding. The
  identity never contains a run, a time, or a count, so all reports of one
  condition in one environment are one finding. Conditions come from a fixed
  catalogue; an adapter may refuse one it does not know.
- **Severity.** `critical`: the system has stopped protecting itself and needs
  a person now. `error`: something is wrong and will not correct itself; act
  the same day. `warning`: a person should look in working hours. `info`: no
  action. Severity belongs to the catalogue entry, with the stated exception
  for observe-only mode, and not to the provider's rules.
- **Deduplication.** The emitter does not deduplicate and holds no state. It
  asserts each active state finding at every evaluation; the adapter maps equal
  identities to one provider-side object. An occurrence is deduplicated by
  `occurrence_id`, which the emitter derives from the identity and the
  evaluation instant, so that a retried publish is the same occurrence.
- **Recurrence.** A state finding that clears and is later active again is the
  same identity with a new `since`. Whether that pages again is the provider's
  rule; the contract guarantees only that the adapter is told both transitions.
  A repeated occurrence is a new occurrence.
- **Recovery.** Every snapshot lists every state condition of its source, as
  active or clear. Clear is an explicit statement. An adapter that cannot
  express it must document what the provider does instead. Occurrences have no
  recovery.
- **Delivery failure.** `publish` and `finish` return a receipt and do not
  raise for transport, authentication, quota, or timeout failures. `delivered`
  means that the provider acknowledged every request, and nothing more: not
  that a rule matched, and not that a person was told. Delivery is at least
  once and unordered. An adapter enforces its own time budget. The caller
  records the receipt and continues.
- **Sensitive data.** A finding has no field for free text taken from data.
  `summary` is a template from the catalogue, filled only with counts.
  `attributes` accepts only keys the catalogue declares for that condition,
  with scalar values. Run, episode, series, and tenant identifiers, titles,
  source or script text, prompts, exception messages, hostnames, connection
  strings, and the owner's name or address must not appear in a finding. An
  adapter builds its payload from an allow-list of fields, sets nothing
  implicitly, and treats its credential as a secret. The rule follows the
  existing one for span attributes.
- **Scope of use.** The port is for conditions that need a person. It is not a
  second logging API. A new source adds a catalogue and a pure function from
  its own report to a snapshot, as recovery does.

### Sentry qualification

How the contract maps onto Sentry, and where it does not.

| Need                       | Sentry mechanism                                  | Verdict                                  |
| -------------------------- | ------------------------------------------------- | ---------------------------------------- |
| Sweep did not run, or hung | Cron monitor: missed check-in, `max_runtime`      | Good. Native, with recovery thresholds.  |
| Sweep ran and failed       | Cron monitor: `error` check-in                    | Good.                                    |
| New state finding          | Event with a fixed fingerprint; "new issue" alert | Adequate.                                |
| State finding clears       | None from a DSN; auto-resolve in whole hours      | Weak. Delayed and unconfirmed.           |
| State finding recurs       | "Resolved issue regresses" alert                  | Weak. Silent until the issue resolves.   |
| Occurrence, and its rate   | Event; "number of events in an interval" filter   | Adequate.                                |
| Severity                   | Event `level`; routed by alert rules              | Adequate. Rules live in Sentry.          |
| Delivery receipt           | HTTP status per request                           | Adequate over HTTP; absent from the SDK. |
| Assured delivery           | None                                              | Not provided.                            |
| Routing to a person        | Alert actions: team, Slack, PagerDuty, Opsgenie   | Outside this repository.                 |

_Table 4: Fit of Sentry to the alerting contract._

Cron Monitoring is the strong fit. A monitor knows its schedule, raises an
issue after `failure_issue_threshold` bad or missed check-ins, and resolves it
after `recovery_threshold` good ones, which is exactly the level-triggered
behaviour the contract wants. Because the service evaluates the absence of a
check-in, a sweep that cannot start, cannot reach the database, or cannot reach
Sentry all look the same from there: missed. That makes it a genuine dead man's
switch for this Job, with these caveats:

- A paid plan includes one cron monitor; others are charged per monitor, and
  "All monitors are automatically deactivated at the start of a new billing
  period if there's not enough on-demand spend". A deactivated monitor is
  silent. This plan uses two: the sweep, and the test monitor.
- During a platform-wide drop in check-ins, a missed check-in "is marked as
  unknown instead, without an issue or alert".
- A monitor that stays broken is muted automatically after about four weeks.
- The Kubernetes agent that can create monitors from CronJobs describes
  itself as beta. It is not used; the Job checks in for itself.

Reliable delivery from a short-lived Job is the weak fit, and the reason for
D17. The SDK delivers from a background thread and an in-memory queue of 100,
with a two-second flush at exit by default; "some events might be lost if the
application shuts down unexpectedly". It does not retry: a rate-limited or
failed request is dropped and counted. It keeps nothing on disk, and a Job
killed with `SIGKILL` loses the queue. Relay can proxy, but buffers in memory
unless spooling is configured, and its documentation promises no delivery
guarantee. Calling the endpoints synchronously, before exit, with a status code
in hand, removes the race at exit but not the larger limit: acceptance by
Sentry is not delivery to a person, and events over quota or under spike
protection are dropped.

State findings are the awkward fit. Sentry's issues are driven by events, not
by levels. An active finding becomes one issue, fed by an event at each sweep
(288 a day, each counted against quota). When the finding clears, the adapter
can only stop sending, and the issue resolves when the project's auto-resolve
age, in whole hours, has passed. Until then a recurrence adds events to an open
issue and raises no new alert unless a frequency rule is set. A metric monitor
over application metrics may give true level-triggered alerts; its recovery
behaviour was not verified, and it is left for a later revision of the adapter.
The log report remains the authoritative statement of current state.

Sensitive data is a good fit only because the adapter does not use the SDK.
Recent SDK versions collect more by default, and `include_local_variables`
defaults to true. The handwritten payload contains what Table 3 allows and
nothing else.

Verdict: suitable as the first provider for the heartbeat and for first
notification of a finding; not sufficient alone. It is provisional until a
deployment has run `alert-test` against it and lived with the recovery lag.

### Independent infrastructure alerts

These must be evaluated by something that does not depend on the sweep or on
the alert provider. None exists in this repository; they belong to roadmap
items 6.3.2 and 6.3.4, and `EP-M6` records them there.

- **The sweep's schedule, seen from the cluster.** No successful Job for 20
  minutes (`time() - kube_cronjob_status_last_successful_time`), a failed Job
  (`kube_job_status_failed`), and a CronJob left suspended
  (`kube_cronjob_spec_suspend`). This duplicates the heartbeat on purpose. It
  is the only signal when the provider is the thing that failed, and exit
  status 3 exists to feed it.
- **Alert delivery failure.** A log-based alert on the `alert_finding` and
  `alert_heartbeat` events with a failed receipt. The failing path cannot
  announce itself.
- **The provider's own health and funding.** Quota exhaustion, a deactivated
  or muted monitor, and a changed or deleted alert rule are visible only in the
  provider. A periodic `alert-test` drill is the control.
- **The route to a person.** Rules, integrations, and rotas are provider
  configuration. They are verified by acknowledgement, not by code.
- **API process faults that create the sweep's work.** Container restarts and
  out-of-memory kills of the API pod, each of which can orphan up to four runs;
  a rising rate of `generation_run_execution_timeouts_total`; and the provider
  adapter's timeout outcomes, which measure spend that the ledger cannot see.
  The API process does not use the alerting port in this item.
- **PostgreSQL availability.** When the database is down the sweep can report
  only that it failed.
- **Egress.** A network policy that blocks the provider's ingest host turns
  every delivery into a failure; it should be alerted on as configuration
  drift, not discovered through missed check-ins.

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
- 2026-12-18: second revision, after a rebase onto `main` at `e35f94f7` and the
  user's review. D2, D3, and D10 are accepted. Six concerns were applied. The
  deadline now also sits in the provider adapter, which will not start a
  request that cannot finish (D13). A draft's cost is recorded on every
  terminal path, including reclamation (D14); the gap proved wider than the
  timeout case. Observation covers every non-terminal run (D8). Eligibility has
  one definition, tested against the SQL, on the database's clock; the reason
  `lease_unreclaimed` became the sweep finding `reclaim.backlog`, and the
  clock-skew guard became a finding (D15). A provider-neutral alerting port and
  heartbeat port were added, with a log adapter and a provisional Sentry
  adapter over HTTP (D16, D17), a test alert and a recorded acknowledgement
  before reclaiming is allowed (D18), and a statement of the alerts still owed
  by infrastructure (D20). The stop procedure now ends a running Job, the
  command handles `SIGTERM`, and a sweep refuses to act on more than twenty
  expired leases (D19). `--max-batches` and `--observe-limit` were removed. The
  work grew by one milestone and about 2,800 lines of budget; it is now three
  pull requests. Implementation still awaits approval.

- 2026-12-20: post-publication review restored narrow dependencies and split
  responsibilities without changing behaviour. `PendingRunFailer.fail` calls a
  shared `claim_run_for_failure` helper instead of fabricating a claimer
  runtime; `RecoverySweepCoordinator` and `RecoveryMetrics` own alert
  orchestration and metric emission around the `RunRecoveryService` engine;
  `DeliveryTestRequest` replaces hidden delivery-test keyword fields and
  carries explicit timeout overrides; `SentryAlertAdapter` accepts an injected
  check-in identifier factory; and `docs/migration-0.2.0.md` documents the
  recovery command, failure categories, lease startup check, and CronJob
  configuration.
- 2026-12-20 (assessment repair): an ExecPlan completeness assessment found six
  correctness gaps, all repaired within the approved scope and with no new
  milestone, dependency, or schema. (1) Each provider attempt now has a total
  `asyncio.timeout(timeout_seconds)` in addition to HTTPX's per-operation
  timeouts; the runbook and `AXIOM-HTTPX` wording were corrected because HTTPX
  timeouts are per operation, not total request deadlines. (2) Sentry envelopes
  now carry one event item each and are sent one per active finding, because
  the Sentry specification permits at most one `event` item per envelope; the
  earlier one-envelope design was wrong and was corrected in code, tests,
  ADR-0036, and these instructions. (3) `draft.generated` now persists the
  provider call's `provider_call_usage` details and reclamation restores them,
  preserving cached and audio usage metrics for pricing; legacy events fall
  back to aggregate usage, and malformed usage counts as unledgered. (4)
  `fail_expired_leases` accepts an optional `run_ids` allow-list and the sweep
  binds reclamation to its observed candidates, so a run that becomes eligible
  between observation and action waits for the next sweep and the mass-expiry
  guard, report, and terminal writes share one candidate set; this optional
  parameter is the single interface exception, is backward compatible, and is
  recorded in the plan's EP-M3 conformance note. (5) Ordinary observation
  exceptions are logged as `generation_run_recovery.sweep_failed` and produce
  outcome `error`, so the coordinator still publishes the `sweep.failed`
  finding and sends a failed heartbeat finish. (6) The recovery CronJob mounts
  only chart volume mounts whose path equals or is a parent of
  `config.PRICING_SNAPSHOT_DIRECTORY`, with their referenced volumes, so a
  volume-supplied pricing catalogue is readable without exposing unrelated
  volumes. The assessment measured 140 non-ExecPlan/non-snapshot files, 14,601
  net code lines, and 1,257 net documentation lines against tolerances of 95,
  8,800, and 1,100. Disposition: the overrun is review-driven growth under the
  approved scope, adds no new feature area, and is recorded here rather than
  treated as a silent variance; the optional port parameter is the named
  interface exception.
- 2026-12-28 (assessment repair): the follow-up ExecPlan completeness
  assessment `EP480-66e08baf-20261220T091900Z` found four correctness gaps and
  asked for recorded deadline and cost negative controls plus the delivery
  disposition. All are addressed within the approved scope, with no new
  milestone, dependency, or schema change. (1) Provider admission now includes
  `PROVIDER_START_HEADROOM_SECONDS` (one second, owned by
  `episodic/canonical/execution_deadline.py`), is checked before retry
  scheduling and again at the send boundary after instrumentation, and is
  shared with `L-CONFIG` and its retry-schedule warning;
  `LLMDeadlineExceededError` telemetry maps to `outcome=error` and
  `failure_category=provider.deadline_exceeded`. The instrumentation-delay
  contract test is in `tests/test_openai_adapter_send_boundary.py`. (2) A
  `TimeoutError` from an observation or reclamation collaborator is logged as
  `generation_run_recovery.sweep_failed`, produces outcome `error`, publishes
  `sweep.failed`, and finishes the heartbeat as failed; only expiry of the
  sweep's own operation timeout produces `interrupted`. Observation and
  reclamation timeout tests are in
  `tests/test_generation_run_recovery_timeouts.py`. (3) Sentry publishes all
  active envelopes concurrently before inspecting receipts, and the alert phase
  splits its budget into findings publication and a reserved heartbeat-finish
  budget (`min(10 seconds, half the phase budget)`), with each delivery call
  bounded by its own `asyncio.timeout`. Tests cover slow concurrent envelopes
  including occurrences and a hanging findings provider that still completes
  the heartbeat. (4) The recovery CronJob mounts chart volume mounts whose path
  equals, is a parent of, or lies below `config.PRICING_SNAPSHOT_DIRECTORY`,
  including a child `subPath` pricing card; the Helm contract test and snapshot
  include that case. Deadline and cost negative-control results are recorded
  under `EP-M1 deadline, provider admission, and cost retention`, including the
  full-lease, inner-timeout, admit-zero, check-once, and post-validation-draft
  failures. Delivery disposition: PR #480 delivers all milestones in one pull
  request rather than the three stacked pull requests described in the approved
  plan; the milestone conformance notes and commit history preserve the
  boundaries, and this deviation is recorded here rather than treated as a
  silent variance. The assessment measured 147 files, 15,243 net code lines,
  and 1,339 net documentation lines at `66e08baf`; at this repair head the
  measured figures are 153 non-ExecPlan/non-snapshot files, 15,789 net code
  lines, and 1,370 net documentation lines against tolerances of 95, 8,800, and
  1,100. The branch was rebased onto `main` at `314d6d2e`; main's provider
  telemetry, aware cost timestamps, and renamed Ruff rules were integrated, and
  the measured figures above are against that new base. Post-rebase validation
  also marked and exercised the users' guide `fail-pending` example in the
  installed-command end-to-end test, captured module-level configuration
  warnings through a current logger handle, and merged the two zero-reclaim
  command tests into one parameterized case to keep CodeScene clean. The
  overrun remains review-driven growth under the approved scope; the optional
  `run_ids` port parameter and the new domain deadline constant are the named
  interface exceptions.
- 2026-12-28 (second assessment repair): the ExecPlan completeness assessment
  `EP480-06fdf9f7-20261228T170234Z` found three correctness gaps and all are
  repaired within the approved scope, with no new milestone, dependency, or
  schema change. (1) A draft committed to `draft.generated` is handed off
  synchronously before unit-of-work cleanup can be cancelled, and
  failure/cancellation reconciliation scans committed draft events, so
  cancellation after commit cannot lose its cost; tests cover both cleanup
  failure and cleanup cancellation
  (`test_draft_exit_fault_still_costs_the_committed_draft`) and event-only
  failure reconciliation. (2) Delayed reclamation prices and bills the draft at
  the captured provider call start or event instant, with additive keyword-only
  `at`/`recorded_at` arguments on `CostRecorderPort` methods and the public
  `draft_captured_instant` helper; the terminal run and failure event retain
  the sweep instant, and `L-INSTANT` is narrowed to match. Tests cover a rate
  change and month boundary, provider-start precedence, event-instant fallback,
  and UTC billing months for offset-aware instants through
  `billing_period_key_for`. (3) The recovery CronJob canonicalizes configured
  and mount paths with Helm `clean`, rejects relative paths while enabled, and
  emits canonical selected `mountPath` values; Helm contract tests cover
  equivalent non-canonical paths and both relative-path refusals. The
  `tests/test_cost_recorder_instants.py` duplication reported by the CodeScene
  delta was removed by sharing the recorder/roll-up helpers and parameterizing
  the naive-instant rejection cases; `cs delta 314d6d2e` is clean. D14,
  `INV-COST`, `L-INSTANT`, the EP-M1/M5 conformance notes, interfaces,
  ADR-0032/ADR-0040, developer and user guides, chart README/values, and the
  infrastructure, preview, and migration docs were updated. Focused evidence:
  the combined recovery, cost, recorder, instant, reconciliation, and Helm
  suite reported `64 passed, 9 snapshots passed`; the Helm path contract tests
  reported `16 passed, 1 snapshot passed` in the Helm module.
- 2026-12-29 (assessment repairs): the ExecPlan completeness assessments
  `EP480-27e83b8a-20261229T000000Z` and `EP480-f8e478dd-20261229T000000Z` found
  that delayed reclamation still depended on the source pricing card, the Helm
  CronJob accepted lexically cleaned paths that differed from runtime
  resolution across symlinks, and a pricing-pin failure could roll back a paid
  draft. The repairs preserve the draft's pricing pin immediately after the
  draft event in a separate transaction, so a missing card or cancellation
  during the pin keeps the committed draft usage durable; reject `..` segments
  in the enabled CronJob's pricing and mount paths; and update D14, `INV-COST`,
  `L-INSTANT`, the EP-M1/M5 sections, ADR-0028/ADR-0032/ ADR-0040, the
  developers' and users' guides, the design and migration docs, and the chart
  docs. Focused evidence: the pricing-pin, persistence, and launcher-pricing
  suites passed (`3 passed` for the storage pin module, `13 passed` for
  persistence and launcher pricing, and `111 passed, 1 skipped` across the
  broader launcher and recovery modules); full sequential gates on the repair
  tree passed (`check-fmt`, `typecheck`, `lint` with three pylint 10.00/10
  profiles, `test` with `3475 passed, 19 skipped, 105 snapshots`,
  `markdownlint` with 0 issues in 144 files, `nixie` with all diagrams
  validated, and `cs delta 314d6d2e` with no issues; logs under
  `/tmp/{check-fmt,typecheck,lint,test,markdownlint,nixie,cs-delta}-episodic-2-6-5-lease-reclamation-and-stuck-run-detection.out`),
  and real-PostgreSQL confirmation on the repair tree with PostgreSQL 17
  (`postgres:17-alpine`) on `127.0.0.1:55432` reported `3 passed` for recovery
  concurrency and `1 passed` for the SIGTERM held-batch rollback test (logs
  `/tmp/pg-episodic-2-6-5-lease-reclamation-and-stuck-run-detection-recovery-concurrency-pin-repair.out`
  and
  `/tmp/pg-episodic-2-6-5-lease-reclamation-and-stuck-run-detection-sigterm-pin-repair.out`),
  with the container removed afterwards. Negative controls: restoring the
  single-transaction pin made the four split-transaction tests fail (`4 failed`
  in `/tmp/pin-split-negative-control.out`), and the earlier pin-preservation
  and `..`-path controls are recorded under the EP-M1 and EP-M5 sections.
- 2026-12-29 (rebase onto `4b8bbd55`): after PR #280 (`4.1.3` request
  correlation) merged to `main`, the branch was rebased from `314d6d2e` onto
  `4b8bbd55` with Git's built-in text merge (`zdiff3`), preserving the 32
  branch commits. Conflicts were resolved by combining both sides:
  `RuntimeConfig` keeps `correlation` and `generation_run_lease`; the
  OpenAI-compatible adapter keeps the extracted `config.py` (with
  `correlation_header_name` and `transport`) and the deadline-aware
  `_send_with_retries`; the Helm helpers define both
  `episodic.correlationHeaderName` and `episodic.runRecoveryName`; the chart
  README keeps both the correlation middleware and recovery CronJob sections;
  the migration guide keeps request-correlation and recovery rows and settings;
  and `pyproject.toml` unions the duplication-gate allow lists,
  composition-root prefixes, and Skylos entry points. Intermediate rebased
  commits that carried conflict markers in `charts/episodic/README.md` were
  rewritten clean; no commit in the rebased series contains conflict markers.
  Earlier gate evidence at `eab1e785` remains historical for that head; fresh
  gates on this rebased head are recorded in the delivery ledger. Because
  main's published `adr-0035-request-correlation-propagation.md` took number
  `0035` after this branch's ADR was written, the recovery ADR was renumbered to
  `docs/adrs/adr-0040-generation-run-execution-deadline-and-recovery-sweep.md`
  per the documentation style guide, with the duplicate-number note under its
  title and every inbound link updated; main's request-correlation ADR keeps
  `0035`. A rebased typecheck failure in
  `tests/test_generation_run_request_correlation.py` (the no-op cancellation
  recorder predated the draft argument) was fixed by accepting the draft
  parameter. Full sequential gates on rebased head `15119240`: `check-fmt` pass
  (1281 files formatted, 146 unchanged), `typecheck` pass (`ty 0.0.32`), `lint`
  pass (coverage 100.0%, Hecate, Skylos, duplication 191 exceptions, three
  Pylint 10.00/10 profiles, Ruff, actionlint), `test` pass
  (`3740 passed, 19 skipped, 106 snapshots`), `markdownlint` pass (0 issues in
  146 files), `nixie` pass (all diagrams validated), and `cs delta 314d6d2e` no
  issues; logs under
  `/tmp/{check-fmt,typecheck,lint,test,markdownlint,nixie,cs-delta}-episodic-2-6-5-lease-reclamation-and-stuck-run-detection.out`.
  Real-PostgreSQL on this head with PostgreSQL 17 (`postgres:17-alpine`) on
  `127.0.0.1:55432`: recovery concurrency `3 passed`, SIGTERM held-batch
  rollback `1 passed` (logs
  `/tmp/pg-episodic-2-6-5-lease-reclamation-and-stuck-run-detection-recovery-concurrency-rebased.out`
  and
  `/tmp/pg-episodic-2-6-5-lease-reclamation-and-stuck-run-detection-sigterm-rebased.out`),
  container removed afterwards.
- 2026-12-29 (assessment repair for `EP480-97e58eff-20261229T111500Z`): the
  session now records the billable draft before the `draft.generated` write can
  be interrupted and the terminal transaction costs that in-memory draft when
  its event never committed; the events API omits the embedded
  `pricing_snapshot` while storage keeps it; and an undecodable committed draft
  event refuses the in-process terminal write instead of skipping its cost.
  Covered by the blocked-write cancellation test, the API event-payload test,
  and the malformed-snapshot refusal tests, with negative controls recorded
  under `EP-M1`.
- 2026-12-29 (assessment repair for `EP480-4e3a5c58-20261229T140300Z`): when a
  terminal failure write fails while holding an in-memory `BillableDraft`, the
  failure writer now commits a snapshotless `draft.generated` event carrying
  its provider response and usage in a separate best-effort transaction unless
  a committed event already names that response, so recovery costs or counts
  the paid usage instead of losing it; the failure is still re-raised and the
  run remains non-terminal. Covered by
  `test_failed_terminal_pricing_preserves_usage_for_recovery` in
  `tests/test_generation_run_draft_usage_preservation.py`, with the negative
  control recorded under `EP-M1`; D14, `INV-COST`, the EP-M1 conformance note,
  interfaces, ADR-0032/ADR-0040, developer and user guides, and the design and
  migration docs were updated.
- 2026-12-29 (assessment repair for the two findings on `f3e2384f`): the
  failure writer now preserves an in-memory billable draft before attempting
  the terminal transaction, so an expired-lease sweep cannot overtake the
  preservation and terminate the run without costing or counting it; the
  session, `BillableDraft`, `DraftCostSource`, and fallback preservation carry
  and embed the pricing snapshot selected before an interrupted event write, so
  later card removal or editing cannot reprice the draft. Preserving
  `draft.generated` before the terminal write lets a still-owned run record the
  draft event alongside its failure even when pricing later rolls back, so the
  earlier cancellation-with-blocked-write test now expects
  `["run.started", "draft.generated", "run.failed"]`. Covered by the
  real-PostgreSQL race test and the fallback snapshot tests, with negative
  controls recorded under `EP-M1`; D14, `INV-COST`, the EP-M1 cost text,
  verification plan, interfaces, ADR-0032/ADR-0040, developer and user guides,
  and the design and migration docs were updated. Full sequential gates on the
  final repair tree: `check-fmt` pass (1290 files formatted, 146 Markdown
  unchanged), `typecheck` pass (`ty 0.0.32`), `lint` pass (Ruff, Pylint
  10.00/10 profiles, duplication 190 exceptions, Hecate, Skylos, ambrleaks),
  `make test` `3767 passed, 20 skipped, 1 warning, 106 snapshots` in 525.19s,
  `markdownlint` 0 issues in 146 files, `nixie` all diagrams validated, and
  `cs delta c34cf2dd` no issues (after extracting `_select_draft_snapshot` in
  `launcher_persistence.py` and `_GateCase` in
  `tests/test_generation_run_launcher_pricing.py` to clear the two CodeScene
  findings); logs under
  `/tmp/{check-fmt,typecheck,lint,test,markdownlint,nixie}-episodic-2-6-5-lease-reclamation-and-stuck-run-detection.out`.
  Real-PostgreSQL 17 (`postgres:17-alpine`, `127.0.0.1:55434`, container
  `episodic-pg-265-race` removed afterwards) on the final tree: recovery
  preservation race `1 passed`, recovery concurrency `3 passed`, SIGTERM
  held-batch rollback `1 passed` (`5 passed in 4.33s`, log
  `/tmp/postgres-episodic-2-6-5-lease-reclamation-and-stuck-run-detection.out`).
- 2026-12-29 (rebase onto `c34cf2dd`): `main` then advanced one Dependabot
  commit (`c34cf2dd`, a `setup-uv` SHA bump in `.github/actions/*/action.yml`);
  the branch was rebased again onto `c34cf2dd` with no conflicts (36 commits,
  only those two action files moving in from `main`, no conflict markers in any
  commit), yielding head `a8f4283c`. Full sequential gates on `a8f4283c`:
  `check-fmt` pass (1281 files formatted, 146 unchanged), `typecheck` pass
  (`ty 0.0.32`), `lint` pass (Hecate, Skylos, duplication 191 exceptions, three
  Pylint 10.00/10 profiles, Ruff, actionlint), `test` pass
  (`3740 passed, 19 skipped, 106 snapshots`; one earlier run hit a
  `psycopg.errors.ConnectionTimeout` in
  `tests/test_generation_run_deadline.py::test_shutdown_cancellation_and_deadline_race_terminate_once[deadline-shutdown-race]`
  under host load 33-45, and the test passed alone `2 passed in 14.38s` before
  the full rerun was green), `markdownlint` pass (0 issues in 146 files),
  `nixie` pass (all diagrams validated), and `cs delta 314d6d2e` no issues;
  logs under
  `/tmp/{check-fmt,typecheck,lint,test,markdownlint,nixie,cs-delta}-episodic-2-6-5-lease-reclamation-and-stuck-run-detection.out`.
  Real-PostgreSQL on `a8f4283c` with PostgreSQL 17 (`postgres:17-alpine`) on
  `127.0.0.1:55432`: recovery concurrency `3 passed`, SIGTERM held-batch
  rollback `1 passed` (logs `/tmp/postgres-concurrency-episodic-2-6-5.out` and
  `/tmp/postgres-sigterm-episodic-2-6-5.out`), container removed afterwards.
- 2026-12-30 (assessment repair for the three findings on `e707fb0e`): the
  usage hold is opened in `initialize` before the claim commits, so a sweep
  cannot win before hold acquisition; preservation is retried a bounded three
  attempts with the hold kept open, so a transient preservation fault does not
  discard the only copy of the usage; and the session-factory concurrency
  capability is probed instead of sniffing Unix-socket URLs, so regular
  PostgreSQL over a Unix socket keeps the hold. Covered by real-PostgreSQL
  tests in `test_generation_run_recovery_hold_acquisition_race.py`,
  `test_generation_run_recovery_failed_preservation_race.py`, and
  `test_generation_run_recovery_unix_socket_hold_race.py`, with negative
  controls recorded under `EP-M1`; `INV-COST`, the EP-M1 cost text, interfaces,
  ADR-0032/ADR-0040, developer and user guides, and the migration doc were
  updated. Full sequential gates on the final repair tree: `check-fmt` pass
  (1298 files formatted, 146 Markdown unchanged), `typecheck` pass
  (`ty 0.0.32`), `lint` pass (Ruff, Pylint 10.00/10 profiles, df12 lints
  10.00/10, duplication gate 191 reasoned exceptions, Hecate, Skylos 4.33.2,
  ambrleaks, interrogate 100%, yamllint, actionlint), `make test`
  `3768 passed, 25 skipped, 1 warning, 106 snapshots` in 578.96s,
  `markdownlint` 0 issues in 146 files, `nixie` all diagrams validated, and
  `cs delta c34cf2dd` no issues; logs under
  `/tmp/{check-fmt,typecheck,lint,test,markdownlint,nixie}-episodic-2-6-5-lease-reclamation-and-stuck-run-detection.out`.
  Real PostgreSQL 17 (`postgres:17-alpine`, `127.0.0.1:55434`) on the final
  tree: the five recovery race test files (hold acquisition, usage hold,
  preservation, failed preservation, Unix-socket hold) `6 passed`, plus the
  SIGTERM held-batch rollback test `1 passed`.
- 2026-12-30 (assessment repair for the four findings on `32314437`): an
  exhausted preservation retry retains the real `BillableDraft` and retries it
  while the hold stays open; an invocation that ends without returned usage
  releases its own hold; holds are owned per invocation through
  `UsageHoldToken` so a duplicate cannot release the owner's hold; and a
  timed-out concurrency probe is retried once before caching a serializing
  answer. Covered by real-PostgreSQL tests in
  `test_generation_run_recovery_failed_preservation_race.py` and
  `test_generation_run_usage_hold_lifecycle_race.py`, with negative controls
  recorded under `EP-M1`; the EP-M1 repair section, interfaces, ADR-0032,
  ADR-0040, the developer and user guides, and the migration doc were updated.
- 2026-12-30 (assessment repair for the three findings on `26b622f3`): an
  exhausted background retry keeps the retained draft and its hold for a later
  attempt, and shutdown makes one final preservation attempt; repeated probe
  timeouts stay inconclusive instead of caching a serializing answer; and a
  launcher's shutdown releases only the holds that launcher owns, never another
  launcher's holds in the shared registry. Covered by real-PostgreSQL tests in
  `test_generation_run_usage_hold_retention_race.py` and
  `test_generation_run_usage_hold_lifecycle_race.py`, with negative controls
  recorded under `EP-M1`; the EP-M1 repair section, interfaces, ADR-0032,
  ADR-0040, the developer and user guides, and the migration doc were updated.
- 2026-12-30 (assessment repair for the four findings on `5775ae14`): usage
  holds are refused and the claim deferred when three concurrency probes are
  all inconclusive; the background retention loop re-checks the live retained
  set after each round; and retained drafts are persisted to a durable usage
  spool (a suspended `workflow_checkpoints` row, no schema change) so usage
  from a fault beyond the hold's server timeout or lost at shutdown is replayed
  and costed by the reclaiming sweep. Covered by real-PostgreSQL tests in
  `test_generation_run_usage_hold_lifecycle_race.py` and
  `test_generation_run_usage_hold_retention_race.py` and the unit test in
  `tests/test_generation_run_retained_draft_usage.py`, with negative controls
  recorded under `EP-M1`; `INV-COST`, the EP-M1 repair sections, interfaces,
  ADR-0032, ADR-0040, the developer and user guides, and the migration doc were
  updated.
- 2026-12-31 (assessment repair for the finding on `18d39e68`): a
  cancelled task no longer gets a draft-free second cancellation write (the
  scheduler and its shutdown fallback skip a claim with a recorded outcome, and
  the hold survives while a draft is retained); spool saves lock the run row,
  refuse missing or terminal runs, and are confirmed before shutdown drops a
  draft or releases its hold; store-level terminal transitions are refused
  while a suspended spool row exists and the failure writer replays suspended
  rows before its terminal write; each launcher invocation has its own hold
  owner; and `_drive_run` acquires the usage hold inside the handler that maps
  `RunNotClaimedError` to `not_claimed`. Covered by real-PostgreSQL tests in
  `test_generation_run_cancellation_preservation_race.py`,
  `test_generation_run_usage_spool_recovery_race.py`,
  `test_generation_run_usage_hold_same_launcher_race.py`, and
  `test_generation_run_usage_hold_lifecycle_race.py`; negative controls are
  recorded under `EP-M1`. Interfaces, ADR-0032, ADR-0040, the developer and
  user guides, and the migration doc were updated.
- 2026-12-30 (assessment repair for the three findings on `77a69bbb`): shutdown
  keeps an owner's hold while a shielded cancellation write is still in flight
  or a run task has not finished; a late-retained draft always gets a retry
  loop and retries a transiently failed spool save; and
  `RetainedDraftUsage.close` logs its deadline timeout from outside
  `asyncio.timeout`. Covered by real-PostgreSQL tests in
  `test_generation_run_cancellation_preservation_race.py` and unit tests in
  `tests/test_generation_run_retained_draft_usage.py`, with negative controls
  recorded under `EP-M1`; the EP-M1 repair section, progress bullet,
  interfaces, ADR-0032, ADR-0040, the developer and user guides, and the
  migration doc were updated.
- 2026-12-31 (assessment repair for the finding on `ecd9720a`): joining a
  hold never touches the owner's `AsyncSession`; `set_timeout` is removed, so a
  cancelled or concurrent join cannot invalidate the owner's connection or row
  lock. Covered by the real-PostgreSQL test
  `test_cancelled_and_concurrent_joins_never_touch_the_owners_session` with
  negative control recorded under `EP-M1`; the EP-M1 repair section,
  interfaces, ADR-0032, ADR-0040, the developer and user guides, and the
  migration note were updated.
- 2026-12-31 (assessment repair for the finding on `63060a7a`): an invocation
  re-arms its own hold to the full lease plus margin right after its claim
  returns (`RunUsageHolds.rearm(token, ttl_seconds=None, claim_proof=None)` via
  `_LauncherRunSession._rearm_hold_at_claim`, with `_RowLockHold.set_timeout`
  on the owner's own session only), so the lifetime starts at that re-arm (the
  claim also hydrates the run before it returns, so it is not exactly the claim
  instant) and a delayed step cannot leave the hold expiring before the lease;
  a hold that already lapsed is replaced through
  `_RowLockHold.open(..., claim_proof=...)` on the invocation's own running row
  while its lease is unexpired, and the replaced session is rolled back and
  closed through `_RowLockHold.discard` and `_discard_tracked` so it never
  stays checked out retaining a lock. The delayed-claim test now injects a real
  read delay on a wall clock and sweeps between the lease expiry and the
  re-armed hold's deadline. Covered by the real-PostgreSQL tests
  `test_delayed_pre_claim_read_keeps_the_hold_past_the_lease`,
  `test_rearm_replaces_a_lapsed_hold_on_the_claimed_row`, and
  `test_replaced_lapsed_hold_is_discarded_after_rearm_failure` with negative
  controls recorded under `EP-M1`; the EP-M1 repair section, interfaces,
  ADR-0032, ADR-0040, the developer guide, and the migration note were updated.
- 2026-12-31 (assessment repair for the finding on `47548b3b`): each
  invocation opens its own row-lock transaction under its own lifetime, tracked
  per `(run, owner)` by `HeldRows` in
  `episodic/generation/usage_hold_registry.py`, so a later claimant's hold
  outlives an earlier holder's lapse and no join or stale commit touches
  another owner's session. Covered by the real-PostgreSQL tests
  `test_cancelled_and_concurrent_joins_keep_the_owners_lock` and
  `test_later_claimants_hold_lasts_past_the_first_owners_lapse` with negative
  controls recorded under `EP-M1`; the EP-M1 repair section, interfaces,
  ADR-0032, ADR-0040, the developer guide, and the migration note were updated.
- 2026-12-31 (assessment repair for the three findings on `13182350`):
  concurrent first hold acquisitions reconcile after opening so a later holder
  joins the registered hold under its own owner and releases its redundant
  transaction; `release_owned` and `drain` take a `deadline_seconds` bound that
  logs `generation_run_launcher.usage_hold_release_timeout` without cancelling
  a stalled commit, and launcher shutdown passes the remaining
  cancellation-write budget; and `_drive_run` wraps hold acquisition, the
  quality-mode read, and the graph in one `run_within_lease` call over the
  invocation's `ExecutionDeadline`. Covered by real-PostgreSQL tests
  `test_concurrent_first_acquisitions_keep_both_owners` and
  `test_shutdown_bounds_a_stalled_hold_release_commit` and deadline tests
  `test_blocked_pre_claim_read_fails_with_the_execution_deadline` and
  `test_delayed_read_shortens_the_graphs_remaining_deadline`, with negative
  controls recorded under `EP-M1`; interfaces, ADR-0032, ADR-0040, the
  developer and user guides, and the migration doc were updated.
- 2026-12-31 (assessment repair for the three findings on `a8cfd97e`): the
  writer now commits a dedicated pricing hand-off row
  (`GenerationUsageSpoolPort.save_handoff`, workflow type
  `generation_run_draft_pricing_handoff`) through `spool_handoff` before it may
  append its draft event, so process loss before the usage upgrade recovers the
  selected snapshot and event instant; a failed hand-off raises and aborts the
  event, keeping the draft and its hold; and a committed event drains
  outstanding detached spool offers (`SpoolOffers`) and resolves the run's rows
  before the writer returns, so a late offer cannot block the success
  transition. Recovery merges both spool workflow types and costs the preferred
  row once. Covered by the real-PostgreSQL tests
  `test_process_loss_before_upgrade_commits_recovers_selected_snapshot`,
  `test_failed_upgrade_with_confirmed_handoff_survives_interruption`,
  `test_failed_pricing_handoff_aborts_event_and_retains_draft`,
  `test_successful_event_write_resolves_the_refused_rearm_spool_row`, and
  `test_committed_event_drains_a_paused_offer_before_success`, with negative
  controls recorded under `EP-M1`; the shield-only claim was corrected. The
  EP-M1 repair section, interfaces, ADR-0032, ADR-0040, the developer guide,
  and the migration note were updated.
- 2026-12-31 (assessment repair for the two findings on `eb96ef7c`): the
  writer awaits a tracked, shielded refreshed spool hand-off (`refresh_guarded`,
  `start_spool_task`, `update_guarded`, `complete_guarded_write`) before
  appending its draft event, and a failed spool save confirms the committed
  row's status and payload coverage (`is_spooled(..., expected=...)`,
  `payload_covers`, `spool_row_covers`) before treating the hand-off as
  durable; shutdown therefore keeps a retained draft and its hold when only a
  provisional row exists. Covered by the real-PostgreSQL tests
  `test_writer_loss_before_refreshed_handoff_commits_recovers_snapshot`,
  `test_successful_event_write_resolves_the_refused_rearm_spool_row`, and
  `test_failed_upgrade_saves_keep_draft_and_hold_across_shutdown` (later
  rewritten by the `a8cfd97e` repair, which replaced the in-task shield
  guarantee with the dedicated hand-off row), with negative controls recorded
  under `EP-M1`; the EP-M1 repair section, interfaces, ADR-0032, ADR-0040, the
  developer guide, and the migration note were updated.
- 2026-12-31 (assessment repair for the finding on `c2649bb3`): the
  `on_pricing_snapshot` callback now carries the writer's event instant with
  the selected snapshot, `remember_snapshot` stores that instant on
  `BillableDraft`, `refresh_guarded` re-offers a guarded draft when a refused
  re-arm already requested a spool offer, and the SQL spool save merges an
  existing suspended row by preferring a snapshot-bearing payload and the later
  captured instant so an older offer cannot downgrade it. Covered by the
  real-PostgreSQL race
  `test_refused_rearm_spools_selected_snapshot_across_period_boundary` (removed
  and edited June card cases, missing call start across the May/June boundary)
  with negative controls recorded under `EP-M1`; the EP-M1 repair section,
  interfaces, ADR-0032, ADR-0040, the developer guide, and the migration note
  were updated.
- 2026-12-31 (assessment repair for the finding on `5f28f80`): the session's
  `draft.generated` event write and its cancellation cleanup run under
  `RetainedDraftUsage.guard_hold` (`_LauncherRunSession._write_draft_event` and
  `_draft_event_guard`, wired by `_execute_run`), with the guarded draft
  refreshed to the selected pricing snapshot
  (`RetainedDraftUsage.refresh_guarded`, `GuardedDrafts.update_draft`,
  `HoldGuard` reading `self.draft`), so a cancelled write whose cleanup stalls
  after rollback keeps its hold re-armed past the hold lifetime; the step
  protocols moved to `episodic/generation/launcher_session_steps.py` to keep
  the session module within the size limit; and
  `LeaseSettings.usage_hold_seconds` and ADR-0040 now state one limit (a live
  worker is re-armed; only a dead process with every write path failing is
  reclaimed without the draft). Covered by the real-PostgreSQL race
  `test_stalled_draft_write_cleanup_beyond_hold_lifetime_keeps_the_hold` with
  negative control recorded under `EP-M1`; the EP-M1 repair section, progress
  bullet, interfaces, ADR-0032, ADR-0040, the developer guide, and the
  migration note were updated.
- 2026-12-31 (assessment repair for the two findings on `5de2444`): a
  cancellation during the failure writer's stalled first preservation hands the
  draft and its hold to retention (`_hand_over_draft`) and flags
  `claim.usage_retained`, so the fallback cancellation write cannot terminalize
  the run without the usage; `HoldKeepalive._forget_worker` drops finished
  workers from `_workers`. Covered by real-PostgreSQL race
  `test_shutdown_during_stalled_first_preservation_keeps_usage` and unit test
  `test_finished_keepalive_workers_leave_the_registry`, with negative controls
  recorded under `EP-M1`; the EP-M1 repair section, progress bullet,
  interfaces, ADR-0032, ADR-0040, the developer guide, and the migration note
  were updated.
- 2026-12-31 (assessment repair for the two findings on `11749c1`): the
  persistent keepalive withholds only a guarded draft and keeps re-arming every
  other retained draft, with `HoldKeepalive.suspend`/`resume` removed; and the
  per-hold re-arm lock is an exclusive flag rechecked after each wake-up
  (`enter_rearm_lock`/`leave_rearm_lock`), so any number of queued re-arms of
  one hold are serialized. Covered by real-PostgreSQL race
  `test_guard_does_not_stop_rearming_other_retained_drafts`, the extended
  `test_concurrent_rearms_of_one_hold_are_serialized`, and unit test
  `test_guard_withholds_only_its_own_draft`, with negative controls recorded
  under `EP-M1`; the EP-M1 repair section, progress bullet, interfaces,
  ADR-0032, ADR-0040, the developer guide, and the migration note were updated.
- 2026-12-31 (assessment repair for the two findings on `d103eea1`): re-arms
  of one hold are serialized by `HeldRows.enter_rearm_lock`, and while a guard
  holds a draft the persistent keepalive is suspended and excludes it, so only
  the guard re-arms the session; each retry worker exits when its own run is no
  longer retained and finished tasks leave `_retry_tasks`. Covered by
  real-PostgreSQL race `test_concurrent_rearms_of_one_hold_are_serialized` and
  unit tests `test_guard_is_the_only_rearmer_while_it_runs` and
  `test_retry_worker_exits_when_its_own_draft_leaves_retention`, with negative
  controls recorded under `EP-M1`; the EP-M1 repair section, progress bullet,
  interfaces, ADR-0032, ADR-0040, the developer guide, and the migration note
  were updated.
- 2026-12-31 (assessment repair for the three findings on `096fa350`): the
  keepalive supervisor now lives until `stop()`, so a draft added after the
  retained set emptied is still re-armed; guarded drafts are exposed to the
  keepalive and the refused-re-arm spool offer via `guarded_hold`, so a refused
  re-arm during initial preservation still spools the draft; and each retained
  draft has its own retry worker with cooperative `close` and `resume`, so a
  stalled retry of one draft does not delay another. Covered by real-PostgreSQL
  tests `test_new_draft_is_guarded_after_run_a_empties_the_set`,
  `test_refused_rearm_during_first_preservation_spools_the_draft`, and
  `test_run_b_recovers_while_run_a_retry_stays_stalled`, with negative controls
  recorded under `EP-M1`; the EP-M1 repair section, progress bullet,
  interfaces, ADR-0032, ADR-0040, the developer guide, and the migration note
  were updated.
- 2026-12-31 (assessment repair for the three findings on `c0b9e015`): each
  retained draft has its own keepalive worker so a stalled re-arm cannot stop
  the others' re-arming; the failure writer's first preservation attempt runs
  under a `HoldGuard` (`RetainedDraftUsage.guard_hold`), so a first
  preservation stalled at its row lock past the hold lifetime keeps its hold;
  and `HeldRows` tracks in-flight re-arms so a replacement cannot re-insert a
  released owner's row and releases wait for in-flight re-arms before
  committing. Covered by real-PostgreSQL tests
  `test_stalled_rearm_of_one_draft_does_not_stop_the_other`,
  `test_stalled_first_preservation_beyond_hold_lifetime_keeps_the_hold`, and
  `test_release_during_a_paused_replacement_leaves_no_hold_or_session`, with
  negative controls recorded under `EP-M1`; the EP-M1 repair section, progress
  bullet, interfaces, ADR-0032, ADR-0040, the developer guide, and the
  migration note were updated.
- 2026-12-31 (assessment repair for the two findings on `4ca2ccc3`): hold
  re-arming moved out of the retry loop into a `HoldKeepalive` task
  (`episodic/generation/retained_hold_keepalive.py`), started before `retain`
  awaits the first spool offer and restarted by `close` and `start_loops`, so a
  stalled retry or spool save cannot let the hold lapse; each re-arm is a
  detached task awaited under `asyncio.shield`, absorbing repeated
  cancellations and re-raising one `CancelledError` only after the in-flight
  re-arms finish, so a shutdown deadline cannot abort re-arm SQL and drop the
  row lock. Covered by real-PostgreSQL tests
  `test_stalled_retry_beyond_hold_lifetime_keeps_the_hold` and
  `test_shutdown_deadline_does_not_cancel_a_stalled_rearm` and unit tests
  `test_stalled_initial_spool_offer_does_not_delay_rearming` and
  `test_repeated_cancellation_waits_for_the_in_flight_rearm`, with negative
  controls recorded under `EP-M1`; the EP-M1 repair section, progress bullet,
  interfaces, ADR-0032, ADR-0040, the developer guide, and the migration note
  were updated.
- 2026-12-31 (assessment repair for the finding on `18d39e68`): a retained
  draft's retry loop waits (sliced and capped by the hold lifetime) and then
  re-arms its own hold before each round, shielded from cancellation, without a
  re-arm at the loop's start where shutdown's cancellation could abort it
  (`RetainedDraftUsage.keep_hold` and `hold_lifetime_seconds`, wired by
  `InProcessGenerationRunLauncher` through `_LauncherHoldHooks` to
  `RunUsageHolds.rearm`), so storage recovering after the hold's server timeout
  meets a live hold instead of a reclaimable run; a failed or refused re-arm
  re-offers the spool, the spool helpers move to `retained_draft_spool.py`, and
  two timing descriptions were corrected (the lifetime starts at the post-claim
  re-arm, and `lock_timeout` bounds lock waits, not every stalled server
  response). Covered by the real-PostgreSQL test
  `test_restored_storage_after_hold_expiry_cannot_overtake_the_retry` and unit
  test `test_retry_loop_rearms_holds_and_caps_its_wait`, with the negative
  control recorded under `EP-M1`; the EP-M1 repair section, interfaces,
  ADR-0032, ADR-0040, the developer guide, and the migration note were updated.
- 2026-12-30 (assessment repair for the three findings on `cd93da8c`): a draft
  retained after `close()` -- a cancellation write that outlived shutdown's
  wait -- is still kept and offered to the spool, and `start_loops()` restarts
  a retention loop for it; `RetainedDraftUsage.close` takes `deadline_seconds`,
  bounds its drain, final preservation and spool pass, logs
  `generation_run_launcher.draft_usage_close_timeout` and re-raises
  `TimeoutError`, which launcher shutdown suppresses while keeping the draft
  and its hold; and the storage-failure limit (every database write path
  failing until the hold lapses and the process exits) is recorded in ADR-0040
  instead of being hidden. Covered by real-PostgreSQL tests in
  `test_generation_run_cancellation_preservation_race.py` and
  `test_generation_run_usage_spool_recovery_race.py` and unit tests in
  `tests/test_generation_run_retained_draft_usage.py`, with negative controls
  recorded under `EP-M1`; the EP-M1 repair section, progress bullet,
  interfaces, ADR-0032, ADR-0040, the developer and user guides, and the
  migration doc were updated.
- 2027-01-01 (assessment follow-up repair for the single documentation finding
  on `d47afac9`, request `EP480-d47afac9-20270101T070356Z`, reply 8275549631):
  the new `EP-M1` paragraph now says the pre-hand-off process-loss test saw
  every spool row resumed and no hand-off row committed, matching the test's
  assertion that no hand-off row was committed, and the `INV-COST` sentence
  naming the failure writer's terminal transaction is reworded to match the
  replay it performs inside that transaction after `_failure_authority`.
- 2027-01-01 (assessment repair for the two findings on `080c83ed`): the
  hand-off guarantee is narrowed and stated in `INV-COST`, ADR-0032, ADR-0040,
  the developer guide, and the migration note: the selected snapshot and event
  instant are durable from the dedicated hand-off row's commit, which the
  writer awaits before appending its draft event, while a process exit after
  selection but before that commit leaves only earlier committed rows and
  recovery replays them at their captured instant against the catalogue in
  force at recovery; and both terminal writers replay any still-suspended
  spooled row inside their authorized terminal transactions through the new
  `replay_transaction_usage` helper (backed by
  `SqlAlchemyGenerationRunPortAdapter.replay_suspended_usage`, which forwards
  to the store); the failure writer's old separate pre-authority replay
  (`PersistenceRuntime.replay_spooled_usage`, a silent no-op in production
  until the forwarding was restored, and then a bug that let an unauthorized
  fallback cancellation write replay a still-retained draft and that took the
  row lock before the failure claim) is removed, so a transient `spool.resolve`
  failure cannot turn a successful run into a failed one. Covered by the
  real-PostgreSQL tests
  `test_process_loss_before_handoff_commit_replays_provisional_facts` in
  `tests/canonical_storage/test_generation_run_usage_hold_spool_pre_handoff_loss_race.py`
  and `test_failed_spool_resolution_still_succeeds` in
  `tests/canonical_storage/test_generation_run_usage_spool_resolve_failure_race.py`,
  with negative controls recorded under `EP-M1`; the EP-M1 repair section,
  progress bullet, interfaces, ADR-0032, ADR-0040, the developer guide, and the
  migration note were updated.
- 2027-01-01 (pre-merge repair for the Unit Architecture visibility finding on
  `d0544b6`, pre-merge reply 8275686820): terminal-transaction usage replay is
  now an explicit typed capability. `GenerationRunUsageReplayPort`
  (`episodic/canonical/generation_run_usage_replay_ports.py`) declares
  `replay_suspended_usage(run_id)` and is mixed into `GenerationRunPort`;
  `replay_transaction_usage` calls the declared method directly rather than
  `getattr` with a zero fallback, so a store without the method raises
  `AttributeError` instead of silently reporting a zero-row replay. The
  in-memory adapter implements the explicit no-spool behaviour (requires a
  mutable run, then returns zero) and `NoopGenerationRunPort` raises
  `RunNotFound`. Covered by unit tests in
  `tests/test_generation_run_replay_capability.py`, contract tests in
  `tests/test_generation_run_usage_replay_port_contract.py`, and
  real-PostgreSQL tests in
  `tests/canonical_storage/test_generation_run_terminal_replay_race.py`, with
  the negative control recorded under `EP-M1`; the EP-M1 repair section,
  progress bullet, interfaces, ADR-0032, the developer guide, the design
  document, and the migration note were updated.
- [x] (2027-01-01) Review repair for the Codex P2 finding 5115877271 on
  `c4ce140e`: a run with more than one draft finalized its roll-up after the
  first draft. `record_draft_cost` now records only the pin and provider call;
  the new `finalize_run_rollup` helper finalizes once after every draft in the
  terminal transaction and in the recovery sweep, and the roll-up timestamp and
  billing month come from the latest draft's captured instant. Covered by
  `tests/canonical_storage/test_generation_run_draft_rollup.py`, the recovery
  service and failure reconciliation unit tests, and the updated recorder
  instant and recovery cost tests; negative control recorded under `EP-M1`.
  Conformance check: repaired within the approved scope with no new milestone,
  dependency, or schema change; the additive `finalize_run_rollup` helper is
  recorded under `Interfaces and dependencies`.
- 2027-01-01 (review repair for the Codex P2 finding 5115877271 on `c4ce140e`):
  a run with more than one recorded draft now finalizes its roll-up once after
  every draft is recorded, through `finalize_run_rollup` in
  `episodic/generation/draft_cost_recording.py`, in the terminal transaction
  and in the recovery sweep. `record_draft_cost` no longer finalizes the run
  itself, and the roll-up uses the latest draft's captured instant.
- 2027-01-01 (formal-review repair for the 44 inline findings on `20bb857d`):
  the five major findings (Sentry start-body correlation fields, recovery
  CronJob database-mount allowlist and scheduling settings, the retained-draft
  race support overlap sort, and the failure-cost deadline evaluator), the 39
  minor findings (Sentry port translation and minute rounding,
  interruption-on-alert-finish reporting, withheld observation-dependent
  clears, one abandonment instant, negative-token decoding, the concurrency
  probe start, invalid-port settings translation, public docstrings, test
  contracts and documentation corrections), and the pre-merge Testing
  (Overall), Unit Architecture and Domain Architecture rows were addressed
  within the approved scope with no new milestone, dependency, or schema
  change; the usage hold registry moved behind the canonical `UsageHoldPort`
  and its `SqlAlchemyUsageHolds` adapter, and direct unit tests were added for
  `episodic/alerting/fanout.py` and the spool save policy.
- 2027-01-01 (CodeScene repair for the three findings on `4f05a370`): the
  `InertUsageHolds` no-op methods were differentiated (`release_nowait` awaits
  `release`; `is_held` derives its answer from `owners_of`) to clear module
  duplication, and the argument-heavy `record_owned_failure` and
  `shutdown_launcher` now take the `OwnedFailure` and `LauncherShutdown`
  dataclasses respectively.
- 2027-01-01 (review-body and assessment repair on `6861a398`): a failed
  concurrency probe is now inconclusive rather than cached as concurrency
  (`test_failed_probe_is_inconclusive_until_the_backend_recovers`), and a
  draft's captured pricing snapshot is authoritative for its own provider call
  (`ProviderCallRecord.selected_snapshot`, with
  `test_two_drafts_across_a_same_month_card_change_keep_their_prices`); the
  keepalive supervisor stops once no protected draft remains and restarts for a
  later one (`RetainedDraftKeepalive`, `GuardedDrafts.has_exposed`); the
  liveness doctests are self-contained, the Helm date pattern rejects
  impossible calendar dates, the recovery CronJob metadata carries
  recovery-only labels, and the recovery findings read `1 expired lease`; the
  race-test gates and tokens are released in finalizers, with
  `_CountingRearmSession` and `_RefusingSession` implementing the async session
  context manager (without it every probe under each delayed/refusing factory
  failed once probe exceptions became inconclusive), and the developer guide,
  users' guide, design document, migration note, ADR-0032 and ADR-0040 were
  aligned.
- 2027-01-01 (reconciliation repair on `307a8459`): `HoldKeepalive.start`
  replaces a supervisor already cancelling and
  `RetainedDraftKeepalive.stop_if_idle` restarts the supervisor when a draft is
  retained during the stop
  (`tests/test_generation_run_keepalive_stop_race.py`); ADR-0032, the migration
  note and the system design qualify the live-process lapse and snapshot-less
  repricing statements consistently; the Unix-socket race verifies the
  configured server's system identifier and start epoch
  (`tests/canonical_storage/test_generation_run_recovery_socket_identity.py`).
- 2027-01-01 (assessment follow-up on `3b4ad5e7`): the
  `RecoveryFindingDefinition.summary_template` docstring now names
  `lease_word`, and the reconciliation section links the earlier keepalive test
  names to the strengthened tests in
  `tests/test_generation_run_keepalive_stop_race.py` while preserving the
  historical control record.
- 2027-01-01 (full-suite repair on `155cb51e`): `_RefusingSession` in
  `tests/canonical_storage/test_generation_run_usage_hold_initial_preservation_race.py`
  now implements `__aenter__`/`__aexit__`, so probes opened through the
  refusing factory reach the real session; the earlier 13 full-suite failures
  under the spool and keepalive tests all shared that proxy and pass after the
  fix.
- 2027-01-01 (six-thread review repair on `624799e5`): six inline threads from
  the `20bb857d` formal review whose CodeRabbit follow-up replies said the
  `4f05a370` repairs were incomplete were re-checked against source and all
  were valid at `624799e5`. The `on_pricing_snapshot` docstring now states that
  the writer selects the snapshot first and then awaits the callback with the
  selected snapshot and the event instant; the retry-race teardown releases
  `gate` as well as `round_gate`; the supervisor-race test captures A's re-arm
  baseline after the retention wait; the faulting unit-of-work support module
  shares a documented `_WrappedUnitOfWork` base for `__aenter__`/`__aexit__` so
  the docstrings add no CodeScene duplication, and `DraftExitFaultUnitOfWork`
  documents its inherited `__aexit__` parameters and close modes; and
  `RecordingCostRecorder.resolve_pricing_snapshot` documents the configured
  `resolve_error` it raises.
- 2027-01-01 (draft-exit rollback follow-up on `707a744a`): CodeRabbit's reply
  accepted the inherited exit parameters and both close modes but noted the
  `DraftExitFaultUnitOfWork` docstring overstated that the fault runs only
  after a commit; the proxy marks `appended` when `append_event` returns, so a
  rolled-back draft write also triggers it. The docstrings now say the fault
  fires after the append returned, including after a rollback, and
  `test_draft_exit_fault_fires_after_a_rolled_back_draft_append` covers both
  modes.
- 2027-01-01 (assessment follow-up on `9578fb52`): the assessment reply
  8290312953 found that `_b_arrives` waited on an absolute re-arm count for run
  B and that `LeaseSettings.usage_hold_seconds` claimed reclamation requires
  the process to have exited. `_b_arrives` now captures B's count after the
  retention wait and the shared `_b_rearmed` helper compares against that
  baseline; the `usage_hold_seconds` docstring now states the ADR-0040 accepted
  live-process lapse limit. The reply's full-suite failure
  (`tests/test_api_request_correlation_properties.py`, example `0\x85`) is
  pre-existing on `main`, whose file is byte-identical here, and passes with a
  fresh Hypothesis database.
- 2027-01-01 (outage docstring follow-up on `e9bf5205`): CodeRabbit's reply
  8290458975 accepted run B's post-retention baseline and asked the
  `LeaseSettings.usage_hold_seconds` docstring to distinguish a hold lapse from
  loss of returned usage: a successful spool save makes the usage durable
  without keeping the hold's row lock alive, and the suspended spool row is
  replayed and costed when a reclaiming sweep or an authorized terminal
  transaction next processes the run. The docstring now states that distinction
  and retains the ADR-0040 accepted live-process limit.
- 2027-01-01 (rebase onto `3074657e`): `main` advanced ten commits from
  `c34cf2dd` to `3074657e` (`66133bc6` typos-config-builder v0.1.5, `40f4bbf6`
  retired-action contract, `c9ac0053`/`7289debd`/`24acd154` shared-action bumps,
  `168348a4` one-per-job df12 gates, `f9d93720` serial coverage note,
  `caedc1af` `scripts/uv_gate.py` helper and CIDR typos ignore, `3074657e`
  mutation-testing pin). The branch was rebased from `8a66fe80` onto `3074657e`
  with Git's `--merge` backend under `zdiff3` and a command-scoped override of
  the ambient Weave driver to `git merge-file --zdiff3`, with `--no-fork-point`,
  `--no-update-refs`, `--no-autostash`, `--reapply-cherry-picks`,
  `--keep-empty` and `--empty=stop`, and replayed all 82 commits with no
  conflict stops; no rebased commit contains conflict markers. `range-diff`
  reports 81 `=` commits and one `!`: `f231c3f9` → `e69e52da`
  (`Align recovery service with review architecture`), whose
  `typos.toml`/`typos.local.toml` hunk is placed beside main's ignore line for
  `NO_COLOR` and `FORCE_COLOR` (both sides retained). The rebase produced head
  `57bf629e`. Main's `uv_gate` helper and retired-action contract superseded
  the branch's earlier Makefile/CI edits, so `Makefile`,
  `.github/workflows/ci.yml`, `scripts/uv_gate.py`, `AGENTS.md`, `uv.lock` and
  the action-revision tests match `3074657e`; the branch's `pyproject.toml`
  Skylos/duplication entries, `typos.toml`/`typos.local.toml`
  `PendingRunFailer` entry, and `docs/developers-guide.md` recovery sections
  are preserved alongside main's changes. The `Concrete steps` block now runs
  `make prepare` and routes focused `pytest` through
  `python3 scripts/uv_gate.py run -- pytest` to follow main's uv convention.
  Gates on `57bf629e`: `check-fmt` pass (1370 files formatted), `typecheck` pass
  (`ty 0.0.32`), `lint` pass (Ruff, Pylint 10.00/10 x3, df12, duplication 194
  exceptions, Hecate, Skylos 4.33.2, ambrleaks, interrogate 100%, yamllint,
  actionlint), `markdownlint` 0/146, spelling pass, `cs delta 3074657e` clean,
  `make test` 4081 passed, 2 skipped, 1 failed in 1019.46 s. The one failure,
  `tests/test_api_request_correlation_properties.py::test_http_request_identifier_obeys_contract`
  (Hypothesis example `supplied='0\x85'`), is pre-existing on `main`: the test
  file and `episodic/*request_correlation*` modules are byte-identical to
  `3074657e`, and it passes with a fresh Hypothesis database. Logs under
  `/tmp/{check-fmt,typecheck,lint,markdownlint,test}-2-6-5-lease-reclamation-and-stuck-run-detection.out`.
- 2027-01-01 (outage-limit follow-up on `ca87e4f2`): the whole-plan
  assessment reply 8291414069 on the rebased head found one documentation
  inconsistency and no new implementation defect: the ExecPlan goal statement
  qualified cost preservation only when the hold lapses and the process exits,
  while ADR-0032's accepted limit also permits reclamation while the process
  remains alive once re-arms stop refreshing the hold. The goal statement now
  states the widened limit, and the three historical passages that repeated the
  process-exit wording are qualified the same way, noting that a successful
  spool save keeps returned usage durable without keeping the hold's row lock
  alive.
- 2027-01-01 (replay-timing and protection follow-up on `b8a3d6f0`): the
  whole-plan assessment reply 8291524063 accepted the goal statement repair and
  found two related documentation inaccuracies: the plan and the
  `LeaseSettings.usage_hold_seconds` docstring said the suspended spool row is
  replayed by the _next_ sweep, though an observe-only sweep does not reclaim
  and a reclaiming sweep skips a locked run; and the `EP-M1` late-retained
  section said the hold and retained draft keep the run skipped until a spool
  save commits, though a hold that lapses first leaves the run reclaimable
  while the draft exists only in memory. Both statements now name the
  applicable replay condition and qualify the protection to a hold that remains
  effective.
