# ADR-0036: Operational alerting port and provisional Sentry adapter

## Status

Accepted, 2026-12-20. Operational findings and heartbeats use a
provider-neutral alerting port with a structured-log default and a provisional
Sentry adapter over HTTP; the deployment must name an operational owner and
record the date its alert route was verified.

## Date

2026-12-20.

## Context and problem statement

The generation-run recovery sweep detects conditions that require a person:
expired leases it reclaimed, stuck runs, a refused mass expiry, an incomplete
observation pass, clock skew, and unledgered draft costs. It also needs a
heartbeat that reports when the sweep itself did not run or failed. An alert
path cannot report its own failure, so the design must distinguish the sweep's
state from the provider's delivery status and from a person's acknowledgement.

The repository previously had structured logs, metrics, and traces, but no
operational alerting contract. A vendor SDK would also add an implicit payload
and a background delivery queue that can lose events when a short-lived Job
exits. The user required a provider-neutral port with Sentry as the first
provider, and an explicit owner and alert-route verification before automatic
reclamation is enabled.

## Decision drivers

- Alerting is separate from metrics, logs, and traces and must not change
  their ports or payloads.
- A finding names a condition an owner can act on, with a stable identity and
  a runbook; run and tenant identifiers must not leak to a provider.
- Delivery returns a receipt and never gates or reverses reclamation.
- A short-lived process must know whether each request was acknowledged.
- The default deployment must keep findings in its structured logs even when
  no external provider is selected.
- A heartbeat must detect a sweep that did not start, in addition to a sweep
  that completed with findings.
- The first provider must be replaceable without changing the contract or the
  finding catalogue.

## Decision outcome

**Operational owner and route attestation (D10, D18).** The chart requires
`runRecovery.operationalOwner` whenever the recovery CronJob is enabled. The
value names a team, rota, or address; it is rendered as an annotation, passed as
`GENERATION_RUN_RECOVERY_OWNER`, and printed in every sweep report. To render
a sweep that reclaims (`observeOnly: false`), the chart also requires
`runRecovery.alertRouteVerifiedOn`, an ISO date recording when the owner
acknowledged a test alert. This is an attestation, not a code-level proof of
human notification. The owner must rerun the test alert whenever the route,
provider, or owner changes.

**Findings and heartbeat ports (D16).** `episodic/alerting/ports.py` defines
`OperationalFinding`, `FindingIdentity`, `FindingSeverity`, `FindingKind`,
`FindingSnapshot`, `DeliveryReceipt`, `OperationalAlertPort`, and
`HeartbeatPort`. The unit of alerting is a finding in the system's own
vocabulary, not a provider issue, monitor, or incident.

- A finding is a `state` condition or an `occurrence`. A state snapshot lists
  every catalogue condition as active or clear, so a stateless sweep needs no
  memory of what it sent. An occurrence is an event with a stable
  `occurrence_id`, so retrying a publish does not duplicate it.
- `FindingIdentity` is `(source, condition, scope)`. It contains no run, time,
  or count. `scope` is the deployment environment, `source` is
  `generation-run-recovery`, and `condition` comes from the fixed catalogue in
  `episodic/generation/run_recovery_finding_catalogue.py`.
- Severity is a catalogue property, with `reclaim.backlog` lowered to
  `warning` in observe-only mode. Active state findings are asserted on every
  sweep; clear conditions are published explicitly. Occurrences have no
  recovery.
- `publish`, `begin`, and `finish` return a `DeliveryReceipt` with the provider
  name, a `delivered` boolean, and an optional fixed failure code. A transport,
  authentication, quota, or timeout failure is a failed receipt, never a raised
  exception from the port contract.
- `HeartbeatCheck` carries the monitor name, scope, expected schedule, grace
  period, and maximum runtime. A heartbeat is a second port because the sweep
  cannot report its own absence.

The structured-log adapters (`episodic/alerting/structured_log.py`) emit
`alert_finding` and `alert_heartbeat` events through the existing logging port.
They are always installed, so findings remain in the deployment's log pipeline
whatever external provider is selected. `FanoutAlertAdapter` and
`FanoutHeartbeatAdapter` deliver to several adapters and combine receipts,
preserving the first fixed failure code.

**Recovery finding catalogue.** The pure function in
`episodic/generation/run_recovery_findings.py` maps a `RecoveryReport` to a
`FindingSnapshot` and is the only constructor for recovery findings. Table 3 of
the ExecPlan lists the eleven conditions: `sweep.failed`,
`sweep.observation_incomplete`, `reclaim.refused_mass_expiry`,
`reclaim.backlog`, `stuck.pending_unclaimed`, `stuck.review_overdue`,
`stuck.unleased`, `cost.unledgered_drafts`, `reclaim.performed`, `clock.skew`,
and `alerting.delivery_test`. Each catalogue entry fixes its kind, default
severity, summary template, runbook anchor, and any scalar attributes it may
carry.

**Delivery isolation and the Sentry adapter (D17).** The sweep sends the
heartbeat start before observation with a five-second budget. After the report
is built, it publishes the snapshot and finishes the heartbeat inside one
20-second phase budget: findings receive the budget minus a reserved heartbeat
finish, and the finish gets the smaller of ten seconds or half the budget.
Adapter exceptions and timeouts become failed receipts, and nothing in
observation, reclamation, or report building reads a receipt.
`operational_alert_deliveries_total{provider,outcome}` counts delivered and
failed receipts.

