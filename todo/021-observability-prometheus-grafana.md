# 021 — Observability: Prometheus metrics, Grafana dashboard, end-to-end `X-Trace-Id`

## Goal & Phase Reference
**Phase 5** (`docs/ROADMAP.md` — *Phase 5: Observability*), extending **NFR-03** (*"Structured logs with `trace_id` and `/health` endpoints on both services"*).
Single outcome: both services expose Prometheus metrics, the bot forwards one `X-Trace-Id` per Telegram update through every MCP call, and an optional `observability` compose profile renders a provisioned Grafana dashboard.

**No OpenTelemetry.** No OTel SDK, no collector, no Jaeger/Tempo, no spans. The correlation primitive is one `ContextVar` plus the `X-Trace-Id` HTTP header; the metrics primitive is `prometheus-client`'s default registry.

## Dependencies
`018-entrypoints-and-health-endpoints.md` (both entrypoints exist and answer `/health`) and `019-dockerfiles-and-compose-wiring.md` (`docker-compose.yml` exists with the three core services).

## Files to Create / Modify
| Path | Action | Purpose |
| :--- | :--- | :--- |
| `src/notekeeper_mcp/observability.py` | create | Metrics, `trace_id` `ContextVar`, ASGI middleware, log filter (≤ 140 lines) |
| `src/notekeeper_mcp/__main__.py` | modify | mount `/metrics`, wrap the ASGI app, install the log filter |
| `src/notekeeper_mcp/server.py` | modify | record tool calls/latency in `_call` (stays ≤ 300 lines) |
| `src/notekeeper_mcp/indexer/watcher.py` | modify | indexer run + embedded-chunk counters |
| `src/notekeeper_mcp/vault/git_sync.py` | modify | Git sync outcome counter |
| `src/notekeeper_bot/observability.py` | create | Metrics, `trace_id` `ContextVar`, aiogram middleware, `MetricsServer`, log filter (≤ 160 lines) |
| `src/notekeeper_bot/config.py` | modify | `tg_metrics_port: int = 9091` |
| `src/notekeeper_bot/__main__.py` | modify | start/stop the metrics server, register the trace middleware outermost |
| `src/notekeeper_bot/telegram/middleware.py` | modify | `updates_total{status}` accepted/dropped counter |
| `src/notekeeper_bot/telegram/handlers.py` | modify | use the update's `current_trace_id()` as the turn `trace_id` |
| `src/notekeeper_bot/graph/workflow.py` | modify | LLM request/latency/token metrics and review-decision counter |
| `src/notekeeper_bot/mcp_bridge.py` | modify | forward `X-Trace-Id` via an `httpx2` request event hook |
| `docker-compose.yml` | modify | `prometheus` + `grafana` behind `profiles: ["observability"]`; bot metrics port |
| `tools/prometheus/prometheus.yml` | create | scrape both services |
| `tools/grafana/provisioning/datasources/prometheus.yml` | create | Prometheus datasource `uid: prometheus` |
| `tools/grafana/provisioning/dashboards/notekeeper.yml` | create | file provider for the dashboard |
| `tools/grafana/dashboards/notekeeper.json` | create | provisioned dashboard |
| `tests/mcp/test_021_observability.py` | create | `/metrics`, metrics content, trace middleware, hooks, compose/dashboard contract |
| `tests/bot/test_021_observability.py` | create | metrics server, trace propagation, counters |
| `tests/mcp/test_019_compose_contract.py` | modify | the "three services" assertion now allows the two profile services |

This is a **cross-cutting exception** to the 1–3-source-file rule in `todo/README.md`: instrumentation is one hook per existing module, and splitting it would ship half-wired metrics. `observability.py` in each package carries the shared machinery; the other edits are a few lines each.

## Verified additions (PyPI JSON, 2026-12-11)
* `prometheus-client` latest **0.26.0**; pin `>=0.21,<1` (already added to `notekeeper-mcp` and `notekeeper-bot` in `todo/001`). The package ships `py.typed`, so no `mypy` override is needed.
* Images match the `smlq_sfw` observability profile: `prom/prometheus:v3.16.0` and `grafana/grafana:13.3.2`.
* `httpx2` 2.18.1 exposes `AsyncClient(event_hooks={"request": [...]})`; a request hook may mutate `request.headers` (verified in the `pydantic/httpx2` source). This is what makes per-request `X-Trace-Id` possible with the MCP SDK's shared client.

