Feature: Pricing-source discovery
  The pricing catalogue combines pinned rate cards with prices that evaluator
  services publish through OpenAPI and SLA4OAI, refuses any price it cannot
  reproduce exactly, and stores every snapshot it loads or discovers.

  Scenario: An unused rate card is archived at start-up
    Given rate cards for gpt-4o-mini and claude-haiku
    When the API process starts and its pricing refresher completes a pass
    Then both rate cards are stored as pricing snapshots
    And restarting the API process stores no new pricing snapshot

  Scenario: A Vidai Mock completion is priced from an archived rate card
    Given a gpt-4o-mini rate card charging 8 minor units per million cached input tokens
    And the API process has started and archived its rate cards
    And the archived snapshot's stored identifier is noted
    And a Vidai Mock server reporting 2000000 prompt tokens of which 1000000 are cached and 500000 completion tokens
    When a generation run completes a chat completion through the OpenAI-compatible adapter and records its cost
    Then the run's ledger entry costs 53 minor units
    And the ledger entry references the noted snapshot identifier

  Scenario: A discovered metered plan prices evaluator requests
    Given an evaluator serving an OpenAPI document whose info.x-sla is "./sla/plans.yaml"
    And its "metered" plan charges 0.01 USD per request with no included quota
    And an evaluator pricing binding for that plan and operation "evaluate"
    When the API process starts and its pricing refresher completes a pass
    And a generation run records one evaluator request directly, because no evaluator client exists yet
    Then the run's ledger entry costs 1 minor unit
    And the stored snapshot's source document is the served plans document byte for byte
    And the stored snapshot records plan "metered", path "/evaluations", and method "post"

  Scenario: A call captured before the first discovery is priced from the first revision
    Given a discovered "metered" plan at 0.01 USD per request
    When an evaluator request captured before the first discovery is recorded
    Then the run's ledger entry costs 1 minor unit

  Scenario: Rediscovering an unchanged plan stores nothing new
    Given a discovered "metered" plan at 0.01 USD per request
    When the pricing refresher completes another pass
    And the API process restarts and its pricing refresher completes a pass
    Then exactly one revision of the evaluator's snapshot is stored

  Scenario: A changed plan becomes a new revision without repricing earlier calls
    Given a generation run pinned to the discovered "metered" plan at 0.01 USD per request
    When the evaluator publishes 0.02 USD per request and the pricing refresher completes a pass
    Then two revisions of the evaluator's snapshot are stored
    And the pinned run still prices one request at 1 minor unit
    And an evaluator request captured before the change prices at 1 minor unit
    And a new run prices one request at 2 minor units

  Scenario: An unreachable evaluator keeps pricing from its stored revision
    Given a discovered "metered" plan at 0.01 USD per request
    When the evaluator's OpenAPI document returns HTTP 503 and the pricing refresher completes a pass
    Then the evaluator subject still resolves to the stored revision
    And a discovery warning names the evaluator and the failure category

  Scenario: A plan republished with custom pricing makes the evaluator unpriceable
    Given a discovered "metered" plan at 0.01 USD per request
    When the evaluator republishes the plan with custom pricing and the pricing refresher completes three attempts
    Then resolving the evaluator subject now fails naming the binding and custom pricing
    And an evaluator request captured before the first refused attempt still prices at 1 minor unit

  Scenario: A plan with an included quota is refused
    Given an evaluator whose "pro" plan includes 20 requests per second with overage at 0.01 USD per request
    And an evaluator pricing binding for that plan
    When the API process starts and its pricing refresher completes a pass
    Then resolving the evaluator subject fails naming plan "pro", metric "requests", and an included quota

  Scenario: An x-sla reference to another origin is refused
    Given an evaluator whose OpenAPI document points info.x-sla at a second server
    And an evaluator pricing binding that allows only the evaluator's origin
    When the API process starts and its pricing refresher completes a pass
    Then the second server receives no request
    And resolving the evaluator subject fails naming the refused origin
    And restarting with the second server's origin allowed sends it exactly one request

  Scenario: A draft 1.0 SLA4OAI document is refused
    Given an evaluator publishing an SLA4OAI 1.0.0 draft document
    And an evaluator pricing binding for that evaluator
    When the API process starts and its pricing refresher completes a pass
    Then resolving the evaluator subject fails naming the unsupported draft dialect
