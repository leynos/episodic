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
