# Integrate request correlation across HTTP, tasks, and outbound provider calls (4.1.3)

This ExecPlan (execution plan) is a living document. The sections `Constraints`,
`Tolerances`, `Risks`, `Progress`, `Surprises & Discoveries`, `Decision Log`,
`Outcomes & Retrospective`, `Conformance Basis`, and `Verification Plan` must
be kept up to date as work proceeds.

Status: COMPLETE — all milestones EP-M0 through EP-M7 implemented and verified
on 2026-12-19. Approved for implementation on 2026-12-18; re-baselined on
2026-12-17 against `main` at `e35f94f7`, after a six-lens design review of the
first draft. See `Design review outcomes` and `Outcomes & retrospective`.

## Purpose / big picture

Today an operator who sees a failure in Episodic cannot follow one HTTP request
through the system. The Falcon HTTP service, the Celery workers, the in-process
generation-run tasks, and the outbound calls to the OpenAI-compatible inference
provider each log independently, and nothing ties those streams together. When
a generation run fails, the only way to correlate a `401` denial, a provider
timeout, and an unmapped `500` is to guess from timestamps.

After this change, every request that enters the HTTP service carries a single
**request correlation identifier**. A "request correlation identifier" is a
short opaque string, by default a UUID version 7 hex value, that identifies one
inbound HTTP request and everything that request causes to happen. It is
created by the service (or accepted from a trusted ingress), attached to the
request, echoed back to the caller in a response header, attached to every log
record the request produces, copied onto any Celery task the request publishes,
inherited by any generation run the request launches, and sent as an HTTP
header on every outbound provider call made on the request's behalf.

It is **not** the domain `correlation_id` that the orchestration layer already
uses for workflow and generation-run identifiers. The two are different things
with different lifetimes, and this plan keeps them apart by name; see D14.

Success is observable like this. Start the service, send a request, and read
the response header:

```bash
curl -i http://127.0.0.1:8080/health/live
```

```http
HTTP/1.1 200 OK
X-Correlation-ID: 019b3c9d5f7a7c1e8f0a1b2c3d4e5f60
content-type: application/json
```

Send a request that is denied, and observe that the denial still carries an
identifier on the response, so the `401` the caller saw can be matched to the
log line the service wrote:

```bash
curl -i -H 'Authorization: Bearer wrong' http://127.0.0.1:8080/v1/series-profiles
```

```http
HTTP/1.1 401 Unauthorized
X-Correlation-ID: 019b3c9d61aa7d2f9e1b2c3d4e5f6071
```

The denial log line on `main` today reads exactly this, at `WARNING`, on
standard error:

```plaintext
episodic.api.authorization [WARN] Authorization denied with unauthorized for GET /v1/series-profiles.
```

After EP-M3b it reads this:

```plaintext
episodic.api.authorization [WARN] Authorization denied with unauthorized for GET /v1/series-profiles. request_correlation_id=019b3c9d61aa7d2f9e1b2c3d4e5f6071
```

and the record carries `request_correlation_id` as a structured field in
femtologging's `key_values`, so a structured sink does not have to parse the
suffix. No call site changes to achieve this: the identifier is attached once,
inside the logging port that every log call already goes through.

A request that reaches the inference provider causes the provider to receive
the same value on the wire:

```plaintext
POST /v1/chat/completions
X-Correlation-ID: 019b3c9d5f7a7c1e8f0a1b2c3d4e5f60
```

## Design review outcomes

### Re-baseline after rebase (2026-12-17)

The branch was rebased from `5af06382` onto `main` at `e35f94f7`, across 128
commits. The plan's prose was untouched by the rebase, but its premises were
not. Every integration point was re-surveyed against the new tree and both
upstream libraries were re-probed. The material changes:

