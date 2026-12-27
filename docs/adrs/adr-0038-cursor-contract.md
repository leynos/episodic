# ADR-038: Public cursor and consistency contract

## Status

Proposed. Awaiting maintainer acceptance.

## Date

2026-12-27.

## Context and problem statement

Offset positions drift when earlier rows disappear. A library bookmark alone
cannot express which user or query produced a position.

## Decision drivers

Support reverse navigation and equal creation times without leaking filter
values or counting every page.

## Options considered

Raw bookmarks couple clients to storage. Server-held snapshots permit
repeatable exports but consume resources across requests. Encryption would hide
boundary values already visible in list items at the cost of additional key
management.

## Decision outcome / proposed direction

Adopt the linked wire contract as proposed. Sign short-lived versioned
positions bound to the authorized query. Return two nullable navigation fields
and no total. Use immutable creation time and UUID in ascending order, with a
fresh read snapshot per page.

## Migration plan

Implement the shared codec and authorization checks before enabling the pilot.
Reject unsupported versions explicitly so clients can restart.

## Known risks and limitations

Signing detects edits but exposes the tuple. Expiry bounds replay while
requiring idle users to restart. Filter membership can change between reads.
Exactly-once traversal applies only to a fixed set in one direction.

## Architectural rationale

The application owns query identity. Storage can optimize reads without
deciding access or transport semantics.

## References

- [Wire contract](../episodic-tui-api-design.md#proposed-cursor-mode)
