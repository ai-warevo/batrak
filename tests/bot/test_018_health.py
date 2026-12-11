"""Task 018: both entrypoints and their HTTP sidecars (`NFR-03`).

The MCP half calls the route function directly: no session, no database, no HTTP.
The bot half fakes every collaborator of `amain()` except the dispatcher assembly,
because the wiring under test is the auth gate's placement, not the network.
"""

from __future__ import annotations

import asyncio
import json
import logging
import socket
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest
from aiogram import Dispatcher
from aiohttp import ClientSession, hdrs, web
from prometheus_client import CONTENT_TYPE_LATEST
from psycopg.rows import dict_row
from pydantic import ValidationError
from starlette.requests import Request

from notekeeper_bot import __main__ as bot_main
from notekeeper_bot.config import BotSettings, load_bot_settings
from notekeeper_bot.observability import LOG_FORMAT
from notekeeper_bot.telegram.handlers import BotDeps
from notekeeper_bot.telegram.handlers import build_dispatcher as real_build_dispatcher
from notekeeper_bot.telegram.middleware import AuthMiddleware
from notekeeper_mcp import server as mcp_server
from notekeeper_mcp.config import load_settings


class _Pool:
    """Stands in for the asyncpg pool: `/health` only ever calls `fetchval`."""

    def __init__(self, *, row: Any = 1, fail: bool = False) -> None:
        self._row = row
        self._fail = fail

    async def fetchval(self, query: str) -> Any:
        if self._fail:
            raise RuntimeError("pool is closed")
        return self._row

    async def close(self) -> None:
        pass


def _publish_runtime(monkeypatch: pytest.MonkeyPatch, *, row: Any = 1, fail: bool = False) -> None:
    monkeypatch.setattr(mcp_server, "runtime", SimpleNamespace(pool=_Pool(row=row, fail=fail)))


def _request() -> Request:
    return cast(Request, SimpleNamespace(headers={}))


def _body(response: Any) -> dict[str, Any]:
    """`/health` bodies are tiny JSON objects; neither server has a typed JSON helper."""
    return cast(dict[str, Any], json.loads(bytes(response.body)))


def test_mcp_health_route_registered() -> None:
    app = mcp_server.mcp.streamable_http_app()
    routes = [route for route in app.routes if getattr(route, "path", None) == "/health"]
    assert len(routes) == 1
    assert "GET" in (getattr(routes[0], "methods", None) or set())


async def test_mcp_health_ok_with_stub_pool(monkeypatch: pytest.MonkeyPatch) -> None:
    _publish_runtime(monkeypatch)
    response = await mcp_server.health(_request())
    assert response.status_code == 200
    assert _body(response) == {"status": "ok", "service": "notekeeper_mcp"}


async def test_mcp_health_degraded_when_db_down(monkeypatch: pytest.MonkeyPatch) -> None:
    _publish_runtime(monkeypatch, fail=True)
    response = await mcp_server.health(_request())
    assert response.status_code == 503
    assert _body(response)["status"] == "degraded"


async def test_health_body_has_no_dsn_or_vault_path(monkeypatch: pytest.MonkeyPatch) -> None:
    settings = load_settings()
    _publish_runtime(monkeypatch)
    body = bytes((await mcp_server.health(_request())).body).decode()
    # Secret hygiene is a shape rule, not a redaction: the body has no room for them.
    assert set(json.loads(body)) == {"status", "service"}
    assert settings.db_dsn not in body
    assert str(settings.vault_root) not in body


