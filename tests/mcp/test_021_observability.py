"""Task 021: MCP observability — `/metrics`, the trace middleware and the metric hooks.

Everything runs in-process: `httpx.ASGITransport(build_app(...))` for the HTTP contract,
and hand-built ASGI scopes where a header value is not even legal on the wire (test 6).
The counters live in the process-wide default registry, so every assertion is a delta.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import asyncpg
import httpx
import pytest
from mcp.server.mcpserver import Context
from mcp.server.mcpserver.exceptions import ToolError as MCPToolError
from prometheus_client import REGISTRY
from starlette.datastructures import Headers
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from notekeeper_core.models import ToolError
from notekeeper_mcp.__main__ import build_app
from notekeeper_mcp.formatting import _call
from notekeeper_mcp.indexer import watcher
from notekeeper_mcp.indexer.watcher import VaultIndexer
from notekeeper_mcp.observability import (
    LOG_FORMAT,
    TraceIdLogFilter,
    TraceIdMiddleware,
    _trace_id,
    bind_trace_id,
    client_metric_label,
    configure_logging,
    current_trace_id,
)
from notekeeper_mcp.storage.embedder import EmbeddingClient
from notekeeper_mcp.vault.git_sync import GitSync, SyncOutcome
from tests.mcp.test_019_compose_contract import _services

ROOT = Path(__file__).resolve().parents[2]
TOOL_CALLS = "notekeeper_mcp_tool_calls_total"


def sample(name: str, labels: dict[str, str] | None = None) -> float:
    return REGISTRY.get_sample_value(name, labels or {}) or 0.0


async def _get(path: str, headers: dict[str, str] | None = None) -> httpx.Response:
    transport = httpx.ASGITransport(app=build_app("127.0.0.1"))
    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1") as client:
        return await client.get(path, headers=headers)


def _scope(headers: list[tuple[bytes, bytes]]) -> Scope:
    return {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.3"},
        "http_version": "1.1",
        "method": "GET",
        "scheme": "http",
        "path": "/",
        "raw_path": b"/",
        "query_string": b"",
        "root_path": "",
        "headers": headers,
        "client": ("127.0.0.1", 1),
        "server": ("127.0.0.1", 80),
    }


async def _drive(app: ASGIApp, headers: list[tuple[bytes, bytes]]) -> list[Message]:
    """One GET through `app` with a raw header list; returns what the app sent."""
    sent: list[Message] = []

    async def receive() -> Message:
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message: Message) -> None:
        sent.append(message)

    await app(_scope(headers), receive, send)
    return sent


def _probe(seen: list[str]) -> ASGIApp:
    """Records the context's trace id, then answers 200 without a body."""

    async def app(scope: Scope, receive: Receive, send: Send) -> None:
        seen.append(current_trace_id())
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b""})

    return app


def _echoed(sent: list[Message]) -> str:
    return Headers(scope=sent[0])["x-trace-id"]


def _ctx(headers: dict[str, str] | None = None) -> Context[Any, Any]:
    """A `Context` whose ASGI request (or lack of one) carries `headers`."""
    request = None if headers is None else SimpleNamespace(headers=headers)
    return cast(
        Context[Any, Any], SimpleNamespace(request_context=SimpleNamespace(request=request))
    )


# --- `/metrics`: the scrape contract ---------------------------------------------------------------


async def test_metrics_returns_200_without_mcp_session() -> None:
    response = await _get("/metrics")  # no session, no Accept, no auth header
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/plain")


async def test_metrics_contains_all_mcp_metric_names() -> None:
    # One call first: a histogram exposes its `_bucket` children only once they are observed.
    async def ok() -> str:
        return "text"

    await _call(_ctx(None), "read_note", ok)
    body = (await _get("/metrics")).text
    for name in (
        "notekeeper_mcp_tool_calls_total",
        "notekeeper_mcp_tool_latency_seconds_bucket",
        "notekeeper_indexer_runs_total",
        "notekeeper_indexer_chunks_embedded_total",
        "notekeeper_git_sync_total",
    ):
        assert name in body


async def test_metrics_is_dispatched_without_redirect() -> None:
    assert (await _get("/metrics")).status_code == 200
    assert (await _get("/metrics/")).status_code == 200
    # Unrelated paths still reach the MCP app: no catch-all metrics handler.
    health = await _get("/health")
    assert health.status_code in (200, 503)
    assert "notekeeper_mcp" in health.text
    assert TOOL_CALLS not in health.text
    assert (await _get("/metrics-other")).status_code == 404


async def test_trace_id_is_echoed_on_a_plain_scrape() -> None:
    """The smoke check of the task's verification block, in-process."""
    response = await _get("/metrics", headers={"X-Trace-Id": "trace-smoke"})
    assert response.headers["x-trace-id"] == "trace-smoke"


