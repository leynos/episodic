# Khufu 1.2.1. Preserve pricing constraint validation across PostgreSQL drivers

Status: IMPLEMENTED. Both milestones and local gates passed. This revision
supersedes the approved chart proposal at
`a7b6d320393c63aeba3e178b0d80b60178b138ab`. No chart or runtime startup changes
are planned.

## Purpose and conformance basis

Follow the [user guide](../users-guide.md) section on generating a no-QA draft.
It explicitly requires a host-side Alembic upgrade over the local PostgreSQL
port forward. Preserve that procedure, the developer guide's database migration
rules and the [preview design](../local-k3d-preview-design.md). Khufu roadmap
1.2.1 and design sections 3.1 and 16 need a working application operation. Use
the [baseline procedure][baseline] to verify the consumer.

[baseline]: https://github.com/leynos/khufu/blob/e601c878779f02b8105a1d91a4d7293c8b3b1d30/docs/execplans/roadmap-1.2.1.md

## Context and orientation

The witness used Episodic `93d0a3bfbb4b83967c4b21ed84f7fd47f3debb5c`. A fresh
rootless kind preview passed both health checks but profile creation and
listing returned 500 on the uninitialized schema. The documented host upgrade
exited 255 at revision `20261010_000013`, rejecting a malformed content-hash
constraint. The caller observed asyncpg return a one-byte value for
PostgreSQL's internal catalogue character type. The validator compares the kind
with a Python string. Confirm the exact affected row before repair.

In `alembic/versions/20261010_000013_name_pricing_snapshot_constraint.py`, the
shared catalogue query feeds online validation and the offline procedural
block. The latter reads the result field by name. Both directions use the same
rename helper. The preceding revision is `20260624_000012`. The unique head at
this base is `20261123_000019`.

Reuse `tests/test_pricing_snapshot_constraint_migration.py` for the existing
PGlite checks, transaction tests and two offline syrupy snapshots. Reuse the
disposable database guard in
`tests/canonical_storage/_postgres_claim_race_support.py` for real drivers. The
checkpoint submission harness forces psycopg and cannot prove asyncpg. The
[original migration tooling plan](2-2-2-migration-tooling-with-alembic.md)
allowed 12 files and 600 net code lines. No repeated increases were found. The
nine open PRs checked on 27 December 2026 contained no overlapping fix.

## Constraints and risks

Do not change names, schema semantics, revision identifiers, migration order,
transaction ownership, production deployment, chart, image, dependencies or the
application. A later corrective revision cannot unblock databases that fail at
this earlier step. Limit the historical edit to decoding catalogue data
consistently. Existing databases beyond this revision need no replay. Never log
URLs, credentials or raw database output. No shared server, borrowed schema,
forced stamp, manual constraint edit or destructive production rollback.

## Tolerances (exception triggers)

Before integration, measure staged changes with `git diff --numstat 93d0a3b`.
After merging main, measure from the merged main commit instead, so that its
changes are not charged to this plan. Count additions minus deletions
independently. Allow 180 net code lines for the shared query, focused
integration tests and snapshot updates including 35 contingency. Allow zero
configuration changes and 45 net documentation lines for migration guidance
including 10 contingency. Exclude ExecPlans. Reassess before exceeding any
limit or if the new query does not resolve the observed rejection.

## Verification plan

Model the input as the named constraints on the resolved pricing table. Exactly
one source or target must exist and must be unique on exactly content_hash.
Source becomes target without changing the backing index or data. Target is a
no-op. Missing, ambiguous, wrong-kind and wrong-column states fail before DDL
without advancing the revision. Reversing direction exchanges the names. Trust
PostgreSQL catalogue identity and transactional DDL. Exercise the finite cases
on database engines and execute offline SQL. A solver cannot establish the
driver's actual decoding.

## Plan of work and milestones

### EP-M1. Reproduce and correct the driver mismatch

Add a focused real-server test in
`tests/integration/test_pricing_constraint_drivers.py` parameterized over
SQLAlchemy asyncpg and async psycopg. Validate the disposable server DSN before
varying only the driver. Require a dedicated database ending in `_test` on a
verified owned server. Never pass the preview application database to the test
harness. Reuse unique database creation and cleanup. Run the original migration
against each driver. Verify the actual driver, the table, expected constraint,
column list and the raw versus text kind. Capture the expected asyncpg failure
before editing the migration. Require the affected row to have the expected
name and column list, raw asyncpg kind equal to the single byte for u and text
projection equal to the string u. Removing the cast must specifically fail on
the malformed constraint diagnostic at revision 20261010_000013. A connection
error or fixture failure does not count.

