# Local k3d preview and Nile Valley integration design

This document records how Episodic integrates with Nile Valley preview and
GitOps workflows.

## Scope

The integration provides four deployable surfaces:

- a Falcon ASGI health surface served through the Granian runtime entrypoint;
- a production container image that runs as a non-root user;
- a Helm chart under `charts/episodic`; and
- local `k3d` preview orchestration under `scripts/local_k8s.py`.

The design follows the existing hexagonal boundary. Health semantics live in
`episodic.canonical.health`; the Falcon adapter maps those observations to the
HTTP JSON contract and status codes. Container, Helm, and local Kubernetes
files remain deployment adapters and do not introduce domain dependencies on
infrastructure.

## Runtime contract

The production HTTP process is:

```shell
granian episodic.api.runtime:create_app_from_env --interface asgi --factory --host 0.0.0.0 --port 8080
```

The runtime requires `DATABASE_URL`. The `/health/live` endpoint reports that
the process has booted, while `/health/ready` reports infrastructure readiness.
The current readiness observer checks database connectivity and returns
`503 Service Unavailable` when the check fails.

## Container image

The Dockerfile builds an Episodic wheel in a builder stage and installs it into
a slim runtime stage. The runtime stage:

- exposes port `8080`;
- runs Granian with the factory target above;
- creates and uses a non-root `episodic` user; and
- declares a `HEALTHCHECK` against `http://127.0.0.1:8080/health/live`.

Docker smoke tests are opt-in because agent environments may not expose a
Docker daemon. Set `EPISODIC_RUN_DOCKER_TESTS=1` when validating a live image
locally.

## Helm chart

`charts/episodic` is the application chart consumed by Nile Valley preview and
GitOps workflows. The chart renders Deployment, Service, ConfigMap, optional
Ingress, optional ExternalSecret, optional PodDisruptionBudget, and
ServiceAccount resources.

Values follow the Nile Valley example chart conventions:

- `config` holds non-secret environment variables;
- `existingSecretName` reuses an operator-managed Kubernetes Secret;
- `secretEnvFromKeys` maps environment variable names to Secret keys;
- `allowMissingSecret` is the fallback optional flag for Secret keys;
- `externalSecret` renders External Secrets Operator resources; and
- `container.livenessProbe` and `container.readinessProbe` default to the
  Episodic health endpoints.

`secretEnvFromKeys` uses object entries. This preserves explicit
`optional: false` values even when `allowMissingSecret` is `true`.

The chart accepts `volumes` and `volumeMounts` values and passes them through
to the Deployment pod and container specifications; the recovery CronJob copies
only the mounts at, above, or below `config.PRICING_SNAPSHOT_DIRECTORY`
(including a `subPath` card) plus any absolute mount path listed in
`runRecovery.allowedVolumeMounts`, and their referenced volumes; when enabled
it normalizes both paths, requires them to be absolute, rejects `..` segments,
and rejects copied `subPathExpr` mounts. The CronJob's Pod template also
carries the chart's `nodeSelector`, `affinity`, and `tolerations`. Since the
application container keeps `readOnlyRootFilesystem` enabled, deployments must
mount writable storage at any path that needs writes. The local values mount an
`emptyDir` at `/tmp` for the source-intake object store at
`/tmp/episodic-object-store`. That storage belongs to the application pod;
replacing the pod removes the uploaded blobs while their Postgres metadata
remains, so the source documents need to be uploaded again before they are used
by another generation run.

## Local preview

The local preview command surface is:

```shell
make local-k8s-up
make local-k8s-status
make local-k8s-logs
make local-k8s-down
```

The Make targets call `uv run --group dev scripts/local_k8s.py`. The CLI uses
Cyclopts and delegates to small helper modules for configuration, validation,
command construction, and orchestration.

`local-k8s-up` validates the required tools, creates or reuses the configured
local cluster, builds and imports the local image unless skipped, creates the
application namespace and Secret, applies a local-only Postgres Service and
StatefulSet, installs the chart with `charts/episodic/values.local.yaml`, and
waits for Helm readiness. The default provider is Docker plus `k3d`; rootless
Podman hosts can use
`make local-k8s-up LOCAL_K8S_ENGINE=podman LOCAL_K8S_PROVIDER=kind`.

The application Secret manifest is generated with its credentials in
`stringData` and applied through `kubectl apply -f -` on standard input. The
runner therefore keeps credential values out of command arguments, which it may
print in dry-run mode or expose in a failed-command diagnostic. The optional
OpenAI base URL and API key are included together.

When a configured `k3d` cluster already exists, `local-k8s-up` inspects the
cluster's host port mappings and fails clearly if the existing ingress port
does not match the requested port. Kind previews use `kubectl port-forward`
instead of a cluster host-port mapping, so existing kind clusters created with
the old host-port model are rejected and should be recreated.
`local-k8s-status` and `local-k8s-logs` first check that the cluster exists, so
calling them before `local-k8s-up` prints a clear missing-cluster message
instead of surfacing a raw `kubectl` traceback.

The default preview values are intentionally local-only:

- cluster: `episodic-preview`;
- namespace: `episodic`;
- image: `localhost/episodic:local`;
- ingress host: `episodic.localhost`;
- ingress port: `8088` for `k3d`, or the suggested local port-forward port for
  kind; and
- Secret name: `episodic-local`.

The default database URL contains local development credentials that match the
local Postgres StatefulSet created by `local-k8s-up`. Production and shared
preview environments must inject real credentials through Kubernetes Secrets or
ExternalSecret resources.

## Validation

Chart output is validated by `tests/test_helm_chart_contract.py` using Helm
linting, Helm template rendering, and a syrupy snapshot for the local manifest.
Local preview helper behaviour is validated by
`tests/test_local_k8s_tooling.py`, which covers command construction,
prerequisite validation, Postgres bootstrap ordering, ingress-port conflict
handling, and idempotent missing-cluster handling without requiring a live
Kubernetes cluster. The Cyclopts command surface is covered by the pytest-bdd
scenario in `tests/features/local_k8s_preview.feature`.

Full milestone validation uses:

```shell
make check-fmt
make typecheck
make lint
make markdownlint
make nixie
make test
```