# --- `TraceIdMiddleware` and the `ContextVar` ------------------------------------------------------


async def test_trace_id_is_extracted_into_contextvar() -> None:
    seen: list[str] = []
    sent = await _drive(TraceIdMiddleware(_probe(seen)), [(b"x-trace-id", b"trace-abc")])
    assert seen == ["trace-abc"]
    assert _echoed(sent) == "trace-abc"
    assert current_trace_id() == ""  # reset once the request is over


async def test_missing_trace_id_is_generated_and_echoed() -> None:
    seen: list[str] = []
    sent = await _drive(TraceIdMiddleware(_probe(seen)), [])
    echoed = _echoed(sent)
    assert re.fullmatch(r"[0-9a-f]{32}", echoed)
    assert echoed == seen[0]


async def test_trace_id_is_sanitized_and_bounded() -> None:
    seen: list[str] = []
    sent = await _drive(TraceIdMiddleware(_probe(seen)), [(b"x-trace-id", b"a\nb" * 40)])
    echoed = _echoed(sent)
    assert 0 < len(echoed) <= 64
    assert all(32 < ord(ch) < 127 for ch in echoed)
    assert echoed == seen[0]


async def test_non_http_scope_passes_through_untouched() -> None:
    seen: list[str] = []
    calls: list[str] = []

    async def app(scope: Scope, receive: Receive, send: Send) -> None:
        calls.append(str(scope["type"]))
        seen.append(current_trace_id())

    await TraceIdMiddleware(app)({"type": "lifespan"}, cast(Receive, None), cast(Send, None))
    assert calls == ["lifespan"]
    assert seen == [""]


async def test_bind_trace_id_prefers_the_request_header() -> None:
    """The long-lived-session case: the task context holds a stale id, the call has a fresh one."""
    token = _trace_id.set("stale")
    try:
        assert bind_trace_id(_ctx({"x-trace-id": "per-call"})) == "per-call"
        assert current_trace_id() == "per-call"
        assert bind_trace_id(_ctx(None)) == "per-call"  # no header: keep the bound value
        assert current_trace_id() == "per-call"
    finally:
        _trace_id.reset(token)


async def test_bind_trace_id_generates_an_id_when_nothing_is_bound() -> None:
    assert bind_trace_id(_ctx(None)) == current_trace_id()
    assert re.fullmatch(r"[0-9a-f]{32}", current_trace_id())


async def test_log_filter_adds_trace_id() -> None:
    """Filters run where the handler emits the record, i.e. inside the request context."""
    lines: list[str] = []

    async def app(scope: Scope, receive: Receive, send: Send) -> None:
        record = logging.LogRecord("t", logging.INFO, __file__, 1, "inside", None, None)
        assert TraceIdLogFilter().filter(record) is True
        lines.append(logging.Formatter(LOG_FORMAT).format(record))

    await _drive(TraceIdMiddleware(app), [(b"x-trace-id", b"trace-abc")])
    assert len(lines) == 1
    assert lines[0].endswith(" INFO t trace=trace-abc inside")  # `%(trace_id)s` renders

    outside = logging.LogRecord("t", logging.INFO, __file__, 1, "outside", None, None)
    assert TraceIdLogFilter().filter(outside) is True
    assert outside.__dict__["trace_id"] == "-"  # a dynamic field: mypy cannot see it


def test_configure_logging_overrides_the_sdk_rich_handler() -> None:
    """The live smoke caught this: `MCPServer.__init__` installs a rich root handler at
    import (`server.mcp` is built at import), and a plain `basicConfig` is then a no-op.
    """
    from mcp.server.mcpserver.utilities.logging import (
        configure_logging as sdk_configure_logging,
    )

    root = logging.getLogger()
    saved = root.handlers[:]
    record = logging.LogRecord("t", logging.INFO, __file__, 1, "hello", None, None)
    try:
        for handler in saved:
            root.removeHandler(handler)
        sdk_configure_logging("INFO")  # what importing `notekeeper_mcp.server` does
        foreign = root.handlers[0]
        assert foreign.formatter is not None
        assert "trace=" not in foreign.formatter.format(record)

        configure_logging()
        configure_logging()  # idempotent: still exactly one handler, one filter

        assert len(root.handlers) == 1
        handler = root.handlers[0]
        assert handler.formatter is not None
        assert [type(f) for f in handler.filters] == [TraceIdLogFilter]
        assert handler.filter(record)  # the handler-level filter feeds the formatter
        assert handler.formatter.format(record).endswith(" INFO t trace=- hello")
    finally:
        for handler in root.handlers[:]:
            root.removeHandler(handler)
        for handler in saved:
            root.addHandler(handler)