Project `CAST(c.contype AS text) AS contype` in the shared query, retaining the
explicit field name for the offline record. Leave the strict string and column
comparisons intact. Exercise the real upgrade and downgrade, preserved index
identity, duplicate rejection and caller rollback. Keep the existing
invalid-state tests. Execute emitted SQL in both directions against an isolated
database, including a malformed case. Do not mix the emitted transaction
boundaries into an unrelated caller transaction. Confirm the only snapshot
difference is the named cast. Remove the cast temporarily and require the
original failure again. Restore and rerun. Document the reason for the cast
alongside the query.

### EP-M2. Prove the documented host workflow

The lead owns the live preview. Follow the pinned baseline with the original
application image and the corrected host migration. Record image and commit
identities. Verify the private context, endpoint, CA, node ID and authenticated
cluster and namespace UIDs. Require the owned PostgreSQL Service, EndpointSlice
owner, addresses, target Pod UID and StatefulSet controller UID to agree.
Reject mixed or external targets. Check an empty database before migration.
Hold the image constant to isolate the host change. This qualifies the
migration, not a rebuilt application image.

## Concrete steps

Use managed CPython 3.14. For the deliberate real-driver gate, inject the
guarded test DSN through the child process environment only. Require both
drivers to run. Missing prerequisites or skips block acceptance.

```sh
uv run --locked pytest -q tests/test_pricing_snapshot_constraint_migration.py
test -n "${EPISODIC_TEST_POSTGRES_DSN:-}"
uv run --locked pytest -q -rs -m slow tests/integration/test_pricing_constraint_drivers.py \
  --junitxml="$run/drivers.xml"
python3 - "$run/drivers.xml" <<'PYTEST'
import sys
import xml.etree.ElementTree as ET

cases = ET.parse(sys.argv[1]).findall(".//testcase")
assert all(not any(c.find(k) is not None for k in ("skipped", "failure", "error")) for c in cases)
for driver in ("asyncpg", "psycopg"):
    assert any(c.get("name") == f"test_pricing_constraint_driver[{driver}]" for c in cases)
PYTEST
uv run --locked pytest tests/test_pricing_snapshot_constraint_migration.py -k offline --snapshot-update
git diff -- tests/__snapshots__/test_pricing_snapshot_constraint_migration.ambr
make fmt
make check-fmt
make typecheck
make lint
make test
make check-migrations
make markdownlint
make nixie
git diff --check
```

Use a fresh private run directory, never a stale JUnit report. Name the
parameterized test and IDs exactly as checked above. Require the actual
connected dialect driver to equal its ID in each case.

Start the forward in its own terminal. Construct the child-only DATABASE_URL in
memory using the verified loopback port, asyncpg driver, generated credentials
and fixed episodic database. Suppress raw output and inspect only exit status
and sanitized revision evidence. Check each forward remains alive before use.
Use the lead's private `$run/migrate.py` helper to launch the following
commands from the candidate root. First run `.venv/bin/alembic upgrade head`
twice. After creating and listing the profile, run
`uv run --locked alembic upgrade head` and list the profile again. Keep the URL
out of the parent environment and arguments. Require every kubectl invocation,
including the helper's reads, to specify both the private kubeconfig and the
verified context explicitly.

```sh
kubectl --kubeconfig "$run/config" --context "kind-$cluster" -n episodic \
  port-forward --address 127.0.0.1 svc/postgres :5432
python3.14 "$run/migrate.py"
kubectl --kubeconfig "$run/config" --context "kind-$cluster" -n episodic \
  exec postgres-0 -- psql -U episodic -d episodic -Atc 'select version_num from alembic_version'
kubectl --kubeconfig "$run/config" --context "kind-$cluster" -n episodic \
  port-forward --address 127.0.0.1 svc/episodic :80
```

## Validation and acceptance

Require all gates and all three upgrades to exit zero. Verify a single version
row at head and the series_profiles relation. Use HTTPX over the loopback
forward with proxies and redirects disabled. Follow the source intake BDD
profile helper with a unique slug and idempotency key and an in-memory bearer.
Require POST 201 and GET 200 on `/v1/series-profiles` with the created ID in
the listing. Repeat the host upgrade and confirm the same ID remains. Record
sanitized evidence and verified cleanup separately from PGlite results.

