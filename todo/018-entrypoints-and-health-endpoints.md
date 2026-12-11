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

## Result

**Status:** DONE — `src/notekeeper_mcp/server.py` (253 → 280 lines: the `/health` route plus the
module-level `runtime` handle, cap 300) and `src/notekeeper_bot/__main__.py` (109 lines, cap 110),
with `tests/bot/test_018_health.py` (13 tests: the 11 from the guide plus the two paths it left
uncovered — degraded before the lifespan ran, and the lifespan publishing/clearing the handle).

**Gate (all green):**
```
uv run ruff check . && uv run ruff format --check .   All checks passed! / 64 files already formatted
uv run mypy src tests                                Success: no issues found in 57 source files
uv run lint-imports                                  Contracts: 2 kept, 0 broken. (66 files, 159 deps)
uv run pytest tests/bot/test_018_health.py           13 passed
uv run pytest -m "not eval"                          294 passed, 66 skipped
```

**Decisions / deviations worth knowing:**
* The bot's `amain()` calls `build_dispatcher(deps)` (task 017) instead of the guide's inline
  `Dispatcher(...)` + `update.outer_middleware` + `include_router` triple. Test 10 then drives the
  real `amain()` with every collaborator faked except the dispatcher assembly: it asserts on the
  `dp.update.outer_middleware` list that `amain` actually built, that `sub_routers` is non-empty, and
  the shutdown order. A test that rebuilt the dispatcher itself would prove nothing about §2.
* `await model.close()` is added (guide §2 omits it): `AsyncOpenAI` owns an httpx client pool and
  this is the only place that can release it. Pinned by the shutdown-order assertion.
* `/health` is registered inside `create_server()`, not only on the module-level `mcp`, so
  test-constructed servers serve it too. `runtime` remains the one intentional piece of mutable
  module state; the lifespan publishes it before `yield` and clears it in `finally` — a cleared
  handle *is* the "degraded" answer, not an error.
* `AsyncPostgresSaver(pool)` needs `# type: ignore[arg-type]`. The pool is built with
  `kwargs={"row_factory": dict_row}` and psycopg's constructor types cannot see that (the same
  blindness `tracing.py` documents for `fetchone`/`fetchall`).
* One startup line, `bot starting; health on port %d`, gives NFR-03 an actual structured record and
  keeps `test_configure_logging_does_not_leak_secrets` honest: it spies `logging.basicConfig` (the
  call is what installs INFO + the single-line format) and then asserts neither the token nor
  `DB_DSN` appears in the captured text.
* The first draft was 114 lines, over the 110 cap; trimmed by shortening the module docstring,
  hoisting the format string into `LOG_FORMAT` and the bot defaults into a local, rather than
  splitting the `/health` sidecar into another module.

**Mutation sweep (`tests/bot/test_018_health.py` after each edit):**

| Mutation | Caught by |
| :--- | :--- |
| `/health` row check dropped (`== 1` → `True`) | `test_mcp_health_degraded_when_db_down` |
| `/health` 503 → 200 | `test_mcp_health_degraded_when_db_down` |
| `/health` lets a pool failure escape | `test_mcp_health_degraded_when_db_down` |
| `/health` missing-runtime guard removed | **equivalent mutant** — see below |
| `/health` status `degraded` → `down` | `test_mcp_health_degraded_when_db_down`, `test_mcp_health_degraded_before_lifespan` |
| `/health` service name changed | `test_mcp_health_ok_with_stub_pool` |
| route registered under `/healthz` | `test_mcp_health_route_registered` |
| route never registered | `test_mcp_health_route_registered` |
| lifespan never publishes `runtime` | `test_lifespan_publishes_and_clears_runtime` |
| lifespan never clears `runtime` | `test_lifespan_publishes_and_clears_runtime` |
| gate moved from `update` to `message` | `test_auth_middleware_applied_before_router` |
| health probe never stopped | `test_auth_middleware_applied_before_router` |
| MCP bridge never closed | `test_auth_middleware_applied_before_router` |
| LLM client never closed | `test_auth_middleware_applied_before_router` |
| pool never closed | `test_auth_middleware_applied_before_router` |
| checkpointer tables not created | `test_auth_middleware_applied_before_router` |
| `drop_pending_updates=False` | `test_auth_middleware_applied_before_router` |
| health probe never started | `test_auth_middleware_applied_before_router` |
| `basicConfig` becomes a no-op | `test_configure_logging_does_not_leak_secrets` |
| `configure_logging()` never called | `test_configure_logging_does_not_leak_secrets` |
| port constant 8080 → 8081 | `test_bot_health_port_is_8080` |

20 of 21 mutations were caught. The survivor — deleting the `if runtime is not None:` fast path —
is an **equivalent mutant**: with the guard replaced by `if True:`, reading `runtime.pool` on a
cleared handle raises `AttributeError` inside the same `try`, so the answer is still 503
`degraded`. The guard is kept for readers (and as a typed early exit), not for behaviour.

**Environment deviation:** none needed — every task-018 test runs without PostgreSQL, `llama.cpp` or
Telegram (the lifespan test fakes the stack like `test_012` does), so the full suite passed without
`NK_TEST_DB_DSN` and no live-DB container was started or removed.
