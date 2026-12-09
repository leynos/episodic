Feature: Observe and review episode generation runs

  Scenario: Observe an initial run before any draft succeeds
    Given an owned episode has a pending first generation run
    And the episode has no successful generation pointer
    When the owner lists the episode generation runs
    Then the response is 200 and includes the pending run
    And another principal cannot observe that run or its count

  Scenario: Record an allowed review decision
    Given an owned non-terminal run has a created review checkpoint
    And approve is an allowed checkpoint option
    When the owner submits approve with review notes
    Then the response is 200 with the trusted responder and responded status
    And exactly one checkpoint.responded event is durable
    And submitting the checkpoint again returns 409

  Scenario: Refuse a checkpoint from another run
    Given two owned runs have distinct review checkpoints
    When a checkpoint is submitted through the other run URL
    Then the response is 404 and neither checkpoint nor event history changes

  Scenario: Roll back an incomplete review decision
    Given an owned non-terminal run has a created review checkpoint
    When persistence fails after staging its response event
    Then a fresh read finds the checkpoint still created
    And no checkpoint.responded event is durable
