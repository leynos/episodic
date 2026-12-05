"""Falcon ASGI transport for the Prometheus orchestration recorder."""

import typing as typ

from falcon import asgi

if typ.TYPE_CHECKING:
    from .prometheus import PrometheusOrchestrationMetrics


class PrometheusScrapeResource:
    """Serve a recorder's text exposition at the scrape endpoint."""

    def __init__(self, recorder: PrometheusOrchestrationMetrics) -> None:
        """Store the recorder that supplies each scrape."""
        self._recorder = recorder

    async def on_get(self, _req: asgi.Request, resp: asgi.Response) -> None:
        """Respond with a consistent snapshot of the recorder's series."""
        resp.text = self._recorder.render()
        resp.content_type = "text/plain; version=0.0.4; charset=utf-8"


def create_scrape_app(recorder: PrometheusOrchestrationMetrics) -> asgi.App:
    """Build a dedicated ASGI application serving *recorder* at `GET /metrics`."""
    app = asgi.App()
    app.add_route("/metrics", PrometheusScrapeResource(recorder))
    return app
