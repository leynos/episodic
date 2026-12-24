# Architectural Decision Record (ADR-003): Celery worker scaffold

## Status

Accepted

## Context

Roadmap item `1.5.2` required Episodic to make the worker boundary real rather
than leaving Celery and RabbitMQ as design-only concepts. The platform already
had a typed Falcon composition root under `episodic/api/`, but it lacked an
equivalent worker runtime, canonical queue topology, and a safe way to add
representative tasks without leaking Celery concerns into the domain.

The design document already committed the system to:

1. RabbitMQ as the durable Celery broker,
2. workload isolation through routing keys and explicit queues, and
3. a split between high-concurrency I/O workers and prefork CPU workers.

The repository does not yet provide a stable RabbitMQ test harness for local
and Continuous Integration (CI) runs, so behavioural coverage also needed a
clear scope decision.

## Decision

The worker scaffold now follows these rules:

1. `episodic/worker/topology.py` is the single source of truth for the
   exchange, queues, workload classes, and task-route metadata. Route-table
   construction rejects malformed task names and workload values that are not
   `WorkloadClass` members.
2. `episodic/worker/runtime.py` is the Celery composition root. It reads
   environment variables, validates RabbitMQ-backed configuration, exposes
   worker launch profiles, and builds the Celery application through
   `create_celery_app(...)` and `create_celery_app_from_env()`.
3. `episodic/worker/tasks.py` holds only representative scaffold tasks and
   their typed payload and dependency seams. These tasks are intentionally
   diagnostic, not business-complete workflow implementations.
4. The canonical queue topology uses one topic exchange, `episodic.tasks`, and
   two queues:
   - `episodic.io` for I/O-bound tasks, bound with `episodic.io.#` and used by
     the `episodic.worker.io_diagnostic` route through
     `episodic.io.diagnostic`;
   - `episodic.cpu` for CPU-bound tasks, bound with `episodic.cpu.#` and used
     by the `episodic.worker.cpu_diagnostic` route through
     `episodic.cpu.diagnostic`.
5. The initial worker-profile split is:
   - I/O-bound workloads default to the `gevent` pool with high concurrency;
   - CPU-bound workloads default to the `prefork` pool with lower concurrency,
     matching the process-isolation path described in
     [`upgrade-python-to-3-14-adopt-concurrent-interpreters.md`](../execplans/upgrade-python-to-3-14-adopt-concurrent-interpreters.md)
     and issue `#66`.
   - CPU-heavy pure-Python tasks may instead use the repository's optional
     interpreter-pool seam by enabling `EPISODIC_USE_INTERPRETER_POOL=1`,
     tuning dispatch with `EPISODIC_INTERPRETER_POOL_MIN_ITEMS`, and capping
     workers with `EPISODIC_INTERPRETER_POOL_MAX_WORKERS`.
6. Behavioural coverage for this roadmap slice remains contract-level rather
   than broker-backed. Tests create the Celery app from environment
   configuration, inspect queue, exchange, exchange type, and routing-key
   metadata, and execute representative tasks in eager mode. A live RabbitMQ
   dispatch path is deferred until the repository has a stable broker fixture
   strategy.

## Rationale

This arrangement preserves the hexagonal boundaries:

- queue topology and worker boot logic stay in dedicated adapter modules;
- domain and application services do not import Celery, Kombu, or RabbitMQ
  clients;
- task bodies depend on typed payloads and injected callables rather than
  concrete adapters; and
- tests can exercise routing and execution deterministically without inventing
  later workflow behaviour.

Using eager-mode behavioural tests is an explicit trade-off. It proves the
public factory, queue contract, and task registration today, whilst avoiding a
fragile pseudo-integration test that would still not guarantee a stable broker
story across developer machines and CI runners.

## Consequences

### Positive

- Episodic now has a typed worker composition root that mirrors the Falcon
  runtime pattern.
- Queue names, routing keys, and worker pools are defined once and reused by
  runtime code, tests, and documentation.
- CPU worker defaults now explicitly distinguish between Celery `prefork`
  process fan-out and the repository's opt-in interpreter-pool path for
  selected pure-Python workloads, with the enabling knobs documented in the
  same place.
- CPU tasks running in `prefork` workers may optionally delegate inner fan-out
  to `InterpreterPoolCpuTaskExecutor`, enabled with
  `EPISODIC_USE_INTERPRETER_POOL`, dispatched with
  `EPISODIC_INTERPRETER_POOL_MIN_ITEMS`, and capped with
  `EPISODIC_INTERPRETER_POOL_MAX_WORKERS`.
- Future roadmap items can add Celery tasks by extending typed dependency seams
  rather than introducing ad hoc globals.

### Negative

- The repository now depends on Celery for the worker scaffold, even though
  the first tasks are intentionally diagnostic.
- The current behavioural tests do not prove a full RabbitMQ round-trip.
  Operators still need a later broker-backed test slice before treating the
  worker runtime as production-validated.
- The default I/O worker profile assumes `gevent` semantics from the design
  document, but the repository does not yet ship a broker-backed operational
  harness for that pool.

## Amendments

### Eventlet pool removed (2026-12-24)

The scaffold also accepted `eventlet` as an opt-in pool override. Eventlet is
deprecated and in bug-fix mode, so
[issue #400](https://github.com/leynos/episodic/issues/400) removed the option
and the dependency. Pool overrides now accept only `gevent` and `prefork`, and
any other value stops the worker at start-up. The default worker-profile split
does not change.

## References

- [docs/execplans/1-5-2-scaffold-celery-workers-with-rabbit-mq-integration.md](../execplans/1-5-2-scaffold-celery-workers-with-rabbit-mq-integration.md)
- [docs/execplans/upgrade-python-to-3-14-adopt-concurrent-interpreters.md](../execplans/upgrade-python-to-3-14-adopt-concurrent-interpreters.md)
- [docs/episodic-podcast-generation-system-design.md](../episodic-podcast-generation-system-design.md)
- [episodic/concurrent_interpreters.py](../../episodic/concurrent_interpreters.py)
- [episodic/worker/topology.py](../../episodic/worker/topology.py)
- [episodic/worker/runtime.py](../../episodic/worker/runtime.py)
- [episodic/worker/tasks.py](../../episodic/worker/tasks.py)
- [tests/test_worker_service_scaffold.py](../../tests/test_worker_service_scaffold.py)
- [tests/features/worker_service_scaffold.feature](../../tests/features/worker_service_scaffold.feature)
- [tests/steps/test_worker_service_scaffold_steps.py](../../tests/steps/test_worker_service_scaffold_steps.py)
