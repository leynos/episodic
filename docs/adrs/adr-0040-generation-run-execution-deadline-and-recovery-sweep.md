# ADR-0040: Generation-run execution deadline and recovery sweep

Renumbered from 0035 on 2026-12-29 (duplicate number).

## Status

Accepted, 2026-12-20. A generation run executes under a lease-derived deadline,
and a scheduled recovery sweep reclaims expired leases once while reporting
every other stuck state without mutating it.

## Date

2026-12-20.

## Context and problem statement

A generation run moves from `pending` to `running` through a conditional claim
that writes `lease_expires_at` and a claim token. The claim token fences
terminal writes, but the lease previously bounded nothing: a healthy run could
outlive it, and no production caller invoked `fail_expired_leases`. A process
crash therefore left an orphaned `running` row forever, while an unclaimed
`pending` run was invisible to lease reclamation.

Putting the existing reclamation primitive on a timer without changing the
lease would fail healthy work. The repository also lacked a cost record when a
run failed, was cancelled, or was reclaimed after a draft had been generated;
lacked a way to report a complete view of non-terminal runs without hiding a
newer stuck run behind older healthy ones; and lacked a provider-neutral
operational alerting contract for the owner who must act on those findings.

The design constraints were: preserve the review-checkpoint guard and
claim-token fence; add no schema change or dependency; keep domain policy and
ports free of framework and storage imports; keep alerting separate from
metrics, logging, and tracing; and leave no automatic retry or reassignment of
a reclaimed run.

## Decision drivers

- An expired lease must mean that no correctly functioning worker still holds
  the run, without relying on lease renewal or cancellation alone.
- Recovery must be safe to run unattended, including under overlapping
  Kubernetes Jobs, crashes, and a slow database.
- Stuck detection must be complete, explainable, and read-only.
- A draft's provider cost must survive every in-process ending and reclamation.
- An operator must be able to stop a sweep and must be warned when input looks
  implausibly large.
- The operational owner must be recorded and the owner's alert route must be
  demonstrated before automatic reclamation is enabled.

## Decision outcome

**Deadline and provider boundary (D3, D13).** Each run has an execution
deadline of `lease - margin`, defaulting to 900 seconds minus 60 seconds. The
launcher enforces that deadline with `asyncio.timeout`, and every provider and
evaluator request made for the run carries the same `ExecutionDeadline`. An
adapter starts a request only when the remaining time admits its entire timeout
plus the one-second start headroom; otherwise it raises
`LLMDeadlineExceededError` before sending. Admission is checked again at the
send boundary after instrumentation starts, so a delay between the retry check
and the POST cannot let the enclosing deadline interrupt an admitted request.
Each adapter attempt is additionally wrapped in a total `asyncio.timeout` equal
to its configured timeout, alongside HTTPX's per-operation timeouts, so a
slowly progressing response cannot outlive the attempt budget. The completion
path is therefore not the only protection: a task that ignores cancellation
still cannot start new paid work after the deadline. A provider may continue
generating or charging after the client times out; that limit is recorded as an
axiom and counted rather than claimed to be prevented (D13).

**Configuration rule.** Start-up accepts a lease configuration only when one
provider attempt fits: `provider timeout + start headroom <= lease - margin`. A
retry schedule whose attempts plus headroom do not fit logs a warning, because
the deadline rule will refuse its later attempts. The execution timeout maps to
the stable `launcher.execution_timeout` category and the
`generation_run_execution_timeouts_total{cause}` counter, with `cause` either
`deadline` or `provider_start_refused`.

