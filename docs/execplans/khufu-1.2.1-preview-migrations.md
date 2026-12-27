# Khufu 1.2.1. Migrate a fresh Episodic preview before serving requests

Status: APPROVED after peer review under the owner's implementation mandate.

## Purpose and conformance basis

An empty preview must support creating and retrieving a series profile. Follow
Khufu roadmap 1.2.1 and design sections 3.1 and 16, Episodic
[preview design](../local-k3d-preview-design.md) sections on Helm and local
Kubernetes, and the [developer guide](../developers-guide.md) sections on
container previews and database migrations. Preserve ADR-033's single replica
and Recreate strategy. Keep the existing HTTP and readiness contracts.

## Context and orientation

The witness used Episodic `93d0a3bfbb4b83967c4b21ed84f7fd47f3debb5c` and Khufu
planning checkpoint `e601c878779f02b8105a1d91a4d7293c8b3b1d30`. The Dockerfile
copies Alembic scripts to the builder. The final image contains the virtual
environment and pricing data. Its installed migration check uses temporary
PGlite. The preview orchestration in `scripts/local_k8s/orchestration.py`
applies a Secret and an empty PostgreSQL dependency before Helm. The chart
starts the API without applying revisions. The test helpers resolve paths from
the checkout. The installed package needs an explicit, image-relative script
location.

The [migration tooling plan](2-2-2-migration-tooling-with-alembic.md) allowed
12 files and 600 net lines of code. No repeated budget increase was identified.
Here the chart contract tests already render Helm and snapshot local manifests.
Reuse them and the deployed API case from
`tests/steps/source_intake_api_helpers.py`.

## Constraints and risks

Only an explicit preview switch on a fresh, verified disposable cluster may
enable migration. Leave default, shared and production deployments unchanged.
Never migrate automatically on API startup. Never trust a hostname as proof of
ownership. Do not expose credentials in argv, logs, traces or fixtures. Exclude
production upgrades, new revisions, new dependencies and Khufu engine changes.
A failed migration must prevent application startup. Restrict retries inside
the entry point to transient connection failures before upgrade. Kubernetes
retries failed init containers. Every attempt must repeat the guard and refuse
an unsafe partial state before migration.

## Tolerances (exception triggers)

Use `git diff --numstat 93d0a3b` with new files staged. Count additions minus
deletions independently. Allow 360 code lines for the guard, executable build
steps, unit and behavioural tests and snapshots including 60 contingency, 120
configuration lines for chart descriptors including 25 contingency and 90
documentation lines for both guides and the design including 20 contingency.
Exclude ExecPlans. Reassess before exceeding any category or altering scope.

## Verification plan

Model an authenticated, freshly provisioned preview with its dedicated Service,
Secret and database. The allowed sequence is empty or previously migrated,
upgrade, verified head, then API startup. Invalid input must produce zero
connections. A failed upgrade must produce zero serving containers. Repeating a
successful upgrade preserves data. Trust the checked Kubernetes identity,
namespace isolation, the shipped Alembic graph and PostgreSQL transactions. Use
generated malformed inputs and fault injection for the guard, rendered chart
checks for wiring and a live run for persistence. These integration
observations do not warrant a solver.

## Plan of work and milestones

### EP-M1. Make migration available only for an explicit local preview

Start with failing tests in `tests/test_helm_chart_contract.py` and
`tests/test_preview_migrations.py`. Add the revision tree and `alembic.ini` to
the final image under `/app`. Use a small application-owned Python entry point
to run Alembic upgrade to head against those assets. Check the installed
revision against the packaged head before returning success.

Validate the local environment and parse the SQLAlchemy URL before any I/O.
Require the preview's asyncpg driver, postgres Service, port 5432, episodic
database and user, and a non-empty password. Reject query overrides, fragments,
alternate hosts, missing settings and malformed encodings. Construct the
connection from validated components with fixed addressing. Pass the open
connection via Alembic configuration attributes as supported by
`alembic/env.py`. Disable SQL parameter logging and sanitize failures before
output. Test generated credential canaries on success and failure. Generate
valid URLs with escaped credentials and malformed variants using Hypothesis.
Assert that valid inputs reach the intended connection and rejected inputs
never reach it. After connecting, inspect the application schema. Refuse a
non-empty unversioned schema, a missing or ambiguous version row on an existing
version table, and any revision outside the packaged history. Exercise a
recognized older revision, an empty schema and a current head.

Add a boolean `localPreviewMigrations` to chart values and schema, default
false. Require explicit opt-in alongside the local overlay. Fail rendering for
non-local configuration, missing or optional database bindings, multiple
replicas or a rolling strategy. Render a single init container reusing the
application image, security posture and required database Secret key only. Do
not pass unrelated credentials. Compare default and enabled renders. Test
non-local settings, missing and optional bindings, two replicas and
RollingUpdate independently and in combination. Require default renders to omit
migration. Check the enabled init container receives no envFrom, bearer or
provider key. Demonstrate failure when the key is perturbed, a second Secret is
injected or the guard is removed. Document usage and the disposable-cluster
precondition in both guides and the preview design. Include pytest-bdd cases
covering refused and accepted targets.

### EP-M2. Exercise an installed candidate on rootless kind

