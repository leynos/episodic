Feature: Request correlation at the HTTP boundary

  Background:
    Given the HTTP service trusts correlation identifiers from the test ingress

  Scenario: A generated correlation identifier is echoed to the caller
    When an anonymous client requests a health endpoint
    Then the response carries a correlation header
    And the correlation header value satisfies the identifier contract

  Scenario: A trusted ingress may supply the correlation identifier
    When the ingress requests a health endpoint with correlation identifier "0195f1d2-3c4b-7a8d-9e0f-112233445566"
    Then the response correlation header equals "0195f1d2-3c4b-7a8d-9e0f-112233445566"

  Scenario: An untrusted client cannot choose the correlation identifier
    When an untrusted client requests a health endpoint with correlation identifier "0195f1d2-3c4b-7a8d-9e0f-112233445566"
    Then the response correlation header does not equal "0195f1d2-3c4b-7a8d-9e0f-112233445566"

  Scenario: A hostile identifier from a trusted ingress is rejected
    When the ingress requests a health endpoint with correlation identifier "abc method=GET path=/admin principal_id=root"
    Then the response correlation header does not contain "principal_id"
    And the correlation header value satisfies the identifier contract

  Scenario: A denied request still carries the correlation identifier
    When an unauthorized client requests a protected endpoint
    Then the response status is 401
    And the response carries a correlation header