## Metric inventory (exported names)
| Metric | Type | Labels | Incremented at |
| :--- | :--- | :--- | :--- |
| `notekeeper_mcp_tool_calls_total` | Counter | `tool`, `client`, `status` (`ok\|error`) | `server._call` |
| `notekeeper_mcp_tool_latency_seconds` | Histogram | `tool` | `server._call` |
| `notekeeper_indexer_runs_total` | Counter | `trigger` (`startup\|watch`), `status` (`ok\|error`) | `VaultIndexer.reindex_file` |
| `notekeeper_indexer_chunks_embedded_total` | Counter | — | `VaultIndexer._reindex_file` after a successful embed call |
| `notekeeper_git_sync_total` | Counter | `status` (`skipped\|clean\|pushed\|conflict\|error`) | `GitSync.run_forever` |
| `notekeeper_bot_updates_total` | Counter | `status` (`accepted\|dropped`) | `AuthMiddleware` |
| `notekeeper_bot_llm_requests_total` | Counter | `status` (`ok\|error`) | `agent_node` |
| `notekeeper_bot_llm_latency_seconds` | Histogram | — | `agent_node` |
| `notekeeper_bot_llm_tokens_total` | Counter | `kind` (`prompt\|completion`) | `agent_node` (needed by the dashboard's token panel) |
| `notekeeper_bot_reviews_total` | Counter | `decision` (`approve\|revise\|cancel`) | `review_node` |

`client` uses a bounded label, not the raw header: an external agent can send any `X-Client`, and an unbounded label is a cardinality attack. Map it to `notekeeper`, `smlq_sfw`, `unknown`, or `other`.

## Step-by-Step Implementation Guide (Junior-Friendly)

### 1. `notekeeper_mcp/observability.py`
```python
import logging
import time
import uuid
from contextvars import ContextVar
from typing import Any, Awaitable, Callable

from prometheus_client import Counter, Histogram, make_asgi_app
from starlette.datastructures import Headers, MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send

_trace_id: ContextVar[str] = ContextVar("trace_id", default="")

TOOL_CALLS = Counter(
    "notekeeper_mcp_tool_calls", "MCP tool calls.", ["tool", "client", "status"]
)
TOOL_LATENCY = Histogram(
    "notekeeper_mcp_tool_latency_seconds", "MCP tool latency.",
    ["tool"], buckets=(0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0),
)
INDEXER_RUNS = Counter(
    "notekeeper_indexer_runs", "Indexer passes.", ["trigger", "status"]
)
CHUNKS_EMBEDDED = Counter(
    "notekeeper_indexer_chunks_embedded", "Chunks sent to the embedding server."
)
GIT_SYNC = Counter("notekeeper_git_sync", "Background Git sync outcomes.", ["status"])


def current_trace_id() -> str:
    return _trace_id.get()


def _clean_trace_id(raw: str | None) -> str:
    return "".join(ch for ch in (raw or "") if 32 < ord(ch) < 127)[:64].strip()


class TraceIdMiddleware:
    """Pure ASGI middleware: no BaseHTTPMiddleware, no response buffering."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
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
        setattr(record, "trace_id", current_trace_id() or "-")
        return True


def configure_logging() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s trace=%(trace_id)s %(message)s",
    )
    for handler in logging.getLogger().handlers:
        if not any(isinstance(f, TraceIdLogFilter) for f in handler.filters):
            handler.addFilter(TraceIdLogFilter())


def bind_trace_id(ctx: Any) -> str:
    """Bind the per-call header; a long-lived MCP session task may not inherit it."""
    request = getattr(getattr(ctx, "request_context", None), "request", None)
    header = request.headers.get("x-trace-id") if request is not None else None
    trace_id = _clean_trace_id(header) or _trace_id.get() or uuid.uuid4().hex
    _trace_id.set(trace_id)
    return trace_id


def metrics_app() -> Any:
    """One ASGI app; mount it, never run a second uvicorn on 9090."""
    return make_asgi_app()


_CLIENT_LABELS = frozenset({"notekeeper", "smlq_sfw", "unknown"})


def client_metric_label(raw: str) -> str:
    cleaned = "".join(ch for ch in raw if 32 < ord(ch) < 127)[:32].strip().lower()
    return cleaned if cleaned in _CLIENT_LABELS else "other"


async def timed_tool(
    tool: str, client: str, fn: Callable[[], Awaitable[str]]
) -> str:
    started = time.perf_counter()
    status = "ok"
    try:
        return await fn()
    except Exception:
        status = "error"
        raise
    finally:
        TOOL_LATENCY.labels(tool=tool).observe(time.perf_counter() - started)
        TOOL_CALLS.labels(
            tool=tool, client=client_metric_label(client), status=status
        ).inc()
```
`prometheus-client` strips a trailing `_total` from a counter name and re-adds it on exposition, so the code names omit it and the wire names are exactly the ones in the inventory table.

### 2. Mount `/metrics` and wrap the app (`notekeeper_mcp/__main__.py`)
```python
import uvicorn
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from notekeeper_mcp.config import load_settings
from notekeeper_mcp.observability import TraceIdMiddleware, configure_logging, metrics_app
from notekeeper_mcp.server import mcp


def build_app(host: str) -> ASGIApp:
    app = mcp.streamable_http_app(host=host)
    metrics = metrics_app()

    async def dispatch(scope: Scope, receive: Receive, send: Send) -> None:
        # Starlette's Mount("/metrics") 307-redirects bare /metrics to /metrics/.
        # Prometheus follows it, but the contract is a 200 on /metrics, so dispatch exactly.
        if scope["type"] == "http" and scope["path"].rstrip("/") == "/metrics":
            await metrics(scope, receive, send)
            return
        await app(scope, receive, send)

    return TraceIdMiddleware(dispatch)


def main() -> None:
    settings = load_settings()
    configure_logging()
    uvicorn.run(
        build_app(settings.mcp_host),
        host=settings.mcp_host,
        port=settings.mcp_port,
        log_config=None,          # root config above is the only log config
    )
```
* `metrics_app()` is the ASGI app from `make_asgi_app()`; the dispatcher serves it at exactly `/metrics` (and `/metrics/`), with no redirect. Do **not** use `app.mount("/metrics", ...)`: the bare-path 307 would break the "200 on `/metrics`" contract.
* `/metrics` is a plain GET: no MCP session, no `Accept: text/event-stream`, no auth header. That is the point of a scrape.
* The trace middleware wraps the dispatcher, so `/metrics` requests are traced too; harmless, and it keeps one request path.

### 3. Instrument the six tools (`server.py`)
Change `_call` to take the tool name and the context, and delegate to the helper:
```python
async def _call(ctx: Context, tool: str, fn: Callable[[], Awaitable[str]]) -> str:
    bind_trace_id(ctx)                 # header wins over the ASGI middleware's value
    try:
        return await timed_tool(tool, client_id(ctx), fn)
    except ToolError as err:                 # notekeeper_core.models.ToolError
        raise MCPToolError(str(err)) from err
```
Each tool changes only its wrapper line; keep the existing body in a local closure, e.g.:
```python
async def read_note(ctx: Context, path: str, heading: str = "") -> str:
    async def _run() -> str:
        ...                                   # the existing body, unchanged
    return await _call(ctx, "read_note", _run)
```
Apply to all six: `search_vault`, `read_note`, `create_note`, `append_to_note`, `update_section`, `delete_note`. The `except Exception` in `timed_tool` marks any non-`ToolError` failure as `error` and re-raises, so no failure path loses its counter.

### 4. Indexer and Git sync hooks
`VaultIndexer` gets a wrapper and a private body (rename the current `reindex_file` body to `_reindex_file`):
```python
async def reindex_file(self, abs_path: Path, *, trigger: str = "watch") -> bool:
    try:
        changed = await self._reindex_file(abs_path)
    except Exception:
        INDEXER_RUNS.labels(trigger=trigger, status="error").inc()
        raise
    INDEXER_RUNS.labels(trigger=trigger, status="ok").inc()
    return changed
```
* `reconcile_startup()` calls `self.reindex_file(path, trigger="startup")`; the watchdog path uses the default.
* In `_reindex_file`, immediately after `vecs = await embedder.embed_documents(...)` succeeds:
  ```python
  CHUNKS_EMBEDDED.inc(len(to_embed))
  ```
  Unchanged files return before this line, so the counter measures real embedding work, not scans.
* In `GitSync.run_forever`, right after `await self.sync_once()`:
  ```python
  outcome = await self.sync_once()
  GIT_SYNC.labels(status=outcome.status).inc()
  ```
  `SyncOutcome.status` is already the bounded `Literal`, so no label mapping is needed.

### 5. `notekeeper_bot/observability.py`
```python
import logging
import threading
import uuid
from contextvars import ContextVar
from typing import Any, Awaitable, Callable
from wsgiref.simple_server import WSGIServer

import httpx2
from aiogram import BaseMiddleware
from aiogram.types import TelegramObject
from prometheus_client import Counter, Histogram, start_http_server

_trace_id: ContextVar[str] = ContextVar("trace_id", default="")

UPDATES = Counter("notekeeper_bot_updates", "Telegram updates.", ["status"])
LLM_REQUESTS = Counter("notekeeper_bot_llm_requests", "LLM requests.", ["status"])
LLM_LATENCY = Histogram(
    "notekeeper_bot_llm_latency_seconds", "LLM request latency.",
    buckets=(0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0, 20.0, 40.0),
)
LLM_TOKENS = Counter("notekeeper_bot_llm_tokens", "LLM token usage.", ["kind"])
REVIEWS = Counter("notekeeper_bot_reviews", "Review decisions.", ["decision"])

_DECISIONS = frozenset({"approve", "revise", "cancel"})


def current_trace_id() -> str:
    return _trace_id.get()


def ensure_trace_id() -> str:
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
    request.headers["X-Trace-Id"] = ensure_trace_id()


def http_client_kwargs() -> dict[str, Any]:
    return {"event_hooks": {"request": [inject_trace_id]}}


def record_update(status: str) -> None:
    UPDATES.labels(status=status).inc()


def record_llm(
    status: str, latency_sec: float, prompt_tokens: int, completion_tokens: int
) -> None:
    LLM_REQUESTS.labels(status=status).inc()
    LLM_LATENCY.observe(latency_sec)
    LLM_TOKENS.labels(kind="prompt").inc(prompt_tokens)
    LLM_TOKENS.labels(kind="completion").inc(completion_tokens)


def record_review(decision: str) -> None:
    REVIEWS.labels(decision=decision if decision in _DECISIONS else "cancel").inc()


class TraceIdLogFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        setattr(record, "trace_id", current_trace_id() or "-")
        return True


def configure_logging() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s trace=%(trace_id)s %(message)s",
    )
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
        except (OSError, ValueError) as err:
            logging.getLogger(__name__).error("metrics server disabled: %s", err)

    def stop(self) -> None:
        if self._httpd is not None:
            self._httpd.shutdown()
            self._httpd.server_close()      # shutdown() alone leaves the socket bound
        if self._thread is not None:
            self._thread.join(timeout=2)
```
`start_http_server(port, addr="0.0.0.0")` exposes metrics to Prometheus on the compose network. Port `0` is a valid test port (the OS picks one, but the caller cannot discover it — tests should bind a `socket`-allocated free port instead).

### 6. Bot settings, entrypoint, and middleware order
`config.py`:
```python
tg_metrics_port: int = Field(default=9091)   # optional; .env.example intentionally untouched
```
`__main__.py`:
* Import `MetricsServer`, `TraceIdMiddleware`, `configure_logging` from `notekeeper_bot.observability`; delete the local `configure_logging`.
* After `dp.update.outer_middleware(AuthMiddleware(...))`, register the trace middleware:
  ```python
  dp.update.outer_middleware(TraceIdMiddleware())
  ```
  **Order matters:** aiogram 3 wraps middlewares with `for m in reversed(middlewares)`, so the **last registered runs first**. Registering `TraceIdMiddleware` after `AuthMiddleware` makes it the outermost wrapper: the trace id exists when the gate logs and when the handler runs. A test asserts this order.
* Start metrics right after logging and stop it in `finally`:
  ```python
  metrics = MetricsServer(settings.tg_metrics_port)
  metrics.start()
  ...
  finally:
      metrics.stop()
  ```
* The health endpoint stays on `8080`; metrics use the separate `9091`.

`telegram/middleware.py` (add `from notekeeper_bot.observability import record_update`):
```python
if user is None or user.id not in self._allowed:
    record_update("dropped")
    return None
record_update("accepted")
return await handler(event, data)
```

`telegram/handlers.py` (add `from notekeeper_bot.observability import current_trace_id`): when building the initial state, use `"trace_id": current_trace_id()` instead of `new_trace_id()`. A callback resume is a new update, so it gets a new id; the `review_id` still links the review across updates. `new_trace_id()` stays for tests and for callers outside an update.

### 7. LLM and review metrics (`graph/workflow.py`)
Add `from notekeeper_bot.observability import record_llm, record_review`.
In `agent_node`, reuse the existing `started` timer:
```python
started = time.perf_counter()
try:
    completion = await model.chat_completions(...)
except Exception:
    record_llm("error", time.perf_counter() - started, 0, 0)
    raise
latency_sec = time.perf_counter() - started
usage = getattr(completion, "usage", None)
prompt_tokens = int(getattr(usage, "prompt_tokens", 0) or 0)
completion_tokens = int(getattr(usage, "completion_tokens", 0) or 0)
record_llm("ok", latency_sec, prompt_tokens, completion_tokens)
latency_ms = int(latency_sec * 1000)       # feed the existing TraceStore.record call
```
In `review_node`, immediately after `decision = interrupt(payload)` returns:
```python
action = (decision or {}).get("action", "cancel")
record_review(action)
```
The helper clamps any unknown/missing action to `cancel`, matching the existing branch semantics.

### 8. Forward `X-Trace-Id` (`mcp_bridge.py`)
Add `from notekeeper_bot.observability import http_client_kwargs`.
In `connect()`, add the hooks to the existing client:
```python
http = await stack.enter_async_context(
    httpx2.AsyncClient(
        headers={"X-Client": CLIENT_NAME},
        timeout=httpx2.Timeout(30.0, read=120.0),
        **http_client_kwargs(),
    )
)
```
Do **not** put `X-Trace-Id` in the static `headers` dict — one client lives for the whole bot process and every update would reuse the first trace id. The request hook reads the current `ContextVar` per request. The MCP side echoes the accepted id in the response header, which is what makes the correlation testable end to end.

### 9. `docker-compose.yml` — optional profile (matching `smlq_sfw`)
Add two services and the `nk_prometheus` volume; keep the existing three services untouched:
```yaml
  prometheus:
    image: prom/prometheus:v3.16.0
    profiles: ["observability"]
    container_name: notekeeper-prometheus
    volumes:
      - ./tools/prometheus/prometheus.yml:/etc/prometheus/prometheus.yml:ro
      - nk_prometheus:/prometheus
    expose:
      - "9090"
    deploy:
      resources:
        limits:
          cpus: "0.5"
          memory: 256M

  grafana:
    image: grafana/grafana:13.3.2
    profiles: ["observability"]
    container_name: notekeeper-grafana
    environment:
      GF_AUTH_ANONYMOUS_ENABLED: "true"
      GF_SECURITY_DISABLE_INITIAL_ADMIN_CREATION: "true"
      GF_ANALYTICS_REPORTING_ENABLED: "false"
      GF_ANALYTICS_CHECK_FOR_UPDATES: "false"
      GF_ANALYTICS_CHECK_FOR_PLUGIN_UPDATES: "false"
      GF_NEWS_NEWS_FEED_ENABLED: "false"
      GF_DASHBOARDS_DEFAULT_HOME_DASHBOARD_PATH: /var/lib/grafana/dashboards/notekeeper.json
    volumes:
      - ./tools/grafana/provisioning:/etc/grafana/provisioning:ro
      - ./tools/grafana/dashboards:/var/lib/grafana/dashboards:ro
    ports:
      - "127.0.0.1:3000:3000"
    deploy:
      resources:
        limits:
          cpus: "0.5"
          memory: 384M

volumes:
  nk_pg:
  nk_prometheus:
```
Also in the `notekeeper-bot` service, add the env var and **append** one entry to the existing `ports:` list (do not declare `ports:` twice):
```yaml
    environment:
      TG_METRICS_PORT: "9091"
    ports:
      - "8080:8080"                  # existing
      - "127.0.0.1:9091:9091"        # operator curl; Prometheus uses the service name
```
The MCP service needs no change: `/metrics` shares port `4242`.
Rules:
* `profiles: ["observability"]` means plain `docker compose up -d` still starts only the three core services. Operators opt in with `docker compose --profile observability up -d`.
* Grafana is anonymous **Viewer** on loopback only; no admin account, no telemetry, dashboard is provisioned read-only from the repository. This is a deliberate demo/ops surface, not a public endpoint.
* No new `.env` keys are introduced. `TG_METRICS_PORT` is optional with a code default; compose sets it explicitly so the container value is deterministic. `.env` / `.env.example` stay untouched.
* Update `tests/mcp/test_019_compose_contract.py::test_compose_has_three_services`: the service set is now five. Rename it `test_compose_has_core_and_observability_services` and assert `{"postgres","notekeeper-mcp","notekeeper-bot"} <= services`, `{"prometheus","grafana"} <= services`, and both new services carry `profiles: ["observability"]`. The other 019 assertions stay unchanged.

### 10. Scrape config (`tools/prometheus/prometheus.yml`)
```yaml
global:
  scrape_interval: 5s
  scrape_timeout: 4s

scrape_configs:
  - job_name: notekeeper_mcp
    static_configs:
      - targets: ["notekeeper-mcp:4242"]
  - job_name: notekeeper_bot
    static_configs:
      - targets: ["notekeeper-bot:9091"]
```
5 s matches the dashboard refresh and the `smlq_sfw` profile; the timeout stays below the interval, as Prometheus requires.

### 11. Grafana provisioning
`tools/grafana/provisioning/datasources/prometheus.yml`:
```yaml
apiVersion: 1

datasources:
  - name: Prometheus
    uid: prometheus
    type: prometheus
    access: proxy
    url: http://prometheus:9090
    isDefault: true
    editable: false
```
`tools/grafana/provisioning/dashboards/notekeeper.yml`:
```yaml
apiVersion: 1

providers:
  - name: notekeeper
    orgId: 1
    folder: notekeeper
    type: file
    disableDeletion: true
    updateIntervalSeconds: 30
    allowUiUpdates: false
    options:
      path: /var/lib/grafana/dashboards
```
`tools/grafana/dashboards/notekeeper.json` — a valid JSON file; keep the `uid` stable (`notekeeper`) and reference the datasource by `uid: prometheus`:
```json
{
  "uid": "notekeeper",
  "title": "Obsi.Note-O-Keeper",
  "tags": ["notekeeper"],
  "timezone": "browser",
  "editable": false,
  "graphTooltip": 1,
  "refresh": "5s",
  "schemaVersion": 41,
  "version": 1,
  "time": {"from": "now-15m", "to": "now"},
  "templating": {"list": []},
  "annotations": {"list": []},
  "panels": [
    {"id": 1, "title": "Scrape targets", "type": "stat",
     "gridPos": {"h": 8, "w": 6, "x": 0, "y": 0},
     "datasource": {"type": "prometheus", "uid": "prometheus"},
     "targets": [{"refId": "A", "expr": "up{job=~\"notekeeper_.*\"}", "legendFormat": "{{job}}"}],
     "options": {"reduceOptions": {"calcs": ["lastNotNull"]}, "colorMode": "background"}},
    {"id": 2, "title": "MCP tool calls / s", "type": "timeseries",
     "gridPos": {"h": 8, "w": 9, "x": 6, "y": 0},
     "datasource": {"type": "prometheus", "uid": "prometheus"},
     "targets": [{"refId": "A", "expr": "sum by (tool, status) (rate(notekeeper_mcp_tool_calls_total[5m]))", "legendFormat": "{{tool}} {{status}}"}]},
    {"id": 3, "title": "MCP tool latency p95", "type": "timeseries",
     "gridPos": {"h": 8, "w": 9, "x": 15, "y": 0},
     "datasource": {"type": "prometheus", "uid": "prometheus"},
     "targets": [{"refId": "A", "expr": "histogram_quantile(0.95, sum by (le, tool) (rate(notekeeper_mcp_tool_latency_seconds_bucket[5m])))", "legendFormat": "{{tool}} p95"}]},
    {"id": 4, "title": "LLM latency p95", "type": "timeseries",
     "gridPos": {"h": 8, "w": 8, "x": 0, "y": 8},
     "datasource": {"type": "prometheus", "uid": "prometheus"},
     "targets": [{"refId": "A", "expr": "histogram_quantile(0.95, sum by (le) (rate(notekeeper_bot_llm_latency_seconds_bucket[5m])))", "legendFormat": "p95"}]},
    {"id": 5, "title": "LLM requests / s", "type": "timeseries",
     "gridPos": {"h": 8, "w": 8, "x": 8, "y": 8},
     "datasource": {"type": "prometheus", "uid": "prometheus"},
     "targets": [{"refId": "A", "expr": "sum by (status) (rate(notekeeper_bot_llm_requests_total[5m]))", "legendFormat": "{{status}}"}]},
    {"id": 6, "title": "LLM tokens / s", "type": "timeseries",
     "gridPos": {"h": 8, "w": 8, "x": 16, "y": 8},
     "datasource": {"type": "prometheus", "uid": "prometheus"},
     "targets": [{"refId": "A", "expr": "sum by (kind) (rate(notekeeper_bot_llm_tokens_total[5m]))", "legendFormat": "{{kind}}"}]},
    {"id": 7, "title": "Chunks embedded / s", "type": "timeseries",
     "gridPos": {"h": 8, "w": 8, "x": 0, "y": 16},
     "datasource": {"type": "prometheus", "uid": "prometheus"},
     "targets": [{"refId": "A", "expr": "rate(notekeeper_indexer_chunks_embedded_total[5m])", "legendFormat": "embedded"}]},
    {"id": 8, "title": "Indexer runs / s", "type": "timeseries",
     "gridPos": {"h": 8, "w": 8, "x": 8, "y": 16},
     "datasource": {"type": "prometheus", "uid": "prometheus"},
     "targets": [{"refId": "A", "expr": "sum by (trigger, status) (rate(notekeeper_indexer_runs_total[5m]))", "legendFormat": "{{trigger}} {{status}}"}]},
    {"id": 9, "title": "Git sync outcomes / s", "type": "timeseries",
     "gridPos": {"h": 8, "w": 8, "x": 16, "y": 16},
     "datasource": {"type": "prometheus", "uid": "prometheus"},
     "targets": [{"refId": "A", "expr": "sum by (status) (rate(notekeeper_git_sync_total[5m]))", "legendFormat": "{{status}}"}]},
    {"id": 10, "title": "Review decisions / s", "type": "timeseries",
     "gridPos": {"h": 8, "w": 12, "x": 0, "y": 24},
     "datasource": {"type": "prometheus", "uid": "prometheus"},
     "targets": [{"refId": "A", "expr": "sum by (decision) (rate(notekeeper_bot_reviews_total[5m]))", "legendFormat": "{{decision}}"}]},
    {"id": 11, "title": "Telegram updates / s", "type": "timeseries",
     "gridPos": {"h": 8, "w": 12, "x": 12, "y": 24},
     "datasource": {"type": "prometheus", "uid": "prometheus"},
     "targets": [{"refId": "A", "expr": "sum by (status) (rate(notekeeper_bot_updates_total[5m]))", "legendFormat": "{{status}}"}]}
  ]
}
```

## Unit / Integration Tests to Write

### `tests/mcp/test_021_observability.py`
Use `httpx.ASGITransport(app=build_app("127.0.0.1"))` for ASGI calls; no port, no Docker. A module-level sample reader is enough for counters:
```python
from prometheus_client import REGISTRY
def sample(name: str, labels: dict[str, str] | None = None) -> float:
    return REGISTRY.get_sample_value(name, labels or {}) or 0.0
```
1. `test_metrics_returns_200_without_mcp_session` — `GET /metrics` with no headers ⇒ 200 and `text/plain`; this is the scrape contract.
2. `test_metrics_contains_all_mcp_metric_names` — body contains `notekeeper_mcp_tool_calls_total`, `notekeeper_mcp_tool_latency_seconds_bucket`, `notekeeper_indexer_runs_total`, `notekeeper_indexer_chunks_embedded_total`, `notekeeper_git_sync_total`.
3. `test_metrics_is_dispatched_without_redirect` — `GET /metrics` and `GET /metrics/` both return 200, and an unrelated path still reaches the MCP app (no catch-all metrics handler).
4. `test_trace_id_is_extracted_into_contextvar` — wrap a tiny ASGI app, send `X-Trace-Id: trace-abc`, assert the app observed `trace-abc` while handling.
5. `test_missing_trace_id_is_generated_and_echoed` — response header matches `^[0-9a-f]{32}$` and equals the context value.
6. `test_trace_id_is_sanitized_and_bounded` — send `"a\nb" * 40` ⇒ response header is printable and ≤ 64 chars.
7. `test_bind_trace_id_prefers_the_request_header` — a fake ctx whose request carries `X-Trace-Id: per-call` rebinds the value even when the task context holds a stale id (the long-lived-session case).
8. `test_log_filter_adds_trace_id` — inside the middleware context, a `LogRecord` processed by `TraceIdLogFilter` has `getattr(record, "trace_id") == "trace-abc"`; outside it is `"-"`.
9. `test_tool_metrics_ok_and_error` — call `_call` with a fake ctx and (a) a lambda returning text, (b) a lambda raising core `ToolError`; assert `status="ok"` and `status="error"` samples each increased by 1.
10. `test_tool_metric_client_label_is_bounded` — `client_metric_label("evil-<random>") == "other"`; `"notekeeper"`/`"smlq_sfw"`/`"unknown"` survive; a raw `X-Client` cannot create unbounded label values.
11. `test_indexer_run_metric_records_trigger_and_status` — instantiate `VaultIndexer(None, fake_embedder, tmp_path)  # type: ignore[arg-type]`, monkeypatch `_reindex_file` to succeed/raise; assert `trigger="startup"` + `status="ok"` and `status="error"` rows.
12. `test_chunks_embedded_counter_increments_by_batch_size` — monkeypatch the embed call to return 3 vectors; assert `notekeeper_indexer_chunks_embedded_total` grows by 3 (DB-gated if the fake needs a real pool).
13. `test_git_sync_metric_records_outcome` — real repo, `GitSync(tmp_path, interval_sec=0.01)`, monkeypatched `has_remote` returns `True`, `sync_once` returns `SyncOutcome("pushed")` and calls `stop.set()`; assert `notekeeper_git_sync_total{status="pushed"}` grows.
14. `test_compose_has_observability_profile` — read `docker-compose.yml` as text: both `prometheus` and `grafana` blocks contain `profiles: ["observability"]`; the three core services still exist.
15. `test_prometheus_scrapes_both_services` — `prometheus.yml` contains `notekeeper-mcp:4242` and `notekeeper-bot:9091`.
16. `test_grafana_dashboard_is_valid_json_and_covers_required_areas` — `json.loads` the dashboard; collect all `expr` strings; assert they mention tool latency/calls, `llm_latency`/`llm_tokens`, `indexer_chunks_embedded`/`indexer_runs`, and `git_sync`.
17. `test_no_opentelemetry_dependency` — neither `pyproject.toml` nor `docker-compose.yml` mentions `opentelemetry`/`otel`.

### `tests/bot/test_021_observability.py`
1. `test_metrics_server_serves_metrics` — allocate a free port with `socket`, `MetricsServer(port).start()`, `urllib.request.urlopen(f"http://127.0.0.1:{port}/metrics")` ⇒ 200 and body contains `notekeeper_bot_updates_total`; `stop()` releases it.
2. `test_metrics_port_defaults_to_9091` — `monkeypatch.chdir(tmp_path)` (so the repo `.env` is not read), clear `TG_METRICS_PORT`, `load_bot_settings()` (with the two required vars set) ⇒ `9091`.
3. `test_trace_hook_sets_header_from_contextvar` — set `_trace_id`, build `httpx2.Request("POST", "http://mcp/mcp")`, `await inject_trace_id(request)` ⇒ `request.headers["X-Trace-Id"]` equals the context id.
4. `test_bridge_client_kwargs_include_request_hook` — `http_client_kwargs()["event_hooks"]["request"] == [inject_trace_id]`; prevents the bridge edit from being lost.
5. `test_updates_metric_counts_accepted_and_dropped` — drive `AuthMiddleware` with an allowed and a disallowed `SimpleNamespace(from_user=...)`; assert both samples grow.
6. `test_review_metric_accepts_only_three_decisions` — `record_review` for each of the three; an `"oops"` maps to `cancel` (sample for cancel grows).
7. `test_llm_metrics_record_status_latency_and_tokens` — `record_llm("ok", 0.2, 10, 5)`; assert request, latency `_count`, and both token samples grow; repeat with `"error"`.
8. `test_trace_middleware_sets_a_fresh_id_per_update` — invoke twice, assert the ids observed differ and the context is reset afterwards.
9. `test_trace_middleware_is_registered_outermost` — after wiring, `dp.update.outer_middleware[-1]` is `TraceIdMiddleware` (aiogram runs the last registered first).
10. `test_metrics_body_has_no_secrets` — with a token in `TG_BOT_TOKEN`, scraped body contains neither the token nor the DSN.

## Definition of Done (Verification Commands)
```bash
uv run ruff check . && uv run ruff format --check .
uv run mypy src tests
uv run lint-imports
uv run pytest tests/mcp/test_021_observability.py tests/bot/test_021_observability.py -v
uv run pytest -m "not eval"
docker compose config --quiet                     # core services only
docker compose --profile observability config --quiet
docker compose up -d --build && sleep 20
curl -s localhost:4242/metrics | grep -E 'notekeeper_mcp_tool_calls|notekeeper_indexer_runs'
curl -s localhost:9091/metrics | grep -E 'notekeeper_bot_updates|notekeeper_bot_reviews'
X=$(curl -si -H 'X-Trace-Id: trace-smoke' localhost:4242/metrics | awk -F': ' 'tolower($1)=="x-trace-id"{print $2}' | tr -d '\r')
test "$X" = "trace-smoke" && echo "trace id echoed"
docker compose --profile observability up -d
open http://127.0.0.1:3000                 # Grafana, pre-loaded dashboard (anonymous Viewer)
docker compose --profile observability down
```
Expected: two 200 scrapes, the echo check prints `trace id echoed`, and Grafana shows the dashboard without logging in. `/health` on `4242` and `8080` must still return 200 after the middleware is added.

## Result

**Status:** complete — `/metrics` on both services, one `X-Trace-Id` per Telegram update
through every MCP call, optional `observability` compose profile with a provisioned Grafana
dashboard. No OpenTelemetry.

### Gate

```text
uv run ruff check .                 -> All checks passed!
uv run ruff format --check .        -> 72 files already formatted
uv run mypy src tests               -> Success: no issues found in 65 source files
uv run lint-imports                 -> Contracts: 2 kept, 0 broken
uv run pytest -m "not eval"         -> 348 passed, 66 skipped, 20 deselected   (no DB)
uv run pytest -m "not eval"         -> 414 passed, 20 deselected               (live pgvector:pg17)
```

### Live run

* Real `python -m notekeeper_mcp` under uvicorn: `/health` 200, `/metrics` 200
  (`text/plain; version=0.0.4`), `X-Trace-Id: trace-smoke` echoed on the response.
* Bot `MetricsServer` on `:9091` serves `notekeeper_bot_*`; `NotekeeperBridge` with
  `_trace_id.set("trace-e2e-0001")` -> session, access and tool-error log lines on the server
  all carry `trace=trace-e2e-0001` (0 lines without it); `tool_calls_total{tool="read_note"}`
  `ok=1 error=1`, `indexer_runs_total{trigger="startup",status="ok"}=1`, `chunks_embedded_total=2`.
* `promtool check config` (prom/prometheus:v3.16.0): SUCCESS; `/api/v1/targets` lists both jobs.
* grafana/grafana:13.3.2 with the shipped provisioning: datasource `prometheus` (default,
  read-only), dashboard `Obsi.Note-O-Keeper` in folder `notekeeper` (11 panels, `canSave=False`),
  anonymous proxy to Prometheus OK, no provisioning errors.

### Decisions / deviations from the guide

1. **aiogram outer middleware order is the opposite of the plan.** `MiddlewareManager.wrap_middlewares`
   wraps in reverse, so the **first** registered middleware is outermost. `TraceIdMiddleware` is
   registered before `AuthMiddleware`; `test_trace_middleware_is_registered_outermost` drives
   aiogram's own wrapping to assert it.
2. `configure_logging()` uses `basicConfig(force=True)`: `MCPServer.__init__` installs the MCP
   SDK's `RichHandler` on the root logger at import, which made the plain `basicConfig` a silent
   no-op (observed live: no `trace=` on any line). Regression test in `tests/mcp/test_021_observability.py`.
3. `timed_tool` records in a `finally` with a `status` flag; the guide's `except … raise` form
   returned before counting, so errors were never recorded.
4. The server binds the trace id from `ctx.request_context.request` headers (`bind_trace_id`):
   long-lived session tasks do not inherit the ASGI `ContextVar`.
5. `record_review` takes the raw `interrupt()` resume value (dict `action` or enum; unknown -> `cancel`).
6. A `GitSync.run_forever` cycle that raises counts as `status="error"`.
7. `workflow.py` exceeded 300 lines -> frame/diff helpers moved to `graph/preview.py`.

### Environment deviation

`docker compose config/up` could not run here (no compose plugin); the same images were built
with the shipped files and exercised via `docker exec`. Observed, not fixed (out of scope): an
unreachable embedding server raises `httpx.ConnectError`, which `EmbeddingClient` never maps to
`ToolError`, so `reconcile_startup` aborts and the MCP service exits at startup whenever a file
needs indexing.
