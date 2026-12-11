"""`python -m notekeeper_bot`: polling bot plus its `/health` sidecar (`NFR-03`).
One `psycopg_pool.AsyncConnectionPool` on `DB_DSN` backs checkpoints and `llm_traces`;
`observability.py` adds the trace-id log filter and the Prometheus scrape port.
"""

from __future__ import annotations

import asyncio
import logging
from contextlib import suppress

from aiogram import Bot
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiohttp import web
from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from openai import AsyncOpenAI
from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool

from notekeeper_bot.config import load_bot_settings
from notekeeper_bot.graph.workflow import build_graph
from notekeeper_bot.mcp_bridge import NotekeeperBridge
from notekeeper_bot.observability import MetricsServer, configure_logging
from notekeeper_bot.telegram.handlers import BotDeps, build_dispatcher
from notekeeper_bot.tracing import TraceStore

# A module constant: the deployment contract (compose healthcheck) fixes this port.
BOT_HEALTH_PORT = 8080


class HealthRunner:
    """`/health` in the polling loop's own event loop (`Dispatcher` has no route hook)."""

    def __init__(self, port: int) -> None:
        self._port = port
        self._app = web.Application()
        self._app.router.add_get("/health", self._handle)
        self._runner: web.AppRunner | None = None

    async def _handle(self, request: web.Request) -> web.Response:
        # Liveness only: a broken note service or LLM surfaces to the user, not here.
        return web.json_response({"status": "ok", "service": "notekeeper_bot"})

    async def start(self) -> None:
        self._runner = web.AppRunner(self._app)
        await self._runner.setup()
        await web.TCPSite(self._runner, "0.0.0.0", self._port).start()

    async def stop(self) -> None:
        if self._runner is not None:
            await self._runner.cleanup()


async def amain() -> None:
    settings = load_bot_settings()  # fails fast without TG_BOT_TOKEN / TG_ALLOWED_USER_IDS
    configure_logging()
    # One startup line; never the token or the DSN (`AGENTS.md` §3).
    logging.getLogger(__name__).info("bot starting; health on port %d", BOT_HEALTH_PORT)
    metrics = MetricsServer(settings.tg_metrics_port)
    metrics.start()  # a bind failure only disables metrics (one ERROR line), never the bot
    try:
        pool = AsyncConnectionPool(
            settings.db_dsn,
            min_size=1,
            max_size=10,
            kwargs={"autocommit": True, "prepare_threshold": 0, "row_factory": dict_row},
            open=False,
        )
        await pool.open()
        try:
            # `row_factory=dict_row` is invisible to psycopg's pool type, and the saver
            # needs it.
            saver = AsyncPostgresSaver(pool)  # type: ignore[arg-type]
            await saver.setup()  # checkpoint tables; idempotent, same DB
            tracer = TraceStore(pool)
            await tracer.open()  # llm_traces; idempotent, same DB
            bridge = NotekeeperBridge(
                settings.mcp_url, max_output_chars=settings.max_tool_output_chars
            )
            await bridge.connect()
            model = AsyncOpenAI(base_url=settings.ai_llm_url, api_key="local")
            graph = build_graph(model, bridge, tracer, settings, saver)
            deps = BotDeps(settings=settings, graph=graph, bridge=bridge, tracer=tracer)
            defaults = DefaultBotProperties(parse_mode=ParseMode.MARKDOWN)
            bot = Bot(token=settings.tg_bot_token, default=defaults)
            dispatcher = build_dispatcher(deps)  # auth gate and router, in that order
            runner = HealthRunner(port=BOT_HEALTH_PORT)
            await runner.start()
            try:
                # Otherwise every message sent while the bot was down replays in a burst.
                await bot.delete_webhook(drop_pending_updates=True)
                await dispatcher.start_polling(bot)
            finally:
                await runner.stop()
                await bridge.close()
                await model.close()
        finally:
            await pool.close()
    finally:
        metrics.stop()


def main() -> None:
    """Entrypoint for `python -m notekeeper_bot` and the container CMD."""
    with suppress(KeyboardInterrupt):
        asyncio.run(amain())


if __name__ == "__main__":
    main()
