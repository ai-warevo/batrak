# 018 — Entrypoints and `/health` on both services

## Goal & Phase Reference
**Phase 4** (`docs/ROADMAP.md` — *Phase 4*, production wiring) closing **NFR-03** (*"Structured logs with `trace_id` and `/health` endpoints on both services"*).
Single outcome: `python -m notekeeper_mcp` and `python -m notekeeper_bot` both start a long-lived process and answer `/health`.

## Dependencies
`012-mcp-server-read-tools.md`, `014-mcp-flat-schema-contract-and-e2e.md`, `017-telegram-auth-keyboards-handlers.md`

## Files to Create / Modify
* Modify: `src/notekeeper_mcp/server.py` — add a `/health` route (stays ≤ 300 lines; move helpers to `formatting.py` if needed)
* Create: `src/notekeeper_bot/__main__.py` (≤ 110 lines)
* Create: `tests/bot/test_018_health.py`

## Step-by-Step Implementation Guide (Junior-Friendly)

### 1. MCP `/health` — use the framework's own hook
`FastMCP.custom_route(path, methods=["GET"])` registers an ASGI route on `mcp.streamable_http_app()` (verified signature: `custom_route(self, path: str, methods: list[str], name: str | None = None, include_in_schema: bool = True)`). No second web framework, no port juggling.
```python
from starlette.requests import Request
from starlette.responses import JSONResponse


@mcp.custom_route("/health", methods=["GET"])
async def health(request: Request) -> JSONResponse:
    try:
        row = await runtime.pool.fetchval("SELECT 1") if runtime is not None else None
        db_ok = row == 1
    except Exception:
        db_ok = False
    body = {"status": "ok" if db_ok else "degraded", "service": "notekeeper_mcp"}
    return JSONResponse(body, status_code=200 if db_ok else 503)
```
**Note on reaching the lifespan state from a route:** the lifespan yields an `AppContext`, which FastMCP exposes to **tools** (`ctx.request_context.lifespan_context`) but not to a raw ASGI route. So keep an explicit module-level handle populated by the lifespan — `runtime: AppContext | None` — and have both the route and the tools read from it. Assign it in `_lifespan` before `yield` and clear it in `finally`. This is the one intentional piece of mutable module state in the package; comment it as such.
* `/health` must **not** require an MCP session, must not require auth headers, and must respond in < 100 ms when healthy.
* Never include the DSN, the vault path, or note counts in the body (secret hygiene). `{"status","service"}` only; `degraded` + 503 is the whole error surface.

