# ADR-037: Async keyset adapter

## Status

Proposed. Awaiting maintainer acceptance.

## Date

2026-12-27.

## Context and problem statement

Deep offset reads discard earlier rows and still count matches. Run and job
history already have deterministic orders.

## Decision drivers

Keep async session ownership in storage and share bidirectional paging
mechanics across two repositories.

## Options considered

Simple offset selects remain preferable for small lists. Handwritten tuple
comparisons avoid a dependency but duplicate reverse traversal and boundary
logic.

## Decision outcome / proposed direction

Propose pinning `sqlakeyset==2.0.1796008381` (Unlicense) inside storage. The
30 November 2026 release follows 2.0.1787969905. PyPI declares Python >=3.9,
SQLAlchemy >=1.3.11, packaging >=20.0, python-dateutil >=2.0 and
typing-extensions >=4.7,<5. The project advertises SQLAlchemy 2 support. Its
async API accepts an AsyncSession and Select.

## Migration plan

Prove the exact release with CPython 3.14 and locked SQLAlchemy 2.0.52 before
exposing either route. Check resolution, licence inventory, async driver
results, timestamp and UUID comparisons, cancellation and transaction cleanup.
If the trial fails, retain offsets and revisit this record.

## Known risks and limitations

Metadata admits 3.14 but cannot prove driver compatibility. Recent releases
imply no support guarantee. Recheck upstream activity, constraints, generated
SQL and marker behaviour on every upgrade.

## Architectural rationale

Typed boundaries let storage replace the library without invalidating the
public contract.

## References

- [Wire contract](../episodic-tui-api-design.md#proposed-cursor-mode)
- [PyPI release](https://pypi.org/project/sqlakeyset/2.0.1796008381/)
- [Release metadata](https://pypi.org/pypi/sqlakeyset/2.0.1796008381/json)
- [Release history](https://pypi.org/project/sqlakeyset/#history)
- [Async API](https://sqlakeyset.readthedocs.io/en/latest/api.html)
