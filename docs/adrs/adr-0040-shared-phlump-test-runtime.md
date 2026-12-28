# Architectural decision record (ADR) 0040: Shared Phlump test runtime

## Status

Proposed.

## Date

2026-12-28.

## Context and problem statement

Episodic needs a disposable SQL database for migration, persistence, and
process tests. Its local Node.js bridge handled fragmented messages, delayed
readers, and rollback when a client disconnected. Ghillie independently needed
reliable reconnection across event loops. Maintaining two bridges would require
both projects to verify the same protocol and process-lifetime fixes.

## Decision drivers

- Preserve the strict database selector, fixture names, and schema reset after
  committed work.
- Verify the exact runtime and its dependencies before starting a listener.
- Keep the test driver, migration policy, and execution of test bodies under
  Episodic's control.

## Options considered

Keeping the staged bridge preserves local control but duplicates wire protocol
and lifecycle maintenance. A shared, pinned Phlump revision lets both projects
run their own application tests against the same implementation. Using only an
external PostgreSQL server would require a separate service for every developer
running the ordinary persistence suite.

## Decision outcome / proposed direction

Replace the local Node.js bridge with the immutable Phlump dependency in
`pyproject.toml` and `uv.lock`. Phlump verifies the Node modules and owns each
worker's private listener. Episodic uses a fresh SQLAlchemy engine per test,
resets the public schema, and runs Alembic migrations. Recycle the listener
after 400 setups, between leases. Process tests use a separate listener.
Production persistence and deployment are unchanged.

## Migration plan

Compare the staged and shared bridges using the same wire workloads. Check
offline cache reuse, cancellation, crash recovery, and committed-write
isolation. Repeat the strict application suite, migration drift check, and live
PostgreSQL races before adopting a new revision. Record the tested revision and
any differences in the qualification evidence.

## Known risks and limitations

Clients share a PGlite session. Disable automatic named preparation in the test
engines and keep concurrency and locking checks on real PostgreSQL. A cold
cache requires npm access. A mismatched receipt must fail setup without
silently changing the backend.

## References

- [Fixture contract and qualification procedure](../testing-sqlalchemy-with-pytest-and-py-pglite.md)
- [Episodic issue 507](https://github.com/leynos/episodic/issues/507)
- [Cross-project qualification](https://github.com/leynos/ghillie/issues/273)
