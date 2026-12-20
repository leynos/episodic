# Testing SQLAlchemy with pytest and py-pglite

This guide documents the database-test approach used in this repository. The
source of truth is `tests/conftest.py`; update this document whenever that
fixture stack changes.

## 1. Overview

Episodic tests SQLAlchemy against py-pglite rather than SQLite. That keeps the
test suite aligned with PostgreSQL semantics while still using an ephemeral,
in-process database.

The project depends on:

- `py-pglite[async]` in the development dependency group.
- `asyncpg` in the main dependency set.
- `pytest-asyncio` for asynchronous tests.

In this repository, tests do not normally construct their own async database
URLs or start `PGliteManager` directly. The shared fixture stack in
`tests/conftest.py` owns py-pglite startup, readiness checks, migrations, and
session creation.

## 2. Shared fixture stack

Database-backed tests should build on these fixtures, in this order:

- `_pglite_sqlalchemy_manager(work_dir)` is an internal async context manager
  that starts `SQLAlchemyAsyncPGliteManager`, waits for the engine to accept
  connections, and stops the manager during session teardown.
- `pglite_sqlalchemy_manager` is the public session-scoped manager fixture.
- `pglite_engine` yields the helper-managed SQLAlchemy `AsyncEngine`.
- `migrated_engine` resets the shared database's `public` schema and then runs
  Alembic migrations by calling
  `episodic.canonical.storage.alembic_helpers.apply_migrations(...)`.
- `session_factory` returns `async_sessionmaker[AsyncSession]` with
  `expire_on_commit=False`.
- `pglite_session` yields an `AsyncSession` created from that migrated engine.
- `canonical_api_client` builds a Falcon test client whose unit-of-work factory
  uses the shared `session_factory`.
- `pglite_node_environment` owns the session work root for py-pglite.
- `pglite_node_modules` primes py-pglite's Node dependencies once for the
  session. It starts one throwaway server in the work root, which is what makes
  py-pglite run `npm install` on the staged `package.json`, and it retries up to
  `PGLITE_START_ATTEMPTS` times, clearing a partial `node_modules` between
  attempts.
- `migrated_database_url` yields a migrated database URL for tests that drive
  the application as a separate process. It starts its own short-lived server
  per test, because those tests mutate process-global environment, and retries
  startup up to `PGLITE_START_ATTEMPTS` times before yielding the URL. That
  server is not shared with the session manager.

The Node module tree installed by `pglite_node_modules` is shared session-wide:
`migrated_database_url` symlinks it into each per-test work directory instead
of reinstalling, and only that tree is shared. `stage_pglite_server` writes the
server files into each work directory, because each server has its own socket
path, and each work directory gets its own socket directory so concurrently
running servers cannot collide. py-pglite runs `npm install` in every work
directory it is handed under a fixed 60-second timeout it does not catch, so
priming the module tree once per session limits that install, and its timeout
risk, to one attempt.

Child processes started with `migrated_database_url` must receive
`PSYCOPG_IMPL=python` in their environment. The suite sets that variable at
import time in `tests/conftest.py` because psycopg-binary segfaults against
py-pglite, and a clean child environment does not inherit it;
`tests/test_generation_run_recovery_e2e.py` is the worked example.

Because `migrated_engine` drops and recreates the `public` schema before
applying migrations, each database-backed test gets isolated schema state while
the `pglite_sqlalchemy_manager` process is session-scoped for SQLAlchemy tests.

### The pinned PGlite server

The fixtures run the server in `tests/fixtures/pglite_node`, not the one
py-pglite 0.5.3 generates. `stage_pglite_server` copies its `package.json` and
`pglite_manager.js` into the work directory before each start, and py-pglite
keeps files that are already there. The staged server differs from the
generated one in two ways:

- It reassembles protocol messages. py-pglite uses `pglite-socket` 0.0.8, which
  treats every socket read as a whole message. A bound value split across two
  reads drops the connection, so tests that sent about 16 KB failed at random.
- It rolls back after each connection, so a client that vanishes
  mid-transaction leaves nothing for the next one.

Like 0.0.8, it serves connections strictly in turn. Do not replace it with a
newer `pglite-socket`. Releases that reassemble messages either refuse a second
connection or, with `maxConnections` raised, interleave its messages with the
first one's on PGlite's only session, which breaks tests that open two sessions
at once.