1. **All eight issues this plan raised have been fixed.**
   [episodic#286](https://github.com/leynos/episodic/issues/286) landed an
   enforced logging port (ADR 0025), so every log call in `episodic/` now goes
   through `episodic/logging.py` and the 29 bypassing call sites are gone.
   [episodic#287](https://github.com/leynos/episodic/issues/287) moved the
   authorization denial to `WARNING` through the port.
   [episodic#288](https://github.com/leynos/episodic/issues/288) made unmapped
   API errors log at `ERROR`. Upstream,
   [falcon-correlate#158](https://github.com/leynos/falcon-correlate/issues/158)
   and [#159](https://github.com/leynos/falcon-correlate/issues/159) shipped in
   `falcon-correlate` 0.2.0, and
   [femtologging#417](https://github.com/leynos/femtologging/issues/417), [#418](https://github.com/leynos/femtologging/issues/418),
   and [#419](https://github.com/leynos/femtologging/issues/419) shipped in
   `femtologging` 0.2.0b1. Each fix was re-verified by probe; see
   `Surprises & discoveries`.
2. **The dependency is still absent.** `falcon-correlate` is not in
   `pyproject.toml` on `main`. EP-M0 still has to add it, but now from PyPI at
   0.2.0, not from a Git tag.
3. **The logging design is replaced.** The first draft decorated message strings
   inside three helpers because femtologging could carry no ambient context. On
   0.2.0b1 it can. D5 now attaches the identifier as a structured field at the
   logging port's single emission choke point, and renders it as a trailing
   suffix only when present.
4. **Three milestones collapsed.** EP-M3a (splitting
   `episodic/observability.py`) is obsolete: it is now the
   `episodic/observability/` package. The logging bootstrap (old D6) is
   obsolete: `configure_logging` is already called by the API, worker, and CLI
   entry points. EP-M3a is reused for the femtologging upgrade (D13).
5. **Hecate now sees third-party imports.** `[tool.hecate]` sets
   `include_external_packages = true`, so constraint C2 is a real gate at last,
   and the new `falcon_correlate` import must be given its own group.
6. **A naming collision appeared.** The orchestration and checkpoint code emits
   JSON events with a `correlation_id` field that carries a *workflow*
   identifier. The request identifier must therefore be logged as
   `request_correlation_id` (D14).
7. **Generation runs launch through a new scheduler.** The detach point moved
   to `episodic/generation/launcher_scheduling.py:183`, still an
   `asyncio.create_task`, so a run still inherits its request's identifier.

### First-draft review (2026-08-23)

The first draft was stress-tested by a six-lens panel: structural integrity,
alternatives, scaling and observability, contracts, failure modes and
operations, and long-term viability. It falsified four premises — that
`make check-architecture` checked third-party imports, that every log call used
the helpers, that `configure_celery_correlation` wired anything, and that
`episodic/observability.py` had room to grow. All four are now moot for the
reasons above, but the findings that produced them are kept, condensed, under
`Surprises & discoveries`, because they explain the shape of several
obligations.

## Constraints

Hard invariants. Violating one of these requires escalation, not a workaround.

- **C1. `create_app` stays pure.** `episodic/api/app.py:69` must not read
  environment variables or construct infrastructure. ADR 0002
  (`docs/adrs/adr-0002-http-service-composition-root.md`) makes
  `episodic/api/runtime.py` the only module that reads configuration for the
  HTTP service. Correlation configuration arrives through `ApiDependencies`,
  already validated, so `create_app` cannot raise a configuration error.
- **C2. Only the seam imports `falcon_correlate`, and hecate enforces it.**
  `[tool.hecate]` at `pyproject.toml:1465-1468` sets
  `include_external_packages = true`, and `logging_backend` (lines 1479-1482)
  already shows the pattern for confining a third-party package to one module.
  EP-M1 adds a `request_correlation_backend` group for `falcon_correlate` that
  only the seam's group may import, and an architecture fixture proving that an
  import from anywhere else fails `make check-architecture`. Domain and
  application modules must not import the seam either; only the composition
  roots, the HTTP app factory, and the LLM outbound adapter may.
- **C3. The request identifier never enters the domain or the database.** No
  domain entity, port signature, repository contract, ORM model, or migration
  gains a request correlation field. ADR 0015
  (`docs/adrs/adr-0015-upload-and-idempotency-ports.md`) already records that
  "correlation to a specific request belongs in logs and trace context". The
  re-baseline survey confirmed that nothing under `episodic/canonical/storage/`
  stores a request identifier today.
- **C4. Untrusted callers cannot choose their identifier, and no caller can
  choose an arbitrary string.** An incoming correlation header is honoured only
  when the request arrives from a configured trusted source. The default
  trusted-source list is empty. Independently of trust, an accepted identifier
  must satisfy a hard contract at the episodic seam before it reaches a log
  record, a response header, or an outbound request. See D9.
- **C5. Secrets stay out of representations.** Any new `RuntimeConfig` field
  that could carry sensitive data uses `dc.field(repr=False)`, as the
  authorization token fields already do. Correlation settings are not secret,
  so this is expected to be a no-op, but the rule still applies.
- **C6. All gates pass at every milestone.** `make check-fmt`,
  `make typecheck`, `make lint`, and `make test` must succeed before each
  milestone is recorded as complete; documentation milestones also need
  `make markdownlint` and `make nixie`.
- **C7. No new runtime dependency beyond `falcon-correlate`, and one version
  bump.** The plan must not introduce `structlog`, `respx`, `opentelemetry-*`,
  or `uuid-utils`. Python 3.14 provides `uuid.uuid7()`, so `falcon-correlate`'s
  `uuid-utils` dependency is excluded by its own environment marker
  (`python_full_version < "3.14"`). The femtologging upgrade in D13 is a
  version change of an existing dependency, not a new one.
- **C8. No module exceeds 400 lines.** `pyproject.toml:224` sets
  `max-module-lines = 400`, and `too-many-lines` is enabled at line 408, so
  this is a blocking `make lint` failure. `episodic/logging.py` is 361 lines,
  which leaves room for D5's edit only if the formatter lives elsewhere; see
  EP-M3b.
- **C9. The logging port stays backend- and transport-agnostic.** ADR 0025
  makes `episodic/logging.py` the single logging port. It must not import the
  correlation seam, `falcon_correlate`, `falcon`, or `httpx`. Ambient request
  context reaches it through an injected provider (D5), so hecate's
  `logging_port` group keeps its current `allowed` list unchanged.

## Tolerances (exception triggers)

- **Scope.** If the change touches more than 34 files or more than 2,000 net
  lines of code and documentation, stop and escalate. The budget fell from the
  first draft's 36 files and 2,400 lines because the observability split, the
  logging bootstrap, and the 29 call-site migrations have all landed on `main`.
- **Interface.** If any port protocol in `episodic/canonical/ports.py`,
  `episodic/llm/ports.py`, `episodic/cost/ports.py`,
  `episodic/observability/_ports.py`, or `episodic/metrics_ports.py` must
  change signature, stop and escalate. The logging port's public helpers keep
  their signatures; `configure_logging` gains one keyword-only, defaulted
  parameter (D5), which is not a breaking change.
- **Dependencies.** `falcon-correlate` is the only new dependency, and
  femtologging 0.2.0b1 is the only authorized version change. If a second new
  dependency appears necessary, stop and escalate.
- **Pre-release.** If femtologging 0.2.0b1 breaks any existing test that cannot
  be fixed by a change confined to `episodic/logging.py`,
  `episodic/_logging_types.py`, and their tests within four attempts, stop,
  record the failure, and fall back to the message-decoration design described
  under D5 `Alternatives`, which works on the current pin.
- **Iterations.** If a single failing test is not green after four focused
  attempts, stop, write the findings into `Surprises & discoveries`, and
  escalate.
- **Upstream library defects.** If `falcon-correlate` or `femtologging` must be
  patched or monkey-patched to satisfy a requirement, stop and escalate; the
  correct response is an upstream issue and a revised pin, not a local shim.
- **Ambiguity.** If the operator-facing header contract admits two readings that
  produce materially different deployments, stop and present the options.
- **Deviation.** D10 is an addition beyond the roadmap's literal wording. The
  reviewer accepted it on 2026-12-18, so it is no longer an exception trigger.
  If falcon-correlate ships an equivalent helper
  ([falcon-correlate#337](https://github.com/leynos/falcon-correlate/issues/337))
  before EP-M5, use it instead of writing a local one.

## Risks

- **Risk R1: `falcon-correlate` is a single-author dependency on a
  security-relevant trust boundary.** Much reduced since the first draft.
  Version 0.2.0 is published on PyPI as a pure-Python wheel
  (`falcon_correlate-0.2.0-py3-none-any.whl`), declares `falcon<5,>=4.3.1` as
  its only unconditional dependency, and moves Celery and httpx behind `celery`
  and `httpx` extras. What remains: one author, a 0.x version, and the trust
  decision described in R2. Severity: low. Likelihood: low. Mitigation: depend
  on `falcon-correlate[celery,httpx]>=0.2.0,<0.3.0` and let `uv.lock` record
  the exact version; state the supply-chain posture in ADR 0035.

- **Risk R2: the trusted-source model does not survive the deployment
  topology.** Three compounding facts, unchanged since the first draft:
  1. `docs/infrastructure-design.md:40` puts **Traefik** in front. Falcon's
     `remote_addr` is the TCP peer, so the address seen is a Traefik **pod** IP
     drawn from the cluster pod CIDR. Pod IPs change on every rollout,
     restart, or autoscale event, and both node pools autoscale
     (`docs/infrastructure-design.md:156`). There is no stable narrow range an
     operator can configure.
  2. The only stable superset is the cluster-wide pod CIDR, which trusts
     **every pod in every namespace**. `charts/episodic/templates/` contains no
     NetworkPolicy, so any pod can reach the Service.
  3. `X-Correlation-ID` is relayed **verbatim**. Traefik does not strip or
     rewrite it, and `charts/episodic/values.yaml:91` has
     `ingress.annotations: {}` with no Traefik `Middleware` resource. The moment
     the ingress is trusted, every internet client controls the value.
  Severity: high. Likelihood: high if the feature is enabled as documented.
  Mitigation: keep the empty default; enforce the hard contract unconditionally
  (D9) so that trusting the ingress cannot yield a hostile value; ship a Traefik
  `Middleware` in the chart that removes any client-supplied header at the
  edge (EP-M7; stock Traefik Headers middleware cannot generate a per-request
  value, so the API generates one); and say in the users' guide that listing
  the pod CIDR is not a supported configuration. Granian populates
  `scope["client"]`, so Falcon's `127.0.0.1` fallback does not fire under the
  deployed server.

- **Risk R3: an `rpc://` Celery result backend disables task propagation.**
  `falcon-correlate` 0.2.0 now resolves the publishing application correctly
  and caches its backend verdict per application (verified: an `rpc://` app
  keeps the task identifier in `properties["correlation_id"]`; a
  `cache+memory://` app and an app with no backend receive the request
  identifier). That is correct behaviour — Celery's RPC backend routes results
  by that property — but it still means an operator who sets
  `EPISODIC_CELERY_RESULT_BACKEND=rpc://` turns correlation off with no signal.
  The default on `main` is no result backend at all
  (`episodic/worker/runtime.py:75`), which correlates. Severity: medium.
  Likelihood: low. Mitigation: refuse to start unless
  `EPISODIC_CELERY_ALLOW_UNCORRELATED_RPC_BACKEND=true`, so a degraded
  deployment is a recorded, reviewable choice. Assert on
  `app.backend.as_uri()`, which is what the library consults. INV-4c.

- **Risk R4: the femtologging upgrade is to a pre-release, 160 commits ahead.**
  `pyproject.toml:15` pins femtologging to Git commit `691a7396`, which is a
  strict ancestor of `v0.2.0-beta1` (GitHub compare: `ahead_by=160`,
  `behind_by=0`). Episodic uses only `get_logger`, `getLogger`, `basicConfig`,
  and `reset_manager`, all present in 0.2.0b1, so the API surface risk is
  small. Behavioural drift across 160 commits is the real risk — default output
  format, level filtering, flush timing. Two behaviours were checked and are
  unchanged: named loggers still do not inherit the root level (episodic's
  `_named_loggers` registry already compensates), and the default formatter
  still renders `logger [LEVEL] message` with `WARN` for warnings. Severity:
  medium. Likelihood: medium. Mitigation: EP-M3a performs the upgrade alone,
  before any correlation code depends on it, with the full suite and a
  characterization test of the default output format. The `Pre-release`
  tolerance defines the fallback. Moving from a Git commit to a published wheel
  also removes a Rust source build from `make build`, which is a net
  supply-chain improvement.

- **Risk R5: Celery verification is vacuous by default.**
  With `task_always_eager=True` Celery never publishes, so
  `before_task_publish` does not fire, and the task body runs in the caller's
  context, so the correlation variable is already set regardless of whether any
  integration exists. The roadmap asks for "Celery eager-mode tests", which
  invites exactly this mistake. The first draft's second vacuity — import-time
  registration — is fixed upstream: 0.2.0 registers nothing until
  `configure_celery_correlation(app)` is called (verified: zero receivers
  before, one per signal after, idempotent across apps). Severity: high.
  Likelihood: high. Mitigation: INV-4a uses a non-eager application on a
  `memory://` broker, and its negative control is simply not calling
  `configure_celery_correlation`.

- **Risk R6: Celery signals are process-global even though configuration is
  per application.** Once any application in a process is configured, an
  **unconfigured** application in the same process also has its publishes
  rewritten (verified). Severity: low. Likelihood: low — episodic builds one
  Celery application per process. Mitigation: record in ADR 0035; no code
  change.

- **Risk R7: injected `httpx` clients bypass correlation.**
  `OpenAICompatibleLLMAdapter` accepts a caller-supplied client
  (`episodic/llm/openai_api/adapter.py:159,170-171`). The fixtures inject one
  (`tests/fixtures/llm.py:231,245`), as does the no-QA slice
  (`tests/steps/no_qa_generation_slice_support.py:284-293`). Severity: medium.
  Likelihood: certain without a fix. Mitigation: D10's
  `correlate_client(client)`. The no-QA slice sets its chaos header after
  construction (line 330), so that call site can adopt it without losing chaos
  injection.

- **Risk R8: correlation identifiers are unbounded and unescaped by default.**
  Re-verified on 0.2.0: with the default `validator=None` and a trusted peer, a
  60,000-character `X-Correlation-ID` and the payload
  `abc method=GET path=/admin principal_id=root` are both accepted, stored in
  the context variable, and echoed in full. With
  `validator=default_uuid_validator` both are rejected (`rejected_invalid`) and
  a fresh identifier is generated. Because D5 renders the identifier as the
  **last** logfmt-style field, an injected pair would win in a last-wins parser
  such as Loki's `| logfmt`, and under EP-M5 the same string would cross a
  trust boundary to the inference provider. Severity: high. Likelihood: medium.
  Mitigation: D9 — the seam always supplies a validator enforcing the hard
  contract. Raised upstream as
  [falcon-correlate#335](https://github.com/leynos/falcon-correlate/issues/335).

- **Risk R9: nothing observes correlation silently failing.**
  The two most likely production failures are both silent: an ingress range
  that stopped matching after a reschedule, and an `rpc://` backend disabling
  task propagation. Severity: medium. Likelihood: high. Mitigation: D11
  forwards upstream's new `CorrelationIDSelectionEvent` to the existing
  `MetricsPort` as one bounded counter. R3's guard covers the second failure.
  Upstream logs a full traceback on every request while a recorder is failing,
  which is why D11's recorder catches its own sink failures and logs one
  bounded warning through the injected logger without the identifier, leaving
  the HTTP response unchanged; raised as
  [falcon-correlate#336](https://github.com/leynos/falcon-correlate/issues/336).

- **Risk R10: `transport=` silently disables environment proxies and TLS
  settings.** `httpx` ignores `verify`, `cert`, `proxy`, `limits`, `http1`,
  `http2`, and `trust_env` whenever a transport is supplied. The adapter today
  builds a bare `httpx.AsyncClient()` (`adapter.py:170`), which honours
  `HTTPS_PROXY`. Severity: medium. Likelihood: low today, certain the day an
  egress proxy appears. Mitigation: `build_correlated_async_client` constructs
  the inner `httpx.AsyncHTTPTransport` explicitly and forwards those settings.
  D12, INV-10. Raised upstream, with the client-retrofit gap, as
  [falcon-correlate#337](https://github.com/leynos/falcon-correlate/issues/337).

- **Risk R11: correlation ends silently at concurrency boundaries.**
  `asyncio.create_task` and `asyncio.to_thread` carry the context;
  `gevent.spawn` gives a fresh empty context; subinterpreters
  (`episodic/concurrent_interpreters.py`) cannot carry context variables; a bare
  `threading.Thread` does not inherit it (re-verified against femtologging
  0.2.0b1's `log_context`, which behaves identically). Celery's prefork pool
  copies no context, so a missed `task_postrun` leaks a stale identifier into
  the next task in that child. Severity: medium. Likelihood: medium.
  Mitigation: AXIOM-9 states the semantics; INV-4d covers the prefork leak; the
  developers' guide names the boundaries.

- **Risk R12: two meanings of `correlation_id` in one log stream.**
  The orchestration layer emits JSON events whose `correlation_id` field is a
  workflow identifier — for example
  `episodic/canonical/storage/workflow_checkpoints.py:131` logs
  `correlation_id=record.workflow_id`, and a comment at line 127 claims
  "Workflow ids are built from request correlation ids", which is not true of
  any code path today. Rendering the HTTP identifier under the same key would
  put two unrelated values under one name in a single line. Severity: medium.
  Likelihood: certain if unaddressed. Mitigation: D14 names the field
  `request_correlation_id`; EP-M3b corrects the misleading comment.

- **Risk R13: a callable formatter costs a Python call per record on the
  femtologging worker thread.** D5's suffix rendering runs in Python for every
  emitted record. Severity: low. Likelihood: unknown until measured.
  Mitigation: EP-M3b measures emit throughput before and after with `hyperfine`
  and records both. If the cost exceeds the budget stated there, switch to the
  `FormatterBuilder` alternative recorded under D5 and accept an empty
  `request_correlation_id=` on lines emitted outside a request.

## Progress

- [x] 2026-12-17 Rebased onto `main` at `e35f94f7`; all six plan commits
  replayed without conflict.
- [x] 2026-12-17 Re-baselined every integration point and re-probed
  `falcon-correlate` 0.2.0 and femtologging 0.2.0b1.
- [x] 2026-12-18 Reviewer accepted D13 (femtologging 0.2.0b1 in production)
  and D10 (`correlate_client`). Raised falcon-correlate#335, #336, and #337 for
  the upstream gaps behind D9, D11, D10, and D12.
- [x] 2026-12-18 EP-M0 Add `falcon-correlate[celery,httpx]` 0.2.0 from PyPI.
- [x] 2026-12-18 EP-M1 Correlation seam, hard contract, configuration, hecate
  group.
- [x] 2026-12-18 EP-M2 Falcon ASGI middleware ahead of authorization, plus
  selection metric.
- [x] 2026-12-18 EP-M3a Upgrade femtologging to 0.2.0b1, alone.
- [x] 2026-12-19 EP-M3b Attach the identifier at the logging port.
- [x] 2026-12-19 EP-M4 Celery publish and worker propagation, and the `rpc://`
      guard.
- [x] 2026-12-19 EP-M5 Outbound provider-call correlation.
- [x] 2026-12-19 EP-M6a Header-contract behavioural scenarios (no inference
      server).
- [x] 2026-12-19 EP-M6b Provider echo-back scenario against Vidai Mock.
- [x] 2026-12-19 EP-M7 Documentation, ADR 0035, Traefik middleware, roadmap
      tick.
- [x] 2026-12-19 Assessment repair: proxy-preserving outbound client, chart
      middleware composition and header matching, conflicting header-name
      rejection, deferred selection metric, and private responsibility-module
      split.
- [x] 2026-12-19 Follow-up assessment repair: reject secret-backed
      `API_CORRELATION_HEADER_NAME` overrides while the chart stripping
      middleware is enabled, and preserve httpx default connection-pool limits
      when no explicit limits are configured.
- [x] 2026-12-19 Formal-review repair: exception-level logging no longer passes
      `extra` to femtologging's strict `exception()` wrapper; property and
      context-reset test fixes; docstyle, tested-example, module-docstring, and
      developer-guide updates; Helm installed in CI; comprehensive formatter
      and Celery runtime tests.
- [x] 2026-12-19 Formal-review follow-up: addressed hosted Ruff findings in the
      logging and property test modules, hosted CodeScene complexity and
      duplication findings in the logging port and event tests, and the
      CodeRabbit context-chain order assertion gap.
- [x] 2026-12-20 Formal-review repair: isolated root logger handlers in the
      shared logging test helper and added direct coverage for
      `_flush_handlers_at_exit`, including root flush, error suppression, and
      single `atexit` registration at import.
- [x] 2026-12-28 Pre-merge repair: injected the correlation logger from the
      composition root, logged one bounded warning with metric name and
      exception type on metrics-sink failure while preserving the response,
      added invalid-provider and invalid-ambient-identifier tests, Helm schema
      rejection tests, and Helm CLI documentation. Rebased onto `main` at
      `314d6d2e` and restored the worker pool error message.
- [x] 2026-12-28 Gate repair after the rebase: extracted the shared
      stderr-warning fallback into `episodic/observability/_warning_fallback.py`,
      split logging dispatch and structured-event serialization out of the
      over-size `_logging_types.py`/`logging.py` modules, moved the structured
      serializer into `_logging_format.py`, and filtered request-correlation
      selection counters out of the source-intake tracing counter assertion.
- [x] 2026-12-28 Assessment repair: cleared the correlation-id context variable
      around the D11 metrics-sink failure warning so the production ambient
      provider attaches no identifier to it, restored the variable afterwards,
      added a real-sink warning assertion plus a RecordingLogger assertion with
      the provider active, and documented the D11 warning as the single exception
      to INV-3's per-request attachment rule. The context-variable approach was
      superseded later the same day by the Unit Architecture repair, which uses
      the dedicated no-context warning helper without mutating ambient state.
- [x] 2026-12-28 Unit Architecture repair: replaced the process-wide
      `_context_fields` registry with explicit `LoggerHandle` providers applied
      through `_named_loggers`; removed middleware mutation of
      `correlation_id_var` in favour of `log_warning_without_context`; exposed
      `CorrelationSettings.build_backend_config` and
      `validate_correlation_header_name`; split request selection into separate
      buffering, metric-emission, and warning-emission units with a single
      module-level per-request `ContextVar`; and replaced `TypeError`-driven
      logging retries with a capability strategy selected once per handle.
      Added regression tests for ambient preservation, header validation,
      backend-config building, handle provider lifecycle, and backend error
      propagation; removed the autouse context restoration fixture.

## Surprises & discoveries

Findings established by probing the runtime, not by reading documentation. Each
has been verified; do not re-litigate them without new evidence. Probes for the
re-baseline ran under CPython 3.14 with
`uv run --no-project --with <package>==<version> python -I`.

### Re-baseline findings (2026-12-17)

- **Observation:** `import falcon_correlate` 0.2.0 loads neither Falcon,
  Celery, nor httpx, and registers no signal handlers. **Evidence:** after the
  import, `"falcon"`, `"celery"`, and `"httpx"` are all absent from
  `sys.modules`, including after importing `falcon_correlate.celery`. Under
  `-X importtime` the package's cumulative 89 ms is almost entirely the
  standard library's `logging` module, which every episodic process has already
  imported. `before_task_publish.receivers` is empty until
  `configure_celery_correlation(app)` is called, then holds one receiver;
  configuring a second application does not add another. **Impact:** retires
  the first draft's D3 and AXIOM-8 and the import-cost half of INV-9.
  `configure_celery_correlation` is now load-bearing, which gives INV-4a an
  honest negative control.

- **Observation:** `configure_celery_correlation` now uses its argument.
  **Evidence:** it rejects a non-weak-referenceable argument
  (`configure_celery_correlation(42)` raises `TypeError`), and per-application
  `rpc://` verdicts are honoured on a real `app.send_task`: an `rpc://` app
  kept its task identifier, while `cache+memory://` and backend-less apps
  carried the request identifier. A direct `before_task_publish.send(...)`
  bypasses `send_task`'s publisher context and falls back to
  `celery.current_app`, so tests must publish through `send_task`. **Impact:**
  INV-4a and INV-4c must publish through `send_task`; the first draft's
  `app.set_current()` workaround is no longer needed.

- **Observation:** the default validator is still `None`, so hostile values
  still pass from a trusted peer, and `default_uuid_validator` rejects them.
  **Evidence:** the matrix in Risk R8, with the new
  `CorrelationIDSelectionEvent` reporting `accepted/trusted` without a
  validator and `rejected_invalid/trusted` with one. Untrusted peers always
  report `untrusted/untrusted` and get a generated identifier. **Impact:** D9
  stands. The seam composes the hard contract with `default_uuid_validator`.

- **Observation:** `falcon-correlate` 0.2.0 reports every selection through an
  optional `metrics_recorder` callback. **Evidence:**
  `CorrelationIDConfig(..., metrics_recorder=cb)` calls `cb` with a frozen
  `CorrelationIDSelectionEvent(outcome, trust, header_name)`. The outcome enum
  has five members: `missing`, `untrusted`, `accepted`, `rejected_invalid`,
  `rejected_validator_error`. Trust has `trusted`, `untrusted`, `not_evaluated`.
  `header_name` is canonicalized to `X-Correlation-ID`, `X-Request-ID`, or
  `other`. **Impact:** D11 no longer needs its own classifier; the labels are
  bounded by construction.

- **Observation:** femtologging 0.2.0b1's `log_context` reaches records, is
  backed by `contextvars`, and isolates concurrent asyncio tasks. **Evidence:**
  inside `with log_context(correlation_id="abc123")`, a callable formatter
  observes `key_values == {"correlation_id": "abc123"}`; three concurrent tasks
  interleaved across `await` points each logged only their own value;
  `asyncio.to_thread` carried the value; a bare `threading.Thread` did not.
  Level methods now accept `extra=`, merged with the context. **Impact:**
  femtologging#417 is fixed. Makes D5 possible.

- **Observation:** handler filters now work and cover child loggers;
  `StdlibHandlerAdapter` now carries the producer's context. **Evidence:**
  `StreamHandlerBuilder.with_filters([...])` accepted a
  `PythonCallbackFilterBuilder`, whose callback ran on the main thread with the
  caller's context for records from both the root and a child logger. A
  standard-library filter behind `StdlibHandlerAdapter` ran on a worker thread
  but read the producer's context variable correctly. **Logger** filters still
  do not cascade to child loggers. **Impact:** femtologging#418 is fixed and
  #419 largely fixed. A handler filter is now a viable alternative to D5's
  design, recorded there.

- **Observation:** femtologging's default formatter still omits `key_values`,
  `FormatterBuilder` renders named fields only in `%` style, and a missing
  field renders as empty. **Evidence:** `basicConfig()` output was
  `episodic.x [INFO] default fmt` with a context active.
  `FormatterBuilder().with_format("%(name)s %(message)s
  correlation_id=%(correlation_id)s")`
  rendered `correlation_id=FMT-1` inside a context and `correlation_id=`
  outside one. A `{}`-style format was emitted literally.
  `with_formatter(FormatterBuilder())` is now accepted. **Impact:** D5 uses a
  port-owned callable formatter so the suffix appears only when a value exists;
  Risk R13.

- **Observation:** episodic's logging is fully routed through the port, and
  the port already has one emission choke point. **Evidence:** `femtologging`
  is imported only at `episodic/logging.py:21-22`; hecate's `logging_backend`
  group confines it there and `tests/test_architecture_enforcement.py:220-240`
  proves the rule with a fixture. All `log_*` wrappers funnel into `_emit`
  (`episodic/logging.py`), and `log_event` is the second, JSON-message path.
  `configure_logging` (`episodic/logging.py:35-71`) calls `basicConfig` and is
  invoked by `episodic/api/runtime.py:288` (through
  `configure_structured_observability`), `episodic/worker/runtime.py:389`, and
  `episodic/cli/entrypoint.py:61`. **Impact:** D5's attach point; old D6
  retired.

- **Observation:** the authorization denial now logs at `WARNING` through the
  port, with bounded labels. **Evidence:**
  `episodic/api/authorization_observability.py:148-161` calls `log_warning` with
  `"Authorization denied with %s for %s %s."`, a decision label, an
  allow-listed method, and an allow-listed route root. **Impact:** the
  `Purpose` transcript quotes it. Nothing to change in the authorization module.

- **Observation:** generation runs detach through `asyncio.create_task` in a new
  scheduler and are never resumed after a restart. **Evidence:**
  `episodic/generation/launcher_scheduling.py:183`; the HTTP path reaches it
  from `episodic/api/resources/generation_runs_scheduling.py:68` through
  `InProcessGenerationRunLauncher.launch`
  (`episodic/generation/launcher.py:261-263`).
  `episodic/generation/run_scheduling.py:156` is a second caller. Expired
  leases are failed, not resumed
  (`episodic/canonical/storage/generation_run_lease_reclamation.py:195`).
  **Impact:** AXIOM-10's location moved; INV-11 pins it.

- **Observation:** the orchestration layer already logs a different
  `correlation_id`. **Evidence:** `grep -rn correlation_id episodic` finds it
  in thirteen modules, chiefly `episodic/orchestration/*`,
  `episodic/worker/tasks.py:86`, and `episodic/asyncio_tasks.py:35`, always as
  a workflow, run, or caller-supplied identifier. **Impact:** Risk R12 and D14.

- **Observation:** Prometheus metrics exist but are not wired in production.
  **Evidence:** `episodic/orchestration/prometheus.py` and
  `episodic/orchestration/prometheus_asgi.py` are constructed only by tests and
  by `docs/developers-guide.md`. The API composition root builds
  `StructuredLogMetrics` through `configure_structured_observability`.
  **Impact:** D11's counter goes to the `MetricsPort` in `ApiDependencies`;
  whichever sink is wired later receives it.

- **Observation:** ADRs moved to `docs/adrs/` with four-digit numbers; 0018 is
  taken. **Evidence:** `docs/adrs/adr-0001-*` through `adr-0034-*`;
  `adr-0018-explicit-versioning-and-history-strategy.md` exists. **Impact:**
  the new ADR is **0035**.

### First-draft findings still in force

- **Observation:** `except OSError, RuntimeError, TypeError, ValueError:`
  clauses are valid PEP 758 syntax in Python 3.14, not Python 2 relics.
  **Impact:** do not "fix" them.

- **Observation:** in Celery eager mode `before_task_publish` does not fire and
  `task.request.correlation_id` is `None`. **Impact:** Risk R5 and the INV-4
  split.

- **Observation:** Falcon runs `process_response` for every middleware even when
  an earlier component sets `resp.complete = True`, and wraps each in its own
  `try/except`. An end-to-end probe produced a `401` carrying the header with
  the correlation middleware registered first. **Impact:** makes the
  denial-correlation requirement satisfiable. The authorization middleware
  still sets `resp.complete = True` (`episodic/api/authorization.py:192`).

- **Observation:** `Request.remote_addr` is the ASGI scope client and cannot be
  spoofed through `X-Forwarded-For`. **Impact:** `trusted_sources` means
  "ingress or proxy source ranges". The security problem is R2, not spoofing.

- **Observation:** response splitting is blocked by Granian, not by the
  application; Falcon's `set_header` only calls `str(value)`. **Impact:** D9's
  hard contract makes it an application guarantee too.

- **Observation:** gevent greenlets get a fresh empty context; Celery's prefork
  pool copies no context at all. **Impact:** AXIOM-9, Risk R11, INV-4d.

- **Observation:** Vidai Mock templates can read request headers; the engine is
  **Tera**, not Jinja2. **Impact:** the constraints recorded in EP-M6b.

- **Observation:** `hypothesis.event()` cannot enforce class coverage, and a
  module-level counter is unsafe under `pytest-xdist`. **Impact:** INV-1 uses
  `@example` anchors.

- **Observation:** a fresh `contextvars.Context()` cannot express INV-4b's
  decisive witness; one shared `Context` driven by sequential `ctx.run` calls
  can. **Impact:** INV-4b specifies the sequence.

- **Observation:** `**client_kwargs: object` fails the typechecker with 18
  `invalid-argument-type` diagnostics. **Impact:** D12 uses explicit parameters.

- **Observation:** `AsyncCorrelationIDTransport` is not an
  `httpx.AsyncBaseTransport` at runtime, yet works by duck typing. **Impact:**
  note it in ADR 0035; recheck on every pin bump.

### First-draft findings superseded by the re-baseline

Kept for the record, so nobody re-derives them from old notes: femtologging's
`log_context` dropping fields (fixed in 0.2.0b1); `StdlibHandlerAdapter` losing
context on the worker thread (fixed); handler filters rejected (fixed); 29 of
48 log sites bypassing the helpers (fixed by #286); the denial at `DEBUG`
(fixed by #287); no logging in `errors.py` (fixed by #288); Celery imported and
signals registered at import time, and the submodule-import non-fix (fixed by
`falcon-correlate` #158); the unused `app` argument and per-publish
`current_app` lookup (fixed by #159); `episodic/observability.py` at 399 lines
(now a package); and hecate seeing no third-party imports (now enabled).

## Decision log

- **D1. Depend on `falcon-correlate[celery,httpx]>=0.2.0,<0.3.0` from PyPI.**
  Rationale: 0.2.0 is published as a wheel, makes Celery and httpx optional
  extras, and contains the fixes for both upstream issues this plan raised. A
  bounded range matches the repository's convention for `falcon` and `httpx`;
  `uv.lock` pins the exact version. Both extras are needed: EP-M4 uses the
  Celery integration and EP-M5 the httpx transport. What the library buys is
  the part that is hardest to get right: the context-variable token lifecycle,
  CIDR validation, per-application `rpc://` handling, and now bounded selection
  events. Date/Author: 2026-08-23; revised 2026-12-17 (was a Git tag pin at
  `v0.1.0`).

- **D2. Introduce `episodic/request_correlation.py` as the single seam, enforced
  by hecate.** Rationale: exactly one module imports `falcon_correlate`. The
  name says "request" to keep it distinct from the domain `correlation_id`.
  Since C2 is now a real gate, the seam is enforced rather than merely
  conventional. A `Protocol` port with an adapter was considered and rejected
  as over-engineering: behind the seam are a context variable, a header name,
  and three library entry points, and a test can simply set the variable.
  Date/Author: 2026-08-23; revised 2026-12-17.

- **D3. Use the library's context variable.**
  Rationale: the first draft accepted an 87 ms Celery import as the price of
  doing so and documented owning the variable as an escape. 0.2.0 removed the
  cost, so the question is closed: the library's Celery handlers and httpx
  transport read their own variable, and sharing it is what makes the three
  integrations agree. Date/Author: 2026-08-23; revised 2026-12-17.

- **D4. The correlation middleware is registered first, and Celery correlation
  is configured per application in the worker composition root.** Rationale:
  Falcon executes `process_request` in registration order, so registering ahead
  of `AuthorizationMiddleware` (`episodic/api/app.py:96`) guarantees the
  identifier exists before any authorization outcome is logged. Because
  `process_response` runs in reverse, the correlation middleware also echoes
  the header last. `configure_celery_correlation(app)` is now what wires
  propagation, so it goes in `create_celery_app` (`episodic/worker/runtime.py`)
  after `app.conf.update(...)` at line 301 and before task registration at line
  317. Publishing from the API process needs no extra call: the API process
  does not build a Celery application today, and if one is added it must call
  the same function. Date/Author: 2026-08-23; revised 2026-12-17.

- **D5. The logging port attaches the identifier as a structured field from an
  injected provider, and a port-owned formatter renders it only when present.**
  Rationale: ADR 0025 made the port the place where "future cross-cutting
  context is attached consistently" (the `LoggerHandle` docstring says so in as
  many words). On femtologging 0.2.0b1 that can be a real structured field
  rather than a decorated string. The design has three parts:
  1. `configure_logging` gains a keyword-only
     `context_fields: cabc.Callable[[], cabc.Mapping[str, str]] | None = None`.
     The port applies it explicitly to every registered `LoggerHandle`; each
     handle owns its provider, and a handle registered after configuration
     receives the stored provider. Composition roots pass
     `request_correlation_log_fields` from the seam. This keeps C9: the port
     never imports the seam, and hecate's `logging_port` group is unchanged.
  2. `_emit` and `log_event` call the provider on the **producer** thread and,
     when it returns a non-empty mapping, pass it as `extra=` to the backend
     call. The capture must happen here, not in a formatter, because
     formatters run on femtologging's worker thread where the request's context
     is not current.
  3. `configure_logging` builds its stream handler with a callable formatter
     that reproduces the default `"{logger} [{level}] {message}"` exactly and
     appends a space and `request_correlation_id=<id>` when, and only when,
     the record's `key_values` contains it. A characterization test pins the
     existing format first (EP-M3a), so the change is provably additive.
  Every existing call site — the authorization observer, the unmapped-error
  serializer, `_log_error_event` in
  `episodic/llm/openai_api/utils_logging.py:35-38`, the structured metrics and
  tracer sinks, `log_worker_startup`, and the unit of work — gains the field
  with no edit. Alternatives considered:
  - **`log_context` at each boundary.** Rejected: it needs a `with` block at the
    HTTP middleware, at Celery prerun and postrun (which cannot hold one), and
    nowhere else, and it duplicates state `falcon-correlate` already keeps.
  - **A `PythonCallbackFilterBuilder` handler filter.** Works on 0.2.0b1 and
    covers child loggers. Rejected for now because it requires replacing
    `basicConfig` with `ConfigBuilder` inside `configure_logging`, interacting
    with the `_named_loggers` level registry, and it is a hidden global rather
    than an explicit step in `_emit`. Reconsider if the port ever needs a
    second filter.
  - **`FormatterBuilder` with `%(request_correlation_id)s`.** Native and fast,
    but renders an empty `request_correlation_id=` on every line emitted outside
    a request. This is the fallback if Risk R13's measurement fails.
  - **Message decoration** (the first draft's design). Works on the current
    femtologging pin and is the fallback under the `Pre-release` tolerance, but
    gives sinks only a string.
  Date/Author: 2026-08-23; replaced 2026-12-17.

- **D6. Retired.** The first draft's logging bootstrap exists on `main`: see
  `Surprises & discoveries`. The composition roots' only new logging work is
  passing the provider. Date/Author: 2026-12-17.

- **D7. The identifier is never a metric label.**
  Rationale: `MetricsPort.increment_counter` takes bounded labels
  (`episodic/observability/_ports.py:19-23`), and a per-request UUID is the
  highest-cardinality value in the system. The first draft planned a reserved
  `trace_context` key in the structured metrics payloads. That is unnecessary
  now: `StructuredLogMetrics` and `StructuredLogTracer`
  (`episodic/observability/_structured.py:92,191`) emit through `log_info`, so
  their records carry `request_correlation_id` in `key_values` from D5, outside
  the label mapping. State the rule in ADR 0035. Date/Author: 2026-08-23;
  revised 2026-12-17.

- **D8. The seam owns the default header constant, pinned by a test.**
  Rationale: the upstream default lives on `CorrelationIDConfig.header_name`.
  The seam defines `DEFAULT_CORRELATION_HEADER_NAME = "X-Correlation-ID"` and a
  test asserts it equals the upstream default, so an upstream change is caught
  at the gate. Date/Author: 2026-08-23; revised 2026-12-17.

- **D9. Enforce a hard identifier contract unconditionally at the seam.**
  Rationale: Risk R8, re-verified on 0.2.0. The seam supplies the middleware
  with a validator that **always** requires `^[A-Za-z0-9_-]{1,64}$` and, when
  `API_CORRELATION_VALIDATE_INCOMING` is true (the default), additionally
  requires `default_uuid_validator`. The setting can never relax below the hard
  contract. Generated UUIDv7 hex values satisfy it by construction. If
  [falcon-correlate#335](https://github.com/leynos/falcon-correlate/issues/335)
  lands a baseline contract upstream, keep the local one: it is cheap and the
  seam should not depend on a default. Date/Author: 2026-08-23.

- **D10. The adapter correlates the client it owns, and injected clients can be
  retrofitted.** Rationale: the roadmap says "wrap *owned* `httpx.AsyncClient`
  instances", and `_owns_client` (`episodic/llm/openai_api/adapter.py:171`)
  distinguishes them. The owned client is built through
  `build_correlated_async_client`. An optional `transport` field on
  `OpenAICompatibleLLMConfig` lets a test drive the **real owned-client path**
  with `httpx.MockTransport`. `correlate_client(client)` appends a request
  event hook that sets the header when an identifier is active and no header is
  already present, so an injecting caller can opt in. 0.2.0 offers
  `async_request_with_correlation_id` for one-off calls but nothing that
  retrofits an existing client. **This is an addition beyond the roadmap's
  literal wording**, accepted by the reviewer on 2026-12-18. The gap is
  upstream: falcon-correlate's httpx integration can wrap a transport but
  cannot correlate an already constructed client, so it is raised as
  [falcon-correlate#337](https://github.com/leynos/falcon-correlate/issues/337).
  If upstream ships the helper first, delegate to it from the seam rather than
  keeping a local copy. Date/Author: 2026-08-23; revised 2026-12-17; accepted
  2026-12-18. Revised 2026-12-19 after assessment: the owned client keeps
  httpx's native `AsyncClient` transport wiring instead of receiving an
  explicit wrapped transport, so `HTTP_PROXY`, `HTTPS_PROXY`, `ALL_PROXY`, and
  `NO_PROXY` remain effective. Correlation is injected through a request event
  hook shared with `correlate_client`. Both paths accept an injected
  `identifier_provider` callable defaulting to
  `current_request_correlation_id`, keeping the ambient dependency explicit and
  tests deterministic. Header validation rejects malformed names and collisions
  with trace, transport, authentication, and provider headers such as
  `Authorization` and `Content-Type`.

- **D11. Forward upstream selection events to one bounded counter.**
  Rationale: Risk R9. The seam passes a `metrics_recorder` that maps each
  `CorrelationIDSelectionEvent` to one `metrics.increment_counter` call on the
  counter `http.request_correlation.selections`, with the labels `outcome`,
  `trust`, and `header`. The label values are closed enums plus a three-value
  canonical header name, so cardinality is at most 45. `untrusted` climbing to
  100% after a deploy is the signal that an ingress range stopped matching;
  `accepted` stuck at zero is the signal that a CIDR never matched. The
  recorder must catch its own sink failures, log one bounded warning through
  the injected logger with the metric name and exception type, and keep the
  identifier out of that warning while leaving the HTTP response unchanged.
  Upstream does isolate a raising recorder, but logs a full traceback per
  request while doing so
  ([falcon-correlate#336](https://github.com/leynos/falcon-correlate/issues/336)),
  so episodic's recorder must not rely on that path. Date/Author: 2026-08-23;
  revised 2026-12-17 (was a hand-rolled classifier); revised 2026-12-19: the
  upstream middleware invokes the recorder before it stores the selected
  identifier, so a thin ASGI wrapper buffers selection events and flushes them
  after `process_request` installs the identifier. The emitted metric log
  record therefore carries `request_correlation_id`, which the real-sink test in
  `tests/test_request_correlation_metrics.py` asserts. Selection handling is
  split into a per-request buffer, a metrics emitter, and a warning emitter,
  with one module-level per-request `ContextVar`. Because the ambient provider
  would otherwise attach the identifier to the sink-failure warning as well,
  the warning emitter uses `log_warning_without_context`, which bypasses the
  handle's provider without setting or resetting the correlation-id context
  variable; the caller's ambient identifier stays unchanged and the warning is
  the documented exception to INV-3's per-request attachment rule.

- **D12. `build_correlated_async_client` takes one configuration object and
  delegates transport and proxy selection to httpx.** Rationale: Risk R10, the
  typechecker finding, and environment proxy preservation. Date/Author:
  2026-08-23. Revised 2026-12-19: the settings moved into a frozen
  `CorrelatedClientConfig` value object so the factory takes one argument and
  clears CodeScene's Excess Arguments rule. A later assessment repair found
  that wrapping an explicit `AsyncHTTPTransport` disabled httpx's environment
  proxy mounts, so the factory now constructs a native `httpx.AsyncClient` with
  `verify`, `limits`, and `proxy` (or an explicit `transport` when a test
  supplies one) and injects the identifier through a request event hook. The
  config also carries an injectable `identifier_provider`; the factory does not
  use `AsyncCorrelationIDTransport`, and environment proxy/`NO_PROXY` behaviour
  is covered by `tests/test_request_correlation_http_proxy.py`.

- **D13. Upgrade femtologging to 0.2.0b1 from PyPI, as its own milestone.**
  Rationale: D5 needs `extra=` and `key_values`, which the current pin lacks.
  The current pin is an unreleased Git commit that builds from Rust source; the
  beta is a published release with CPython 3.14 wheels for Linux x86-64 and
  aarch64, macOS, and Windows, and is a strict superset of the pinned history.
  A pre-release in production is a real cost, but a smaller one than an
  unreleased commit. Doing it alone, before EP-M3b, means any regression is
  attributable to the upgrade rather than to correlation code. Pin exactly,
  `femtologging==0.2.0b1`, because uv does not select pre-releases from a range
  without an explicit opt-in, and revisit when 0.2.0 final ships. Accepted by
  the reviewer on 2026-12-18: episodic and femtologging are developed in
  tandem, so a femtologging defect found here is fixed upstream and re-pinned
  rather than worked around. Date/Author: 2026-12-17; accepted 2026-12-18.

- **D14. Log the request identifier as `request_correlation_id`.**
  Rationale: Risk R12. The HTTP header keeps the conventional name
  `X-Correlation-ID`, but the log field must not collide with the domain
  `correlation_id` already present in orchestration events. The seam's ambient
  read is named `current_request_correlation_id()` for the same reason.
  Date/Author: 2026-12-17.

- **D15. Refuse an `rpc://` result backend unless acknowledged.**
  Rationale: Risk R3. Upstream now handles `rpc://` correctly, which makes it a
  silent opt-out rather than a bug. Making it an explicit opt-out costs one
  boolean and one branch. Date/Author: 2026-08-23 (as part of R3); recorded
  separately 2026-12-17.

## Outcomes & retrospective

Status: COMPLETE, 2026-12-19. Every milestone EP-M0 through EP-M7 is delivered
and verified.

- **Dependency and seam (EP-M0, EP-M1):** `falcon-correlate[celery,httpx]`
  0.2.0 is pinned from PyPI. `episodic/request_correlation.py` is the public
  facade; implementation is split across private
  `episodic/_request_correlation_*` modules and only
  `episodic/_request_correlation_backend.py` imports `falcon_correlate`. Hecate
  enforces the seam and backend groups; `episodic/request_correlation_http.py`
  owns outbound client helpers. The hard identifier contract is unconditional
  and header-name validation rejects malformed or conflicting HTTP headers.
- **HTTP boundary (EP-M2):** the Falcon correlation middleware is registered
  first, ahead of authorization, so health, denial, error, and resource traffic
  all carry the identifier. Response headers echo it by default, including on
  `401` denials, and the selection counter uses bounded labels only.
- **Logging (EP-M3a, EP-M3b):** femtologging is upgraded to 0.2.0b1 from PyPI,
  and the logging port attaches ambient fields through the injected
  `context_fields` provider. Rendered records gain a trailing
  `request_correlation_id=<id>` suffix only when the field is present; the
  structured field is also present in `key_values`.
- **Celery and launcher (EP-M4, INV-11):** publish and worker context
  propagation is configured in the worker composition root, with an `rpc://`
  guard acknowledged only by `EPISODIC_CELERY_ALLOW_UNCORRELATED_RPC_BACKEND`.
  Launched generation runs inherit the launching request's identifier, verified
  by a non-vacuous context-emptying seed.
- **Outbound provider calls (EP-M5):** the OpenAI-compatible adapter builds an
  owned correlated client and can retrofit an injected client with
  `correlate_client`; the no-QA slice uses that retrofit.
- **Behavioural coverage (EP-M6a, EP-M6b):** the five header-contract scenarios
  and the live Vidai Mock echo-back scenario pass; both were seeded to fail
  before being restored.
- **Documentation and chart (EP-M7):** ADR 0035 is added and indexed; ADR 0025
  carries the amendment; the users' and developers' guides, migration guide,
  infrastructure design, system design, resources docstring, and roadmap item
  4.1.3 reflect the implementation.

**CodeScene remediation (2026-12-19).** All six files flagged by the hosted
code-health review were refactored rather than suppressed: the outbound client
settings moved into a frozen `CorrelatedClientConfig` value object so
`build_correlated_async_client` takes one argument; the worker configuration
parsers use lookup tables and small converters to lower mean cyclomatic
complexity; `RaisingMetrics` shares one failure helper; the runtime wiring test
uses a captured stub class and environment helper instead of nested closures;
the two retrofitted-client adapter tests are parameterized; and the BDD steps
share request and header-comparison helpers. Each file now scores 10.00 under
`cs review`.

**Recorded deviation.** The chart's Traefik `Middleware` removes any
client-supplied correlation header (Traefik treats an empty
`customRequestHeaders` value as removal) instead of writing a new value.
Traefik's stock Headers middleware has no per-request identifier generator, so
a static value would collapse every request onto one identifier. The API
generates a fresh UUIDv7 whenever the header is absent; an operator who
overwrites the header with a generating proxy or plugin disables the chart
middleware and configures `API_CORRELATION_TRUSTED_SOURCES`. ADR 0035 and the
users' guide state this model.

**Reconciliation.** `docs/roadmap.md` item 4.1.3 is ticked and its dependency
bullet now names the published `0.2.0` release. The two obsolete paragraphs in
`docs/episodic-podcast-generation-system-design.md` are replaced with the
implemented state. `docs/infrastructure-design.md` records the Traefik pod-IP
peer address and the absence of a NetworkPolicy restricting pod-to-Service
traffic. `docs/episodic-tui-api-design.md` makes no request-correlation claim
that requires an edit.

**Assessment repair (2026-12-19).** The ExecPlan assessment and Unit
Architecture review identified four correctness gaps and several structural
requirements; all were repaired in the follow-up candidate:

1. **Environment proxy routing.** `build_correlated_async_client` now builds a
   native `httpx.AsyncClient` (no explicit transport) and injects the
   identifier with a request event hook, preserving `HTTP_PROXY`, `HTTPS_PROXY`,
   `ALL_PROXY`, and `NO_PROXY`. `tests/test_request_correlation_client.py`
   verifies explicit settings, and
   `tests/test_request_correlation_http_proxy.py` exercises real loopback proxy
   and `NO_PROXY` routing through the owned-client path.
2. **Chart stripping middleware attachment.**
   `charts/episodic/templates/ingress.yaml` composes the chart middleware into
   any operator-supplied `traefik.ingress.kubernetes.io/router.middlewares`
   annotation without duplicating it, and `middleware.yaml` fails rendering when
   `ingress.correlationMiddleware.headerName` differs from
   `config.API_CORRELATION_HEADER_NAME` case-insensitively. New tests in
   `tests/test_helm_chart_correlation_contract.py` cover composition,
   no-duplication, disabled passthrough, mismatch failure, and case-insensitive
   match.
3. **Header collision rejection.** Header validation requires an RFC token and
   rejects `traceparent`, `tracestate`, and standard transport, authentication,
   content-negotiation, caching, and provider headers such as `Authorization`,
   `Content-Type`, `Host`, `Cookie`, and `X-Forwarded-For`. Settings, adapter
   configuration, loader, and client-construction tests cover rejection and
   accepted custom names.
4. **Selection metric log correlation.** A thin ASGI wrapper buffers
   `CorrelationIDSelectionEvent` calls until the upstream middleware installs
   the selected identifier, then flushes the bounded counter increment. The
   real femtologging assertion in `tests/test_request_correlation_metrics.py`
   proves the `metric_counter` record carries `request_correlation_id`.

The Unit Architecture findings were also addressed: `_send_once` again
documents its full `Raises` contract; outbound injection takes an injectable
`identifier_provider` (defaulting to `current_request_correlation_id`);
`request_correlation.py` has no lazy `__getattr__` and no cycle with the
outbound module; `build_correlation_middleware` returns a concrete typed
`CorrelationMiddleware` and `episodic/api/app.py` drops its `typ.cast`; and
`falcon_correlate` is imported only by the private backend adapter across the
responsibility modules. At that assessment point the logging port's process-wide
`_ContextFieldsRegistry` provider was retained as the ADR 0025 injection seam
configured at composition roots with `request_correlation_log_fields`; the
2026-12-28 Unit Architecture repair later replaced it with explicit per-handle
providers. A second local CodeScene delta pass on the repair found complexity
in header validation and duplication in the new Helm tests; those were
refactored, and `cs delta` reports no findings on the repaired working tree.

**Follow-up assessment repair (2026-12-19).** The reassessment on `82527d41`
identified two remaining defects, both repaired in the follow-up candidate.
Helm rendering now fails when `secretEnvFromKeys` maps
`API_CORRELATION_HEADER_NAME` while the ingress stripping middleware is
enabled, because explicit secret environment variables override the ConfigMap
and could desynchronize the stripped header; Helm tests cover rejection and the
disabled-middleware case. `build_correlated_async_client` now omits
`httpx.Limits` when no limits are configured so httpx's default 100-connection,
20-keepalive pool limits remain in force, and a client test compares the
default pool with a plain `httpx.AsyncClient`.

**Formal-review repair (2026-12-19).** The first formal CodeRabbit review on
`60a62fca` requested changes. Exception-level logging (`log_exception` and
`log_event("exception", ...)`) now dispatches through the backend's generic
`log("ERROR", ...)` whenever ambient fields are present, keeping
`request_correlation_id` on the record without passing `extra` to
femtologging's strict `exception()` wrapper; a backend without a generic `log`
entry point falls back to appending the fields to the message, so no
`TypeError` reaches the caller. The property test now classifies and checks
identifiers with an independent lexical predicate, and the hard-contract test
explicitly rejects `abc=def`, `abc/def`, and `abc:def`. The launched-run test
resets the context token with Python 3.14's token context manager.
Documentation removes first- and second-person wording, adds the five
`tested-example` markers, expands the four flagged module docstrings, and
updates the developers' guide with the implemented state, dependency pins,
worker configuration module, and Hecate group list. The CI and coverage
workflows install Helm from a pinned `setup-helm` action so the chart contract
tests run rather than skip. `tests/test_logging_output_format.py` and
`tests/test_logging_format_chains.py` cover every formatter branch (escapes,
cause and context chains, suppression, groups, nesting boundary, caret
underlines, frame omissions, notes, and all truncation rules),
`tests/test_logging_request_context.py` adds an end-to-end chained
`log_exception` capture, and `tests/test_worker_request_correlation.py` now
exercises a runtime-created Celery app publishing under an active identifier.
The focused repair suite passed 146 tests. Ten seeded mutations of formatter
branches (line-separator escaping, cause separator, suppressed context,
exception-group members, nesting cap, caret underline, truncation summaries,
frame omission, module prefix, and CRLF indentation) each caused the targeted
formatter tests to fail; the source was restored byte-for-byte after every
mutation.

A follow-up repair addressed the hosted Ruff and CodeScene findings raised on
`c0fd089d`. Eight Ruff findings were fixed across the logging and property test
modules. The convenience dispatch moved into `episodic/_logging_types.py` as
`_split_event_fields`, `_emit_structured_exception`, and
`_dispatch_convenience`, with the level name supplied from
`episodic/logging.py` so that `_logging_types.py` remains free of stdlib
`logging` imports. The two duplicate exception-event tests were combined into
one parametrized case table, and the affected assertions gained failure
messages or named expectations. `episodic/logging.py` is 398 lines and
`episodic/_logging_types.py` is 392 lines, both under the 400-line limit. Local
`cs check` reports 10.00 code health for the repaired `logging.py` and
`test_logging_event_context.py`. On this repair tree, `make check-fmt`,
`make markdownlint`, `make nixie`, `make lint`, `make typecheck`, and
`make test` passed (3311 passed, 11 skipped, 3 warnings, 95 snapshots).

CodeRabbit's pre-merge reconciliation then identified that the context-chain
test checked for the separator and inner exception but not their order relative
to the outer exception. The context-rendered branch now asserts the exact
rendered chain (inner traceback, context separator, outer traceback), and the
explicit-cause branch also asserts that the context exception is absent. A
temporary mutation reversing `_render_exception`'s chain and traceback order
failed the context-rendered case while the suppression and explicit-cause cases
passed; `episodic/_logging_format.py` was restored byte-for-byte (SHA-256
`18fe318012ba08546119e4159e6593a6d9bca8e57bfc7dcb2388d611d82d94d2`). On the
following commit, `make check-fmt`, `make markdownlint`, `make nixie`,
`make lint`, and `make typecheck` passed, and the focused formatter tests
passed 32 tests. A full `make test` run on the loaded host reported 3309
passed, 11 skipped, 95 snapshots, and two `pytest-timeout` fixture-setup errors
in `tests/test_env_runtime_wiring.py`; that file passed 10 tests alone in 11.57
s, so the timeouts were host contention and not a regression.

CodeRabbit's formal review of `494c03e4` then raised one minor inline finding in
`tests/logging_support.py`: `install_context_fields` stubbed `basicConfig` but
still let `configure_logging` clear the real root logger's handlers. The helper
now routes root-logger lookup to a handler-isolation stub and a regression test
confirms root handlers stay untouched while the context provider remains
active; temporary removal of that isolation failed the test. The same head's
pre-merge Testing (Overall) check required direct coverage of
`_flush_handlers_at_exit`. New tests in `tests/test_logging_configuration.py`
assert that the hook flushes the root logger, suppresses a flush failure, and
is registered exactly once with `atexit` at import through a fresh-interpreter
probe. Focused logging tests passed 84 tests, and a literal `make test` rerun on
`494c03e4` passed 3311 tests, 11 skipped, 3 warnings, and 95 snapshots in
815.56 s; the earlier fixture-setup timeouts did not recur. The final repair
tree passed `make check-fmt`, `make markdownlint`, `make nixie`, `make lint`,
`make typecheck`, and `make test` (3315 passed, 11 skipped, 3 warnings, 95
snapshots in 588.76 s).

**Pre-merge gate repair (2026-12-28).** After rebasing onto `main` at
`314d6d2e`, the new correlation-sink warning handler duplicated the
authorization observer's fixed stderr fallback; both now call
`episodic.observability._warning_fallback.write_warning_fallback`, preserving
their own fixed, credential-free markers. The rebased logging port also
exceeded the 400-line ceiling once `flush_logging` and the named-logger flush
support landed from `main`: structured-event formatting moved to
`episodic._logging_format`, compatibility dispatch helpers moved to
`episodic._logging_dispatch`, and both new private modules joined the
`logging_internals` Hecate prefix list. `episodic/logging.py` is now 385 lines,
`episodic/_logging_types.py` 217, `episodic/_logging_dispatch.py` 213, and
`episodic/_logging_format.py` 378. The source-intake tracing counter assertion
now ignores the additive `http.request_correlation.selections` counter so its
upload and idempotency assertions remain order-exact. The rebased Ruff renamed
four legacy suppression ids, so the affected tests now cite
`boolean-annotated-positional-parameter`, `builtin-parameter-shadowing`, and
`hardcoded-password-argument`; the HTTP proxy test's context manager returns
`Generator` to match the Ruff rule. Two Pylint assertions use truth tests for
empty warning-call and log-field collections. A reasoned duplication exception
covers the unrelated field-layout similarity between `_DispatchContext` and the
`EpisodeTemplate`/`SeriesProfile` domain records. The two Helm schema tests are
parameterized as `test_schema_rejects_invalid_correlation_values` after
CodeScene reported their duplicated structure.

**Assessment repair (2026-12-28).** The ExecPlan reassessment on `13cf7bb1`
found one remaining correctness defect: the D11 metrics-sink failure warning
was emitted after the middleware installed the identifier, and the production
`request_correlation_log_fields` provider therefore attached
`request_correlation_id` to the warning despite D11 requiring it to be omitted.
`_SelectionMetricsRecorder._warn_sink_failure` now clears the correlation-id
context variable through a small `_without_ambient_identifier` context manager
around the warning emission and restores it immediately afterwards, so the
warning carries no ambient field while every other request record still does.
`tests/test_request_correlation_metrics.py` now runs the warning case with
`request_correlation_log_fields` active, asserts the recording backend receives
no `extra`, and adds a real configured femtologging output test asserting the
rendered warning line has no `request_correlation_id=` suffix and does not
contain the active identifier. ADR 0035, the developers' guide, D11, and INV-3
record this as the single documented exception to per-request identifier
attachment. The same assessment noted the rebased base's five additional
PostgreSQL-tier skips above. Local gates on this repair: `make check-fmt`,
`make markdownlint`, `make nixie`, `make lint`, and `make typecheck` exited
zero; `make test` reported 3500 passed, 16 skipped, 1 warning, and 95 snapshots
passed in 700.84 s.

**Unit Architecture repair (2026-12-28).** The pre-merge Unit Architecture
finding on `23ff40d0` required six changes, all implemented in this candidate:

1. Removed `_without_ambient_identifier` and the middleware's mutation of
   `correlation_id_var`. Added public `log_warning_without_context`, which
   omits the handle's provider without changing ambient context, and wired the
   D11 warning emitter to it.
2. Added `CorrelationSettings.build_backend_config(metrics_recorder=...)` and
   changed the middleware to use it; `_backend_config` remains private.
3. Replaced the `_validate_header_name` re-export with public
   `validate_correlation_header_name` and updated all callers.
4. Split selection handling into `_SelectionBuffer`, `_SelectionMetricsEmitter`,
   `_SinkWarningEmitter`, and `_SelectionRecorder`, with one module-level
   `_PENDING_SELECTIONS` `ContextVar`.
5. Removed the process-wide `_context_fields` singleton and the autouse test
   restoration fixture. `LoggerHandle` owns its ambient provider explicitly, and
   `_NamedLoggerRegistry` tracks handles and applies configuration to them.
6. Removed the `TypeError`-driven retry from `_logging_dispatch.py`. A
   `LoggerHandle` inspects backend signatures once at construction and selects
   its call strategy; backend errors surface unchanged.

Regression coverage added: D11 warning omission and ambient preservation,
source guard that the middleware does not reference `correlation_id_var`,
public header validator normalization/rejection, public backend-config
construction, explicit handle provider lifecycle, and backend error
propagation. Focused logging/correlation tests passed (166 tests, 4 snapshots)
before docs edits.

Local gates on this repair candidate (2026-12-28, working tree on top of
`23ff40d0`): `make check-fmt`, `make markdownlint`, `make nixie`, `make lint`,
and `make typecheck` exited zero; the final full `make test` run reported 3507
passed, 16 skipped, 1 warning, and 95 snapshots passed in 788.19 s.

**CodeScene follow-up (2026-12-28).** The hosted CodeScene run on `7c5d562e`
reported `Overall Code Complexity` in
`episodic/_request_correlation_settings.py` and `Complex Method` in
`_BackendStrategy.emit_convenience` (`episodic/_logging_dispatch.py`).
`_normalize_trusted_sources` and `_build_backend_config` were extracted from
`CorrelationSettings.__post_init__`; `emit_convenience` now delegates keyword
construction and target/fallback selection to small helpers. Local `cs check`
reports 10.00 for both files. Skylos entry points record the helpers reached
through the dataclass hook and the strategy object. Gates on this candidate:
`make check-fmt`, `make typecheck`, `make lint` (including Skylos, duplication,
Hecate, Ruff, Pylint, and ambrleaks), and full `make test` (3507 passed, 16
skipped, 1 warning, 95 snapshots in 585.12 s) exited zero.

**Logger-handle retention repair (2026-12-28).** CodeRabbit's review of
`7cb6cff5` found that `_NamedLoggerRegistry.handles` strongly retained every
handle created by `get_logger`, so repeated `build_task_creator` calls retained
a handle each time. The registry now keeps handles in a `weakref.WeakSet` and
reconfiguration still reaches live handles. `tests/test_logging_registry.py`
adds `test_unreferenced_logger_handles_are_reclaimed`, which performs repeated
logger lookups and asserts the handles are collected and the registry empties.
The developers' guide records the weak tracking contract, and follow-up tests
cover duplicate weak registration, live-handle reconfiguration, and registry
equality. Local gates on the final candidate: `make check-fmt`,
`make markdownlint`, `make nixie`, `make typecheck`, `make lint`, and full
`make test` (3511 passed, 16 skipped, 1 warning, 95 snapshots in 736.33 s)
exited zero.

**Validation-branch mutation evidence (2026-12-28).** Re-run on the current
repair candidate and reverted byte-for-byte after each probe:

- Baseline selected tests: 44 passed in 2.14 s.
- Removing `_contract_identifier`'s validation branch in
  `episodic/request_correlation_http.py` made
  `tests/test_request_correlation_client.py` fail 12 tests with 14 passed.
- Removing `current_request_correlation_id`'s type/pattern guard in
  `episodic/_request_correlation_logging.py` made
  `tests/test_request_correlation_logging.py` fail 6 tests with 2 passed.
- Removing the `enabled` boolean type and `headerName` `minLength` constraints
  from `charts/episodic/values.schema.json` made
  `tests/test_helm_chart_correlation_contract.py` fail 10 tests.

Original file hashes were verified after restoration (`056611d2` for the HTTP
module, `87876013` for the logging module, and `df52ca7e` for the schema).

**Non-vacuity evidence (2026-12-19).** Both previously unrecorded seeds were
run against temporary local mutations and reverted before committing:

- **INV-3 formatter-thread seed.** Moving the ambient-provider read from
  `episodic.logging._emit` into `format_record` (with `extra` disabled) made
  `tests/test_api_request_correlation.py::test_denial_log_carries_identifier`
  and `tests/test_request_correlation_metrics.py` fail because the formatter
  thread had no active identifier and the real rendered lines lacked their
  `request_correlation_id=` suffix. Two tests failed; source files were
  restored byte-for-byte.
- **INV-5 owned-client seed.** Replacing the adapter's owned-client
  construction with an uncorrelated
  `httpx.AsyncClient(transport=config.transport)` (the transport retains the
  test mock instead of touching the network) made
  `tests/test_llm_openai_adapter_correlation.py` fail 2 tests with missing
  `x-correlation-id` / `x-request-id` headers; the other 14 passed. The file
  was restored byte-for-byte.

**Accepted verification and scope deviations (2026-12-19, updated
2026-12-28).** Before the rebase, the full suite's 11 skips were pre-existing
environment gates: ten required `EPISODIC_TEST_POSTGRES_DSN` against a real
PostgreSQL server (seven generation-run claim concurrency tests and three
checkpoint-submission integration tests), and one required
`EPISODIC_RUN_DOCKER_TESTS=1` plus a working Docker executable and daemon.
After the rebase onto `main` at `314d6d2e`, the full suite reports 16 skips:
the same ten, the Docker smoke test, and five additional PostgreSQL-tier cases
already present in the rebased base (two
`tests/canonical_storage/test_source_intake_transition_properties.py`
properties and three `tests/test_cost_snapshot_concurrency.py` live-PostgreSQL
writers), all gated on the same unset `EPISODIC_TEST_POSTGRES_DSN`. This host
has neither a PostgreSQL server/client nor a Docker executable/daemon (it
provides rootless Podman), so those opt-in tiers cannot run here; they match
the baseline `main` suite and are accepted as an environment deviation with the
remaining unit and integration coverage passing. The scope tolerance (34 files
/ 2,000 net lines) was exceeded: the accepted candidate `8cb4f39d` touched 73
files and 8,214 changed lines across the whole EP-M0–EP-M7 plan (production,
tests, chart, and documentation), and this repair adds the private modules and
new test files. The disposition is to retain the whole-plan delivery because
splitting it would leave the approved roadmap item incomplete; no unrelated
feature work was folded in.

**Remaining non-blocking items.** `femtologging` remains pinned to the
`0.2.0b1` pre-release until `0.2.0` final ships. Upstream issues
`falcon-correlate#335`, `#336`, and `#337` remain open. The identifier is not
persisted on generation runs or included in the API error envelope, and
WebSocket connections carry no identifier; these limits are recorded in ADR
0035. The full local test gate on the repaired tree reported 3268 passed and 11
skipped; the skips are environment-gated PostgreSQL and Docker smoke checks.

## Context and orientation

This section orients contributors who are new to the repository. Line numbers
are as of `main` at `e35f94f7`.

Episodic is a podcast-generation system written in Python 3.14 and managed with
`uv`. It follows hexagonal architecture: a pure domain, ports declared as
`typing.Protocol` classes, and adapters that implement those ports. `hecate`
enforces import boundaries, including third-party ones, from the groups in
`[tool.hecate]` at `pyproject.toml:1465` onward. Groups match on the **first**
matching prefix, so a broad prefix placed early silently voids later groups
while the check still passes; order new groups carefully.

Relevant components:

- **The HTTP service.** `episodic/api/app.py:69` defines
  `create_app(dependencies, *, authorization_observer=None)`, a pure factory.
  Middleware is registered at lines 96-110: `AuthorizationMiddleware` first,
  then `_GenerationRouteMetricsMiddleware`, then `_ShutdownHooksMiddleware`
  when shutdown hooks exist. Routes are registered in `episodic/api/routes.py`,
  including the generation-run endpoints at lines 179-227. Health routes are
  outside `/v1/` and are not authorized.
- **The composition root.** `Dockerfile:46` runs
  `granian episodic.api.runtime:create_app_from_env --interface asgi --factory`.
  `create_app_from_env` (`episodic/api/runtime.py:286-350`) configures logging
  and structured observability at line 288, loads `RuntimeConfig` at line 292,
  and builds `ApiDependencies` at line 332. `_build_llm_port` is at lines
  100-123.
- **Configuration.** `episodic/api/runtime_config.py:33-96` defines the frozen
  `RuntimeConfig`; `_load_runtime_config(environ=None)` is at lines 295-330.
  Variables are mostly unprefixed (`DATABASE_URL`, `OPENAI_*`); the
  authorization pair uses `API_` (lines 205 and 211). New correlation variables
  use `API_CORRELATION_*`, matching the authorization precedent for HTTP-only
  settings.
- **Dependencies bag.** `episodic/api/dependencies.py:120-162` defines
  `ApiDependencies`, `frozen=True, slots=True`, with two required fields
  followed by fifteen defaulted ones ending in `unmapped_error_emitter`. Its
  `__post_init__` is at line 79.
- **Authorization.** `episodic/api/authorization.py` guards `/v1/` paths,
  writes denial envelopes, and sets `resp.complete = True` (line 192). Outcomes
  are logged by `AuthorizationObserver` in
  `episodic/api/authorization_observability.py:148-192` through `log_warning`.
- **Errors.** `episodic/api/errors.py:111-134` logs unmapped errors once at
  `ERROR` through `log_error`, then returns a `500`.
- **Logging.** `episodic/logging.py` (361 lines) is the port:
  `configure_logging` (35-71), `LoggerHandle` (76), `get_logger` (103),
  `_emit`, the `log_*` wrappers (220-260), `format_log_event` (280), and
  `log_event` (308). Private protocols live in `episodic/_logging_types.py`.
  See ADR 0025 and `docs/developers-guide.md:3907` onward.
- **Observability.** `episodic/observability/` is a package: ports in
  `_ports.py`, structured log sinks in `_structured.py`. `MetricsPort` is at
  `_ports.py:16`.
- **The workers.** `episodic/worker/runtime.py` holds `WorkerRuntimeConfig`
  (53-95), whose `result_backend` defaults to `None`; `load_runtime_config`
  (198), which wraps construction in `except ValueError` and re-raises as
  "RabbitMQ-backed worker configuration is invalid." (237-238);
  `create_celery_app` (267-318); and `create_celery_app_from_env` (369), which
  configures logging at line 389.
- **Generation runs.** `episodic/generation/launcher_scheduling.py:179-194`,
  `GenerationRunScheduler.launch`, detaches each run with `asyncio.create_task`
  at line 183. Runs execute in-process, not on Celery.
- **The inference adapter.** `episodic/llm/openai_api/adapter.py` defines
  `OpenAICompatibleLLMConfig` (69-118) and `OpenAICompatibleLLMAdapter`, which
  takes `client: httpx.AsyncClient | None = None` (line 159) and builds a bare
  `httpx.AsyncClient()` when none is given (170-171). Config validation is
  `_llm_config_checks` in `episodic/llm/openai_api/utils_config.py:131-166`.

The library being integrated, `falcon-correlate` 0.2.0, exports from
`falcon_correlate/__init__.py`:

- `CorrelationIDMiddlewareASGI(*, config=None, correlation_id_context_var=...)`.
  `process_request` selects a trusted and valid incoming value or generates
  one, and sets `req.context.correlation_id` and `correlation_id_var`.
  `process_response` echoes and resets.
- `CorrelationIDConfig`, a frozen dataclass with fields `header_name`
  (default `"X-Correlation-ID"`), `trusted_sources` (default empty),
  `generator` (default `default_uuid7_generator`), `validator` (default `None`),
  `echo_header_in_response` (default `True`), and the keyword-only
  `metrics_recorder` (default `None`).
- `CorrelationIDSelectionEvent`, `IncomingIDOutcome`, `SourceTrust`,
  `MetricsRecorder`.
- `correlation_id_var`, `default_uuid7_generator`, `default_uuid_validator`.
- `configure_celery_correlation(app)`, `setup_correlation_id_in_worker`,
  `clear_correlation_id_in_worker`, `propagate_correlation_id_to_celery`.
- `AsyncCorrelationIDTransport(wrapped_transport, header_name)` and
  `async_request_with_correlation_id`.

Do **not** use `ContextualLogFilter`, `ContextualLogFormatter`, or
`RECOMMENDED_LOG_FORMAT`: they target the standard-library logging stack, and
episodic logs through femtologging behind its own port.

Relevant reading, in priority order: `docs/roadmap.md:698-717`;
`docs/episodic-podcast-generation-system-design.md:2316-2322` and `2378`
onward; ADR 0002, ADR 0003, ADR 0014, ADR 0015, ADR 0017, and ADR 0025 in
`docs/adrs/`; `docs/infrastructure-design.md` for the Traefik topology behind
Risk R2; `docs/developers-guide.md` for `## Linting` (line 276), the Vidai Mock
pin (634), `## Celery worker runtime` (956), and `## Logging` (3907);
`docs/testing-async-falcon-endpoints.md`; and
`docs/documentation-style-guide.md` for the ADR template.

Relevant skills: `hexagonal-architecture`; `python-router`, then
`python-errors-and-logging`; `python-testing` and `hypothesis`; `leta` for
navigation; `vidai-mock` for the behavioural inference double; `skylos` for
dead-code findings on test-only parameters.

## Conformance basis

- Roadmap: `docs/roadmap.md`, item 4.1.3 at lines 698-717, as of `e35f94f7`.
  **RM-4.1.3**, with sub-requirements in roadmap order: **a.** dependency;
  **b.** middleware before authorization; **c.** runtime configuration; **d.**
  Celery propagation; **e.** outbound `httpx` wrapping; **f.** Falcon,
  Celery-eager, and `MockTransport` tests; **g.** users' and developers' guide
  documentation.
- Design: `docs/episodic-podcast-generation-system-design.md:2316-2322` and the
  paragraph beginning at line 2378, **DD-CORR**.
- ADRs constraining the approach: **ADR 0002** (composition root),
  **ADR 0003** (Celery worker scaffold), **ADR 0014** (hexagonal enforcement),
  **ADR 0015** (correlation belongs in logs), **ADR 0017** (no-QA run
  execution), **ADR 0025** (central logging port).
- New ADR at EP-M7: **ADR 0035**,
  `docs/adrs/adr-0035-request-correlation-propagation.md`.
- No Terms of Reference document exists; the roadmap item and the design
  paragraphs are the governing statements.

Trace links:

```plaintext
RM-4.1.3.a -> EP-M0  -> tests::test_request_correlation_settings::test_default_header_matches_upstream
RM-4.1.3.c -> EP-M1  -> tests::test_runtime_configuration::test_correlation_settings_from_environment
RM-4.1.3.b -> EP-M2  -> tests::test_api_request_correlation::test_denied_request_echoes_header
RM-4.1.3.b -> EP-M3b -> tests::test_api_request_correlation::test_denial_log_carries_identifier
RM-4.1.3.d -> EP-M4  -> tests::test_worker_request_correlation::test_publish_writes_active_identifier
RM-4.1.3.e -> EP-M5  -> tests::test_llm_openai_adapter_correlation::test_owned_client_sends_header
RM-4.1.3.f -> EP-M6a -> tests/features/request_correlation.feature
RM-4.1.3.f -> EP-M6b -> tests/features/request_correlation_provider.feature
RM-4.1.3.g -> EP-M7  -> docs/users-guide.md, docs/developers-guide.md, ADR 0035
```

## Verification plan

### Axioms

Treated as given. Do not verify third-party internals; do verify episodic-owned
logic against the real interface.

- **AXIOM-1.** `CorrelationIDMiddlewareASGI` selects a trusted and valid
  incoming identifier or generates one, sets `req.context.correlation_id` and
  `correlation_id_var`, echoes and resets in `process_response`, and reports one
  `CorrelationIDSelectionEvent` per request to `metrics_recorder`.
- **AXIOM-2.** Falcon executes `process_request` in registration order and
  `process_response` in reverse, runs every registered `process_response` even
  when an earlier component sets `resp.complete = True`, and wraps each in its
  own `try/except`.
- **AXIOM-3.** `Request.remote_addr` is the ASGI scope `client` address,
  falling back to `'127.0.0.1'` when the scope omits it. Granian populates it;
  `httpx.ASGITransport` sets it from its `client=` argument.
- **AXIOM-4.** Celery fires `before_task_publish` only on a real publish, and
  fires `task_prerun` and `task_postrun` around every execution including eager
  execution.
- **AXIOM-5.** After `configure_celery_correlation(app)`, a publish through
  `app.send_task` writes the active identifier to
  `properties["correlation_id"]` unless `app.backend.as_uri()` begins with
  `rpc://`. Signals are process-global.
- **AXIOM-6.** `httpx.AsyncClient(transport=...)` routes every request through
  the supplied transport; `httpx.MockTransport` observes the fully built
  request; and httpx discards `verify`, `cert`, `proxy`, `limits`, `http1`,
  `http2`, and `trust_env` whenever a transport is supplied.
- **AXIOM-7.** Python 3.14 provides `uuid.uuid7()`.
- **AXIOM-8.** `import falcon_correlate` imports no third-party package other
  than what `falcon_correlate` itself contains, and registers no signal
  handlers.
- **AXIOM-9.** A gevent greenlet receives a fresh empty context; Celery's
  prefork pool copies no context; subinterpreters carry no context variables;
  `asyncio.create_task` and `asyncio.to_thread` copy the current context.
- **AXIOM-10.** femtologging 0.2.0b1 merges `extra=` into a record's
  `key_values`, hands a callable formatter the record including `key_values`,
  and runs formatters on its worker thread.

### Obligations

**INV-1 — Response and request context agree; untrusted callers cannot choose
the identifier; and no identifier violates the hard contract.**

- Obligation: for every request, `req.context.correlation_id` matches
  `^[A-Za-z0-9_-]{1,64}$`; when echoing is enabled the response carries exactly
  one header of the configured name whose value equals it; and that value
  equals a caller-supplied header value **only if** `remote_addr` falls inside
  a configured trusted source *and* the value satisfies the hard contract
  *and*, when `validate_incoming_ids` is set, the UUID-shape check.
- Method: property test with Hypothesis, plus parameterized boundary tests.
- Domain: header values drawn from valid UUIDs (hyphenated, hex-only, mixed
  case), malformed strings, empty and whitespace-only strings, strings of 65
  and 60,000 characters, strings containing CR, LF, tab, space, `=`, and
  non-ASCII; remote addresses inside and outside the configured ranges;
  configurations varying `validate_incoming_ids` and `echo_response_header`.
- Artefact: `tests/test_api_request_correlation_properties.py`, driving
  `create_app(deps)` through
  `httpx.ASGITransport(app=..., client=(addr, port))` as
  `tests/fixtures/api.py:84-107` does, so the remote address is controlled.
- Evidence: `uv run pytest tests/test_api_request_correlation_properties.py`.
- Non-vacuity: pin one representative of each class (`accepted`, `untrusted`,
  `rejected_invalid`, `missing`) with `@example`, classify inside the body, and
  assert the class-specific postcondition. Set
  `@settings(max_examples=100, deadline=None)`. The `accepted` anchor must use
  a real CIDR so a fail-closed trust regression breaks it. The negative control
  is `trusted_sources=("0.0.0.0/0",)`: the `untrusted` assertion must then fail.

**INV-2 — The identifier survives authorization denial.**

- Obligation: a request that `AuthorizationMiddleware` rejects with `401`, or
  answers with `503` because the authorization port raised, still carries the
  correlation header.
- Method: parameterized test over the three outcomes.
- Artefact: `tests/test_api_request_correlation.py`.
- Evidence: `uv run pytest tests/test_api_request_correlation.py -k denial`.
- Non-vacuity: the same test asserts the header is *absent* when
  `echo_response_header` is false. Registering the correlation middleware after
  `AuthorizationMiddleware` is the seeded fault that must break INV-3's
  integration assertion.

**INV-3 — Log records carry the active identifier as a structured field, and
the rendered line shows it only when present.**

- Obligation: (a) when the injected provider returns
  `{"request_correlation_id": cid}`, every record emitted through `log_debug`,
  `log_info`, `log_warning`, `log_error`, `log_exception`, and `log_event`
  carries that pair in `key_values`; when it returns an empty mapping, or none
  is configured, no `extra` is passed and records are unchanged. (b) The
  port-owned formatter renders exactly the pre-upgrade default line, plus a
  space and `request_correlation_id=<id>` if and only if the field is present.
  (c) The real authorization denial record, emitted inside a request, carries
  the same value the response header carries. (d) The single exception required
  by D11 is the metrics-sink failure warning, which must omit the identifier:
  the warning emitter uses `log_warning_without_context`, which omits the
  handle's provider without setting or resetting the correlation-id context
  variable, so the caller's ambient value is unchanged while every other
  request record keeps the identifier.
- Method: parameterized unit tests against a recording backend; a formatter
  unit test over constructed record mappings; one integration test capturing
  real output.
- Domain: all six emitters; provider absent, empty, and present; templates with
  and without `%s` arguments; `log_event` with and without fields, including a
  domain `correlation_id` field that must remain inside the JSON message and
  never be renamed.
- Artefact: `tests/test_logging.py`, a new
  `tests/test_logging_request_context.py` if `tests/test_logging.py` would pass
  400 lines, and
  `tests/test_api_request_correlation.py::test_denial_log_carries_identifier`.
- Evidence:
  `uv run pytest tests/test_logging.py tests/test_logging_request_context.py`.
- Non-vacuity: the provider-absent case is the witness that attachment is
  conditional. The integration test must capture **real** femtologging output —
  install a capturing callable formatter through `configure_logging` with
  `force=True` — not a fake logger, because a fake is always wired and proves
  nothing about the backend. Seeded fault: move the provider call from `_emit`
  into the formatter; the integration test must then fail, because the
  formatter runs on the worker thread (AXIOM-10).

**INV-4 — Celery propagation.**

- **INV-4a — publish writes the active identifier.**
  Obligation: on a configured, non-eager application with a `memory://` broker
  and no result backend, `app.send_task(...)` with an identifier active sets
  `properties["correlation_id"]` to it; with none active, Celery's task
  identifier remains. Artefact: `tests/test_worker_request_correlation.py`.
  Evidence: `uv run pytest tests/test_worker_request_correlation.py -k publish`.
  Non-vacuity: an application on which `configure_celery_correlation` was not
  called, in a process where no application was configured, must keep the task
  identifier. Run that case in a subprocess, because signals are process-global
  (Risk R6) and any earlier test that configured an application would otherwise
  mask it. Connect the observing receiver **after** configuring, or it runs
  first and sees the pre-overwrite properties.

- **INV-4b — the worker restores the identifier from the message.**
  Obligation: given a task request carrying `correlation_id`, the worker-side
  handler makes that value visible for the task and restores the previous value
  afterwards. Method: parameterized unit test driven through one shared
  `contextvars.Context`. Domain: message identifier present, absent, and
  non-string; an ambient identifier set to a different value first. Artefact:
  `tests/test_worker_request_correlation.py`. Non-vacuity: drive one `Context`
  in sequence:

  ```python
  ctx = contextvars.Context()
  ctx.run(lambda: correlation_id_var.set("AMBIENT"))
  ctx.run(setup_correlation_id_in_worker, task=fake_task)
  assert ctx.run(correlation_id_var.get) == "FROM-MESSAGE"
  ctx.run(clear_correlation_id_in_worker)
  assert ctx.run(correlation_id_var.get) == "AMBIENT"
  ```

  Sharing one `Context` is mandatory: the library stores reset tokens in a
  second context variable, so split contexts make cleanup return early and the
  test pass vacuously.

- **INV-4c — the `rpc://` interaction is explicit, and eager mode does not
  pretend.** Obligation: on an `rpc://` application `send_task` leaves the task
  identifier in place; `create_celery_app` refuses an `rpc://` backend unless
  `EPISODIC_CELERY_ALLOW_UNCORRELATED_RPC_BACKEND` is true, and logs a warning
  when it is; with `task_always_eager=True`, `before_task_publish` does not
  fire. Domain: backend absent, `cache+memory://`, and `rpc://`;
  acknowledgement set and unset; eager true. Non-vacuity: INV-4a's non-eager
  case fires exactly once, so the eager counter is demonstrably capable of
  being non-zero.

- **INV-4d — no identifier leaks between sequential tasks in a prefork child.**
  Obligation: three tasks in one shared context — with an identifier, without
  one, then with a different one — each see only their own value. Non-vacuity:
  a run with `task_postrun` suppressed must **fail** the no-leak assertion,
  asserting the observed stale value explicitly.

**INV-5 — Outbound provider calls carry the identifier.**

- Obligation: when the adapter owns its client and an identifier is active,
  every outbound request carries the configured header with that value; when no
  identifier is active the header is absent; a header the caller already set is
  not overwritten. `correlate_client` produces the same behaviour on an
  injected client.
- Method: parameterized unit tests using `httpx.MockTransport`.
- Domain: identifier present and absent; default and non-default header names;
  a caller-set header; owned and retrofitted clients.
- Artefact: `tests/test_llm_openai_adapter_correlation.py`.
- Non-vacuity: construct the adapter with `client=None` and
  `OpenAICompatibleLLMConfig(transport=httpx.MockTransport(handler))`, which
  exercises the real owned-client path; the fixtures in `tests/fixtures/llm.py`
  inject a client and cannot. Seeded fault: revert `adapter.py:170` to a bare
  `httpx.AsyncClient()`.

**INV-6 — Configuration is validated at construction.**

- Obligation: `CorrelationSettings.__post_init__` rejects an empty header name,
  a malformed IP address or CIDR, a CIDR with host bits set, and the reserved
  names `traceparent` and `tracestate`, raising `CorrelationConfigurationError`
  before any application object is built.
- Domain: empty and whitespace header names; `traceparent`; `tracestate`;
  `10.0.0.5/24`; `not-an-ip`; a valid mixed IPv4 and IPv6 list; an empty list;
  whitespace and trailing commas; a bare string as `trusted_sources`.
- Artefact: `tests/test_request_correlation_settings.py`.
- Non-vacuity: the valid-list case must construct. Translate both `TypeError`
  and `ValueError` from upstream. A list must be coerced to a tuple, or the
  frozen instance is unhashable.

**INV-7 — The operator-facing configuration surface is stable.**

- Obligation: resolved settings for representative environments match a
  recorded `syrupy` snapshot.
- Domain: empty environment; a production-shaped environment; a header-name
  override only.
- Artefact: `tests/test_request_correlation_settings.py` with
  `tests/__snapshots__/test_request_correlation_settings.ambr`.
- Non-vacuity: the three variants must differ in the snapshot.

**INV-8 — End-to-end observability through a real inference server.**

- Obligation: a request to the source-to-script slice produces a response header
  and a provider-side request header carrying the same identifier.
- Method: `pytest-bdd` scenario against a live Vidai Mock that echoes the
  received header.
- Artefact: `tests/features/request_correlation_provider.feature` with
  `tests/steps/test_request_correlation_provider_steps.py`.
- Non-vacuity: assert **equality** of the provider-observed and response
  values, not mere presence.

**INV-9 — Only the seam imports `falcon_correlate`, and the logging port
imports neither.**

- Obligation: `make check-architecture` rejects an import of `falcon_correlate`
  from any module outside `episodic.request_correlation`, and rejects an import
  of `episodic.request_correlation` from `episodic.logging`.
- Method: architecture fixture tests in the existing style.
- Artefact: `tests/test_architecture_enforcement.py`, with fixture packages
  under `tests/fixtures/architecture/`, mirroring
  `femtologging_outside_logging_port` (lines 220-240).
- Non-vacuity: a positive fixture in which the seam itself imports
  `falcon_correlate` must pass, so the rule is not simply rejecting the package
  everywhere. Check rule order against Context's first-match warning.

**INV-10 — The client factory honours transport-level settings.**

- Obligation:
  `build_correlated_async_client(CorrelatedClientConfig(verify=…, limits=…, proxy=…))`
  applies those settings to the inner transport.
- Artefact: `tests/test_request_correlation_client.py`.
- Non-vacuity: a naive factory that passes them to `AsyncClient` alongside
  `transport=` must fail the test.

**INV-11 — A launched generation run inherits its request's identifier.**

- Obligation: a run launched while an identifier is active observes that
  identifier inside the scheduled task, after the launching coroutine has
  returned and reset the variable.
- Method: unit test driving `GenerationRunScheduler.launch` with a stub run
  task that records `current_request_correlation_id()`.
- Artefact: `tests/test_generation_run_request_correlation.py`.
- Non-vacuity: launching with no identifier active must record `None`. Seeded
  fault: wrap the scheduled coroutine in `contextvars.Context().run`, which
  must fail the test. INV-8 silently depends on this property; this obligation
  makes the dependency explicit.

**INV-12 — The selection counter is bounded and cannot fail a request.**

- Obligation: every request increments
  `http.request_correlation.selections` exactly once with labels drawn from the
  closed sets; a metrics sink that raises does not change the response.
- Artefact: `tests/test_api_request_correlation.py`.
- Non-vacuity: a raising `MetricsPort` must still yield the normal response
  with the correlation header.

### Residual gaps

- **WebSocket connections will carry no identifier.**
  `CorrelationIDMiddlewareASGI` defines no `_ws` hooks. No WebSocket code
  exists in `episodic/` today, but `docs/episodic-tui-api-design.md` specifies
  a WebSocket event stream. Record in ADR 0035.
- **The identifier is header-only and invisible to a terminal user.** The error
  envelope has no correlation field, so a user filing a bug report cannot quote
  the value unless their client shows headers. Adding one is an API-contract
  change outside this item.
- **`Access-Control-Expose-Headers` is not set** and no CORS middleware exists.
- **Upstream accepts one header name only**, so an Envoy or ingress-nginx
  `x-request-id` would not join. Upstream canonicalizes `X-Request-ID` in its
  metrics, which suggests the direction; record in ADR 0035.
- **A generation run is joined to its request only through logs.** C3 keeps the
  identifier out of `generation_runs`, so a run's later persisted events join by
  `run_id`, and only log records join run to request. A run reclaimed after a
  restart is failed, not resumed, so no identifier-less resumption occurs today.
- **`WorkerRuntimeConfig` gains no correlation field.** No worker task builds
  an HTTP client or reads the header name. If one ever does, hoist the new
  field's validation out of the `try:` at `episodic/worker/runtime.py:237`, or
  a bad CIDR will be reported as a broker problem.
- **Logs from a bare thread, a greenlet, or a subinterpreter carry no
  identifier** (Risk R11). Stated in the developers' guide.
- Behaviour under a real RabbitMQ broker and a real Granian process is not
  exercised; the Celery obligations use `memory://` and the HTTP obligations
  use the ASGI transport. This is the existing project convention.

## Plan of work

### Stage A — orient (no code changes)

Read `docs/roadmap.md:698-717`, the design paragraphs named in
`Conformance basis`, ADR 0002, ADR 0003, ADR 0014, ADR 0025, and
`docs/infrastructure-design.md`. Then read the modules named in
`Context and orientation`, using `leta show <symbol>` rather than whole files.
Read `Surprises & discoveries` in full before writing code.

### Stage B — red

Write the failing test first. Where a test cannot yet import the module under
construction, that import failure **is** the red state; do not stub the module.
Where a test can be written against an existing importable surface, mark it
`@pytest.mark.xfail(strict=True, reason="...")`, observe the expected failure,
then remove the marker in the green step. No `xfail` may survive into the final
tree.

### Stage C — implement

Take the milestones in order. Each ends with all gates green and a commit.
EP-M3a may be taken before EP-M0 if a reviewer prefers to land the femtologging
upgrade separately; it has no dependency on the other milestones.

### Stage D — refactor and document

Fold documentation, the ADR, chart changes, and the roadmap tick into EP-M7,
then run the whole gate suite once more.

## Milestones and plateaus

### EP-M0 — Add the dependency

- **Outcome:** `falcon_correlate` is installed from PyPI and importable, and its
  default header name is pinned by a test.
- **Requirements:** RM-4.1.3.a.
- **Edits:** `pyproject.toml`, `[project].dependencies`: insert in alphabetical
  position after `"falcon>=4.3.1,<5.0"` the line
  `"falcon-correlate[celery,httpx]>=0.2.0,<0.3.0"`. Run `make build` and commit
  `uv.lock`. Confirm the lock resolves `falcon-correlate` 0.2.0 and adds no
  `uuid-utils` entry for CPython 3.14.
- **Acceptance evidence:**

  ```bash
  uv run python -c "import importlib.metadata as md; print(md.version('falcon-correlate'))"
  uv run python -c "import sys, falcon_correlate; print(sorted(m for m in ('celery', 'falcon', 'httpx') if m in sys.modules))"
  ```

  prints `0.2.0`, then `[]`.
- **Conformance check:** one new dependency, authorized by `Tolerances`. The
  hecate rule arrives with the first importer in EP-M1; until then nothing
  imports the package.
- **Recovery:** revert `pyproject.toml` and `uv.lock`, rerun `make build`.
- **Compatibility decision:** none.

### EP-M1 — The seam, its configuration, and its boundary

- **Outcome:** one episodic-owned module exposes the settings type, the loader,
  the hard contract, the ambient read, the log-field provider, the middleware
  factory, the client factories, and the Celery configuration call; hecate
  confines `falcon_correlate` to it.
- **Requirements:** RM-4.1.3.c; discharges INV-6, INV-7, INV-9, INV-10.
- **New file:** `episodic/request_correlation.py`. Public surface:

  ```python
  DEFAULT_CORRELATION_HEADER_NAME: str = "X-Correlation-ID"
  REQUEST_CORRELATION_LOG_FIELD: str = "request_correlation_id"
  CORRELATION_ID_PATTERN: re.Pattern[str]  # ^[A-Za-z0-9_-]{1,64}$


  class CorrelationConfigurationError(ValueError): ...


  @dc.dataclass(frozen=True, slots=True)
  class CorrelationSettings:
      header_name: str = DEFAULT_CORRELATION_HEADER_NAME
      trusted_sources: tuple[str, ...] = ()
      validate_incoming_ids: bool = True
      echo_response_header: bool = True

      def __post_init__(self) -> None: ...


  def load_correlation_settings(
      environ: cabc.Mapping[str, str] | None = None,
  ) -> CorrelationSettings: ...


  def current_request_correlation_id() -> str | None: ...


  def request_correlation_log_fields() -> cabc.Mapping[str, str]: ...


  def build_correlation_middleware(
      settings: CorrelationSettings,
      *,
      metrics: MetricsPort,
      logger: LoggerHandle,
  ) -> CorrelationMiddleware: ...


  @dc.dataclass(frozen=True, slots=True)
  class CorrelatedClientConfig:
      header_name: str = DEFAULT_CORRELATION_HEADER_NAME
      transport: httpx.AsyncBaseTransport | None = None
      timeout: httpx.Timeout | float | None = None
      base_url: httpx.URL | str = ""
      verify: ssl.SSLContext | str | bool = True
      limits: httpx.Limits | None = None
      proxy: httpx.Proxy | str | None = None
      identifier_provider: Callable[[], str | None] = current_request_correlation_id


  def build_correlated_async_client(
      config: CorrelatedClientConfig | None = None,
  ) -> httpx.AsyncClient: ...


  def correlate_client(
      client: httpx.AsyncClient,
      *,
      header_name: str = DEFAULT_CORRELATION_HEADER_NAME,
      identifier_provider: Callable[[], str | None] = (current_request_correlation_id),
  ) -> httpx.AsyncClient: ...


  def configure_celery_correlation(app: Celery) -> Celery: ...
  def setup_correlation_id_in_worker(*, task: object | None = None) -> None: ...
  def clear_correlation_id_in_worker() -> None: ...


  correlation_id_var: contextvars.ContextVar[str | None]
  ```

  Notes for the implementer:

  - `build_correlation_middleware` returns the concrete ASGI
    `CorrelationMiddleware` wrapper, so `episodic/api/app.py` needs no cast;
    the `falcon_correlate` class remains confined to the private backend
    adapter behind the seam. `episodic/api/app.py` obtains the logging-port
    handle `get_logger("episodic.api.request_correlation")` and injects it as
    the required `logger` keyword argument.
  - `__post_init__` builds and caches the upstream `CorrelationIDConfig` with
    `object.__setattr__`, so validation happens at construction (INV-6) and
    `create_app` cannot raise (C1). The `metrics_recorder` cannot be cached
    there because it needs the `MetricsPort`; `CorrelationSettings` exposes
    `build_backend_config(metrics_recorder=...)` and the middleware uses this
    public method, which cannot fail on an already-validated config.
  - The validator always enforces `CORRELATION_ID_PATTERN`, and additionally
    `default_uuid_validator` when `validate_incoming_ids` is set (D9). The
    public validator is `validate_correlation_header_name`.
  - The metrics emitter maps events to D11's counter. It catches a sink
    failure and delegates to a warning emitter, which logs one bounded warning
    through `log_warning_without_context` with the metric name and exception
    type, keeping the identifier out of the warning message without mutating
    the correlation-id context variable (D11).
  - `request_correlation_log_fields` returns
    `{REQUEST_CORRELATION_LOG_FIELD: cid}` or an empty mapping; it is the
    provider passed to `configure_logging` (D5).
  - Coerce `trusted_sources` to a tuple; translate both `TypeError` and
    `ValueError` into `CorrelationConfigurationError`.
  - Reject malformed HTTP header tokens, `traceparent`, `tracestate`, and
    standard transport, authentication, content-negotiation, caching, and
    provider headers such as `Authorization`, `Content-Type`, `Host`, and
    `X-Forwarded-For`.
  - `configure_celery_correlation`, `setup_correlation_id_in_worker`,
    `clear_correlation_id_in_worker`, and `correlation_id_var` re-export
    upstream, so worker-side tests and callers can drive the library's
    documented signals without importing `falcon_correlate`.
  - `build_correlated_async_client` takes a `CorrelatedClientConfig` and keeps
    httpx's native transport/proxy wiring; correlation is injected through a
    request event hook with an injectable identifier provider (D12).
  - The implementation is split by responsibility across private
    `episodic/_request_correlation_*` modules; only the backend module imports
    `falcon_correlate`, and `episodic/request_correlation_http.py` depends on
    the public seam rather than the reverse. Keep every module under 400 lines
    (C8). Give every public symbol a NumPy-style docstring.
- **Environment variables:**

  | Variable                               | Default            | Meaning                                                                                            |
  | -------------------------------------- | ------------------ | -------------------------------------------------------------------------------------------------- |
  | `API_CORRELATION_HEADER_NAME`          | `X-Correlation-ID` | Header read inbound and written outbound.                                                          |
  | `API_CORRELATION_TRUSTED_SOURCES`      | empty              | Ingress or proxy IP addresses and CIDR ranges. Empty trusts nothing. Read Risk R2 before setting.  |
  | `API_CORRELATION_VALIDATE_INCOMING`    | `true`             | Whether a trusted caller's identifier must additionally be a UUID. Cannot relax the hard contract. |
  | `API_CORRELATION_ECHO_RESPONSE_HEADER` | `true`             | Whether to write the header on responses.                                                          |

  Parse booleans in the style of `episodic/worker/runtime.py:109`
  (`_parse_bool`). Strip whitespace and ignore empty list entries.
- **Wiring:** `episodic/api/runtime_config.py` gains a trailing
  `correlation: CorrelationSettings = dc.field(default_factory=CorrelationSettings)`
  on `RuntimeConfig`, set in `_load_runtime_config`, with
  `CorrelationConfigurationError` translated to `RuntimeConfigurationError`.
- **Hecate:** in `pyproject.toml`, add two groups near `logging_backend`:
  `request_correlation` with prefixes `["episodic.request_correlation"]`, and
  `request_correlation_backend` with prefixes `["falcon_correlate"]`. Allow
  `request_correlation` to import `request_correlation`,
  `request_correlation_backend`, `external_libraries` (for `httpx`),
  `external_workers` (for the `Celery` annotation), `domain_ports` (where
  `episodic.observability` and its `MetricsPort` are grouped), and
  `logging_port` (for the bounded sink-failure warning). Add
  `request_correlation` to the `allowed` lists of exactly three groups:
  `composition_root` (`episodic.api.runtime`, `episodic.worker.runtime`),
  `inbound_adapter` (`episodic.api.app`), and `outbound_adapter`
  (`episodic.llm.openai_api`). Do **not** add it to `logging_port` (C9), to
  `cli`, or to `application`. Then add the INV-9 fixtures.
- **Skylos:** `transport`, `verify`, `limits`, and `proxy` on
  `CorrelatedClientConfig` are supplied only by tests, and tests are outside
  the dead-code roots. Expect `df12-skylos` parameter findings. After verifying
  each, add a precise typed entry-point rule naming the test caller in
  `[tool.df12_skylos]`, as `AGENTS.md` requires.
- **Red tests:** `tests/test_request_correlation_settings.py`,
  `tests/test_request_correlation_client.py`, new cases in
  `tests/test_runtime_configuration.py` and
  `tests/test_architecture_enforcement.py`.
- **Acceptance evidence:**

  ```bash
  uv run pytest tests/test_request_correlation_settings.py \
    tests/test_request_correlation_client.py \
    tests/test_runtime_configuration.py \
    tests/test_architecture_enforcement.py -v
  make check-architecture
  ```

- **Recovery:** delete the module, the hecate groups, and the config field.
- **Compatibility decision:** none; `RuntimeConfig` gains a trailing defaulted
  field and is constructed by keyword.

### EP-M2 — Middleware wiring and the selection metric

- **Outcome:** every HTTP request carries a contract-satisfying identifier on
  `req.context`, the response echoes it when configured, denials carry it,
  untrusted callers cannot choose it, and every selection is counted.
- **Requirements:** RM-4.1.3.b; discharges INV-1, INV-2, INV-12.
- **Edits:**
  - `episodic/api/dependencies.py`: append
    `correlation: CorrelationSettings = dc.field(default_factory=CorrelationSettings)`
    **after** `unmapped_error_emitter` (line 162).
  - `episodic/api/app.py`, in `create_app` before line 96:

    ```python
    # Authorization logs its outcomes, so the identifier must exist first.
    app.add_middleware(
        build_correlation_middleware(
            dependencies.correlation,
            metrics=dependencies.metrics,
            logger=get_logger("episodic.api.request_correlation"),
        )
    )
    ```

  - `episodic/api/runtime.py`, in the `ApiDependencies(...)` construction at
    line 332: pass `correlation=config.correlation`.
  - `episodic/api/runtime.py`: log a warning through the port when a loopback
    address or a range wider than `/16` appears in the trusted-source list
    (Risk R2).
- **Red tests:** `tests/test_api_request_correlation.py` and
  `tests/test_api_request_correlation_properties.py`.
- **Acceptance evidence:**

  ```bash
  uv run pytest tests/test_api_request_correlation.py \
    tests/test_api_request_correlation_properties.py -v
  ```

- **Conformance check:** ADR 0002 holds; `create_app` reads no environment and
  cannot raise a configuration error.
- **Recovery:** remove the `add_middleware` call and the field.
- **Compatibility decision:** none.

### EP-M3a — Upgrade femtologging to 0.2.0b1

- **Outcome:** episodic runs on femtologging 0.2.0b1 with unchanged behaviour,
  proven by the existing suite plus a characterization test of the output
  format.
- **Requirements:** prerequisite for RM-4.1.3.b under D5; D13.
- **Red test first:** add `tests/test_logging_output_format.py`, which
  configures logging with `force=True`, emits one record per level through the
  port, captures standard error, and asserts the exact rendered lines. It
  passes on the current pin; it is the guard that EP-M3b's formatter must keep
  passing.
- **Edits:** `pyproject.toml:15`: replace the Git pin with
  `"femtologging==0.2.0b1"`. Run `make build` and commit `uv.lock`; confirm the
  lock now records a PyPI wheel rather than a Git source.
- **Watch for:** changed default output; `basicConfig` signature drift; the
  `reset_manager` behaviour that test fixtures rely on; flush timing in tests
  that read output immediately; level filtering
  (`episodic/cli/entrypoint.py:48-53` documents that the old pin did not filter
  by level).
- **Acceptance evidence:** the full gate suite, plus
  `uv run python -c "import importlib.metadata as md; print(md.version('femtologging'))"`
  printing `0.2.0b1`.
- **Recovery:** revert `pyproject.toml` and `uv.lock`. If the `Pre-release`
  tolerance trips, record why and switch EP-M3b to message decoration.
- **Compatibility decision:** none if the characterization test passes
  unchanged; otherwise record the format change in `Surprises & discoveries`
  and in the users' guide.

### EP-M3b — Attach the identifier at the logging port

- **Outcome:** every log record produced on a request's behalf carries
  `request_correlation_id` in `key_values`, and the rendered line ends with it.
- **Requirements:** RM-4.1.3.b; discharges INV-3.
- **Edits:**
  - `episodic/logging.py`: add the keyword-only `context_fields` parameter to
    `configure_logging` and store the provider in module state (it is
    process-global configuration, like the backend itself). In `_emit` and
    `log_event`, call the provider and pass `extra=` only when it returns a
    non-empty mapping, so existing recording fakes in tests keep working for
    every call made outside a request. Build the stream handler with the
    port-owned formatter and pass it to `basicConfig(handlers=[...])`.
  - **New** `episodic/_logging_format.py` holding the callable formatter, so
    `episodic/logging.py` stays under 400 lines. Add its prefix to the
    `logging_internals` hecate group.
  - `episodic/api/runtime.py:288` and `episodic/worker/runtime.py:389`: pass
    `context_fields=request_correlation_log_fields`. For the API, thread it
    through `configure_structured_observability` in
    `episodic/observability/_structured.py:226-245` as a keyword-only,
    defaulted parameter. Leave `episodic/cli/entrypoint.py:61` alone: the CLI
    handles no inbound requests, and its hecate group (`cli`) may not import
    the seam, so the default of no provider is correct there.
  - `episodic/canonical/storage/workflow_checkpoints.py:127`: correct the
    comment claiming workflow identifiers derive from request correlation
    identifiers (Risk R12).
- **Measure (Risk R13):** before and after the change, time 100,000
  `log_info` emissions to a file handler with `hyperfine`, once with no
  identifier and once with one active. Record both in `Artefacts and notes`. If
  the active case is more than twice the pre-change cost, switch to the
  `FormatterBuilder` alternative.
- **Red tests:** INV-3's unit tests, and the integration test in
  `tests/test_api_request_correlation.py`.
- **Acceptance evidence:** run

  ```bash
  uv run pytest tests/test_logging.py tests/test_logging_output_format.py \
    tests/test_api_request_correlation.py -v
  ```

  then run the service and confirm a denial produces the `Purpose` transcript
  on standard error.
- **Conformance check:** `make check-architecture` passes with `logging_port`'s
  `allowed` list unchanged.
- **Recovery:** revert the port changes and call sites.
- **Compatibility decision:** additive. The characterization test proves lines
  without an identifier are byte-identical; lines with one gain a suffix. If a
  snapshot captures a log line, update it deliberately and note it.

### EP-M4 — Celery propagation

- **Outcome:** a task published while a request is in flight carries the
  identifier on the wire; the worker restores it around execution and does not
  leak it between tasks; worker log records carry it through D5; and an
  `rpc://` backend cannot silently disable it.
- **Requirements:** RM-4.1.3.d; discharges INV-4a through INV-4d.
- **Edits:**
  - `episodic/worker/runtime.py`, in `create_celery_app` after
    `app.conf.update(...)` (line 301) and before `register_scaffold_tasks`
    (line 317): call `configure_celery_correlation(app)` through the seam.
  - In the same function: when `app.backend.as_uri()` begins with `rpc://`,
    raise unless `EPISODIC_CELERY_ALLOW_UNCORRELATED_RPC_BACKEND` is true, and
    log a warning when it is. Add the boolean to `WorkerRuntimeConfig`, parsed
    with `_parse_bool`, and document it next to `EPISODIC_CELERY_RESULT_BACKEND`.
- **Red tests:** `tests/test_worker_request_correlation.py`, structured exactly
  as INV-4a through INV-4d prescribe.
- **Acceptance evidence:**

  ```bash
  uv run pytest tests/test_worker_request_correlation.py -v
  ```

- **Conformance check:** ADR 0003 still holds; `episodic/worker/tasks.py`, whose
  `IoDiagnosticRequest.correlation_id` (line 86) is a caller-supplied domain
  value, is unchanged.
- **Recovery:** remove the call, the guard, and the field.
- **Compatibility decision:** overwriting the AMQP `correlation_id` property is
  the library's documented behaviour and is safe because no deployed consumer
  reads it and the `rpc://` guard protects the only Celery feature that does.
  Record in ADR 0035.

### EP-M5 — Outbound provider calls

- **Outcome:** the inference provider receives the identifier on every request
  the adapter makes with its own client, and an injected client can be
  retrofitted.
- **Requirements:** RM-4.1.3.e; discharges INV-5.
- **Reviewer decision:** D10's `correlate_client` was accepted on 2026-12-18.
  Check
  [falcon-correlate#337](https://github.com/leynos/falcon-correlate/issues/337)
  before starting; if upstream now provides the helper, re-export it from the
  seam instead.
- **Edits:**
  - `episodic/llm/openai_api/adapter.py`: add
    `correlation_header_name: str = DEFAULT_CORRELATION_HEADER_NAME` and
    `transport: httpx.AsyncBaseTransport | None = None` to
    `OpenAICompatibleLLMConfig` after `token_limit_param` (line 115). Add a
    header-name check to `_llm_config_checks`
    (`episodic/llm/openai_api/utils_config.py:131-166`), because upstream
    raises `ValueError` from a third-party constructor otherwise.
  - `adapter.py:170`: build the owned client with
    `build_correlated_async_client(CorrelatedClientConfig(header_name=…,
    transport=…))`. Leave `_owns_client` untouched. Document in the `client`
    parameter that an injected client is the caller's responsibility.
  - `episodic/api/runtime.py:100-123`, `_build_llm_port`: pass
    `correlation_header_name=config.correlation.header_name`.
  - `tests/steps/no_qa_generation_slice_support.py:284-293`: wrap the injected
    client with `correlate_client`. The chaos header is set at line 330, after
    construction, so nothing is lost.
- **Red tests:** `tests/test_llm_openai_adapter_correlation.py`.
- **Acceptance evidence:**

  ```bash
  uv run pytest tests/test_llm_openai_adapter_correlation.py -v
  ```

- **Conformance check:** `episodic.llm.openai_api` remains an outbound adapter;
  hecate allows it the seam and nothing more.
- **Recovery:** revert the edits.
- **Compatibility decision:** none; both new config fields are defaulted and
  construction sites are keyword-based.

### EP-M6a — Header-contract scenarios

- **Outcome:** the operator-facing header contract is observed end to end
  without an inference server.
- **Requirements:** RM-4.1.3.f.
- **New file:** `tests/features/request_correlation.feature`:

  ```gherkin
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
  ```

- **New file:** `tests/steps/test_request_correlation_steps.py`. Drive the app
  through
  `httpx.ASGITransport(app=create_app(dependencies), client=(addr, port))` with
  `base_url="http://testserver"`, following `tests/fixtures/api.py:84-107`. Use
  `("203.0.113.9", 5000)` for the untrusted peer.
- **Acceptance evidence:**

  ```bash
  uv run pytest tests/steps/test_request_correlation_steps.py -v
  ```

  Five scenarios pass, with no skips.
- **Recovery:** additive; delete the files.
- **Compatibility decision:** none.

### EP-M6b — Provider echo-back scenario

- **Outcome:** the identifier is observed crossing the provider boundary.
- **Requirements:** RM-4.1.3.f; discharges INV-8.
- **New files:** `tests/features/request_correlation_provider.feature` with one
  scenario, and `tests/steps/test_request_correlation_provider_steps.py`. Reuse
  `find_free_port` (`tests/steps/vidaimock_harness.py:217`) and
  `start_vidaimock_process` (`tests/steps/vidaimock_harness.py:367`); they
  moved out of `generation_orchestration_vidaimock.py`.
- **Four constraints established by probing Vidai Mock:**
  1. The template engine is **Tera**. Header keys are lowercased; use bracket
     syntax: `{{ headers['x-correlation-id'] | default(value='ABSENT') }}`.
     Since the header name is configurable, build the key from
     `header_name.lower()`.
  2. Templates load once at start-up; write config and template before starting
     the process.
  3. Embed the echoed value in a **valid draft payload** —
     `_VALID_DRAFT` is at `tests/steps/no_qa_generation_slice_support.py:39` —
     because the slice parses completion content as a draft-script document.
  4. Build the adapter with `client=None`, or wrap an injected client with
     `correlate_client`; otherwise the scenario fails for the wrong reason.
- **Acceptance evidence:**

  ```bash
  uv run pytest tests/steps/test_request_correlation_provider_steps.py -v
  ```

  One scenario passing, or one skip naming the missing `vidaimock` binary on a
  machine without it. CI installs a pinned binary and fails if it is missing.
- **Recovery:** additive; delete the files.
- **Compatibility decision:** none.

### EP-M7 — Documentation, ADR, chart, roadmap

- **Outcome:** an operator can configure and debug correlation without reading
  the source, and cannot accidentally adopt the dangerous configuration.
- **Requirements:** RM-4.1.3.g.
- **Edits:**
  - **New:** `docs/adrs/adr-0035-request-correlation-propagation.md`,
    following the ADR template in `docs/documentation-style-guide.md`. Record
    D1, D2, D4, D5, D9, D10, D11, D13, D14, and D15; the trusted-source security
    model and why the pod CIDR is not supported; that the identifier must never
    be a metric label; the process-global Celery signals (Risk R6); the
    `rpc://` interaction; the single-header-name and WebSocket limitations; and
    the runtime non-`isinstance` transport. State plainly that the request
    identifier is distinct from the domain `correlation_id`, and reference ADR
    0015 and ADR 0025.
  - `docs/adrs/adr-0025-central-logging-port.md`: add a short note that the
    port now attaches ambient request context through `configure_logging`'s
    provider, linking ADR 0035.
  - `docs/users-guide.md`: the four `API_CORRELATION_*` variables and
    `EPISODIC_CELERY_ALLOW_UNCORRELATED_RPC_BACKEND`; the identifier contract;
    that trusted sources means the ingress or proxy range, not the end client;
    that the pod CIDR is not supported; the honest options (overwrite at the
    edge, or trust nothing); that a generation run keeps the identifier of the
    request that launched it; the `request_correlation_id` log field; and the
    `curl -i` transcripts from `Purpose`.
  - `docs/developers-guide.md`: the seam and its hecate group; why the logging
    port takes a provider rather than importing the seam; the eager-mode trap;
    the concurrency boundaries where correlation ends; the
    `request_correlation_id` versus `correlation_id` naming rule; and the local
    debugging workflow. Extend the `## Logging` section at line 3907.
  - `docs/migration-0.2.0.md`: if 4.1.3 ships in 0.2.0, add an `Optional` row
    for the new variables and a note that log lines may gain a trailing field.
  - `charts/episodic/`: add a Traefik `Middleware` and reference it from the
    Ingress, overwriting `X-Correlation-ID` at the edge (Risk R2).
  - `docs/infrastructure-design.md`: record that the peer address is a Traefik
    pod IP and that no NetworkPolicy restricts pod-to-Service traffic.
  - `docs/episodic-podcast-generation-system-design.md`: replace the
    "separate boundary" paragraph at lines 2319-2322 and the "still needs a
    dedicated request-correlation workstream" paragraph at line 2378 with what
    now exists, linking ADR 0035.
  - `episodic/api/resources/__init__.py:9-10`: update the docstring that defers
    request-level correlation to 4.1.3.
  - `docs/contents.md`: index ADR 0035.
  - `docs/roadmap.md:698`: tick 4.1.3 to `[x]`, and amend its first bullet,
    which still says "once a pinned release or Git revision is selected".
- **Acceptance evidence:** `make markdownlint` (which runs the spelling gate)
  and `make nixie` pass, then the full gate suite.
- **Conformance check:** every discovery in this plan is reflected in the
  documents above; no unrecorded deviation remains.
- **Recovery:** `git revert`.
- **Compatibility decision:** none.

## Concrete steps

Run everything from the repository root,
`/home/leynos/.lody/repos/github---leynos---episodic/worktrees/d18130de-405b-4adf-a88f-ccf6940c7394`.

Confirm the branch:

```bash
git branch --show-current
```

```plaintext
4-1-3-integrate-request-correlation.md
```

Install dependencies after editing `pyproject.toml`, pinning the interpreter so
`make` does not rebuild the virtual environment onto a different Python:

```bash
UV_PYTHON=3.14 make build
```

Run the gates sequentially, never in parallel, capturing output because long
output is truncated:

```bash
make check-fmt 2>&1 | tee /tmp/check-fmt-episodic-$(git branch --show-current).out
make typecheck 2>&1 | tee /tmp/typecheck-episodic-$(git branch --show-current).out
make lint      2>&1 | tee /tmp/lint-episodic-$(git branch --show-current).out
make test      2>&1 | tee /tmp/test-episodic-$(git branch --show-current).out
```

Run a focused test during red-green work:

```bash
uv run pytest tests/test_request_correlation_settings.py -v
```

Fix formatting before committing:

```bash
make fmt
```

Commit after each milestone, naming the milestone and the roadmap item.

## Validation and acceptance

**Definition of done.**

- Tests: `make test` passes with no skips other than the Vidai Mock skip in
  EP-M6b on a machine lacking the binary, and every obligation is discharged by
  a named artefact.
- Verification: INV-1 through INV-12 each have a passing artefact **and** a
  recorded non-vacuity check. An obligation whose non-vacuity check was not
  performed is not discharged.
- Lint and typecheck: `make check-fmt`, `make typecheck`, and `make lint` exit
  zero, including `make check-architecture`, the 400-line limit, and the
  blocking `df12-skylos` scan.
- Documentation: `make markdownlint` and `make nixie` pass.
- Security: the trusted-source default is empty; the hard contract is
  unconditional; INV-1's `rejected_invalid` class is exercised with a
  logfmt-injection payload and a 60,000-character value.

**Manual acceptance.** Start the service trusting nothing and run the two
`curl -i` commands from `Purpose`. Both responses must carry the header.
Confirm the denial line appears on standard error ending in
`request_correlation_id=<the header value>`. Repeat with
`API_CORRELATION_ECHO_RESPONSE_HEADER=false` and confirm the header disappears
while the log lines still carry the identifier.

**Red-Green-Refactor evidence.** For each milestone record the red command and
its expected failure, the green command and result, and the gate commands after
refactoring. Paste short transcripts into `Artefacts and notes`.

## Idempotence and recovery

Every step is re-runnable. `make build` is idempotent. Test files are additive.
Edits to existing files are trailing defaulted fields, one `add_middleware`
call, one `configure_celery_correlation` call, three provider arguments, the
logging port change, the femtologging version, and two hecate groups; each is
reversible with `git revert` of its milestone commit. Nothing writes to a
database, migrates a schema, or changes a persisted format.

If `uv sync` fails, confirm network access to PyPI; both packages are public
wheels and need no credential.

## Artefacts and notes

Re-baseline probes, 2026-12-17, CPython 3.14.7:

```plaintext
falcon_correlate 0.2.0: import 89.4 ms; falcon/celery/httpx loaded: False/False/False
receivers before configure: 0 0 0; after configure a: 1 1 1; after configure b: 1
rpc     backend=rpc://          props.correlation_id=task-id
mem     backend=cache+memory:// props.correlation_id=REQUEST
nob     backend=None            props.correlation_id=REQUEST
no-validator           peer=10.0.0.1 hostile echoed_len=   44 same=True  ev=accepted/trusted
no-validator           peer=10.0.0.1 big     echoed_len=60000 same=True  ev=accepted/trusted
default_uuid_validator peer=10.0.0.1 hostile echoed_len=   32 same=False ev=rejected_invalid/trusted
femtologging 0.2.0b1: ('episodic.api.authorization', 'inside ctx', {'correlation_id': 'abc123'})
femtologging 0.2.0b1: tasks A/B/C each logged only their own value across awaits
femtologging 0.2.0b1: basicConfig default -> "episodic.x [INFO] default fmt" (no key_values)
```

Milestone transcripts to be added during implementation.

EP-M0, 2026-12-18: `uv add`-equivalent edit to `pyproject.toml`;
`UV_PYTHON=3.14 make build` added only `falcon-correlate` 0.2.0 (plus its
`celery` and `httpx` extras) to `uv.lock`. `uuid-utils` was already locked via
`langchain_core` and `langsmith`, so the dependency diff adds none.
`import falcon_correlate` loads none of `celery`, `falcon`, or `httpx`;
`tests/test_request_correlation_settings.py::test_default_header_matches_upstream`
pins the upstream default `X-Correlation-ID`. Full gates green: 3088 passed,
11 skipped.

EP-M1, 2026-12-18: the seam splits across `episodic/request_correlation.py`
(settings, contract, loader, ambient read, log fields, middleware factory,
Celery alias) and `episodic/request_correlation_http.py` (outbound `httpx`
factories) to stay under the 400-line limit (C8); both sit in the single
`request_correlation` hecate group. `RuntimeConfig` gains the trailing
`correlation` field, validated at load time by `_correlation_settings`.
`pyproject.toml` gains the two hecate groups, the skylos entry-point rule for
`_is_valid_identifier`, and three reasoned duplication allowances: the
`_parse_bool` pair (each parser raises its own error type), the annotation
TYPE_CHECKING import family (rebuilt around the 50-member entry so one entry
covers all 55), and `episodic/request_correlation.py` in the matching family.
`configure_celery_correlation` adapts upstream's generic signature by calling
and returning the app, avoiding the trivial-alias-wrapper lint. Focused tests:
`tests/test_request_correlation_settings.py`,
`tests/test_request_correlation_client.py`,
`tests/test_runtime_configuration.py`,
`tests/test_architecture_enforcement.py`, and
`tests/test_architecture_request_correlation.py` (29 passed, 3 snapshots).
`make lint`, `make typecheck`, `make check-fmt` green.

EP-M2, 2026-12-18: `ApiDependencies` gains a trailing `correlation` field;
`create_app` registers the seam's Falcon ASGI middleware before
`AuthorizationMiddleware`, so authorization decisions and denials observe the
selected identifier; and `create_app_from_env` forwards the validated settings
and warns through the logging port for loopback or wider-than-`/16` trusted
sources (Risk R2). `pyproject.toml` gains skylos entry-point rules for the two
runtime warning helpers because Skylos does not follow calls made from the
`create_app_from_env` entry point, and extends the annotation-only
TYPE_CHECKING duplication allowance to include the family shared with
`episodic/generation/launcher.py`. Red: the new integration, property and
runtime tests failed with
`ApiDependencies.__init__() got an unexpected keyword argument 'correlation'`
and a missing `_warn_on_risky_trusted_sources`; green: the focused run passed
36 tests in 5.82s. The Hypothesis property suite runs 100 examples with pinned
examples for `accepted`, `untrusted`, `rejected_invalid` and `missing`, plus the
`0.0.0.0/0` negative control; the selection counter test asserts closed label
sets and that a raising metrics sink still returns 200 with a header. Existing
authorization-observer tests were narrowed to the
`authorization_adapter_failure_total` call because every request now also
increments the selection counter, and the three route-metric suites include the
selection counter in their exact counter lists; those six focused files passed
76 tests. `make check-fmt`, `make typecheck` and `make lint` green. Full
`make test`: 3163 passed, 11 skipped in 1317.73s (the untracked EP-M3a
characterization test was already present in the working tree and passes on the
current pin). An earlier full run hit shared-host py-pglite timeouts; the
re-run alone on this worktree passed with no timeouts.

EP-M3a, 2026-12-18: `tests/test_logging_output_format.py` was added first and
passed on the old Git pin (`1 passed in 0.58s`), pinning the stderr lines
`episodic.format.probe [DEBUG] debug 1`, `[INFO] info 2`, `[WARN] warning 3` and
`[ERROR] error 4`. `pyproject.toml` now pins `femtologging==0.2.0b1`;
`make build` rewrote `uv.lock` from the Git source 0.1.0 to the PyPI wheel
0.2.0b1, and `importlib.metadata.version("femtologging")` prints `0.2.0b1`. The
logging test modules passed 45 tests and 3 snapshots on the new pin, so the
default rendered format is unchanged. `make check-fmt`, `make typecheck` and
`make lint` green; full `make test` reported 3162 passed, 11 skipped and one
`pytest-timeout` failure on
`tests/steps/test_http_service_scaffold_steps.py::test_granian_serves_health_endpoints`
under shared-host load; that test passed alone in 8.09s on an immediate
re-run, confirming the failure was contention rather than the dependency
upgrade. The hosted `lint-test` job for this commit also passed (run
50401933826), including its full-suite `Generate coverage` step.

EP-M3b, 2026-12-19: the port now attaches ambient fields and renders them.
`episodic/logging.py` adds keyword-only `context_fields` to `configure_logging`
and applies it explicitly to every registered `LoggerHandle`. At this milestone
the provider lived in a `_context_fields` registry; the 2026-12-28 Unit
Architecture repair superseded that with explicit per-handle providers. `_emit`
and `log_event` pass `extra=` only when the provider returns a non-empty
mapping and capture the provider on the producer thread. The new module
`episodic/_logging_format.py` ports femtologging 0.2.0b1's default renderer
byte for byte and appends `request_correlation_id=<id>` only when the record's
`key_values` carry that field. It also accepts the femtologging `exception`
wrapper, which has no `extra` parameter, by falling back to the generic
`log("ERROR", ...)` entry point; this was verified by the recording backend
test. `configure_logging` builds the stream handler with the port formatter, and
`episodic/observability/_structured.py` threads `context_fields` through
`configure_structured_logging` and `configure_structured_observability`.
`episodic/api/runtime.py` and `episodic/worker/runtime.py` pass
`request_correlation_log_fields`; the CLI keeps the no-provider default.
`episodic/canonical/storage/workflow_checkpoints.py`'s misleading comment now
states that workflow ids are domain identifiers independent of request
correlation. `pyproject.toml` adds `episodic._logging_format` to the
`logging_internals` prefix list while leaving `logging_port`'s allowed list
unchanged; hecate passes.

Red/green: running the new tests against a throwaway `git archive HEAD` copy of
the pre-change tree failed with
`ImportError: cannot import name '_logging_format' from 'episodic'` and
`ImportError: cannot import name '_context_fields' from 'episodic._logging_types'`
(25 collection errors in 0.53s). After the change, running the focused logging
and correlation test modules (`test_logging_request_context`,
`test_logging_output_format`, `test_logging_configuration`,
`test_observability`, and `test_api_request_correlation`) passed 73 tests in
0.80s. The real-output integration test `test_denial_log_carries_identifier`
configures femtologging with `force=True` and captures the rendered stderr,
asserting the denial line ends with `request_correlation_id=<response header>`.
Manual service transcript with Granian and a wrong bearer token:

```plaintext
HTTP/1.1 401 Unauthorized
x-correlation-id: 01a28b5f394f743fb280bf31910f3175
...
episodic.api.authorization [WARN] Authorization denied with unauthorized for GET /v1/series-profiles. request_correlation_id=01a28b5f394f743fb280bf31910f3175
```

Risk R13 measurement: 100,000 `log_info` emissions to a file handler under
`hyperfine`, 7 runs with one warmup, on the shared host at load average ~60.
Pre-change baseline (default formatter): mean 1.481 s ± 0.166 s over 5 runs
(min 1.270, max 1.696); a later matched 7-run run with the same explicit exit
path measured 3.348 s ± 0.597 s under higher host load (min 2.508, max 4.270).
After the change, no identifier: mean 1.269 s ± 0.425 s (min 0.755, max 2.001);
with an active identifier: mean 888.8 ms ± 123.9 ms (min 780.4, max 1141.4).
The active case is below the pre-change cost, so the >2x trigger did not trip
and the `FormatterBuilder` alternative was not needed. Note that the callable
formatter path can still abort the interpreter during a bare
`femtologging.reset_manager()` at shutdown on this femtologging wheel; the
benchmark therefore exits with `os._exit(0)` after a confirmed
`flush_handlers()`. This is recorded as a discovered femtologging shutdown
hazard, not a change in this milestone. Full-gate validation then showed the
hazard also affected short-lived processes: a callable formatter's worker
thread could lose the final record or abort during interpreter finalization.
`episodic.logging` therefore registers an `atexit` hook that calls
`flush_handlers()` on the root logger; this uses the documented shutdown API
rather than patching femtologging. The same gate run exposed three fixes in the
port tests: `_logging_types` must stay free of the stdlib `logging` import (the
retry plan now receives the level name from `episodic/logging.py`), the generic
fallback must run after the `except TypeError` block so a caller's active
exception remains visible to `exc_info=True`, and a root `conftest` fixture
restores the process-wide logging context provider after each test so
composition-root tests cannot leak it into later cases. Real-output logging
tests now flush handlers instead of calling `reset_manager()`, which would
strand logger handles imported by other modules, and
`tests/test_runtime_metrics_wiring.py` asserts the provider forwarded by the
API composition root. Full `make test` at this commit: 3194 passed, 11 skipped,
95 snapshots passed in 503.04s; `make typecheck` at this commit also passed
(`ty 0.0.32`, all checks passed).

EP-M4, 2026-12-19: the seam now re-exports `correlation_id_var`,
`setup_correlation_id_in_worker`, and `clear_correlation_id_in_worker` from
upstream so worker-side tests and callers stay off `falcon_correlate`.
`create_celery_app` calls `configure_celery_correlation(app)` after configuring
`conf` and before registering scaffold tasks, refuses an `rpc://` result
backend unless `WorkerRuntimeConfig.allow_uncorrelated_rpc_backend` (parsed from
`EPISODIC_CELERY_ALLOW_UNCORRELATED_RPC_BACKEND` with `_parse_bool`) is true,
and logs a warning when acknowledged. The acknowledgement is documented next to
`EPISODIC_CELERY_RESULT_BACKEND` in both guides.

Red/green: `tests/test_worker_request_correlation.py` passed 20 tests in 1.67s
after the implementation. The publish non-vacuity case runs an unconfigured
application in a subprocess and sees Celery's task identifier; configured
`send_task` sets `properties["correlation_id"]`; rpc backends leave the task
identifier; eager mode records zero `before_task_publish` calls; worker-side
setup/cleanup restores the ambient value; and the prefork sequence yields
`["TASK-A", None, "TASK-C"]`, while suppressing `task_postrun` yields the
expected stale `TASK-A`. `make check-fmt`, `make typecheck`, `make lint` and
the full `make test` gates are run at the commit boundary. Full `make test` at
this commit: 3214 passed, 11 skipped, 95 snapshots passed in 691.93s.

EP-M5, 2026-12-19: `falcon-correlate#337` was re-checked and is still open, so
`episodic.request_correlation_http` keeps the local `correlate_client` helper.
`OpenAICompatibleLLMConfig` gains trailing `correlation_header_name` and
`transport` fields; `_llm_config_checks` validates the header name through the
seam's public `validate_correlation_header_name` (named `_validate_header_name`
before the 2026-12-28 Unit Architecture repair; rejecting empty, whitespace,
`traceparent`, `tracestate`, and non-strings), and the config-rejection log
snapshot now includes `correlation_header_name`. The adapter builds an owned
client through `build_correlated_async_client(CorrelatedClientConfig(...))`
(the config object replaced the original keyword parameters during CodeScene
remediation), leaves `_owns_client` unchanged, and documents injected clients
as caller-owned for correlation. `_build_llm_port` forwards
`config.correlation.header_name` and the no-QA slice wraps its injected client
with `correlate_client`. `tests/test_llm_openai_adapter_correlation.py` covers
owned-client propagation with and without an active identifier, custom headers,
retrofitted injected clients including caller-set headers, config validation,
and response normalization; the focused adapter/configuration/runtime run
passed 116 tests with 4 snapshots. `make check-fmt`, `make typecheck`,
`make lint`, `make markdownlint` and `make nixie` pass. Full `make test` at
this commit: 3228 passed, 11 skipped, 95 snapshots passed in 513.76s.

EP-M6a, 2026-12-19: `tests/features/request_correlation.feature` carries the
five header-contract scenarios from the plan verbatim, and
`tests/steps/test_request_correlation_steps.py` drives the application through
`httpx.ASGITransport` with `client=(203.0.113.9, 5000)` for the untrusted peer
and `("10.0.0.1", 5000)` for the trusted ingress. Parameterized steps use
`pytest_bdd.parsers.parse` so quoted and numeric values reach the step
functions as typed arguments. Red/green:
`uv run pytest tests/steps/test_request_correlation_steps.py -v` reports 5
passed with no skips.

EP-M6b, 2026-12-19: `tests/features/request_correlation_provider.feature` has
one scenario echoing the correlation header through a live Vidai Mock. The Tera
template reads `headers['x-correlation-id']` (built from the configured header
name lowercased) with `default(value='ABSENT')`, and embeds the value as the
draft title so it persists into the TEI attachment. `configure_vidaimock`
gained an optional `response_template` keyword so the template is written
before the server starts; `start_vidaimock_process` retains its own
`find_free_port`-based port selection. The scenario asserts equality of the
provider-observed title and the response `X-Correlation-ID`, and that the
identifier satisfies the contract and is UUID-form. Red/green:
`uv run pytest tests/steps/test_request_correlation_provider_steps.py -v`
reports 1 passed; the no-QA slice regression run reports 8 passed. Seeding the
template with the wrong header key fails the scenario at the provider-observed
assertion.

Also added `tests/test_generation_run_request_correlation.py` for INV-11 (two
passing cases); a seeded empty `contextvars.Context()` on the scheduled task
fails the inheritance case with `observed == [None]`.

EP-M7, 2026-12-19: documentation, ADR, chart, and roadmap delivered. Added ADR
0035 (and the ADR 0025 amendment note), the users' guide request-correlation
section with the environment table and `curl -i` transcripts, the developers'
guide seam, Hecate, naming, eager-mode, concurrency, and debugging guidance,
the 0.2.0 migration guide rows and section, the infrastructure-design peer
address and NetworkPolicy facts, the replaced system-design paragraphs, the
resources package docstring, the ADR index entry, and the ticked roadmap item
4.1.3. The chart adds a Traefik `Middleware`
(`charts/episodic/templates/middleware.yaml`) that removes any client-supplied
`X-Correlation-ID` at the edge via an empty `customRequestHeaders` value,
referenced from the Ingress annotation
`traefik.ingress.kubernetes.io/router.middlewares`; the header name and enable
toggle live under `ingress.correlationMiddleware`. Helm contract tests cover
the rendered Middleware, the Ingress reference, and the disabled default. The
Helm contract tests (`tests/test_helm_chart_contract.py` and
`tests/test_helm_external_secret_contract.py`) passed 12 tests under
`UV_PYTHON=3.14 uv run pytest`.

Manual acceptance against Granian with an unreachable database (health and
authorization paths only), default empty trusted sources: `GET /health/live`
returned `200` with a UUIDv7 `x-correlation-id`; a wrong bearer
`GET /v1/series-profiles` returned `401` with a different identifier, and
stderr carried the authorization denial record for `GET /v1/series-profiles`,
ending with `request_correlation_id=<same value>`. With
`API_CORRELATION_ECHO_RESPONSE_HEADER=false`, both responses omitted the header
while the denial line still ended with `request_correlation_id=<value>`.

Gate evidence: `make fmt`, `make check-fmt`, `make typecheck`, `make lint`
(including interrogate 100%, hecate, skylos, duplication, ruff, pylint),
`make markdownlint` (including the spelling gate), and `make nixie` exited
zero; the full `make test` gate reported 3268 passed and 11 skipped
(environment-gated PostgreSQL and Docker smoke checks) in 662.21 s, with 95
snapshots passed.

**Milestone gate evidence (C6).** Each commit recorded below has a full-suite
gate result. Where a local `make test` result was not recorded at the time, the
hosted `lint-test` job for that commit passed the same full coverage suite
alongside formatting, Markdown lint, repository lint, spelling, dead-code,
duplication, and typecheck steps:

| Milestone         | Commit     | Full-gate result                                                                                               |
| ----------------- | ---------- | -------------------------------------------------------------------------------------------------------------- |
| EP-M0             | `83cf1626` | Local full gates: 3088 passed, 11 skipped.                                                                     |
| EP-M1             | `416b0c80` | Hosted `lint-test` run 50204253038 passed (full coverage suite).                                               |
| EP-M2             | `e168dfcb` | Hosted `lint-test` run 50396799870 passed (full coverage suite).                                               |
| EP-M3a            | `e506acbd` | Hosted `lint-test` run 50401933826 passed (full coverage suite).                                               |
| EP-M3b            | `d3618c78` | Local `make test`: 3194 passed, 11 skipped, 95 snapshots, 503.04 s; local `make typecheck` passed.             |
| EP-M4             | `fc0cb864` | Local `make test`: 3214 passed, 11 skipped, 95 snapshots, 691.93 s (retry after shared-host timeout).          |
| EP-M5             | `3680214f` | Local `make test`: 3228 passed, 11 skipped, 95 snapshots, 513.76 s.                                            |
| EP-M6a            | `73245b6e` | Hosted `lint-test` run 50433870279 passed (full coverage suite).                                               |
| EP-M6b            | `e1324635` | Hosted `lint-test` run 50435512177 passed (full coverage suite).                                               |
| EP-M7             | `8cb4f39d` | Local `make test`: 3238 passed, 11 skipped, 95 snapshots, 704.94 s; hosted `lint-test` run 50492737221 passed. |
| Assessment repair | `82527d41` | Local `make test`: 3265 passed, 11 skipped, 95 snapshots, 519.68 s; hosted `lint-test` run 50508311214 passed. |
| Follow-up repair  | `f022be91` | Local `make test`: 3268 passed, 11 skipped, 95 snapshots, 662.21 s; hosted `lint-test` run 50511293981 passed. |

The EP-M4 first full run timed out on
`tests/test_runtime_object_store_wiring.py::test_create_app_from_env_wires_object_store_for_uploads`
under shared-host load; the test passed alone in 3.63 s and the recorded full
retry passed. The EP-M3a local timeout and isolated rerun are recorded above,
with the hosted full-suite run supplying the independent milestone result.

## Interfaces and dependencies

At the end of EP-M5 the public surface of `episodic/request_correlation.py` is
as specified under EP-M1, except that outbound client helpers live in
`episodic/request_correlation_http.py` and are not re-exported by the facade.
`episodic.logging.configure_logging` gains one keyword-only, defaulted
parameter, `context_fields`.

`ApiDependencies`, `RuntimeConfig`, `WorkerRuntimeConfig`, and
`OpenAICompatibleLLMConfig` each gain trailing defaulted fields as specified in
their milestones.

Dependency changes in `pyproject.toml`:

```plaintext
falcon-correlate[celery,httpx]>=0.2.0,<0.3.0     (new)
femtologging==0.2.0b1                            (replaces the Git commit pin)
```

No port protocol changes: `episodic/canonical/ports.py`,
`episodic/llm/ports.py`, `episodic/cost/ports.py`,
`episodic/observability/_ports.py`, and `episodic/metrics_ports.py` are
untouched.
