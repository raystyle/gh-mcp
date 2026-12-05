"""Optional observability: logs, metrics and traces to OpenObserve, gated by environment.

Enable by setting ``OPENOBSERVE_URL`` (plus ``OPENOBSERVE_ORG`` and
``OPENOBSERVE_AUTH_TOKEN``) on the machine running the server. Unset, nothing
here imports an SDK or adds overhead — the server behaves exactly as before.

What is instrumented when enabled:

- every inbound MCP message: a span per request (SDK ``OpenTelemetryMiddleware``,
  tool name and error status included) and a duration histogram + call counter
  here (``mcp.server.request``), so slow or failing tools show up as metrics
  before anyone reads a trace;
- every GitHub API call: an httpx client span (which upstream endpoint, how long);
- the process log: standard ``logging`` records ship as OTLP log records.

The OpenObserve instance is a shared service on the LAN (see
``deploy/openobserve`` in the README); every service authenticates with the same
Basic token and separates itself by ``OTEL_SERVICE_NAME``.
"""

from __future__ import annotations

import logging
import os
import time
from collections.abc import Awaitable, Callable, Mapping
from typing import Any

URL_ENV = "OPENOBSERVE_URL"
ORG_ENV = "OPENOBSERVE_ORG"
TOKEN_ENV = "OPENOBSERVE_AUTH_TOKEN"

_initialized = False


def observability_enabled(env: Mapping[str, str] | None = None) -> bool:
    environ = os.environ if env is None else env
    return bool(environ.get(URL_ENV, "").strip())


def init(env: Mapping[str, str] | None = None) -> bool:
    """Enable all signals. Returns False (and does nothing) when OPENOBSERVE_URL is unset."""
    global _initialized
    environ = os.environ if env is None else env
    if _initialized or not observability_enabled(environ):
        return _initialized
    try:
        from openobserve import openobserve_init
    except ImportError:  # pragma: no cover - the extra is optional
        logging.getLogger(__name__).warning(
            "OPENOBSERVE_URL is set but openobserve-python-sdk is not installed; "
            "observability stays off. Install with: uv sync --extra observability"
        )
        return False

    # httpx instrumentation defaults to the legacy http.client.duration metric
    # in milliseconds; opt in to the stable http.client.request.duration
    # (seconds, consistent with mcp.request.duration) so dashboards can read
    # both histograms in one unit.
    os.environ.setdefault("OTEL_SEMCONV_STABILITY_OPT_IN", "http")

    openobserve_init()

    # Bridge standard logging into OTLP log records. Root-level so httpx,
    # uvicorn and our own modules all ship; WARNING floor keeps volume sane.
    from opentelemetry.sdk._logs import LoggingHandler

    handler = LoggingHandler()
    handler.setLevel(logging.WARNING)
    logging.getLogger().addHandler(handler)

    _initialized = True
    return True


class ToolMetricsMiddleware:
    """Duration histogram and call/error counters per MCP method and tool.

    Spans (the SDK's OpenTelemetryMiddleware) tell you *why* a call failed;
    these counters tell you *that* it is failing, cheaply and continuously.

    Streaming and notification-style methods are skipped: an open SSE stream
    (`subscriptions/listen`) would otherwise dominate every latency ranking
    with its connection lifetime, and notifications carry no result to grade.
    """

    SKIP_METHODS = frozenset({"subscriptions/listen", "notifications/cancelled", "notifications/initialized"})

    def __init__(self) -> None:
        from opentelemetry import metrics

        meter = metrics.get_meter("gh-mcp")
        self.duration = meter.create_histogram("mcp.request.duration", unit="s")
        self.calls = meter.create_counter("mcp.requests")
        self.errors = meter.create_counter("mcp.errors")

    async def __call__(
        self,
        ctx: Any,
        call_next: Callable[[Any], Awaitable[Any]],
    ) -> Any:
        if ctx.method in self.SKIP_METHODS:
            return await call_next(ctx)
        name = ctx.params.get("name") if isinstance(ctx.params, dict) else None
        attributes = {"mcp.method": ctx.method}
        if isinstance(name, str):
            attributes["mcp.tool"] = name
        start = time.perf_counter()
        try:
            result = await call_next(ctx)
        except Exception:
            self.errors.add(1, attributes)
            self.duration.record(time.perf_counter() - start, attributes)
            raise
        # Tool errors are reported in-band (isError), not as exceptions: read them
        # back from the result so failed calls count even when the call "succeeded".
        error = bool(getattr(result, "isError", False)) if ctx.method == "tools/call" else False
        if error:
            self.errors.add(1, attributes)
        self.calls.add(1, attributes | {"status": "error" if error else "ok"})
        self.duration.record(time.perf_counter() - start, attributes)
        return result


def instrument_httpx(client: Any) -> None:
    """Attach OTLP spans to the GitHub API client. No-op when disabled."""
    if not _initialized:  # pragma: no cover - cheap guard
        return
    from opentelemetry.instrumentation.httpx import HTTPXClientInstrumentor

    HTTPXClientInstrumentor().instrument_client(client._client)


def install(server: Any) -> None:
    """Append the metrics middleware. No-op when disabled.

    Spans need no wiring here: the SDK already puts its OpenTelemetryMiddleware
    in every server's chain, and it starts emitting as soon as openobserve_init()
    sets the global TracerProvider.
    """
    if not _initialized:
        return
    server.middleware.append(ToolMetricsMiddleware())  # type: ignore[union-attr]
