# Episodic Helm chart

This chart deploys the Episodic HTTP service for Nile Valley preview and GitOps
workflows.

The chart supports non-secret environment variables through `config`, existing
Kubernetes Secrets through `existingSecretName`, and External Secrets Operator
resources through `externalSecret`.

`secretEnvFromKeys` maps environment variable names to keys inside the resolved
Secret. Each entry uses the object form:

```yaml
secretEnvFromKeys:
  DATABASE_URL:
    key: database-url
    optional: false
```

When `optional` is omitted, the chart falls back to `allowMissingSecret`.

`externalSecret.creationPolicy` defaults to `Owner`. With this setting, the
target Secret rendered by `templates/externalsecret.yaml` through
`include "episodic.secretName" .` is owned by the ExternalSecret and is deleted
when that ExternalSecret is removed. Use `Merge` or `None` when the Secret
lifecycle should be managed outside this release.

When `ingress.enabled` is true, the chart also renders a Traefik `Middleware`
named `<fullname>-correlation` and references it from the Ingress. The
middleware removes any client-supplied correlation header (`X-Correlation-ID`
by default, configurable through `ingress.correlationMiddleware.headerName`) so
the API generates a fresh identifier unless its trusted-source range accepts
one. Set `ingress.correlationMiddleware.enabled` to `false` when another edge
component generates the header. When `ingress.correlationMiddleware` is enabled,
`ingress.correlationMiddleware.headerName` must match
`config.API_CORRELATION_HEADER_NAME` (case-insensitively), and rendering fails
if `secretEnvFromKeys` maps `API_CORRELATION_HEADER_NAME`, because explicit
secret environment variables would override the ConfigMap and could
desynchronize the stripping header; configure the header through
`config.API_CORRELATION_HEADER_NAME` instead, or disable the middleware. If
`ingress.annotations` already sets
`traefik.ingress.kubernetes.io/router.middlewares`, the chart prepends the
correlation middleware to the operator's list unless it is already present,
instead of dropping the reference or duplicating it.

## Recovery sweep CronJob

The chart can schedule `episodic-run-recovery sweep` to fail generation runs
whose worker disappeared. The sweep is disabled by default, and the local
preview never enables it because that preview applies migrations by hand.

`runRecovery` has these values:

| Value                  | Default         | Purpose                                                                                  |
| ---------------------- | --------------- | ---------------------------------------------------------------------------------------- |
| `enabled`              | `false`         | Render the recovery `CronJob`.                                                           |
| `observeOnly`          | `true`          | Report findings without reclaiming runs.                                                 |
| `schedule`             | `"*/5 * * * *"` | Cron expression in `Etc/UTC`, also sent to heartbeat monitoring.                         |
| `operationalOwner`     | `""`            | Required non-empty owner, rendered as an annotation and `GENERATION_RUN_RECOVERY_OWNER`. |
| `alertRouteVerifiedOn` | `""`            | Required ISO date when `observeOnly` is `false`, rendered as an annotation.              |
| `maxReclaim`           | `20`            | Passed to `--max-reclaim`; the sweep refuses to act if more leases are reclaimable.      |
| `alerting.provider`    | `log`           | Alert provider, either `log` or `sentry`.                                                |
| `alerting.environment` | `""`            | Scope reported to the provider; the empty value means `production` in the command.       |
| `resources`            | `{}`            | Optional container resource requests and limits for the CronJob.                         |

The CronJob runs with `concurrencyPolicy: Forbid`, a 120-second starting
deadline, a 240-second active deadline, no Job retries, and history limits of
one successful and three failed Jobs. Its Pod reuses the Deployment image, pull
secrets, service account, and security contexts. It mounts `DATABASE_URL` from
the resolved Secret, and mounts `SENTRY_DSN` only when `alerting.provider` is
`sentry`; rendering fails if a needed key is missing from `secretEnvFromKeys`.
It also copies only the chart `volumeMounts` whose `mountPath` equals, is a
parent of, or is below `config.PRICING_SNAPSHOT_DIRECTORY` (default
`/app/config/pricing-snapshots`, including a `subPath` file card), plus any
absolute mount path listed in `runRecovery.allowedVolumeMounts` (for example
`/etc/ssl/postgresql`), with the `volumes` they reference, so a volume-supplied
pricing catalogue or database certificate is readable without mounting
unrelated volumes such as `/tmp`. When the CronJob is enabled,
`config.PRICING_SNAPSHOT_DIRECTORY` and every `mountPath` are normalized with
Helm's canonical path cleaning, both must be absolute paths without any `..`
path segment (lexical cleaning can differ from runtime filesystem resolution
across symlinks), and the rendered environment value and selected `mountPath`
use the normalized form so equivalent paths such as `/srv/./pricing/` and
`/srv/pricing` match. Rendering fails on a `secretEnvFromKeys` entry for
`PRICING_SNAPSHOT_DIRECTORY` and on a copied mount that uses `subPathExpr`. The
CronJob's Pod template carries the chart's `nodeSelector`, `affinity`, and
`tolerations`. The CronJob and its Job and Pod templates use the recovery-only
`app.kubernetes.io/name: <fullname>-run-recovery` label, never the API selector
labels, so deleting Jobs by that label does not select the API Deployment.

### Rollout order

1. Deploy the API release that carries the execution deadline, and wait one
   full lease period before enabling recovery.
2. Enable the CronJob in observe-only mode with an operational owner:
   `--set runRecovery.enabled=true --set runRecovery.operationalOwner="..."`.
   When using Sentry, also add `secretEnvFromKeys.SENTRY_DSN`,
   `runRecovery.alerting.provider=sentry`, and the alert environment. If the
   pricing catalogue lives on a volume rather than in the image, declare its
   `volumeMounts`/`volumes` entries covering
   `config.PRICING_SNAPSHOT_DIRECTORY` before enabling the CronJob.
3. Configure the alert provider's route to the named owner. Run
   `episodic-run-recovery alert-test` with the deployment's settings, and have
   the owner acknowledge the test alert.
4. Review a day of observe-only reports, then set `alertRouteVerifiedOn` to
   the acknowledgement date and `runRecovery.observeOnly=false`. Repeat the
   test alert whenever the route, provider, or owner changes.

### Stop procedure

To stop recovery immediately, suspend the CronJob and delete its running Jobs
in this order:

```bash
kubectl patch cronjob <name>-run-recovery -p '{"spec":{"suspend":true}}'
kubectl delete jobs -l app.kubernetes.io/name=<name>-run-recovery
```

Suspension stops the next tick but does not affect a Job that has already
started. Deleting the Jobs sends `SIGTERM` to their Pods, which roll back an
open batch, print a report with outcome `interrupted`, and exit within the
30-second grace period. Batches committed before the stop stand. The CronJob's
name and the Job and Pod label are the chart's full name with its last
character trimmed as needed to append `-run-recovery` within 52 characters.
`helm upgrade --set runRecovery.enabled=false` also removes the CronJob and its
Jobs, but takes longer to apply.