Sentry is the provisional first provider and is called directly with `httpx`,
not through `sentry-sdk`, because the SDK cannot return a per-request receipt
and its background queue can be lost when a short-lived Job exits. Heartbeats
POST to the cron check-in URL for monitor `generation-run-recovery` with
`status=in_progress` then `ok` or `error`, linked by `check_in_id`. The first
check-in carries the monitor configuration derived from
`GENERATION_RUN_RECOVERY_SCHEDULE`: check-in margin 2 minutes, maximum runtime
5 minutes, failure issue threshold 2, recovery threshold 1, and UTC. Each
active finding is sent as its own envelope request with one event item, because
the Sentry envelope specification permits at most one `event` item per
envelope. The event's fingerprint is made only from the identity. Envelopes are
dispatched concurrently before any receipt is inspected, so a slow request
cannot starve later occurrence findings; a delivered receipt means every active
finding was acknowledged. Clear state findings send nothing because a Sentry
DSN cannot resolve an issue; the log report remains authoritative for cleared
state. Each request has a five-second timeout and at most two attempts, with a
retry only for a transport error or a 5xx status. A 429 or other 4xx fails
immediately. Receipts retain only a status code or fixed failure code, never a
response body or the DSN.

The Sentry event payload is a closed allow-list: `event_id`, `timestamp`,
`level`, `message`, `fingerprint`, and `tags`. Tags are limited to `source`,
`condition`, `scope`, `kind`, `severity`, `runbook`, `is_active`, optional
`since` and `count`, and the catalogue's scalar attributes `outcome`,
`reclaimable`, `backlog_count`, and `overdue`. No run, episode, series, or
tenant identifier, stored text, exception message, owner value, hostname, or
connection string can enter a payload.

**Delivery test and exit status (D18).** `episodic-run-recovery alert-test`
needs no database. It sends a complete heartbeat to monitor
`generation-run-recovery-test` and one `alerting.delivery_test` occurrence,
prints its receipts as JSON, and exits 0 or 3. A sweep that completed or
refused but did not deliver its findings or heartbeat exits 3 after printing
the report; findings alone never change the exit status. This gives the
Kubernetes Job a failure signal that does not depend on the alert provider.

**Independent infrastructure alerts (D20).** Some alerts cannot depend on the
sweep or on its provider, because the sweep is not running, the provider is
unreachable, or the fault occurs in the API process. Roadmap items 6.3.2 and
6.3.4 carry these as owed work: the sweep CronJob's last-successful time,
failed Jobs, and suspended state; log-based alerts for failed alert-delivery
receipts; the provider's quota, deactivated or muted monitor, and changed alert
rules; the provider-to-person route and acknowledgement drills; API process
restarts, out-of-memory kills, execution-timeout counters, and provider adapter
timeout outcomes; PostgreSQL availability; and provider-ingest egress
configuration drift.

### Sentry qualification

Sentry fits the heartbeat well: a cron monitor evaluates missed check-ins,
applies failure and recovery thresholds, and reports `max_runtime`. It is
adequate for first notification of a new state finding and for occurrence
rates, with event levels and alert rules set in Sentry. It is weak for state
recovery: a DSN cannot resolve an issue explicitly, auto-resolve happens in
whole hours, and a recurrence can remain silent until then. It does not provide
assured delivery or routing to a person; quota exhaustion, spike protection,
and a deactivated monitor can drop or silence events. The handwritten adapter
contains only the allow-listed fields, whereas the SDK collects more by
default. Sentry is therefore provisional until a deployment runs `alert-test`
against it, records the owner's acknowledgement, and lives with the recovery
lag.

## Consequences

### Positive

- Recovery alerting is provider-neutral and replaceable without changing
  finding construction or the recovery service.
- The log adapter always preserves findings, while the fan-out adapter can add
  an external provider.
- Owner attribution and the alert-route date are enforced where the sweep is
  enabled, rather than left to prose.
- Heartbeats cover a sweep that never started, and exit status 3 exposes
  delivery failure to Kubernetes.
- Provider payloads contain a closed allow-list and cannot carry run data.

### Negative

- Sentry does not express explicit recovery; operators see the log report for
  cleared state, and repeated state findings continue to count against quota.
- Delivery receipts prove provider acknowledgement, not that a person acted;
  the test alert and route attestation require an owner process.
- The handwritten Sentry client must be kept aligned with the documented
  check-in and envelope endpoints.
- Independent cluster, route, provider-health, database, and egress alerts
  remain unbuilt until roadmap items 6.3.2 and 6.3.4 deliver them.

### Neutral

- The logging, metrics, tracing, and span-attribute contracts are unchanged.
  Alerting is a separate port and is not a log handler, metrics sink, or span
  exporter.
- The structured-log adapters are always available even when
  `EPISODIC_ALERT_PROVIDER` selects `sentry`.
- Provisioning a Sentry project, alert rules, and integrations remains outside
  this repository.

## References

- ExecPlan: `docs/execplans/2-6-5-lease-reclamation-and-stuck-run-detection.md`
- [ADR-0025: Central logging port](adr-0025-central-logging-port.md)
- [ADR-0040: Generation-run execution deadline and recovery sweep](adr-0040-generation-run-execution-deadline-and-recovery-sweep.md)
- [Roadmap](../roadmap.md)