`package.json` pins the PGlite version, and the CI npm cache key hashes that
file. Call `stage_pglite_server` in any new fixture that starts py-pglite.

### Preferred fixture choices

- Use `session_factory` for repository, service, and unit-of-work tests.
- Use `pglite_session` for direct ORM-style assertions.
- Use `pglite_engine` for low-level engine or connectivity checks.
- Use `canonical_api_client` for synchronous Falcon endpoint tests.
- Reach for `pglite_sqlalchemy_manager` only when a test genuinely needs the
  py-pglite manager itself.

## 3. Writing asynchronous database tests

Most asynchronous persistence tests should depend on `session_factory` and use
`SqlAlchemyUnitOfWork`:

```python
import typing as typ

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from episodic.canonical.storage import SqlAlchemyUnitOfWork


@pytest.mark.asyncio
async def test_series_profile_round_trip(
    session_factory: typ.Callable[[], AsyncSession],
) -> None:
    async with SqlAlchemyUnitOfWork(session_factory) as uow:
        await uow.series_profiles.add(profile)
        await uow.commit()

    async with SqlAlchemyUnitOfWork(session_factory) as uow:
        stored = await uow.series_profiles.get(profile.id)

    assert stored == profile
```

This is the standard pattern across repository and service tests because it
exercises the same unit-of-work boundary used by the application.

When a test needs direct session access instead of the unit of work, use
`pglite_session`:

```python
import pytest
import sqlalchemy as sa


@pytest.mark.asyncio
async def test_session_executes_sql(pglite_session) -> None:
    result = await pglite_session.execute(sa.text("SELECT 1"))
    assert result.scalar_one() == 1
```

`pglite_session` is backed by the migrated engine, so the current Alembic
schema is already present.

## 4. Writing engine-level tests

Use `pglite_engine` only for lower-level checks that need direct `AsyncEngine`
access:

```python
import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncEngine


@pytest.mark.asyncio
async def test_engine_is_live(pglite_engine: AsyncEngine) -> None:
    async with pglite_engine.connect() as connection:
        result = await connection.execute(sa.text("SELECT 1"))

    assert result.scalar_one() == 1
```

Do not re-create an engine with `create_async_engine(...)` inside ordinary
tests. The helper-managed engine from py-pglite is the supported path here.

## 5. Writing synchronous Falcon API tests

Falcon endpoint tests in this repository stay synchronous at the test boundary
and use `canonical_api_client`:

```python
def test_create_series_profile(canonical_api_client) -> None:
    response = canonical_api_client.simulate_post(
        "/series-profiles",
        json={
            "slug": "my-series",
            "title": "My Series",
            "configuration": {},
        },
    )

    assert response.status_code == 201
```

The client is already wired to `create_app(...)` with
`SqlAlchemyUnitOfWork(session_factory)`, so API tests share the same migrated
py-pglite database stack as repository tests.

## 6. Migrations and schema drift

`migrated_engine` is the fixture boundary that applies the current Alembic
migration set to the ephemeral database. Tests should therefore prefer
`migrated_engine`, `session_factory`, or `pglite_session` over `pglite_engine`
when they need the actual application schema.

The repository also enforces migration drift separately:

- `make check-migrations` runs
  `python -m episodic.canonical.storage.migration_check`.
- That command starts a separate ephemeral py-pglite instance with plain
  `PGliteManager`.
- It then creates an async SQLAlchemy engine from
  `config.get_connection_string()`, applies Alembic migrations, and compares
  the migrated schema against `Base.metadata`.

That drift check is related to the test fixtures, but it is not implemented
through `tests/conftest.py`.

## 7. Operational rules

- Node.js 18 or newer is required because py-pglite runs a WebAssembly-based
  PostgreSQL runtime.
- Step modules split out to keep files under the 400-line ceiling are registered
  in `pytest_plugins` in `tests/conftest.py`, because pytest-bdd installs step
  fixtures in the defining module. The recovery sweep steps live in
  `tests.steps.generation_run_recovery_sweep_steps` and are registered that way.
- `make test` defaults `PYTEST_XDIST_WORKERS=1` and runs plain pytest in that
  mode. Keep that default unless deliberately investigating worker-count
  behaviour; setting a value above one adds `pytest -n <n>`, and higher worker
  counts can trigger py-pglite cross-worker process termination.
