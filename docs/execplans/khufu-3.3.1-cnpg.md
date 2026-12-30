# Qualify the Episodic consumer for CloudNativePG (3.3.1)

## Purpose and constraints

Approved for implementation under the Khufu marathon. This change follows
Episodic PR 511 at `ff2463da`. Khufu roadmap 3.3.1 requires 3.2 and 2.6.4.
Design sections 6.2, 8 and 12 require the shared operator, application
credential and a distinct migration, readiness and application check. The
Episodic application must retain its database name, owner and writable object
store. Do not select an operator, generate credentials in the contract or
change the operational preview. Keep the temporary extraction fixture until
3.3.2.

## Milestones and acceptance

- [ ] M1. Check the real consumer interfaces independently. Drive the declared
  asyncpg URI through Alembic configuration, SQLAlchemy engine construction and
  psycopg probe arguments. Use a generated credential containing reserved
  delimiters and expose only a Boolean comparison. Exercise the installed Khufu
  codec separately. Verify local Helm rendering still provides both health
  probes and ephemeral space for the declared object store. Require Helm.
  Exercise drift in the codec and readiness path as negative controls.
- [ ] M2. After the approved bearer mapping, protected Khufu release, PR 505
  migration fix and live 3.2 and 2.6.4 evidence, run the installed application
  against qualified CNPG. Confirm the application database, role, migration
  head, authenticated probe, write and read-back, profile and template edits,
  stale-write rejection, history and structured brief. Repeat after credential
  rotation and verify inventory-scoped teardown. Record exact application,
  wheel, lock and image identities and redacted results.

## Procedure and recovery

Run from the checkout with CPython 3.14 and Helm available.

```sh
make fmt
make check-fmt
make typecheck
make lint
make test PYTEST_XDIST_WORKERS=1
make markdownlint
make nixie
uv run pytest -q tests/test_khufu_cnpg.py
```

A missing driver, unparseable URI, absent mount or mismatched HTTP path must
fail. Check the deployed chart inputs before adjusting the expectation. Revert
M1 independently if necessary. Preserve failed live inventory and resume only
after authenticating the target. No destructive cleanup by name.

## Decisions and evidence

Review identified that a parser-only assertion cannot prove an application
migration. M1 exercises the real engine and chart, with separate installed
producer evidence. Reserve migration acceptance for M2. Khufu PR 124 at
`237c752ca4fafb82e76ca0e4bab431803cee1e89` provides the candidate URI codec. No
hosted release is assumed.
