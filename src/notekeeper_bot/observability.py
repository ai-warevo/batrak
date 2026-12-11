"""Metrics, the `trace_id` `ContextVar`, the Telegram trace middleware and the log filter.

One id per Telegram update (`TraceIdMiddleware`) travels as `X-Trace-Id` on every MCP
call (`inject_trace_id`, attached to the bridge's shared `httpx2` client through
`http_client_kwargs`), which is what correlates a bot turn with the MCP server's
`notekeeper_mcp_tool_calls_total`. Metrics live in `prometheus-client`'s default
registry and are served by `MetricsServer` on `TG_METRICS_PORT`: no OpenTelemetry
(`todo/021`). `prometheus-client` re-adds `_total` on exposition.
"""

from __future__ import annotations

import logging
import threading
import uuid
from collections.abc import Awaitable, Callable
from contextvars import ContextVar
from typing import Any
from wsgiref.simple_server import WSGIServer

import httpx2
from aiogram import BaseMiddleware
from aiogram.types import TelegramObject
from prometheus_client import Counter, Histogram, start_http_server

LOG_FORMAT = "%(asctime)s %(levelname)s %(name)s trace=%(trace_id)s %(message)s"

_trace_id: ContextVar[str] = ContextVar("trace_id", default="")

UPDATES = Counter("notekeeper_bot_updates", "Telegram updates.", ["status"])
LLM_REQUESTS = Counter("notekeeper_bot_llm_requests", "LLM requests.", ["status"])
LLM_LATENCY = Histogram(
    "notekeeper_bot_llm_latency_seconds",
    "LLM request latency.",
    buckets=(0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0, 20.0, 40.0),
)
LLM_TOKENS = Counter("notekeeper_bot_llm_tokens", "LLM token usage.", ["kind"])
REVIEWS = Counter("notekeeper_bot_reviews", "Review decisions.", ["decision"])

_DECISIONS = frozenset({"approve", "revise", "cancel"})


def current_trace_id() -> str:
    return _trace_id.get()


def ensure_trace_id() -> str:
    """The update's id, or a fresh bound one for a turn that started outside an update."""
    trace_id = _trace_id.get()
    if not trace_id:
        trace_id = uuid.uuid4().hex
        _trace_id.set(trace_id)
    return trace_id


class TraceIdMiddleware(BaseMiddleware):
    """Outermost Telegram middleware: one trace id per update."""

    async def __call__(
        self,
        handler: Callable[[TelegramObject, dict[str, Any]], Awaitable[Any]],
        event: TelegramObject,
        data: dict[str, Any],
    ) -> Any:
        token = _trace_id.set(uuid.uuid4().hex)
        try:
            return await handler(event, data)
        finally:
            _trace_id.reset(token)


async def inject_trace_id(request: httpx2.Request) -> None:
    """`httpx2` request hook: read the `ContextVar` per request, never per client."""
    request.headers["X-Trace-Id"] = ensure_trace_id()


def http_client_kwargs() -> dict[str, Any]:
    """Spread into the bridge's `httpx2.AsyncClient`; the hook is the whole mechanism."""
    return {"event_hooks": {"request": [inject_trace_id]}}


def record_update(status: str) -> None:
    UPDATES.labels(status=status).inc()


def record_llm(status: str, latency_sec: float, prompt_tokens: int, completion_tokens: int) -> None:
    LLM_REQUESTS.labels(status=status).inc()
    LLM_LATENCY.observe(latency_sec)
    LLM_TOKENS.labels(kind="prompt").inc(prompt_tokens)
    LLM_TOKENS.labels(kind="completion").inc(completion_tokens)


def record_review(decision: Any) -> None:
    """Count a review decision: the `interrupt()` resume value, or a bare action string.

    Anything but the three known actions counts as `cancel`, matching `_review_outcome`.
    """
    action = str(decision.get("action", "cancel")) if isinstance(decision, dict) else str(decision)
    REVIEWS.labels(decision=action if action in _DECISIONS else "cancel").inc()


class TraceIdLogFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        # Dynamic record field for `%(trace_id)s`; `mypy --strict` rejects `record.trace_id`.
        setattr(record, "trace_id", current_trace_id() or "-")  # noqa: B010
        return True


def configure_logging() -> None:
    """The one log config: every root line carries `trace=<id>` (`NFR-03`).

    `force=True` so a handler some dependency installed at import time can never win
    over it; the filter is attached after, so `basicConfig` stays the single formatter.
    """
    logging.basicConfig(level=logging.INFO, format=LOG_FORMAT, force=True)
    for handler in logging.getLogger().handlers:
        if not any(isinstance(f, TraceIdLogFilter) for f in handler.filters):
            handler.addFilter(TraceIdLogFilter())


class MetricsServer:
    """`start_http_server` is a daemon thread; a bind failure must not kill the bot."""

    def __init__(self, port: int) -> None:
        self._port = port
        self._httpd: WSGIServer | None = None
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        try:
            self._httpd, self._thread = start_http_server(self._port, addr="0.0.0.0")
        except (OSError, ValueError):  # port taken, or out of range
            logging.getLogger(__name__).exception("metrics server disabled")

    def stop(self) -> None:
        if self._httpd is not None:
            self._httpd.shutdown()
            self._httpd.server_close()  # `shutdown()` alone leaves the socket bound
        if self._thread is not None:
            self._thread.join(timeout=2)