**Cost on every terminal path (D14).** The session records the billable draft
and a provisional captured instant as soon as the provider returns, before the
`draft.generated` write can be interrupted by a cancellation or deadline, and
replaces them through a synchronous post-commit hand-off as soon as its
`draft.generated` event commits, before validation and before unit-of-work
cleanup can be cancelled. The terminal transaction costs the in-memory draft
when no committed event carries its provider response identifier, and a
committed event that cannot be decoded raises and rolls the terminal write back
instead of omitting its cost. Success, failure, cancellation, timeout, and
escalation write the draft's cost entry in the transaction that applies the
terminal transition; the failure and cancellation writers reconcile committed
`draft.generated` events so a lost hand-off cannot leave a committed draft
unbilled. The selected immutable pricing snapshot is resolved and embedded in
the `draft.generated` payload before that event commits, and its pricing pin is
committed in a separate transaction immediately after `draft.generated`; a
process stop, pin failure, or later card edit or removal therefore cannot
change the draft's cost while a pin failure or cancellation still leaves the
committed event's usage durable for retry. A terminal write that cannot price a
committed draft rolls back rather than committing a terminal state that omits
its cost. Before attempting a terminal failure write while holding an in-memory
billable draft, the failure writer commits a `draft.generated` event carrying
the provider response, usage, and any pricing snapshot selected before an
interrupted event write in a separate best-effort transaction guarded by the
invoking claim (unless a committed event already names that response), so the
usage is durable before an expired-lease sweep can reclaim the run; a failed
terminal transaction retries preservation before propagating, and recovery
costs the preserved snapshot rather than a changed catalogue. A worker also
holds its run row `FOR KEY SHARE` in a dedicated transaction from before the
claim commits while returned usage is only in memory, so the sweep's
`FOR UPDATE SKIP LOCKED` query skips it; the worker's own appends and status
transitions use `FOR NO KEY UPDATE` to stay compatible with that hold, and
preservation compares the claim proof with the stored claim under the row lock.
A failed preservation is retried a bounded number of times with the hold open;
when those attempts exhaust, the launcher retains the real billable draft in
`RetainedDraftUsage` and retries it in the background while the hold stays
open, keeping the draft and hold after a failed background round and making one
final attempt at shutdown. A hold belongs to the invocation that took it
(`UsageHoldToken`), so a duplicate invocation that loses the claim cannot
release the owner's hold, a launcher's shutdown releases only its own holds,
and an invocation that ends with no returned usage releases its own hold at
once. Whether a session factory can serve concurrent sessions is probed rather
than inferred from a Unix-socket URL; a timed-out or otherwise failed probe is
inconclusive and retried at doubling deadlines, comprising the initial probe
followed by two retries, and a configured factory's claim is deferred when
three probes at doubling deadlines all time out or fail rather than claiming
the run unheld, so a failed probe is never cached as concurrency. A retained
draft is spooled to a suspended `workflow_checkpoints` row with its claim
proof, captured instant, and `draft.generated` payload; a hold keepalive gives
each retained draft its own worker that re-arms the draft's hold every third of
the hold lifetime, independent of the retry loop and its spool saves, and each
re-arm is a detached task that a cancellation of the keepalive (a shutdown
deadline, a repeated cancel) awaits under a shield rather than cancels, so a
stalled retry or a stalled re-arm through shutdown never aborts the re-arm SQL
and drops the lock; the session's initial `draft.generated` event write,
including a unit-of-work cleanup stalled after rollback, runs under the same
guard, and the failure writer's first preservation attempt runs under the same
guard, so a first preservation stalled at its lock keeps its hold, and a
release waits for any in-flight re-arm and closes a replacement opened for a
released owner; the guarded draft is refreshed with the pricing snapshot the
event write selects and the writer's event instant, so a refused re-arm
mid-write spools the same immutable price and timestamp even when provider call
start is absent; the writer awaits a dedicated spool hand-off row carrying the
selected facts before it may append its draft event, so the selected snapshot
and event instant are durable from that commit onward; if the process exits
after selection but before the hand-off row commits, only earlier committed
facts survive and recovery costs them against the catalogue in force at
recovery (an offer made before selection carries no snapshot and is replayed at
its captured provisional instant). A hand-off row that cannot commit aborts the
event write and keeps the retained draft and its hold, the usage-row upgrade
that follows is best effort, recovery costs the preferred row of either
hand-off workflow type once and resumes every grouped row, and a committed
draft event drains any outstanding detached spool offers for the run and
resolves its rows before the writer returns, so the run's success transition is
not blocked by a late offer; the terminal success transaction also replays any
row still suspended inside that transaction before it applies the terminal
status, as the failure writer's terminal transaction does, through the typed
`GenerationRunUsageReplayPort` capability that `GenerationRunPort` composes, so
a transient resolution failure cannot turn a successful run into a failed one
and a store without the capability raises rather than being read as a zero-row
replay; a failed spool save counts as a hand-off only when the committed row is
resolved or its payload already covers the offered facts, so a provisional row
cannot let shutdown drop the retained draft and its hold; a spool save merges
an existing suspended row by preferring a snapshot-bearing payload and then the
later captured instant, so an older in-flight or committed offer cannot
downgrade it; a re-arm that fails or is refused re-offers the draft to the
spool, so a fault that outlasts the hold's server timeout still leaves the run
locked while retries continue, and a shutdown that cannot preserve the draft
leaves that row for lease reclamation, which replays it into the reclaiming
transaction before `run.failed` and costs the draft exactly once. A spool save
locks the run row key-share and refuses a missing or terminal run, and the
store refuses a terminal transition while a suspended spool row exists, so a
save can never commit behind a completed reclamation or be stranded against a
terminal run. A cancelled task keeps its draft: the executor's cancellation
write hands the draft to retention and the scheduler skips its fallback write
for a claim with a recorded outcome; shutdown keeps a draft whose spool save
fails, and releases a hold only when no draft is retained and the run is
neither still executing nor awaiting a cancellation write. Shutdown bounds
`RetainedDraftUsage.close` with `deadline_seconds` and logs
`generation_run_launcher.draft_usage_close_timeout` when a stalled database
call exceeds it; a draft retained after `close` (a cancellation write that
finished after shutdown's wait) is still kept and spooled and starts its own
retention loop through `retain`, and `resume()` restarts retry workers for
drafts that survive a bounded `close`; each retained draft has its own retry
worker that stops once its own draft leaves retention, and the hold keepalive
supervisor runs while any retained or guarded draft needs protection and stops
once none remains, with a later retained draft restarting it; re-arms of one
hold are serialized through `HeldRows.enter_rearm_lock` (an exclusive per-hold
flag), and a draft under the initial-preservation guard is withheld from the
persistent keepalive while the guard re-arms it, with other drafts still
re-armed, so no two workers re-arm one session. The protection has an accepted
limit during a storage outage: if re-arms and spool saves both keep failing
until the hold expires, the run may become reclaimable while its process is
still alive. Each launcher invocation owns its hold through its own
`LauncherHoldOwner`, so a duplicate invocation on the same launcher cannot
release it. Each invocation opens its own row-lock transaction under its own
lifetime, tracked per `(run, owner)`, so a later claimant's hold outlives an
earlier holder's lapse and no join touches another owner's session; an
invocation re-arms its own hold to the full lease plus margin right after its
claim returns (the claim also hydrates the run before it returns, so the
lifetime starts at that re-arm rather than exactly at the claim instant) and a
delayed step cannot leave the hold expiring before the lease, replacing a
lapsed hold on its own claimed row while the lease is unexpired and rolling
back and closing the replaced session; shutdown bounds its hold-release wait
with `deadline_seconds` and logs
`generation_run_launcher.usage_hold_release_timeout` without cancelling a
stalled commit. A cancellation during the failure writer's first preservation
hands the draft and its hold to retention, so a fallback cancellation write
cannot terminalize the run without the usage, and finished keepalive workers
leave the registry. One absolute execution deadline bounds hold acquisition,
the quality-mode read, and the graph. The public event response omits the
embedded `pricing_snapshot` while the stored event keeps it for recovery. A
reclaimed run has no session, so the sweep reads `draft.generated` events and
records their costs inside the reclaiming transaction. Pricing and billing use
the captured call start when the provider recorded one and the event's
`occurred_at` otherwise, while `pinned_at` remains wall-clock pin-creation
metadata and the terminal run and failure event keep the sweep instant
(`L-INSTANT`). The event persists the provider call's detailed
`provider_call_usage` metrics so reclamation prices the draft with the same
cached and audio details as the in-process path; legacy events fall back to
aggregate usage, and a malformed usage object is counted as `unledgered_drafts`
rather than invented. A missing or unpriceable legacy event is counted the same
way. Each path is atomic with the one terminal transition a run can have.

**Scheduling and at-most-once reclamation (D2, D4, D5).** The sweep is a
one-shot application command run by a Kubernetes `CronJob`, not an API
background loop, Celery Beat task, or database job. Kubernetes may start a tick
zero, one, or several times. Safety comes from the database effect: one
transaction per batch, the row lock, the `running` predicate re-evaluated on
the locked row version, and the terminal guard. The candidate query uses
`FOR UPDATE SKIP LOCKED`; a run locked by another writer is treated as not mine
rather than blocking every later batch. Every reclaimed run receives one
`run.failed` event and one terminal status with the stored claim token.

**Automatic detection is read-only (D6).** Age is suspicion, not proof of
abandonment. The sweep reports old pending runs and other stuck shapes but
never mutates them automatically. The owner has one audited remedy,
`episodic-run-recovery fail-pending RUN_ID`, which claims and fails one pending
run in one transaction with `operator.abandoned`.

**Complete observation and one eligibility rule (D8, D15).** A new
`GenerationRunLivenessPort` reads every non-terminal run in one read-only
snapshot, ordered by identifier and paged through the whole set. The service
classifies each observation in Python; Table 2 defines the ordered liveness
rule, with the first matching row winning. `is_reclaimable` is the single
definition of eligibility, and a property test requires the SQL candidate query
to select exactly the runs it accepts at the same database instant. The sweep
passes its observed reclaimable identifiers as an optional `run_ids` allow-list
to `fail_expired_leases`, so a run that becomes eligible between observation
and action waits for the next sweep and the refusal count, report, and terminal
writes share one candidate set. A 200-page ceiling prevents a runaway pass;
reaching it produces an `incomplete` report and finding rather than silent
truncation.

**Fail visibly, not with savepoints (D9).** Reclamation does not isolate
candidates with savepoints. A failing batch fails the sweep with outcome
`error`, preserving the committed prefix and making the fault visible rather
than silently swallowing a broken invariant. An ordinary observation or
reclamation exception, including a `TimeoutError` raised by a collaborator, is
reported as outcome `error`, logged as `generation_run_recovery.sweep_failed`,
and followed by the normal alert snapshot and a failed heartbeat finish; only
expiry of the sweep's own operation timeout produces `interrupted`.

**Exit status and findings (D11).** Findings do not change the sweep's exit
status: exit 0 means the sweep completed or refused, even if it found stuck
runs. Non-completion exits 1, invalid settings or arguments exit 2, and a
completed or refused sweep whose alerts or heartbeat were not delivered exits 3.

**Complete reporting and operator stop (D19).** The command prints one stable
JSON report with outcome `completed`, `refused`, `incomplete`, `interrupted`, or
`error`. It handles `SIGTERM` and `SIGINT` by cancelling the sweep: the open
batch rolls back, committed batches stand, and the report is still printed with
outcome `interrupted`. A sweep that observes more reclaimable runs than
`max_reclaim` refuses to reclaim any of them, records
`reclaim.refused_mass_expiry`, and leaves the decision to the owner, who can
rerun by hand with a higher limit. A committed reclamation cannot be undone.

## Consequences

### Positive

- An orphaned running run is failed exactly once and a client polling the run
  sees a terminal failure instead of waiting forever.
- Healthy work cannot outlive its lease through a single hung provider call or
  a missed retry window.
- Draft provider spend is recorded on success, failure, cancellation, timeout,
  and reclamation, with a visible count for legacy events that cannot be priced.
- Every non-terminal run is observed and stuck states are distinguishable
  without weakening the review guard.
- Operators can stop an in-flight sweep and can refuse implausibly large
  batches before any terminal write.
- Reclamation is verifiable against an independent SQL predicate and a
  real-PostgreSQL contention transcript.

### Negative

- Detection latency is about one lease plus one sweep interval; a deployment
  with long provider timeouts must lengthen its lease, and explicit lease
  renewal remains future work.
- A reclaimed run is failed rather than retried or reassigned; the client must
  start a new run with a new idempotency key.
- A provider may charge for a request that this system timed out or closed;
  the ledger cannot show usage that was never received.
- A database clock fault or a bad release can trigger a mass-expiry refusal
  until the owner investigates and reruns by hand.
- Reclamation is not reversible once committed.
- If preservation and every spool save fail for longer than the usage hold's
  server-side timeout, and the process then exits, the in-memory draft dies
  with it and no database write can make it durable: the sweep reclaims the run
  without the draft. The hold keeps the run skipped until it lapses, and no
  cost is invented. While the process stays alive the hold keepalive re-arms
  the draft's hold independently of stalled retries and spool saves, so a
  transient storage failure does not leave the run reclaimable ahead of a
  retry; if re-arms and spool saves both keep failing until the hold expires,
  the run can become reclaimable while its process is still alive.
  `LeaseSettings.usage_hold_seconds` is the lifetime one hold covers before its
  server-side timeout, not a deadline for a live worker: the draft event write
  and its cancellation cleanup are guarded too, so a worker stalled there is
  re-armed as well. A re-arm that fails or is refused re-offers the draft to
  the spool, so this limit applies only once the process is gone, or the
  re-arms fail and the spool save cannot commit either. A spool save that can
  commit, or preservation that can commit, removes this limit; a persistent
  database outage does not.

### Neutral

- No schema change or new dependency is introduced for the sweep; the command
  reuses the existing claim, cost, and pricing ports.
- The lease and claim fields stay out of the public run representation.
- The review-checkpoint guard remains unchanged; checkpoint expiry remains a
  separate roadmap item.

## References

- ExecPlan: `docs/execplans/2-6-5-lease-reclamation-and-stuck-run-detection.md`
- [ADR-0017: No-QA generation execution and TEI persistence](adr-0017-no-qa-generation-run-execution-and-tei-persistence.md)
- [ADR-0024: Review checkpoint persistence](adr-0024-review-checkpoint-persistence.md)
- [ADR-0029: QA-gated mode branching and the content-generation graph](adr-0029-qa-gated-mode-branching-and-content-generation-graph.md)
- [ADR-0032: Cost accounting ports and pricing engine](adr-0032-cost-accounting-ports-and-pricing-engine.md)
- [ADR-0036: Operational alerting port and provisional Sentry adapter](adr-0036-operational-alerting-port-and-provisional-sentry-adapter.md)