- Concurrent xdist workers share one py-pglite process. Schema resets must go
  through `_schema_reset_lock` in `tests/fixtures/database.py` so one worker
  cannot drop `public` while another worker is applying migrations.
- The project-level pytest timeout is 180 seconds so function-scoped
  py-pglite startup and Alembic migration application have room to complete on
  shared hosts. Treat repeated near-timeout database tests as fixture or
  migration performance bugs, not as an invitation to raise the timeout again.
- `EPISODIC_TEST_DB=sqlite` disables the py-pglite-backed fixtures. Tests that
  depend on those fixtures will be skipped.
- If `EPISODIC_TEST_DB` requests a non-SQLite backend and py-pglite is not
  available, the fixtures raise a clear error rather than silently skipping.
- Do not add a parallel raw-`asyncpg` fixture stack or bespoke connection
  bootstrap unless py-pglite compatibility has been re-verified for the current
  dependency set.

### Real-PostgreSQL tests for multi-connection behaviour

py-pglite serves one connection at a time: a second session fails to connect
with `psycopg.errors.ConnectionTimeout` even while the first is idle. Any test
that needs two concurrent transactions therefore has to run against a real
server. `tests/canonical_storage/test_generation_run_claim_concurrency.py` is
the worked example. It runs only when `EPISODIC_TEST_POSTGRES_DSN` names a
disposable server whose base database ends in `_test`, and skips otherwise. The
DSN must select the psycopg async driver, for example
`postgresql+psycopg://user:secret@127.0.0.1:5432/episodic_test`.

The fixture in `tests/canonical_storage/_postgres_claim_race_support.py` does
not touch the base database's schema. Every fixture invocation creates its own
`<database>_w<worker>_<pid>_<nonce>` database, migrates it, and drops only that
database at teardown. The nonce makes the name unique per invocation, so two
independent pytest runs on the same server cannot select the same database, and
parallel xdist workers cannot reset each other's schema. The name is truncated
by UTF-8 bytes, not characters, so the suffix survives a multibyte base name
inside PostgreSQL's 63-byte identifier limit. Creation never drops an existing
database: a name collision fails the test rather than destroying data.

Every server-backed test and fixture goes through `require_dsn`, which skips
when the variable is unset and fails when the base database does not end in
`_test`, so the guard protects every path that creates or drops a database. The
DSN user must be allowed to create and drop databases. Because Alembic's
environment context is process-global, migrations started from one process are
serialized with an `asyncio.Lock`; separate processes still migrate in parallel
against their own databases. A test runs two invocations concurrently and
asserts each owns a distinct database that survives until its own teardown.

The claim tests poll `pg_stat_activity` for a row-lock wait. The pricing
snapshot tests in `tests/test_cost_snapshot_concurrency.py` use the same
fixture and poll `pg_blocking_pids` to confirm that one writer is waiting on
the other before committing or rolling back. For distinct snapshots, the second
call must finish while the first is still paused inside `ensure`. These tests
complement the py-pglite suite that `make test` runs by default.

To run just the live pricing snapshot cases with rootless Podman, start a
disposable server on a loopback port. The `timeout` command stops waiting if
the server does not accept connections within 60 seconds.

```sh
podman run --rm -d --name episodic-pricing-postgres \
  -p 127.0.0.1:55432:5432 -e POSTGRES_PASSWORD=episodic \
  docker.io/library/postgres:18
timeout 60 sh -c \
  'until podman exec episodic-pricing-postgres pg_isready -h 127.0.0.1; do sleep 1; done' &&
EPISODIC_TEST_POSTGRES_DSN=postgresql+psycopg://postgres:episodic@127.0.0.1:55432/episodic_test \
  uv run pytest tests/test_cost_snapshot_concurrency.py -k live_postgres
podman stop episodic-pricing-postgres
```

## 8. Maintenance guidance

When changing the database-test approach, keep these files in sync:

- `tests/conftest.py`
- `docs/developers-guide.md`
- `docs/testing-sqlalchemy-with-pytest-and-py-pglite.md`

If the fixture stack changes, update this guide to describe the new public
entry points and retire any examples that no longer match the repository.