## Idempotence and recovery

On failure inspect the version and constraint state after rollback. Stop on any
unexpected state. Release only test-owned databases and forwards. Recheck
identity before deleting the owned cluster and verify absence. Revert the
source patch if necessary. Do not downgrade an existing estate database.

## Progress

- [x] 27 December 2026. Confirmed the documented host path and live failure.
- [x] 27 December 2026. EP-M1. Reproduced the driver mismatch, applied the
  named cast and verified both paths with the focused suites.
- [x] Run the full repository gates and review their evidence.
- [x] 27 December 2026. EP-M2. Verified a cold upgrade, repeat runs, the
  profile operation and teardown on the owned preview.

## Surprises & discoveries

The local guide supplies the migration step outside the application image. The
initial diagnosis missed that procedure. The failure occurs after connection,
inside a catalogue guard shared by upgrade and downgrade.

## Decision log

Withdraw the chart proposal. Retain the existing deployment boundary and
normalize the catalogue representation at the shared SQL projection.

## Outcomes & retrospective

At the unmodified migration, both PostgreSQL driver tests ran. The asyncpg case
observed the expected byte value, projected string and content_hash key before
failing on the malformed constraint diagnostic. The psycopg case passed. This
control reached the precise rejection before the upgrade.

With the named text cast, the same two driver cases passed without skips. Both
preserved the unique index through upgrade, downgrade and re-upgrade. The
asyncpg case also executed the emitted offline transactions separately, checked
both revision transitions and verified that an incorrect column prevented
downgrade. The only snapshot differences were the two projections. The focused
PGlite and snapshot suite passed all 16 cases, including both snapshots and the
rollback checks. Focused Ruff and ty checks passed.

On the verified empty preview database, both direct Alembic runs exited zero.
The sole version row was `20261123_000019` and the series_profiles relation
existed. Helm succeeded with the unchanged Episodic image from `93d0a3b` (image
ID `5f07476edf87cc59d68c461389ff03194e3bbea0f09d1205e95dfa4312deef83`). The
application could write to `/tmp`. Liveness and readiness returned 200.

HTTPX used the loopback forward with `trust_env=False` and redirects disabled.
The authenticated POST returned 201. The GET returned 200 and contained the
created profile ID. The locked uv upgrade exited zero. A second GET returned
200 with the same ID.

The lead closed both forwards, dropped the disposable test database and
verified the cluster UID and database target before cluster deletion. Podman
reported the original node absent with exit 1. The cluster was absent from the
kind inventory.

### Integration with main at `66133bc6`

Main was merged on 31 December 2026 at `ef7ffb52`. Against `66133bc6`, this
plan adds 134 net Python lines, leaves the snapshot length unchanged and makes
no configuration change, so it stays within every limit.

The real-driver gate ran again on a disposable PostgreSQL 17 server. Both cases
passed. With only the cast removed, psycopg passed and asyncpg failed with the
malformed constraint diagnostic.

EP-M2 was repeated from that head on a fresh rootless kind cluster with the
unchanged `93d0a3b` image and PostgreSQL 16.16. The run passed 33 checks,
including the cluster, namespace target and Pod identities, two direct upgrades
from an empty database to `20261123_000019`, both health endpoints, profile
creation and listing, and the locked uv repeat. The owned cluster was then
deleted and its absence confirmed.

The first attempt completed both upgrades but Helm refused the chart. Main now
renders a Traefik `Middleware` when ingress is enabled (#280), and a kind
cluster has no Traefik definitions. The accepted run set the documented
`ingress.correlationMiddleware.enabled=false`. That chart change is outside
this plan and does not affect the host migration.

## Revision note

Replaced the init container proposal with a historical migration compatibility
repair after the host run identified the failing revision. Peer review added
explicit target selection, credential isolation, JUnit driver checks and a
specific red control. The revised scope is approved for implementation.

Recorded EP-M1 results for the original migration and corrected candidate.
Recorded EP-M2 with the unchanged image, actual host commands, application
operation and teardown.

The eight local gates passed. The ordinary suite reported 3,246 passed, 18
skipped, one warning and 94 passing snapshots. The skipped set includes the two
real pricing driver cases. Both ran and passed separately against the owned
PostgreSQL server, with case identities and outcomes verified. The other skips
cover separate concurrency, checkpoint and image tests. The HTTP scaffold
scenario and `make check-migrations` passed. The live application operation
above used the separately built preview image.
