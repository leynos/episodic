# ADR-035: Request-correlation propagation

## Status

Accepted, 2026-12-19. Implements roadmap item `4.1.3` ("Integrate request
correlation across HTTP, tasks, and outbound provider calls"). The delivery
record and verification evidence are in the
[execution plan](../execplans/4-1-3-integrate-request-correlation.md).

## Date

2026-12-19.

## Context and problem statement

Operators could not follow one HTTP request through Episodic. The Falcon HTTP
service, Celery workers, in-process generation-run tasks, and outbound
OpenAI-compatible provider calls each logged independently, so a `401` denial,
a provider timeout, and an unmapped `500` could only be correlated by guessing
from timestamps.

This ADR records the decisions that give every inbound HTTP request one
**request correlation identifier**: a short opaque token, by default a UUID
version 7 hex string, created by the service or accepted from a trusted
ingress. The identifier travels on the request context, the response header,
every log record the request produces, Celery task messages, launched
generation runs, and outbound provider requests.

The request correlation identifier is **distinct** from the domain
`correlation_id` already used by the orchestration layer for workflow and
generation-run identifiers. The two have different lifetimes, so they stay
apart by name: log records and configuration use `request_correlation_id`
(D14), and the seam reads the ambient value through
`current_request_correlation_id()`.

## Decision drivers

- End-to-end observability across HTTP, Celery, the in-process launcher, and the
  inference provider.
- No hostile or unbounded identifier can reach headers, logs, or metric labels.
- The trusted-source boundary must fail closed by default.
- One enforced seam for the third-party library so the rest of the tree cannot
  depend on it directly.
- Additive, defaulted configuration and no persisted schema change.

## Requirements

### Functional requirements

- Every inbound request selects a contract-satisfying identifier, stores it on
  `req.context.correlation_id` and the ambient context variable, and echoes it
  in the configured response header when echoing is enabled.
- A request denied by authorization returns its denial response with the same
  correlation header.
- Log records emitted during the request carry `request_correlation_id` as a
  structured field and, in the rendered line, as a trailing suffix.
- Celery tasks published during the request carry the identifier on the wire;
  worker execution restores it and removes it between tasks.
- Outbound `httpx` requests to the inference provider carry the identifier on
  the configured header.
- Runtime configuration covers the header name, trusted ingress source ranges,
  incoming-ID validation, and response-header echoing.

### Technical requirements

- Only the private `episodic/_request_correlation_backend.py` adapter imports
  `falcon_correlate`, enforced by Hecate; the public seam re-exports the names
  other modules use.
- The logging port never imports the seam; it receives the identifier's context
  fields through an injected provider.
- The hard identifier contract is enforced unconditionally, regardless of
  configuration.
- The selection counter uses only bounded labels; the identifier never becomes a
  metric label.

## Options considered

### Option A: One `falcon-correlate` dependency behind a single seam

Depend on `falcon-correlate[celery,httpx]>=0.2.0,<0.3.0` from PyPI, wrapping
its middleware and Celery signal configuration behind the
`episodic/request_correlation.py` facade. `uv.lock` pins the exact version. The
library owns the context-variable token lifecycle, CIDR validation,
per-application `rpc://` handling, and bounded selection events.

### Option B: Application-owned context variable and hand-rolled propagation

Keep an application context variable, hand-write Falcon middleware, Celery
signal handlers, and an `httpx` request hook. This removes the third-party
dependency but duplicates the token lifecycle and the subtle integration points
the library already gets right.

| Topic                 | Option A                     | Option B                             |
| --------------------- | ---------------------------- | ------------------------------------ |
| Maintenance burden    | Low; upstream owns mechanics | High; application-owned integrations |
| Supply-chain exposure | One single-author dependency | None for correlation                 |
| Behaviour parity      | Shared defaults and tests    | Application-specific behaviour       |

_Table 1: Comparison of correlation-propagation options._

Option A is accepted (D1, D2, D3). The single-author dependency is a low risk:
the package is a pure-Python wheel, and the only import boundary is the seam's
private backend adapter. Outbound clients use `httpx.AsyncClient`'s native
transport wiring plus a request event hook so environment proxy variables and
`NO_PROXY` continue to work; `AsyncCorrelationIDTransport` is not used for
owned clients.

## Decision outcome / proposed direction

The public request-correlation seam is `episodic/request_correlation.py` (D2);
it re-exports the settings model, hard identifier contract, ambient reads,
logging field provider, Falcon middleware factory, and Celery configuration
call from private responsibility modules. Only the private
`episodic/_request_correlation_backend.py` adapter imports `falcon_correlate`.
The outbound client helpers live in `episodic/request_correlation_http.py` and
depend on the seam; the seam does not import them. Hecate enforces the boundary
with a `request_correlation` group covering `episodic.request_correlation`,
`episodic.request_correlation_http`, and `episodic._request_correlation`, and an
`outbound_adapter` allowance for the OpenAI-compatible adapter.

Configuration rejects malformed HTTP header names and names that collide with
W3C trace headers or standard transport, authentication, or provider headers
such as `Authorization` and `Content-Type`. Outbound clients accept an injected
identifier provider, defaulting to `current_request_correlation_id`, and build
the native `httpx.AsyncClient` transport so environment proxy routing and
default connection-pool limits are preserved. The owned and retrofitted paths
share one request-hook injector.

The Falcon correlation middleware is registered **first**, ahead of
`AuthorizationMiddleware`, so the identifier exists before any authorization
decision is logged; because Falcon runs `process_response` in reverse, it also
echoes the header last (D4). `configure_celery_correlation(app)` is called in
the worker composition root after `app.conf.update(...)` and before task
registration (D4).

The logging port attaches the identifier as a structured field from an injected
provider (D5), rather than importing the seam. `configure_logging` gains a
keyword-only `context_fields` provider that the port applies explicitly to
every registered `LoggerHandle`; each handle owns its provider, and `_emit` and
`log_event` call it on the producer thread and pass a non-empty mapping as
`extra=`. A port-owned callable formatter renders `request_correlation_id=<id>`
only when the field is present, so records emitted outside a request are
unchanged. The adapter's client is built through
`build_correlated_async_client`, and injected clients can be retrofitted with
`correlate_client` (D10). Selection events are buffered per request by a
middleware wrapper and flushed only after the inner middleware installs the
identifier, then forwarded to the bounded counter
`http.request_correlation.selections` with `outcome`, `trust`, and `header`
labels (D11). The metrics emitter catches sink failures and delegates to a
dedicated warning emitter, which logs one bounded warning through
`log_warning_without_context` with the metric name and exception type, never
the identifier, and does not alter the HTTP response. The no-context helper
omits the handle's provider without mutating the correlation-id context
variable, so the caller's ambient value stays unchanged while the emitted
metric log record still carries the selected `request_correlation_id`.

The hard identifier contract (D9) is enforced at the seam: every identifier
must match `^[A-Za-z0-9_-]{1,64}$`, and when `validate_incoming_ids` is enabled
(the default) a trusted incoming identifier must also pass
`default_uuid_validator`. The contract never relaxes below the pattern.
Generated identifiers are UUIDv7 hex values and satisfy both.

### Trusted-source security model

Falcon's `Request.remote_addr` is the ASGI scope client address, which is the
TCP peer. Behind Traefik, that peer is a Traefik **pod** IP from the cluster
pod CIDR, not the end client; pod IPs change on every rollout, restart, or
autoscale event, and both node pools autoscale. The only stable superset is the
cluster-wide pod CIDR, which would trust **every pod in every namespace**; the
chart ships no `NetworkPolicy`, so any pod can reach the Service. Listing the
pod CIDR is therefore **not a supported configuration**. Trusted sources mean
the ingress or proxy source range, not the end client.

Because Traefik relays `X-Correlation-ID` verbatim, the chart ships a Traefik
Headers `Middleware` that removes any client-supplied header at the edge (Risk
R2), so the API generates a fresh identifier. Traefik treats an empty
`customRequestHeaders` value as removal; it has no stock per-request UUID
generator. The honest operator options are to overwrite the identifier at the
edge with a proxy or plugin that generates it (disable the chart middleware and
configure `API_CORRELATION_TRUSTED_SOURCES`), or to trust nothing and let the
service generate one. The default `trusted_sources` is empty. The hard contract
ensures that even a trusted ingress cannot supply a hostile value. When an
operator already sets `traefik.ingress.kubernetes.io/router.middlewares`, the
chart prepends its stripping middleware to that list instead of dropping the
reference, and rendering fails if the middleware's `headerName` differs from
`config.API_CORRELATION_HEADER_NAME` (case-insensitively) or if
`secretEnvFromKeys` maps `API_CORRELATION_HEADER_NAME`, because an explicit
secret environment variable would override the ConfigMap and could
desynchronize the stripping header.

The identifier is never a metric label (D7): it is a per-request UUID and the
highest-cardinality value in the system. Metric labels stay bounded; the
identifier appears only in structured log fields and headers.

### Celery, `rpc://`, and process-global signals

`configure_celery_correlation(app)` installs process-global Celery signals
(Risk R6). In eager mode `before_task_publish` does not fire and
`task.request.correlation_id` is `None`; a fresh `contextvars.Context()` cannot
express the worker-pre-run sequence, but a shared `Context` driven by sequential
`ctx.run` calls can. The `rpc://` result backend routes results by the
message's `correlation_id` property, so upstream leaves that property as
Celery's own task identifier there, which disables propagation. The worker
refuses an `rpc://` result backend unless
`EPISODIC_CELERY_ALLOW_UNCORRELATED_RPC_BACKEND=true` (D15); with the
acknowledgement it logs a warning and continues. The default of no result
backend correlates.

`femtologging` was upgraded to `0.2.0b1` from PyPI, as its own milestone,
because D5 needs `extra=` and `key_values` (D13); the previous pin was an
unreleased Git commit. The pin is exact and is revisited when 0.2.0 final ships.

### Limits

- **One header name only.** Upstream accepts a single header name, so an Envoy
  or ingress-nginx `x-request-id` would not join. Upstream canonicalizes
  `X-Request-ID` in its metrics.
- **WebSocket connections carry no identifier.**
  `CorrelationIDMiddlewareASGI` defines no `_ws` hooks; no WebSocket code
  exists today, but the TUI API design specifies an event stream.
- **Logs from a bare thread, a greenlet, or a subinterpreter** carry no
  identifier, because they do not inherit the context variable.
- **The identifier is header-only** and invisible to a terminal user; the error
  envelope has no correlation field.
- **`Access-Control-Expose-Headers` is not set** and no CORS middleware exists.
- **A generation run is joined to its request only through logs.** The
  identifier is not persisted on `generation_runs`; a run keeps the identifier
  of the request that launched it, and later persisted events join by `run_id`.

## Goals and non-goals

- Goals:
  - One identifier from HTTP ingress to provider egress, observable in logs.
  - Fail-closed trust defaults and an unconditional hard contract.
  - Additive configuration with no schema change.
- Non-goals:
  - OpenTelemetry trace propagation (`traceparent` and `tracestate` are
    reserved and rejected as a correlation header name).
  - Cross-process W3C context propagation.
  - Persisting the identifier in the database.

## Migration plan

The feature is additive and defaulted. Existing deployments gain generated
identifiers and the response header without configuration; log lines emitted
during a request gain a trailing `request_correlation_id=<id>` suffix.
Operators that want trusted ingress propagation configure
`API_CORRELATION_TRUSTED_SOURCES` and adjust the chart's Traefik `Middleware`;
the chart composes with existing Traefik middleware references and validates
that its stripping header matches the API's configured header. An `rpc://`
Celery result backend fails startup until acknowledged with
`EPISODIC_CELERY_ALLOW_UNCORRELATED_RPC_BACKEND=true`. No database migration is
required.

## Known risks and limitations

- **Single-author dependency at a security boundary.** `falcon-correlate` is a
  0.x library; it is pure Python and bounded by the seam. Re-pin and re-check
  its middleware ordering and selection-event contract on every bump.
- **Trusted-source topology.** The peer address seen by Falcon is the ingress
  pod IP; trusting the pod CIDR is unsupported. See above.
- **`rpc://` silent opt-out.** Refused unless acknowledged (D15).
- **Process-global Celery signals.** Configuring one Celery app configures the
  process; tests and hosts must not mix configured and unconfigured apps in one
  process.
- **Formatter cost.** Rendering the identifier suffix runs in Python for every
  emitted record; the measurement is recorded in the execution plan.

## Outstanding decisions

- Whether to add a correlation field to the API error envelope (an API-contract
  change outside roadmap item 4.1.3).
- Whether to adopt upstream `correlate_client` should
  [falcon-correlate#337](https://github.com/leynos/falcon-correlate/issues/337)
  land a helper that retrofits an existing client.
- When `femtologging` 0.2.0 final ships, move the pin off the pre-release.

## Architectural rationale

The decision keeps one import boundary for a cross-cutting concern, consistent
with ADR 0014's hexagonal enforcement and the central logging port of ADR 0025.
It attaches ambient context at the port where every log call already passes,
without the port importing the correlation seam, and it keeps the request
identifier distinct from the domain `correlation_id` recorded by ADR 0015 and
the orchestration events. The trusted-source model fails closed, and the chart
removes any client-supplied header at the edge, so enabling the feature cannot
hand control of a log-correlating value to an untrusted client.

## References

- [ADR 015: Upload and idempotency ports](adr-0015-upload-and-idempotency-ports.md)
- [ADR 025: Central logging port](adr-0025-central-logging-port.md)
- [ADR 014: Hexagonal architecture enforcement](adr-0014-hexagonal-architecture-enforcement.md)
- [Request-correlation execution plan](../execplans/4-1-3-integrate-request-correlation.md)
- [Users' guide](../users-guide.md)
- [Developers' guide](../developers-guide.md)