async def test_mcp_health_degraded_before_lifespan(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(mcp_server, "runtime", None)
    response = await mcp_server.health(_request())
    assert response.status_code == 503
    assert _body(response)["status"] == "degraded"


async def test_health_needs_no_session_headers(monkeypatch: pytest.MonkeyPatch) -> None:
    _publish_runtime(monkeypatch)
    response = await mcp_server.health(_request())
    assert response.status_code == 200
    assert "www-authenticate" not in response.headers  # no auth challenge, no 401


class _FakeIndexer:
    def __init__(self, *args: Any, **kwargs: Any) -> None:
        pass

    async def reconcile_startup(self) -> int:
        return 0


class _FakeGit:
    def __init__(self, *args: Any, **kwargs: Any) -> None:
        pass

    async def ensure_repository(self) -> None:
        pass

    async def run_forever(self, stop: asyncio.Event) -> None:
        await stop.wait()


class _FakeWatcher:
    def __init__(self, *args: Any, **kwargs: Any) -> None:
        pass

    def start(self) -> None:
        pass

    async def stop(self) -> None:
        pass


async def test_lifespan_publishes_and_clears_runtime(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Without this handle `/health` would report `degraded` for a healthy server."""
    settings = SimpleNamespace(
        vault_root=tmp_path,
        db_dsn="postgresql://notekeeper:pw@127.0.0.1:5432/notekeeper",
        ai_embed_url="http://127.0.0.1:6970/v1/embeddings",
        ai_embed_api_key="",
        ai_embed_model="nomic-embed-text-v1.5",
        embed_timeout_sec=1.0,
        vault_git_sync_interval_sec=60,
        vault_wikilinks=False,
    )

    async def _noop(*args: Any, **kwargs: Any) -> None:
        pass

    async def _pool(*args: Any, **kwargs: Any) -> Any:
        return _Pool()

    monkeypatch.setattr(mcp_server, "load_settings", lambda: settings)
    monkeypatch.setattr(mcp_server, "apply_migrations", _noop)
    monkeypatch.setattr(mcp_server, "create_pool", _pool)
    monkeypatch.setattr(mcp_server, "EmbeddingClient", lambda *args, **kwargs: None)
    monkeypatch.setattr(mcp_server, "VaultIndexer", _FakeIndexer)
    monkeypatch.setattr(mcp_server, "GitSync", _FakeGit)
    monkeypatch.setattr(mcp_server, "WatcherService", _FakeWatcher)
    monkeypatch.setattr(mcp_server, "VaultMutator", lambda *args, **kwargs: None)

    async with mcp_server._lifespan(cast(Any, None)):
        assert mcp_server.runtime is not None
        assert mcp_server.runtime.root == tmp_path
        assert (await mcp_server.health(_request())).status_code == 200
    assert mcp_server.runtime is None


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


async def test_bot_health_handler_returns_ok() -> None:
    response = await bot_main.HealthRunner(port=0)._handle_health(cast(web.Request, None))
    assert response.status == 200
    assert _body(response) == {"status": "ok", "service": "notekeeper_bot"}


async def test_bot_health_starts_and_stops_cleanly() -> None:
    port = _free_port()
    runner = bot_main.HealthRunner(port=port)
    await runner.start()
    try:
        async with ClientSession() as session:
            async with session.get(f"http://127.0.0.1:{port}/health") as response:
                assert response.status == 200
                assert await response.json() == {"status": "ok", "service": "notekeeper_bot"}
            # The same port serves the scrape: there is no second metrics server.
            async with session.get(f"http://127.0.0.1:{port}/metrics") as response:
                assert response.status == 200
                assert response.headers[hdrs.CONTENT_TYPE] == CONTENT_TYPE_LATEST
                assert "notekeeper_bot_updates_total" in await response.text()
    finally:
        await runner.stop()
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        probe.bind(("127.0.0.1", port))  # `stop()` released the port


def test_bot_http_port_is_8080() -> None:
    assert bot_main.BOT_HTTP_PORT == 8080


async def test_amain_fails_fast_without_token(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.chdir(tmp_path)  # the repo `.env` must not satisfy the required fields
    monkeypatch.delenv("TG_BOT_TOKEN", raising=False)
    monkeypatch.delenv("TG_ALLOWED_USER_IDS", raising=False)
    reached: list[str] = []

    class _NeverPool:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            reached.append("pool")

    class _NeverBridge:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            reached.append("bridge")

    monkeypatch.setattr(bot_main, "AsyncConnectionPool", _NeverPool)
    monkeypatch.setattr(bot_main, "NotekeeperBridge", _NeverBridge)
    with pytest.raises(ValidationError):
        await bot_main.amain()
    assert reached == []  # no database, no MCP call, no Telegram client


@dataclass
class _Wiring:
    """What a fake-`amain` run captured, so the wiring tests can inspect it."""

    settings: BotSettings
    deps: BotDeps | None = None
    dispatcher: Dispatcher | None = None
    port: int | None = None
    webhook_drop: bool | None = None
    model_kwargs: dict[str, Any] = field(default_factory=dict)
    pool_kwargs: dict[str, Any] = field(default_factory=dict)
    events: list[str] = field(default_factory=list)


def _patch_amain(monkeypatch: pytest.MonkeyPatch) -> _Wiring:
    """Fake every collaborator of `amain()` except the dispatcher and its router."""
    settings = BotSettings(tg_bot_token="42:secret-token", tg_allowed_user_ids=[42])
    wiring = _Wiring(settings=settings)
    events = wiring.events

    class _Pool:
        def __init__(self, dsn: str, **kwargs: Any) -> None:
            wiring.pool_kwargs = dict(kwargs)
            events.append("pool")

        async def open(self) -> None:
            events.append("pool-open")

        async def close(self) -> None:
            events.append("pool-close")

    class _Saver:
        def __init__(self, pool: Any) -> None:
            events.append("saver")

        async def setup(self) -> None:
            events.append("saver-setup")

    class _Tracer:
        def __init__(self, pool: Any) -> None:
            events.append("tracer")

        async def open(self) -> None:
            events.append("tracer-open")

    class _Bridge:
        def __init__(self, url: str, *, max_output_chars: int = 16000) -> None:
            events.append("bridge")

        async def connect(self) -> None:
            events.append("bridge-connect")

        async def close(self) -> None:
            events.append("bridge-close")

    class _Model:
        def __init__(self, **kwargs: Any) -> None:
            wiring.model_kwargs = dict(kwargs)
            events.append("model")

        async def close(self) -> None:
            events.append("model-close")

    class _Bot:
        def __init__(self, token: str, default: Any = None) -> None:
            events.append("bot")

        async def delete_webhook(self, **kwargs: Any) -> None:
            wiring.webhook_drop = bool(kwargs.get("drop_pending_updates"))
            events.append("delete-webhook")

    class _Health:
        def __init__(self, port: int) -> None:
            wiring.port = port
            events.append("health")

        async def start(self) -> None:
            events.append("health-start")

        async def stop(self) -> None:
            events.append("health-stop")

    def _build(deps: BotDeps) -> Dispatcher:
        wiring.deps = deps
        wiring.dispatcher = real_build_dispatcher(deps)
        return wiring.dispatcher

    async def _poll(self: Dispatcher, *args: Any, **kwargs: Any) -> None:
        events.append("polling")

    for name, value in {
        "load_bot_settings": lambda: settings,
        "AsyncConnectionPool": _Pool,
        "AsyncPostgresSaver": _Saver,
        "TraceStore": _Tracer,
        "NotekeeperBridge": _Bridge,
        "AsyncOpenAI": _Model,
        "Bot": _Bot,
        "HealthRunner": _Health,
        "build_graph": lambda *args: "graph",
        "build_dispatcher": _build,
    }.items():
        monkeypatch.setattr(bot_main, name, value)
    # The one call that would hit the network.
    monkeypatch.setattr(Dispatcher, "start_polling", _poll)
    return wiring


async def test_auth_middleware_applied_before_router(monkeypatch: pytest.MonkeyPatch) -> None:
    wiring = _patch_amain(monkeypatch)
    await bot_main.amain()

    dispatcher = wiring.dispatcher
    assert dispatcher is not None
    # The gate lives on `update`, so it wraps commands, callbacks and plain text alike.
    assert any(isinstance(m, AuthMiddleware) for m in dispatcher.update.outer_middleware)
    assert dispatcher.sub_routers  # and the handlers sit behind it

    deps = wiring.deps
    assert deps is not None
    assert deps.settings.tg_allowed_user_ids == [42]
    assert wiring.port == bot_main.BOT_HTTP_PORT
    pool_kwargs = wiring.pool_kwargs["kwargs"]
    assert pool_kwargs["autocommit"] is True
    assert pool_kwargs["prepare_threshold"] == 0
    assert pool_kwargs["row_factory"] is dict_row
    # Startup order: both table setups, the MCP session, then the polling loop.
    assert "saver-setup" in wiring.events
    assert "tracer-open" in wiring.events
    assert "bridge-connect" in wiring.events
    assert wiring.webhook_drop is True  # else old messages replay in a burst
    assert wiring.events.index("health-start") < wiring.events.index("polling")
    # Shutdown order: the HTTP sidecar goes first, the pool last.
    assert wiring.events[-4:] == ["health-stop", "bridge-close", "model-close", "pool-close"]


async def test_amain_passes_the_llm_key_to_the_model(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """`AI_API_KEY` empty = the `Bearer local` placeholder llama.cpp ignores; set = used."""
    monkeypatch.chdir(tmp_path)  # the repo `.env` must not satisfy the required fields
    monkeypatch.setenv("TG_BOT_TOKEN", "42:secret-token")  # keep `load_bot_settings` happy
    monkeypatch.setenv("TG_ALLOWED_USER_IDS", "[42]")
    monkeypatch.delenv("AI_API_KEY", raising=False)
    wiring = _patch_amain(monkeypatch)
    wiring.settings.ai_api_key = ""
    await bot_main.amain()
    assert wiring.model_kwargs["api_key"] == "local"

    monkeypatch.setenv("AI_API_KEY", "sk-example-not-a-real-key")
    settings = load_bot_settings()
    assert settings.ai_api_key == "sk-example-not-a-real-key"  # env name, not field name
    wiring = _patch_amain(monkeypatch)
    wiring.settings.ai_api_key = settings.ai_api_key
    await bot_main.amain()
    assert wiring.model_kwargs["api_key"] == "sk-example-not-a-real-key"
    assert wiring.model_kwargs["base_url"] == settings.ai_llm_url


async def test_configure_logging_does_not_leak_secrets(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO)
    calls: list[dict[str, Any]] = []
    real_basic_config = logging.basicConfig

    def _spy(**kwargs: Any) -> None:
        calls.append(kwargs)
        real_basic_config(**kwargs)
        # `force=True` drops every root handler, pytest's capture handler included.
        logging.getLogger().addHandler(caplog.handler)

    monkeypatch.setattr(logging, "basicConfig", _spy)
    wiring = _patch_amain(monkeypatch)
    await bot_main.amain()

    assert calls == [{"level": logging.INFO, "format": LOG_FORMAT, "force": True}]
    assert "%(trace_id)s" in LOG_FORMAT  # every root line carries the correlation id
    assert "bot starting" in caplog.text  # logging is configured and reaches the root
    assert wiring.settings.tg_bot_token not in caplog.text
    assert wiring.settings.db_dsn not in caplog.text