Use the [Khufu baseline procedure][baseline] with the new Episodic revision, a
fresh private kubeconfig and unique tag. Verify the node ID, API endpoint,
public CA and authenticated kube-system UID before mutation and deletion. The
caller must record the created namespace, Service and StatefulSet UIDs and
recheck them before enabling migration. Require a ClusterIP Service without
external addresses, matching the dedicated selector and port. Inspect every
EndpointSlice for the Service and verify its Service owner UID. Require at
least one ready endpoint. Every address must match the referenced local Pod IP,
with matching namespace, Pod name and target reference UID. Require that Pod's
controller owner UID to match the recorded StatefulSet. Reject mixed, external,
missing or ambiguous endpoints. Repeat the checks before restart. A DNS name
cannot establish ownership. Abort on any mismatch. Use generated credentials
through stdin and keep only sanitized observations.

[baseline]: https://github.com/leynos/khufu/blob/e601c878779f02b8105a1d91a4d7293c8b3b1d30/docs/execplans/roadmap-1.2.1.md

## Concrete steps

Run from the isolated Episodic checkout with managed CPython 3.14.

```sh
uv run --locked pytest -q tests/test_helm_chart_contract.py tests/test_preview_migrations.py
helm lint charts/episodic -f charts/episodic/values.local.yaml --set localPreviewMigrations=true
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

Use a clean candidate checkout and the baseline's private temporary directory,
kubeconfig and verified cluster. Reject occupied tags and archives. Build, save
and verify the image before loading. Verify the loaded image ID with the node
runtime. Repeat the caller checks after PostgreSQL bootstrap before running
Helm.

```sh
set -eo pipefail
export KIND_EXPERIMENTAL_PROVIDER=podman
tag="khufu-$(git rev-parse --short=12 HEAD)-$cluster"
image="localhost/episodic:$tag"
archive="$TMPDIR/episodic-local-image.tar"
if podman image exists "$image"; then exit 1; else test "$?" = 1; fi
test ! -e "$archive"
podman build --tag "$image" .
podman save --output "$archive" "$image"
id=$(podman image inspect --format '{{.Id}}' "$image")
test "$(tar -xOf "$archive" manifest.json | jq -er '.[0].Config')" = "$id.json"
kind load image-archive "$archive" --name "$cluster"
podman exec "$cluster-control-plane" crictl images -o json | jq -e --arg id "sha256:$id" '.images | any(.id == $id)'
```

Deploy after the ownership check. Run the forward in its own terminal.

```sh
helm --kube-context "kind-$cluster" upgrade --install episodic charts/episodic -n episodic \
  -f charts/episodic/values.local.yaml --set-string image.tag="$tag" \
  --set localPreviewMigrations=true --wait --timeout 5m
kubectl -n episodic exec postgres-0 -- psql -U episodic -d episodic -Atc 'select version_num from alembic_version'
kubectl -n episodic port-forward --address 127.0.0.1 svc/episodic :80
```

Stop the first forward after the HTTP checks. Recheck ownership, then run the
following commands and use the newly assigned loopback port.

```sh
kubectl -n episodic rollout restart deployment/episodic
kubectl -n episodic rollout status deployment/episodic --timeout=5m
kubectl -n episodic port-forward --address 127.0.0.1 svc/episodic :80
```

## Validation and acceptance

Require zero gate exits. Compare the database revision with the candidate's
Alembic head. Verify the writable temporary mount, both health checks and
authenticated POST and GET on `/v1/series-profiles` with HTTPX over the actual
loopback forward. Disable environment proxies and redirects. Read the bearer
into memory without printing it. Require 201 then 200 and the created ID among
the items. Restart the preview Deployment. Require a different application Pod
UID and a new successful init container ID with exit zero. Map both init and
API image references through the runtime to the loaded image ID before and
after restart. Require the same PostgreSQL Pod UID, database OID, revision and
profile ID afterwards. In a separate fresh run, disable migration and reproduce
the missing table. In isolated runs, distinguish an invalid database URL
rejected before connection from a real post-connection failure. For the latter,
create a sentinel table on a fresh unversioned preview database before
installation. Require the schema refusal and an unchanged sentinel. For both
failures observe a failed init attempt and a subsequent retry. Require no API
container ID, previous start or ready endpoint throughout the observation
window. Inspect output for generated canaries in memory and retain no raw logs.
Record image and revision identities, assertions and verified teardown.

## Idempotence and recovery

Stop the owned port forward and repeat identity checks before deleting the
owned cluster. Verify absence. Leave ambiguous targets untouched. Revert the
consumer change to withdraw the feature. Never downgrade a shared database.

## Progress

- [x] 27 December 2026. Reproduced the empty schema on the parent revision.
- [ ] EP-M1. Package and protect local migrations.
- [ ] EP-M2. Verify a new preview and a restart.

## Surprises & discoveries

The rootless preview returned 200 from both health endpoints and 500 from both
profile operations. PostgreSQL reported zero public tables, no Alembic version
table and a missing series_profiles relation.

## Decision log

Keep the migration under consumer control. An explicit switch separates the
verified disposable run from any existing local overlay user.

## Outcomes & retrospective

Only the failure is demonstrated. The correction and parity remain unverified.

## Revision note

Initial draft for review after the failed Khufu baseline.

Peer review added endpoint ownership checks, a schema guard, independent
failure cases, restart identity assertions and pinned reproduction steps.
Approval covers the revised plan. Both implementation milestones remain open.
