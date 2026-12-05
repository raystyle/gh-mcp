"""Observability layer: gating, and the metrics middleware. No SDK or network needed."""

from __future__ import annotations

import logging
import os
import sys
from typing import Any, ClassVar

import pytest

from gh_mcp import observe


def test_disabled_when_url_unset(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.delenv(observe.URL_ENV, raising=False)
    observe._initialized = False
    assert observe.observability_enabled({}) is False
    assert observe.init({}) is False


def test_enabled_reads_env(monkeypatch: pytest.MonkeyPatch):
    assert observe.observability_enabled({observe.URL_ENV: "http://o:5080"}) is True
    monkeypatch.setenv(observe.URL_ENV, "http://o:5080")
    assert observe.observability_enabled() is True


def test_semconv_opt_in_defaults_to_http(monkeypatch: pytest.MonkeyPatch):
    """init() sets the httpx stable-semconv opt-in unless the operator already set it."""
    monkeypatch.setenv(observe.URL_ENV, "http://o:5080")
    monkeypatch.delenv("OTEL_SEMCONV_STABILITY_OPT_IN", raising=False)
    observe._initialized = False

    # Stub the SDK and OTel imports so the side effect is observable without
    # real exporters (the observability extra is not installed in dev).
    import types

    fake_sdk = types.ModuleType("openobserve")
    fake_sdk.openobserve_init = lambda: None  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "openobserve", fake_sdk)
    fake_logs = types.ModuleType("opentelemetry.sdk._logs")
    fake_logs.LoggingHandler = logging.NullHandler  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "opentelemetry.sdk._logs", fake_logs)

    assert observe.init() is True
    assert os.environ["OTEL_SEMCONV_STABILITY_OPT_IN"] == "http"

    monkeypatch.setenv("OTEL_SEMCONV_STABILITY_OPT_IN", "http/dup")
    observe._initialized = False
    observe.init()
    assert os.environ["OTEL_SEMCONV_STABILITY_OPT_IN"] == "http/dup"  # setdefault: operator wins


def test_install_is_noop_when_uninitialized():
    class FakeServer:
        middleware: ClassVar[list[Any]] = []

    server = FakeServer()
    observe._initialized = False
    observe.install(server)
    assert server.middleware == []


# ---------- ToolMetricsMiddleware ----------


class FakeHistogram:
    def __init__(self) -> None:
        self.values: list[tuple[float, dict[str, Any]]] = []

    def record(self, value: float, attributes: dict[str, Any]) -> None:
        self.values.append((value, attributes))


class FakeCounter:
    def __init__(self) -> None:
        self.values: list[dict[str, Any]] = []

    def add(self, amount: int, attributes: dict[str, Any]) -> None:
        self.values.append(attributes | {"__amount": amount})


class FakeMeter:
    def __init__(self) -> None:
        self.duration, self.calls, self.errors = (
            FakeHistogram(),
            FakeCounter(),
            FakeCounter(),
        )

    def create_histogram(self, name: str, unit: str = "") -> FakeHistogram:
        return self.duration

    def create_counter(self, name: str) -> FakeCounter:
        return self.calls if name == "mcp.requests" else self.errors


class FakeCtx:
    def __init__(self, method: str, params: dict[str, Any] | None = None) -> None:
        self.method = method
        self.params = params


class FakeResult:
    def __init__(self, is_error: bool = False) -> None:
        self.isError = is_error


@pytest.fixture
def metrics(monkeypatch: pytest.MonkeyPatch):
    fake = FakeMeter()
    monkeypatch.setattr("opentelemetry.metrics.get_meter", lambda name: fake)
    return observe.ToolMetricsMiddleware(), fake


@pytest.mark.anyio
async def test_success_records_duration_and_ok_counter(metrics):
    middleware, fake = metrics
    result = await middleware(
        FakeCtx("tools/call", {"name": "search_repositories"}),
        lambda ctx: _ok(FakeResult()),
    )
    assert result is not None
    assert fake.calls.values == [
        {
            "mcp.method": "tools/call",
            "mcp.tool": "search_repositories",
            "status": "ok",
            "__amount": 1,
        }
    ]
    assert fake.errors.values == []
    assert len(fake.duration.values) == 1
    assert fake.duration.values[0][1]["mcp.tool"] == "search_repositories"


@pytest.mark.anyio
async def test_in_band_tool_error_counts_as_error(metrics):
    middleware, fake = metrics
    await middleware(
        FakeCtx("tools/call", {"name": "graph_build"}),
        lambda ctx: _ok(FakeResult(is_error=True)),
    )
    assert fake.errors.values == [{"mcp.method": "tools/call", "mcp.tool": "graph_build", "__amount": 1}]
    assert fake.calls.values[0]["status"] == "error"


@pytest.mark.anyio
async def test_exception_counts_as_error_and_reraises(metrics):
    middleware, fake = metrics
    with pytest.raises(RuntimeError, match="boom"):
        await middleware(FakeCtx("tools/list"), _raise)
    assert fake.errors.values == [{"mcp.method": "tools/list", "__amount": 1}]
    assert fake.calls.values == []  # the call counter only counts completed calls
    assert len(fake.duration.values) == 1


@pytest.mark.anyio
async def test_streaming_methods_are_not_measured(metrics):
    middleware, fake = metrics
    result = await middleware(FakeCtx("subscriptions/listen"), lambda ctx: _ok(FakeResult()))
    assert result is not None
    assert fake.calls.values == []  # SSE lifetime must not pollute latency metrics
    assert fake.errors.values == []
    assert fake.duration.values == []


@pytest.mark.anyio
async def test_non_tool_method_has_no_tool_attribute(metrics):
    middleware, fake = metrics
    await middleware(FakeCtx("ping"), lambda ctx: _ok(FakeResult()))
    assert fake.calls.values[0] == {"mcp.method": "ping", "status": "ok", "__amount": 1}
    assert "mcp.tool" not in fake.calls.values[0]


async def _ok(result: Any) -> Any:
    return result


async def _raise(_ctx: Any) -> Any:
    raise RuntimeError("boom")
