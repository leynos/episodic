# ADR-039: Opt-in cursor rollout

## Status

Proposed. Awaiting maintainer acceptance.

## Date

2026-12-27.

## Context and problem statement

Planning [PR #425](https://github.com/leynos/episodic/pull/425) has landed and
2.6.3 serves offset history. Existing API tests consume totals. The planned TUI
has no shipped list migration in this tree. No GitHub release was listed at
design time.

## Decision drivers

Preserve working /v1 calls and let sequential readers avoid exact counts. ADR
009 permits dropping unversioned paths before v0.1.0.

## Options considered

Replacing every list breaks count and page-number consumers. Parallel route
aliases and internal compatibility wrappers add maintenance without a known
caller.

## Decision outcome / proposed direction

Keep offset as the /v1 default indefinitely. Offer explicit cursor mode on
episode runs first and owner jobs second. Keep events, idempotency and all
other collections unchanged. Any removal requires a separate version decision.

## Migration plan

Ship tested examples with each route. Readers needing totals stay on offset.
Sequential clients opt in only on supported releases, retain tokens per query
and restart on rejection. To roll back, move readers back to offset from page
one before withdrawing support. Never reinterpret an outstanding cursor as an
offset.

## Known risks and limitations

Two public modes require regression coverage. Unknown parameters may be ignored
on older servers, so clients must verify the response shape before following
tokens.

## Architectural rationale

One route can serve both workflows without forcing new storage mechanics on
existing callers.

## References

- [Wire contract](../episodic-tui-api-design.md#proposed-cursor-mode)
