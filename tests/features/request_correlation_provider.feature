Feature: Request correlation across the provider boundary

  Scenario: The provider receives the same correlation identifier as the response
    Given a Vidai Mock inference server echoes the correlation header into its draft
    And a series profile exists
    And a host presenter profile and a guest presenter profile are bound
    And an ingestion job with an attached source document
    When I create a draft-without-qa generation run for the ingested episode
    And I poll the generation run until it reaches a terminal state
    And I fetch the episode TEI as application/tei+xml
    Then the provider-observed correlation identifier equals the response header