# --- `_call`: tool counters and latency ------------------------------------------------------------


async def test_tool_metrics_ok_and_error() -> None:
    ok_labels = {"tool": "read_note", "client": "unknown", "status": "ok"}
    err_labels = {"tool": "read_note", "client": "unknown", "status": "error"}
    before = (sample(TOOL_CALLS, ok_labels), sample(TOOL_CALLS, err_labels))
    latency_before = sample("notekeeper_mcp_tool_latency_seconds_count", {"tool": "read_note"})

    async def ok() -> str:
        return "text"

    async def boom() -> str:
        raise ToolError("no such note")

    assert await _call(_ctx(None), "read_note", ok) == "text"
    with pytest.raises(MCPToolError, match="no such note"):
        await _call(_ctx(None), "read_note", boom)

    assert sample(TOOL_CALLS, ok_labels) - before[0] == 1
    assert sample(TOOL_CALLS, err_labels) - before[1] == 1
    count = sample("notekeeper_mcp_tool_latency_seconds_count", {"tool": "read_note"})
    assert count - latency_before == 2


async def test_tool_metric_client_label_comes_from_the_header() -> None:
    labels = {"tool": "search_vault", "client": "notekeeper", "status": "ok"}
    before = sample(TOOL_CALLS, labels)

    async def ok() -> str:
        return ""

    await _call(_ctx({"x-client": "notekeeper", "x-trace-id": "t-1"}), "search_vault", ok)
    assert sample(TOOL_CALLS, labels) - before == 1
    assert current_trace_id() == "t-1"  # `_call` bound the per-call header


def test_tool_metric_client_label_is_bounded() -> None:
    assert client_metric_label("evil-<random>") == "other"
    for known in ("notekeeper", "smlq_sfw", "unknown", "SMLQ_SFW "):
        assert client_metric_label(known) in {"notekeeper", "smlq_sfw", "unknown"}
    assert client_metric_label("") == "other"


# --- indexer and Git sync hooks --------------------------------------------------------------------


