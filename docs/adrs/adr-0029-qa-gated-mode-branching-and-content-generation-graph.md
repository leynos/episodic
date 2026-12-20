# ADR-0029: QA-gated mode branching and the content-generation graph

## Status

Accepted, 2026-11-22. Roadmap item `4.4.1` routes every generation run through
a compiled content-generation graph whose quality branch either persists a
no-QA draft directly or evaluates a QA-gated candidate before persistence or
escalation.

> **Amended by ADR-0035 (2026-12-20):** the execution deadline bounds
> evaluation nested inside the run, and a reclaimed run with an open checkpoint
> stays guarded; see [Amendments](#amendments).

## Date

2026-11-22.

## Context and problem statement

ADR-0017 introduced `InProcessGenerationRunLauncher` as the scheduling port and
implemented a single-pass no-QA path. Its `launch(run_id)` sequence claims the
run, generates one draft, persists TEI with `qa_status=skipped`, and records a
terminal status. Roadmap item `4.4.1` must add the first slice of the *Content
Generation Graph* described in
`docs/episodic-podcast-generation-system-design.md`: a quality branch that
routes a run either to direct draft persistence (no-QA) or through QA
evaluation (QA-gated), with distinct terminal states and unambiguous branch
ownership.

Three forces shape the design:

- The `draft_without_qa` contract must not change. Its REST shape, event
  stream, metrics, span outcomes, persisted provenance, and cancellation
  behaviour are pinned by a characterization suite.
- The launcher must remain the single writer of a run's events and status, with
  ordered publication. Which task executes a node is an implementation detail;
  the runner owns and names its graph task and every node task so that rule
  stays observable.
- Hecate (ADR-0014, ADR-0022) keeps LangGraph mechanics out of node functions
  and keeps the application layer independent of orchestration. The composition
  root injects the graph.

Roadmap items `4.4.2` to `4.4.4` will add Chrono evaluators, refinement, and a
checkpointed escalation. This decision deliberately leaves room for those
without reopening the run or launcher ports.

## Decision drivers

- Preserve the no-QA observable contract exactly.
- Keep one writer per run and ordered event publication.
- Keep cancellation shutdown-safe at every node.
- Keep domain policy and port protocols in `domain_ports`, node functions in
  `orchestration_nodes`, and the graph builder and runner in `orchestration`.
- Fail closed on any evaluation uncertainty.
- Accept `qa_gated` only where a deployment can evaluate it.

## Decision outcome

Every generation run executes through one compiled LangGraph `StateGraph`,
injected into the launcher through `ContentGenerationGraphPort`. The topology
is:

```plaintext
START → initialize → [quality branch]
  draft_without_qa: generate_draft_without_qa → persist_draft_without_qa → END
  qa_gated:         generate_qa_candidate → evaluate → [evaluation route]
                      pass:     persist_qa_passed_draft → END
                      escalate: escalate → END
```

The recorded decisions are:

- **D1: inject a compiled graph through a domain port.** The graph is compiled
  once. `LangGraphContentGenerationGraph` lives in `orchestration` and
  implements `ContentGenerationGraphPort` from `domain_ports`. The composition
  root injects it as a required launcher field. Per-run collaborators reach
  nodes through LangGraph's runtime context, and the builder wraps each plain
  node function in a closure
  `lambda state, runtime: node(state, runtime.context)`, so node functions
  import no LangGraph.
- **D2: graph state holds domain values only.** `ContentGenerationGraphState`
  carries `request`, `verdict`, `evaluations`, and `terminal`. Application
  objects stay in a per-run run session that implements
  `ContentGenerationSteps`. Nodes reach run state only through the step port.
- **D3: fork before generation, and give each branch its own nodes.** Both
  generate nodes delegate to one step method, and both persist nodes delegate
  to one step method, but each branch owns its nodes and terminal. The only
  shared node is `initialize`.
- **D4: make `escalate` a failing terminal in this item.** The run fails with
  `error_category="qa.escalation_required"` and `qa_status=failed`, writes no
  TEI, records the provider cost, and appends `qa.escalated`. Approval
  preparation, refinement, parallel evaluator fan-out, and a checkpointed
  escalation belong to roadmap items `4.2.1` and `4.4.2` to `4.4.4`.
- **D5: define the QA-status lifecycle.** `QaStatus` gains `pending`, `passed`
  and `failed`. For `qa_gated`, `skip_qa_rationale` must be absent, `qa_status`
  must be one of those three, and `passed` holds if and only if the run
  succeeded. `GenerationRunStatusUpdate` gains `qa_status` with an `UNCHANGED`
  sentinel, so an omitted value keeps the persisted status rather than clearing
  it. Both store adapters resolve updates through one domain helper,
  `apply_status_update`, which re-validates via `dc.replace`.
- **D6: the TEI envelope reports the producing run's `quality_mode`.**
  `EpisodeTeiUpdate` refuses any QA status other than `skipped` or `passed`, so
  TEI can never be persisted for a run that has not passed.
- **D7: accept `qa_gated` only where the deployment can evaluate it.**
  `ContentGenerationGraphPort.accepted_quality_modes()` is the single source of
  truth, copied into `ApiDependencies.accepted_quality_modes`. The capability
  check runs inside the idempotent work, after body parsing and before the
  gated-rationale rule; both errors release the idempotency key.
- **D8: aggregate verdicts with "all must pass", and isolate evaluator
  errors.** An empty set is `inconclusive`; any failure is `failed`; otherwise
  any inconclusive result is `inconclusive`; otherwise the draft passed. Each
  evaluator runs under `asyncio.timeout`. An exception, timeout, or self-raised
  `CancelledError` becomes that evaluator's inconclusive evaluation with an
  error classification. A genuine cancellation is always re-raised.
- **D9: define the QA-gated event stream.** `run.started`, `draft.generated`,
  `qa.evaluation_started`, then one terminal unit of work containing
  `qa.result` and either `tei.persisted` plus `run.succeeded`, or
  `qa.escalated` plus `run.failed`. No-QA runs emit no new events.
- **D10: escalation reuses the failure write path.** `Failure` gains
  `qa_status`, `is_draft_error`, and `escalation`. The escalated draft did
  spend inference, so its cost is recorded; QA verdicts do not count as draft
  errors for alerting.
- **D11: validate the generator's draft as TEI before evaluation.** QA must not
  pass invalid TEI. For no-QA runs the failure classification and event order
  are unchanged.
- **D12: the runner translates graph-level failures.** It translates
  LangGraph's node-cancellation wrapper back into `asyncio.CancelledError`, so
  a generator that raises `CancelledError` itself keeps today's
  `launcher.shutdown` classification. It raises `ContentGenerationGraphError`
  (category `orchestration.incomplete`) when the final state has no terminal or
  the terminal's branch is not the run's branch.

Deviations from the system-design diagram, all deliberate:

- The fork comes before generation, with one generate node per branch.
- Persist Draft is split into one node per branch.
- Aggregate as a separate node, Refine, Prepare for Approval, and a
  checkpointed Escalate are deferred.

## Implementation notes

The implemented slice matches the topology above. Three findings refined the
detail without changing the decision:

- LangChain wraps every node call in a task of its own, so nodes never run in
  the launcher's task. The runner owns the graph task, names it
  `generation-run-{run_id}`, renames each node task to the same convention, and
  cancels and drains in-flight node tasks on shutdown. This keeps event appends
  attributable to their run and stops a cancelled run from writing after
  teardown.
- `quality_branch` and `terminal` span attributes are recorded for no-QA runs
  as well as gated ones, because the quality branch is the decision worth
  observing. This is the only change the no-QA characterization baseline
  records.
- The gated-rationale rejection is a `400 validation_error` with
  `details.constraint="exclusive_with_quality_mode"` and
  `details.quality_mode="qa_gated"`.

## Verification

- A Hypothesis property drives the production runner over generated quality
  modes, evaluator outcomes, and injected faults, and proves branch ownership
  and determinism. A graph with the two branches exchanged proves the ownership
  checker rejects a foreign terminal.
- Static topology assertions and a Mermaid snapshot pin the compiled graph.
- A migration test compares PostgreSQL enum labels with the Python enums in
  staged transactions, because Alembic metadata comparison ignores labels.
- REST tests cover the capability gate, the gated-rationale rejection, the
  unchanged 422, replay after capability withdrawal, and key release after a
  rejected retry.
- Launcher tests cover every QA-gated cell, including cancellation while an
  evaluator awaits and inside either terminal transaction.

## Consequences

### Positive

- A QA-gated run that succeeds is equivalent to "QA passed".
- Branch ownership is visible in topology and enforced at runtime, so a
  routing mistake fails loudly instead of silently taking the wrong route.
- The no-QA path keeps its direct route and its entire observable contract.
- Deployments without evaluators refuse `qa_gated` before spending inference.
- Evaluator outages are distinguishable from genuine QA failures through
  events, metrics, and logs.

### Negative

- A hung evaluator holds a launcher concurrency permit until its timeout
  elapses. The default timeout is two minutes.
- The escalate terminal fails runs in `4.4.1`; roadmap item `4.4.4` will pause
  them instead. The `qa.escalated` event is the stable signal across that
  change, and `qa.escalation_required` is specific to `4.4.1`.
- The candidate draft lives only in the session's memory. `4.4.4` needs a
  durable draft artefact for review and resume.
- No lease renewal happens at `evaluate`; roadmap item `2.6.2` must not reclaim
  a run on a stale lease while `current_node="evaluate"`.

### Neutral

- `accepted_quality_modes` always contains `draft_without_qa`, so a deployment
  policy that forbids it is not supported until the approval workflow exists.
- Alembic `compare_metadata` ignores enum labels, so a parity test compares the
  PostgreSQL labels with the Python enum values directly.

## Amendments

### Execution deadline and evaluation (2026-12-20)

Amended by
[ADR-0035](adr-0035-generation-run-execution-deadline-and-recovery-sweep.md).
The decision above is unchanged. Each run now executes under a lease-derived
deadline of `lease - margin`, enforced by the launcher with `asyncio.timeout`;
the evaluator node refuses an evaluator whose timeout cannot fit in the
remaining deadline, as a provider request does, and the refusal is classified as
`launcher.execution_timeout`. Evaluation no longer runs for an unbounded time
inside a run. The negative consequence that a stale lease must not reclaim a
run while `current_node="evaluate"` is addressed by the deadline: a healthy
worker stops itself before its lease expires, and a run with an open review
checkpoint is never reclaimed regardless.

## References

- ADR-0009, the source-to-script slice.
- ADR-0014, hexagonal architecture enforcement.
- ADR-0017, no-QA generation execution and TEI persistence. Its rule that run
  creation accepts only `draft_without_qa` is superseded in part by D7.
- ADR-0022, orchestration architecture enforcement.
- ExecPlan `docs/execplans/4-4-1-qa-gated-mode-branching.md`.
- `docs/episodic-podcast-generation-system-design.md`, "Content Generation
  Graph".
- `docs/episodic-tui-api-design.md`, "Generation runs" and the event catalogue.

## Addendum: claim-token authority and bounded shutdown (2026-11-29)

The decisions below were taken while implementing roadmap item `4.4.1`. They
refine D1 to D12 without replacing them.

- **D23: authorize and reconcile claims with a unique proof.** A
  pending-to-running claim stores a per-attempt UUID in the nullable
  `generation_runs.claim_token` column (revision `20261123_000019`). Every
  terminal write names that proof through
  `GenerationRunStatusUpdate.claim_token`, and both store adapters compare it
  under the store lock, the SQL adapter under its row lock. `RunClaimMismatch`
  refuses a terminal write that omits the proof or names a different one. A run
  with no stored claim has no owner to check, so an internal path may still
  terminate it.
- **D19: keep the launcher the only writer, authorized by a claim rather than
  a task name.** The graph's nodes reach run state only through
  `_LauncherRunSession`, the single `ContentGenerationSteps` implementation, so
  every status and event write still comes from the injected launcher
  components. Two launchers in one process can target the same run id, so a
  task name cannot prove ownership; the claim token decides which invocation
  may write.
- **D24: bound the cancellation and reconciliation waits.** Cancellation
  writes are shielded so a second cancellation cannot lose them, and shutdown
  bounds each wait. `DEFAULT_CANCELLATION_WRITE_TIMEOUT_SECONDS = 10.0` is in
  `episodic/generation/launcher_scheduling.py`, and
  `DEFAULT_RECONCILE_TIMEOUT_SECONDS = 10.0` is in
  `episodic/generation/launcher_claim.py`. A write that misses its deadline is
  abandoned rather than cancelled, so it can still land, and each miss
  increments `generation_run_cancellation_write_timeouts_total`. A
  reconciliation that misses its deadline increments
  `generation_run_claim_reconcile_timeouts_total` and logs
  `generation_run_launcher.claim_reconcile_timeout` with the run id, and an
  unverified proof logs `generation_run_launcher.claim_unverified`; the claim
  is not adopted, so the failure path must confirm the stored proof itself
  before it writes.
- **D25: resolve the failure authority inside the failure transaction, and
  publish QA metrics only after the terminal write commits.** A failure write
  compares the durable `claim_token_for(run_id)` with the attempt's proof
  inside its own unit of work, so it opens no nested unit of work. QA outcome
  and gate metrics are observed only after the terminal write succeeds, so a
  rolled-back write emits no verdict.
- **D26: report QA observations from the run session and record them from the
  launcher.** `_LauncherRunSession` appends `QaBypassed` and `QaConcluded`
  observations, and the launcher records them in a `finally` once the graph has
  finished, so every observation follows its committed write. The no-QA
  characterization snapshot changes only by moving the bypass counter after the
  terminal counter; its names, labels, and values are unchanged.
- **Port consequences.** `claim_run_for_execution` takes an `ExecutionClaim`
  that carries the proof; `claim_token_for` reads the stored proof;
  `GenerationRunStatusUpdate` carries an optional `claim_token`; and both store
  adapters apply `require_terminal_claim` from
  `episodic/canonical/generation_run_terminal_claim.py`.
