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
`MCPServer.custom_route(path, methods=["GET"])` registers an ASGI route on `mcp.streamable_http_app()` (mcp 2.3 signature: `custom_route(self, path, methods, name=None, include_in_schema=True)`). No second web framework, no port juggling.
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
**Note on reaching the lifespan state from a route:** the lifespan yields an `AppContext`, which `MCPServer` exposes to **tools** (`ctx.request_context.lifespan_context`) but not to a raw ASGI route. So keep an explicit module-level handle populated by the lifespan — `runtime: AppContext | None` — and have both the route and the tools read from it. Assign it in `_lifespan` before `yield` and clear it in `finally`. This is the one intentional piece of mutable module state in the package; comment it as such.
* `/health` must **not** require an MCP session, must not require auth headers, and must respond in < 100 ms when healthy.
* Never include the DSN, the vault path, or note counts in the body (secret hygiene). `{"status","service"}` only; `degraded` + 503 is the whole error surface.

### 2. Bot entrypoint (`src/notekeeper_bot/__main__.py`)
The bot uses the same PostgreSQL 17 `DB_DSN` as the MCP server: one `psycopg_pool.AsyncConnectionPool` backs both `AsyncPostgresSaver` and `TraceStore`. There is no SQLite file and no `CHECKPOINT_DB`.
```python
import asyncio
import logging
from contextlib import suppress

from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.fsm.storage.memory import MemoryStorage
from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from openai import AsyncOpenAI
from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool

from notekeeper_bot.config import load_bot_settings
from notekeeper_bot.graph.workflow import build_graph
from notekeeper_bot.mcp_bridge import NotekeeperBridge
from notekeeper_bot.telegram.handlers import BotDeps, build_router
from notekeeper_bot.telegram.middleware import AuthMiddleware
from notekeeper_bot.tracing import TraceStore

BOT_HEALTH_PORT = 8080


def configure_logging() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )


async def amain() -> None:
    settings = load_bot_settings()                      # fails fast without TG_BOT_TOKEN / TG_ALLOWED_USER_IDS
    configure_logging()

    pool = AsyncConnectionPool(
        settings.db_dsn,
        min_size=1,
        max_size=10,
        kwargs={"autocommit": True, "prepare_threshold": 0, "row_factory": dict_row},
        open=False,
    )
    await pool.open()
    try:
        saver = AsyncPostgresSaver(pool)
        await saver.setup()                             # checkpoint tables, same DB
        tracer = TraceStore(pool)
        await tracer.open()                             # llm_traces, same DB

        bridge = NotekeeperBridge(settings.mcp_url,
                                  max_output_chars=settings.max_tool_output_chars)
        await bridge.connect()
        model = AsyncOpenAI(base_url=settings.ai_llm_url, api_key="local")
        graph = build_graph(model, bridge, tracer, settings, saver)
        deps = BotDeps(settings=settings, graph=graph, bridge=bridge, tracer=tracer)

        bot = Bot(token=settings.tg_bot_token,
                  default=DefaultBotProperties(parse_mode=ParseMode.MARKDOWN))
        dp = Dispatcher(storage=MemoryStorage())
        dp.update.outer_middleware(AuthMiddleware(set(settings.tg_allowed_user_ids)))   # FIRST gate
        dp.include_router(build_router(deps))

        runner = HealthRunner(port=BOT_HEALTH_PORT)     # aiohttp app, see §3
        await runner.start()
        try:
            await bot.delete_webhook(drop_pending_updates=True)
            await dp.start_polling(bot)
        finally:
            await runner.stop()
            await bridge.close()
    finally:
        await pool.close()


def main() -> None:
    with suppress(KeyboardInterrupt):
        asyncio.run(amain())
```
Wiring rules:
* `dp.update.outer_middleware(...)` **before** `include_router` — the gate must wrap every handler.
* `delete_webhook(drop_pending_updates=True)` prevents a burst of old messages replaying after a restart.
* `AsyncPostgresSaver.setup()` is idempotent and must run after `pool.open()`; `TraceStore.open()` runs its own idempotent DDL.
* `main()` wrapper so `CMD ["python","-m","notekeeper_bot"]` works in Docker.
* The health port is a module constant (`8080`), not an env var: `.env.example` has no bot-health entry, and adding one would duplicate the fixed deployment contract.

### 3. Bot `/health` — `aiohttp` (already installed via `aiogram`)
aiogram 3 depends on `aiohttp`, and `Dispatcher.start_polling()` already runs an `AppRunner` internally. The lazy-but-honest option is a tiny standalone app inside the same event loop:
```python
from aiohttp import web

class HealthRunner:
    def __init__(self, port: int) -> None:
        self._port = port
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
`configure_logging()` emits single-line records: `%(asctime)s %(levelname)s %(name)s %(message)s`. Pass the `trace_id` inside the message text at the call sites (`logger.info("trace=%s step=%d …", trace_id, step)`) rather than building a logging-filter pipeline. **Never** log `TG_BOT_TOKEN`, `DB_DSN`, or full note bodies at `INFO`.

### 5. Forbidden
`notekeeper_bot` must not import `notekeeper_mcp` — the health check of the *server* is done over HTTP (`GET http://notekeeper-mcp:4242/health`) if the bot ever needs it, never by import. `asyncpg`/`pgvector` stay banned; `psycopg` is used only for the bot's own checkpoint/trace tables.

## Unit / Integration Tests to Write
`tests/bot/test_018_health.py`:
1. `test_mcp_health_route_registered` — inspect the ASGI route table of `mcp.streamable_http_app()` and assert a `GET /health` route exists.
2. `test_mcp_health_ok_with_stub_pool` — stub `AppContext.pool.fetchval` returning 1 ⇒ status 200 and body `{"status":"ok","service":"notekeeper_mcp"}` (call the route function directly with a fake `Request`).
3. `test_mcp_health_degraded_when_db_down` — stub raises ⇒ 503 and `"degraded"`.
4. `test_health_body_has_no_dsn_or_vault_path` — assert neither the DSN nor the vault path appears in the serialized body.
5. `test_health_needs_no_session_headers` — calling the handler with empty headers returns 200/503, not 401/400.
6. `test_bot_health_handler_returns_ok` — `HealthRunner._handle` yields `{"status":"ok","service":"notekeeper_bot"}`.
7. `test_bot_health_starts_and_stops_cleanly` — `start()` on a free port, `GET /health` with `aiohttp` client, then `stop()`; assert the port is released.
8. `test_bot_health_port_is_8080` — the module constant matches the compose healthcheck.
9. `test_amain_fails_fast_without_token` — `monkeypatch.chdir(tmp_path)` (so the repo `.env` is not read), delete `TG_BOT_TOKEN`/`TG_ALLOWED_USER_IDS` from `os.environ`, then `amain()` raises `ValidationError` **before** any network call (assert the bridge's `connect` was never reached).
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
curl -s localhost:4242/health                 # -> {"status":"ok","service":"notekeeper_mcp"}
curl -s localhost:8080/health                 # -> {"status":"ok","service":"notekeeper_bot"}
```
