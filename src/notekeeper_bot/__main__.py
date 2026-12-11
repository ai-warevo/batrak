"""`python -m notekeeper_bot`: polling bot plus its `/health` + `/metrics` sidecar (`NFR-03`).
One `psycopg_pool.AsyncConnectionPool` on `DB_DSN` backs checkpoints and `llm_traces`;
`observability.py` adds the trace-id log filter and the Prometheus counters.
"""

from __future__ import annotations

import asyncio
import logging
from contextlib import suppress

from aiogram import Bot
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiohttp import hdrs, web
from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from openai import AsyncOpenAI
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest
from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool

from notekeeper_bot.config import load_bot_settings
from notekeeper_bot.graph.workflow import build_graph
from notekeeper_bot.mcp_bridge import NotekeeperBridge
from notekeeper_bot.observability import configure_logging
from notekeeper_bot.telegram.handlers import BotDeps, build_dispatcher
from notekeeper_bot.tracing import TraceStore

# A module constant: the deployment contract (compose healthcheck, Prometheus scrape
# target, the vpsqa health gate) fixes this port for both endpoints.
BOT_HTTP_PORT = 8080


class HealthRunner:
    """`/health` and `/metrics` in the polling loop's own event loop.

    One aiohttp application on one port, like the MCP server: no second server, no
    extra thread, and a failed bind fails startup loudly instead of disabling metrics.
    """

    def __init__(self, port: int) -> None:
        self._port = port
        self._app = web.Application()
        self._app.router.add_get("/health", self._handle_health)
        self._app.router.add_get("/metrics", self._handle_metrics)
        self._runner: web.AppRunner | None = None

    @property
    def port(self) -> int:
        """The bound port: 0 asks the OS for a free one, so it is not always the request."""
        return self._runner.addresses[0][1] if self._runner else self._port

    async def _handle_health(self, request: web.Request) -> web.Response:
        # Liveness only: a broken note service or LLM surfaces to the user, not here.
        return web.json_response({"status": "ok", "service": "notekeeper_bot"})

    async def _handle_metrics(self, request: web.Request) -> web.Response:
        # `content_type=` would reject this value: aiohttp forbids a charset in it.
        return web.Response(
            body=generate_latest(), headers={hdrs.CONTENT_TYPE: CONTENT_TYPE_LATEST}
        )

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
    logging.getLogger(__name__).info("bot starting; health and metrics on port %d", BOT_HTTP_PORT)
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
        bridge = NotekeeperBridge(settings.mcp_url, max_output_chars=settings.max_tool_output_chars)
        await bridge.connect()
        model = AsyncOpenAI(base_url=settings.ai_llm_url, api_key=settings.ai_api_key or "local")
        graph = build_graph(model, bridge, tracer, settings, saver)
        deps = BotDeps(settings=settings, graph=graph, bridge=bridge, tracer=tracer)
        defaults = DefaultBotProperties(parse_mode=ParseMode.MARKDOWN)
        bot = Bot(token=settings.tg_bot_token, default=defaults)
        dispatcher = build_dispatcher(deps)  # auth gate and router, in that order
        runner = HealthRunner(port=BOT_HTTP_PORT)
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


def main() -> None:
    """Entrypoint for `python -m notekeeper_bot` and the container CMD."""
    with suppress(KeyboardInterrupt):
        asyncio.run(amain())


if __name__ == "__main__":
    main()
