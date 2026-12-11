"""Metrics, the `trace_id` `ContextVar`, the ASGI trace middleware and the log filter.

The correlation primitive is one `ContextVar` plus the `X-Trace-Id` HTTP header; the
metrics primitive is `prometheus-client`'s default registry. No OpenTelemetry here
(`todo/021`). `prometheus-client` strips a trailing `_total` from a counter name and
re-adds it on exposition, so `TOOL_CALLS` is scraped as `notekeeper_mcp_tool_calls_total`.
"""

from __future__ import annotations

import logging
import time
import uuid
from collections.abc import Awaitable, Callable
from contextvars import ContextVar
from typing import Any

from mcp.server.mcpserver import Context
from prometheus_client import Counter, Histogram, make_asgi_app
from starlette.datastructures import Headers, MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send

LOG_FORMAT = "%(asctime)s %(levelname)s %(name)s trace=%(trace_id)s %(message)s"

_trace_id: ContextVar[str] = ContextVar("trace_id", default="")

TOOL_CALLS = Counter("notekeeper_mcp_tool_calls", "MCP tool calls.", ["tool", "client", "status"])
TOOL_LATENCY = Histogram(
    "notekeeper_mcp_tool_latency_seconds",
    "MCP tool latency.",
    ["tool"],
    buckets=(0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0),
)
INDEXER_RUNS = Counter("notekeeper_indexer_runs", "Indexer passes.", ["trigger", "status"])
CHUNKS_EMBEDDED = Counter(
    "notekeeper_indexer_chunks_embedded", "Chunks sent to the embedding server."
)
GIT_SYNC = Counter("notekeeper_git_sync", "Background Git sync outcomes.", ["status"])


def current_trace_id() -> str:
    return _trace_id.get()


def _clean_trace_id(raw: str | None) -> str:
    """Printable ASCII only, at most 64 chars: the value is echoed in a response header."""
    return "".join(ch for ch in (raw or "") if 32 < ord(ch) < 127)[:64].strip()


class TraceIdMiddleware:
    """Pure ASGI middleware: no `BaseHTTPMiddleware`, no response buffering."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":  # lifespan: nothing to trace
            await self.app(scope, receive, send)
            return
        trace_id = _clean_trace_id(Headers(scope=scope).get("x-trace-id")) or uuid.uuid4().hex
        token = _trace_id.set(trace_id)

        async def send_with_header(message: Message) -> None:
            if message["type"] == "http.response.start":
                MutableHeaders(scope=message)["X-Trace-Id"] = trace_id
            await send(message)

        try:
            await self.app(scope, receive, send_with_header)
        finally:
            _trace_id.reset(token)


class TraceIdLogFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        # Dynamic record field for `%(trace_id)s`; `mypy --strict` rejects `record.trace_id`.
        setattr(record, "trace_id", current_trace_id() or "-")  # noqa: B010
        return True


def configure_logging() -> None:
    """The one log config: every root line carries `trace=<id>` (`NFR-03`).

    `force=True` matters: `MCPServer.__init__` runs the MCP SDK's own `configure_logging`,
    which installs a rich handler on the root logger at import time (`server.mcp` is built
    at import). Without `force`, `basicConfig` is a silent no-op and that handler wins.
    """
    logging.basicConfig(level=logging.INFO, format=LOG_FORMAT, force=True)
    for handler in logging.getLogger().handlers:
        if not any(isinstance(f, TraceIdLogFilter) for f in handler.filters):
            handler.addFilter(TraceIdLogFilter())


def bind_trace_id(ctx: Context[Any, Any]) -> str:
    """Bind the per-call header; a long-lived MCP session task may not inherit it."""
    request = ctx.request_context.request
    header = request.headers.get("x-trace-id") if request is not None else None
    trace_id = _clean_trace_id(header) or _trace_id.get() or uuid.uuid4().hex
    _trace_id.set(trace_id)
    return trace_id


def metrics_app() -> ASGIApp:
    """One ASGI app, mounted by `__main__.build_app`; never a second uvicorn on 9090."""
    return make_asgi_app()


_CLIENT_LABELS = frozenset({"notekeeper", "smlq_sfw", "unknown"})


def client_metric_label(raw: str) -> str:
    """Bounded `client` label: an external agent may send any `X-Client` (cardinality attack)."""
    cleaned = "".join(ch for ch in raw if 32 < ord(ch) < 127)[:32].strip().lower()
    return cleaned if cleaned in _CLIENT_LABELS else "other"


async def timed_tool(tool: str, client: str, fn: Callable[[], Awaitable[str]]) -> str:
    """Run one tool body, then observe its latency and count its outcome."""
    started = time.perf_counter()
    status = "error"  # a failed or cancelled call delivered nothing
    try:
        result = await fn()
        status = "ok"
    finally:  # must run before the exception propagates, or errors are never counted
        TOOL_LATENCY.labels(tool=tool).observe(time.perf_counter() - started)
        TOOL_CALLS.labels(tool=tool, client=client_metric_label(client), status=status).inc()
    return result