### 2. Bot entrypoint (`src/notekeeper_bot/__main__.py`)
Wiring order matters — build in exactly this sequence so a failure at any step leaves nothing half-started:
```python
async def amain() -> None:
    settings = load_bot_settings()                      # fails fast without BOT_TOKEN / ALLOWED_USER_ID
    configure_logging(settings.log_level)               # structured: level + logger name only
    Path(settings.checkpoint_db).parent.mkdir(parents=True, exist_ok=True)

    async with AsyncSqliteSaver.from_conn_string(settings.checkpoint_db) as saver:
        tracer = TraceStore(settings.checkpoint_db)     # SAME file as the checkpointer
        await tracer.open()
        bridge = NotekeeperBridge(settings.mcp_url,
                                  max_output_chars=settings.max_output_chars)
        await bridge.connect()
        model = AsyncOpenAI(base_url=settings.llm_base_url, api_key="***")
        graph = build_graph(model, bridge, tracer, settings, saver)
        deps = BotDeps(settings=settings, graph=graph, bridge=bridge, tracer=tracer)

        bot = Bot(token=settings.bot_token,
                  default=DefaultBotProperties(parse_mode=ParseMode.MARKDOWN))
        dp = Dispatcher(storage=MemoryStorage())
        dp.update.outer_middleware(AuthMiddleware(settings.allowed_user_id))   # FIRST gate
        dp.include_router(build_router(deps))

        runner = HealthRunner(port=settings.health_port)   # aiohttp app, see §3
        await runner.start()
        try:
            await bot.delete_webhook(drop_pending_updates=True)
            await dp.start_polling(bot)
        finally:
            await runner.stop()
            await bridge.close()
            await tracer.close()
```
* `dp.update.outer_middleware(...)` **before** `include_router` — the gate must wrap every handler.
* `delete_webhook(drop_pending_updates=True)` prevents a burst of old messages replaying after a restart.
* `main()` wrapper: `def main() -> None: asyncio.run(amain())` so `CMD ["python","-m","notekeeper_bot"]` works in Docker.
* Add `health_port: int = Field(default=7701)` to `BotSettings` (task 015's file).
* Catch `KeyboardInterrupt` at the top level and exit 0.

### 3. Bot `/health` — `aiohttp` (already installed via `aiogram`)
aiogram 3 depends on `aiohttp`, and `Dispatcher.start_polling()` already runs an `AppRunner` internally. The lazy-but-honest option is a tiny standalone app inside the same event loop:
```python
from aiohttp import web

class HealthRunner:
    def __init__(self, port: int) -> None:
        self._app = web.Application()
        self._app.router.add_get("/health", self._handle)
        self._runner: web.AppRunner | None = None

    async def _handle(self, request: web.Request) -> web.Response:
        return web.json_response({"status": "ok", "service": "notekeeper_bot"})

    async def start(self) -> None:
        self._runner = web.AppRunner(self._app)
        await self._runner.setup()
        await web.TCPSite(self._runner, "0.0.0.0", self._port).start()

    async def stop(self) -> None:
        if self._runner is not None:
            await self._runner.cleanup()
```
Do not add FastAPI/uvicorn to the bot package — `aiohttp` is already in the tree (dependency matrix, `ARCHITECTURE.md §5`). Keep `/health` unauthenticated and free of Telegram secrets.

### 4. Structured logs with `trace_id` (NFR-03)
```python
def configure_logging(level: str) -> None: ...
```
Emit single-line records: `%(asctime)s %(levelname)s %(name)s %(message)s`. Pass the `trace_id` inside the message text at the call sites (`logger.info("trace=%s step=%d …", trace_id, step)`) rather than building a logging-filter pipeline. **Never** log `BOT_TOKEN`, `PG_DSN`, or full note bodies at `INFO`.

### 5. Forbidden
`notekeeper_bot` must not import `notekeeper_mcp` — the health check of the *server* is done over HTTP (`GET http://…:7700/health`) if the bot ever needs it, never by import.

## Unit / Integration Tests to Write
`tests/bot/test_018_health.py`:
1. `test_mcp_health_route_registered` — inspect the ASGI route table of `mcp.streamable_http_app()` and assert a `GET /health` route exists.
2. `test_mcp_health_ok_with_stub_pool` — stub `AppContext.pool.fetchval` returning 1 ⇒ status 200 and body `{"status":"ok","service":"notekeeper_mcp"}` (call the route function directly with a fake `Request`).
3. `test_mcp_health_degraded_when_db_down` — stub raises ⇒ 503 and `"degraded"`.
4. `test_health_body_has_no_dsn_or_vault_path` — assert neither the DSN nor the vault path appears in the serialized body.
5. `test_health_needs_no_session_headers` — calling the handler with empty headers returns 200/503, not 401/400.
6. `test_bot_health_handler_returns_ok` — `HealthRunner._handle` yields `{"status":"ok","service":"notekeeper_bot"}`.
7. `test_bot_health_starts_and_stops_cleanly` — `start()` on a free port, `GET /health` with `aiohttp` client, then `stop()`; assert the port is released.
8. `test_bot_settings_have_health_port_default_7701`.
9. `test_amain_fails_fast_without_token` — with `BOT_TOKEN`/`ALLOWED_USER_ID` unset, `amain()` raises `ValidationError` **before** any network call (assert the bridge's `connect` was never reached).
10. `test_auth_middleware_applied_before_router` — assert the middleware list of `dp.update` contains `AuthMiddleware` (guards the ordering rule in §2).
11. `test_configure_logging_does_not_leak_secrets` — a smoke log line never contains the token value.

## Definition of Done (Verification Commands)
```bash
uv run ruff check . && uv run ruff format --check .
uv run mypy src tests
uv run lint-imports
uv run pytest tests/bot/test_018_health.py -v
uv run pytest -m "not eval"
```
Manual smoke (with `docker compose up -d postgres` and a real vault):
```bash
uv run python -m notekeeper_mcp &            # then:
curl -s localhost:7700/health                 # -> {"status":"ok","service":"notekeeper_mcp"}
curl -s localhost:7701/health                 # -> {"status":"ok","service":"notekeeper_bot"}
```