class _NoDb:
    """Stands in for the repository: the indexer test is about the counter, not Postgres."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.sha = ""
        monkeypatch.setattr(watcher, "get_file_sha256", self._sha)
        monkeypatch.setattr(watcher, "select_chunks_to_embed", self._select)
        monkeypatch.setattr(watcher, "upsert_file_chunks", self._upsert)

    async def _sha(self, pool: Any, rel: str) -> str:
        return self.sha

    async def _select(self, pool: Any, rel: str, chunks: list[Any]) -> list[Any]:
        return list(chunks)

    async def _upsert(self, *args: Any, **kwargs: Any) -> None:
        self.sha = str(args[2])  # the sha `upsert_file_chunks` stored for this file


class _Embedder:
    def __init__(self) -> None:
        self.batches: list[int] = []

    async def embed_documents(self, texts: list[str]) -> list[list[float]]:
        self.batches.append(len(texts))
        return [[0.0] for _ in texts]


def _indexer(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> tuple[VaultIndexer, _Embedder]:
    _NoDb(monkeypatch)
    embedder = _Embedder()
    indexer = VaultIndexer(cast(asyncpg.Pool, None), cast(EmbeddingClient, embedder), tmp_path)
    return indexer, embedder


async def test_indexer_run_metric_records_trigger_and_status(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    indexer, _ = _indexer(monkeypatch, tmp_path)
    note = tmp_path / "a.md"
    note.write_text("# A\n", encoding="utf-8")
    runs = "notekeeper_indexer_runs_total"
    startup_ok = {"trigger": "startup", "status": "ok"}
    startup_err = {"trigger": "startup", "status": "error"}
    watch_ok = {"trigger": "watch", "status": "ok"}
    before = (sample(runs, startup_ok), sample(runs, startup_err), sample(runs, watch_ok))

    assert await indexer.reindex_file(note, trigger="startup") is True
    note.write_text("# A\n\nchanged\n", encoding="utf-8")  # else the hash guard skips it
    assert await indexer.reindex_file(note) is True

    async def boom(path: Path) -> bool:
        raise RuntimeError("embedder down")

    monkeypatch.setattr(indexer, "_reindex_file", boom)
    with pytest.raises(RuntimeError, match="embedder down"):
        await indexer.reindex_file(note, trigger="startup")

    after = (sample(runs, startup_ok), sample(runs, startup_err), sample(runs, watch_ok))
    assert [a - b for a, b in zip(after, before, strict=True)] == [1, 1, 1]


async def test_chunks_embedded_counter_increments_by_batch_size(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    indexer, embedder = _indexer(monkeypatch, tmp_path)
    note = tmp_path / "a.md"
    note.write_text("# A\n\nalpha\n\n## B\n\nbeta\n\n## C\n\ngamma\n", encoding="utf-8")
    counter = "notekeeper_indexer_chunks_embedded_total"
    before = sample(counter)

    assert await indexer.reindex_file(note) is True
    assert sample(counter) - before == embedder.batches[0] == 3
    # An unchanged file returns before the counter: the metric measures embedding work.
    assert await indexer.reindex_file(note) is False
    assert sample(counter) - before == 3
    assert embedder.batches == [3]


async def test_git_sync_metric_records_outcome(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    sync = GitSync(tmp_path, interval_sec=1)
    stop = asyncio.Event()

    async def has_remote() -> bool:
        return True

    async def pushed() -> SyncOutcome:
        stop.set()
        return SyncOutcome("pushed")

    monkeypatch.setattr(sync, "has_remote", has_remote)
    monkeypatch.setattr(sync, "sync_once", pushed)
    before = sample("notekeeper_git_sync_total", {"status": "pushed"})
    await asyncio.wait_for(sync.run_forever(stop), timeout=5.0)
    assert sample("notekeeper_git_sync_total", {"status": "pushed"}) - before == 1


async def test_git_sync_metric_counts_a_raised_cycle_as_error(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    sync = GitSync(tmp_path, interval_sec=1)
    stop = asyncio.Event()

    async def has_remote() -> bool:
        return True

    async def boom() -> SyncOutcome:
        stop.set()
        raise RuntimeError("git vanished")

    monkeypatch.setattr(sync, "has_remote", has_remote)
    monkeypatch.setattr(sync, "sync_once", boom)
    before = sample("notekeeper_git_sync_total", {"status": "error"})
    await asyncio.wait_for(sync.run_forever(stop), timeout=5.0)
    assert sample("notekeeper_git_sync_total", {"status": "error"}) - before == 1


# --- deployment artifacts --------------------------------------------------------------------------


def _dashboard_exprs() -> str:
    path = ROOT / "tools/grafana/dashboards/notekeeper.json"
    dashboard = json.loads(path.read_text(encoding="utf-8"))
    assert dashboard["uid"] == "notekeeper"
    assert all(p["datasource"]["uid"] == "prometheus" for p in dashboard["panels"])
    return " ".join(t["expr"] for p in dashboard["panels"] for t in p["targets"])


def test_compose_has_observability_profile() -> None:
    services = _services()
    assert {"postgres", "notekeeper-mcp", "notekeeper-bot"} <= set(services)
    for name in ("prometheus", "grafana"):
        assert 'profiles: ["observability"]' in services[name]
    for name in ("postgres", "notekeeper-mcp", "notekeeper-bot"):
        assert "profiles:" not in services[name]  # plain `docker compose up` starts them


def test_compose_bot_publishes_one_loopback_port_and_no_metrics_env() -> None:
    bot = _services()["notekeeper-bot"]
    # One port for `/health` and `/metrics`, on loopback: the operator's curl only.
    assert '"127.0.0.1:8080:8080"' in bot
    assert "TG_METRICS_PORT" not in bot
    assert "9091" not in bot


def test_prometheus_scrapes_both_services() -> None:
    config = (ROOT / "tools/prometheus/prometheus.yml").read_text(encoding="utf-8")
    assert "notekeeper-mcp:4242" in config
    assert "notekeeper-bot:8080" in config
    assert "9091" not in config


def test_grafana_dashboard_is_valid_json_and_covers_required_areas() -> None:
    exprs = _dashboard_exprs()
    for needle in (
        "notekeeper_mcp_tool_calls_total",
        "notekeeper_mcp_tool_latency_seconds_bucket",
        "notekeeper_bot_llm_latency_seconds_bucket",
        "notekeeper_bot_llm_tokens_total",
        "notekeeper_indexer_chunks_embedded_total",
        "notekeeper_indexer_runs_total",
        "notekeeper_git_sync_total",
    ):
        assert needle in exprs


async def test_dashboard_queries_names_the_mcp_scrape_exposes() -> None:
    """A panel that queries a misspelled metric renders empty forever: catch it here."""
    body = (await _get("/metrics")).text
    names = set(re.findall(r"notekeeper_(?:mcp|indexer|git)_[a-z_]+", _dashboard_exprs()))
    assert names  # the dashboard does query the MCP side
    for name in sorted(names):
        assert name in body, name


def test_no_opentelemetry_dependency() -> None:
    for relative in ("pyproject.toml", "docker-compose.yml"):
        text = (ROOT / relative).read_text(encoding="utf-8").lower()
        assert "opentelemetry" not in text
        assert "otel" not in text
