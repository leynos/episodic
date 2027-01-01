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
