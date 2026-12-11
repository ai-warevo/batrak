"""Task 021: bot observability — the metrics server, the per-update trace id, the counters.

No Telegram, no database, no MCP server. The `httpx2` hook is read on the wire through a
`MockTransport`, `MetricsServer` binds a port the OS picks (never the real 9091), and the
counters are read from the process-wide registry as deltas.
"""

from __future__ import annotations

import json
import logging
import re
import socket
import urllib.request
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import httpx2
import pytest
from aiogram.types import TelegramObject
from prometheus_client import REGISTRY

from notekeeper_bot.config import BotSettings, load_bot_settings
from notekeeper_bot.mcp_bridge import CLIENT_NAME, NotekeeperBridge
from notekeeper_bot.observability import (
    MetricsServer,
    TraceIdMiddleware,
    _trace_id,
    current_trace_id,
    http_client_kwargs,
    inject_trace_id,
    record_llm,
    record_review,
    record_update,
)
from notekeeper_bot.telegram import handlers
from notekeeper_bot.telegram.handlers import BotDeps, build_dispatcher
from notekeeper_bot.telegram.middleware import AuthMiddleware

ROOT = Path(__file__).resolve().parents[2]
UPDATES = "notekeeper_bot_updates_total"
REVIEWS = "notekeeper_bot_reviews_total"


def sample(name: str, labels: dict[str, str] | None = None) -> float:
    return REGISTRY.get_sample_value(name, labels or {}) or 0.0


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _port_is_free(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            probe.bind(("127.0.0.1", port))
        except OSError:
            return False
    return True


def _scrape(port: int) -> str:
    with urllib.request.urlopen(f"http://127.0.0.1:{port}/metrics", timeout=5) as response:
        assert response.status == 200
        return str(response.read().decode())


def _event(user_id: int) -> TelegramObject:
    """A fake middleware event; the real gate receives `Update` objects instead."""
    return cast(TelegramObject, SimpleNamespace(from_user=SimpleNamespace(id=user_id)))


class _Handler:
    def __init__(self) -> None:
        self.calls = 0

    async def __call__(self, event: TelegramObject, data: dict[str, Any]) -> str:
        self.calls += 1
        return "handled"


# --- `MetricsServer` -------------------------------------------------------------------------------


def test_metrics_server_serves_metrics() -> None:
    port = _free_port()
    server = MetricsServer(port)
    server.start()
    try:
        assert "notekeeper_bot_updates_total" in _scrape(port)
    finally:
        server.stop()
    assert _port_is_free(port)  # `stop()` released the socket


def test_metrics_server_survives_a_taken_port(caplog: pytest.LogCaptureFixture) -> None:
    port = _free_port()
    first = MetricsServer(port)
    first.start()
    second = MetricsServer(port)
    with caplog.at_level(logging.ERROR, logger="notekeeper_bot.observability"):
        second.start()  # must not raise: the bot keeps running without metrics
        second.stop()
    first.stop()
    assert "metrics server disabled" in caplog.text
    assert _port_is_free(port)


def test_metrics_port_defaults_to_9091(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.chdir(tmp_path)  # the repo `.env` is not read
    monkeypatch.delenv("TG_METRICS_PORT", raising=False)
    monkeypatch.setenv("TG_BOT_TOKEN", "42:secret-token")
    monkeypatch.setenv("TG_ALLOWED_USER_IDS", "[42]")
    assert load_bot_settings().tg_metrics_port == 9091
    monkeypatch.setenv("TG_METRICS_PORT", "9999")
    assert load_bot_settings().tg_metrics_port == 9999


def test_metrics_body_has_no_secrets(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.chdir(tmp_path)
    token = "1234567890:AAFsecret-token-must-not-leak"
    monkeypatch.setenv("TG_BOT_TOKEN", token)
    monkeypatch.setenv("TG_ALLOWED_USER_IDS", "[42]")
    monkeypatch.setenv("DB_DSN", "postgresql://notekeeper:secret_password@127.0.0.1:5432/nk")
    settings = load_bot_settings()
    assert settings.tg_bot_token == token
    assert "secret_password" in settings.db_dsn
    record_update("accepted")
    port = _free_port()
    server = MetricsServer(port)
    server.start()
    try:
        body = _scrape(port)
    finally:
        server.stop()
    assert token not in body
    assert "secret_password" not in body
    assert "postgresql://" not in body


# --- `X-Trace-Id` on the bridge's shared client ----------------------------------------------------


async def test_trace_hook_sets_header_from_contextvar() -> None:
    request = httpx2.Request("POST", "http://mcp/mcp")
    token = _trace_id.set("ctx-id")
    try:
        await inject_trace_id(request)
        assert request.headers["X-Trace-Id"] == "ctx-id"
    finally:
        _trace_id.reset(token)


async def test_trace_hook_reaches_the_wire_once_per_request() -> None:
    """One client, two requests, two ids: the hook reads the context per request."""
    seen: list[str] = []

    def transport(request: httpx2.Request) -> httpx2.Response:
        seen.append(request.headers["X-Trace-Id"])
        return httpx2.Response(200, text="ok")

    async with httpx2.AsyncClient(
        transport=httpx2.MockTransport(transport), **http_client_kwargs()
    ) as client:
        await client.post("http://mcp/mcp")
        token = _trace_id.set("second-update")
        try:
            await client.post("http://mcp/mcp")
        finally:
            _trace_id.reset(token)
    assert re.fullmatch(r"[0-9a-f]{32}", seen[0])  # nothing bound: the hook mints one
    assert seen[1] == "second-update"


async def test_bridge_client_carries_the_request_hook(monkeypatch: pytest.MonkeyPatch) -> None:
    """Guards the bridge edit itself: losing `**http_client_kwargs()` loses correlation."""
    seen: dict[str, Any] = {}

    class _Spy:
        def __init__(self, **kwargs: Any) -> None:
            seen.update(kwargs)
            raise RuntimeError("stop before any network")

    monkeypatch.setattr(httpx2, "AsyncClient", _Spy)
    with pytest.raises(RuntimeError, match="stop before any network"):
        await NotekeeperBridge("http://127.0.0.1:1/mcp").connect()
    assert http_client_kwargs() == {"event_hooks": {"request": [inject_trace_id]}}
    assert seen["event_hooks"] == {"request": [inject_trace_id]}
    assert seen["headers"] == {"X-Client": CLIENT_NAME}  # never a static `X-Trace-Id`


async def test_one_trace_id_per_update_rides_every_mcp_call() -> None:
    forwarded: list[str] = []

    async def handler(event: TelegramObject, data: dict[str, Any]) -> str:
        for _ in range(2):  # two MCP calls inside one update
            request = httpx2.Request("POST", "http://mcp/mcp")
            await inject_trace_id(request)
            forwarded.append(request.headers["X-Trace-Id"])
        forwarded.append(current_trace_id())  # what the turn's `trace_id` is built from
        return "handled"

    middleware, event = TraceIdMiddleware(), _event(42)
    await middleware(handler, event, {})
    await middleware(handler, event, {})
    assert forwarded[0] == forwarded[1] == forwarded[2]  # update 1: one id everywhere
    assert forwarded[3] == forwarded[4] == forwarded[5] != forwarded[0]  # update 2: a new one


# --- `TraceIdMiddleware` on the dispatcher ---------------------------------------------------------


async def test_trace_middleware_sets_a_fresh_id_per_update() -> None:
    seen: list[str] = []

    async def handler(event: TelegramObject, data: dict[str, Any]) -> str:
        seen.append(current_trace_id())
        return "handled"

    async def boom(event: TelegramObject, data: dict[str, Any]) -> str:
        raise RuntimeError("handler failed")

    middleware, event = TraceIdMiddleware(), _event(42)
    await middleware(handler, event, {})
    await middleware(handler, event, {})
    with pytest.raises(RuntimeError, match="handler failed"):
        await middleware(boom, event, {})
    assert len(set(seen)) == 2
    assert all(re.fullmatch(r"[0-9a-f]{32}", value) for value in seen)
    assert current_trace_id() == ""  # reset after every update, failed ones included


async def test_trace_middleware_is_registered_outermost(monkeypatch: pytest.MonkeyPatch) -> None:
    at_gate: list[str] = []

    class _ProbeGate(AuthMiddleware):
        async def __call__(
            self,
            handler: Any,
            event: TelegramObject,
            data: dict[str, Any],
        ) -> Any:
            at_gate.append(current_trace_id())
            return await super().__call__(handler, event, data)

    monkeypatch.setattr(handlers, "AuthMiddleware", _ProbeGate)
    deps = BotDeps(
        # The two required fields have no default on purpose; pydantic-settings fills them.
        settings=BotSettings(_env_file=None, tg_bot_token="1:test", tg_allowed_user_ids=[42]),  # type: ignore[call-arg]
        graph=cast(Any, None),
        bridge=cast(Any, None),
        tracer=cast(Any, None),
    )
    chain = build_dispatcher(deps).update.outer_middleware
    # aiogram runs outer middlewares in *registration* order: `wrap_middlewares` wraps in
    # reverse, so the first registered is the outermost. The trace middleware therefore
    # sits right before the gate, and aiogram's own built-ins sit before both.
    assert isinstance(chain[-1], AuthMiddleware)
    assert isinstance(chain[-2], TraceIdMiddleware)

    reached: list[str] = []

    async def inner(event: TelegramObject, **kwargs: Any) -> str:
        reached.append(current_trace_id())
        return "handled"

    # The dispatcher's own wrapping, driven by hand over our two middlewares (the
    # built-ins ahead of them need a live `Bot`).
    wrapped = chain.wrap_middlewares(list(chain)[-2:], inner)
    assert await wrapped(_event(7), {}) is None  # the gate drops the stranger, silently
    assert re.fullmatch(r"[0-9a-f]{32}", at_gate[0])  # the id already exists at the gate
    assert reached == []
    assert current_trace_id() == ""
    assert await wrapped(_event(42), {}) == "handled"  # and it is the handler's id too
    assert reached == [at_gate[1]] != [at_gate[0]]  # one id per update, fresh each time
    assert current_trace_id() == ""


# --- counters --------------------------------------------------------------------------------------


async def test_updates_metric_counts_accepted_and_dropped() -> None:
    handler, gate = _Handler(), AuthMiddleware({42})
    accepted, dropped = {"status": "accepted"}, {"status": "dropped"}
    before = (sample(UPDATES, accepted), sample(UPDATES, dropped))

    assert await gate(handler, _event(42), {}) == "handled"
    assert await gate(handler, _event(7), {}) is None

    after = (sample(UPDATES, accepted), sample(UPDATES, dropped))
    assert [a - b for a, b in zip(after, before, strict=True)] == [1, 1]
    assert handler.calls == 1


def test_review_metric_accepts_only_three_decisions() -> None:
    decisions = ("approve", "revise", "cancel")
    labels = {decision: {"decision": decision} for decision in decisions}
    before = {decision: sample(REVIEWS, label) for decision, label in labels.items()}

    record_review("approve")
    record_review("revise")
    record_review("cancel")
    record_review("oops")  # unknown action
    record_review({"action": "revise"})  # the raw `interrupt()` resume value
    record_review({"action": "nope"})
    record_review(None)  # a non-dict resume value
    record_review("")

    after = {decision: sample(REVIEWS, label) for decision, label in labels.items()}
    # "cancel", "oops", {"action": "nope"}, None and "" all count as `cancel`.
    assert {d: after[d] - before[d] for d in decisions} == {"approve": 1, "revise": 2, "cancel": 5}


def test_llm_metrics_record_status_latency_and_tokens() -> None:
    requests = "notekeeper_bot_llm_requests_total"
    latency = "notekeeper_bot_llm_latency_seconds_count"
    tokens = "notekeeper_bot_llm_tokens_total"
    before = (
        sample(requests, {"status": "ok"}),
        sample(requests, {"status": "error"}),
        sample(latency),
        sample(tokens, {"kind": "prompt"}),
        sample(tokens, {"kind": "completion"}),
    )

    record_llm("ok", 0.2, 10, 5)
    record_llm("error", 0.3, 0, 0)

    after = (
        sample(requests, {"status": "ok"}),
        sample(requests, {"status": "error"}),
        sample(latency),
        sample(tokens, {"kind": "prompt"}),
        sample(tokens, {"kind": "completion"}),
    )
    assert [a - b for a, b in zip(after, before, strict=True)] == [1, 1, 2, 10, 5]


def test_dashboard_queries_names_the_bot_scrape_exposes() -> None:
    """A panel that queries a misspelled metric renders empty forever: catch it here."""
    dashboard = json.loads(
        (ROOT / "tools/grafana/dashboards/notekeeper.json").read_text(encoding="utf-8")
    )
    exprs = " ".join(t["expr"] for p in dashboard["panels"] for t in p["targets"])
    names: set[str] = set(re.findall(r"notekeeper_bot_[a-z_]+", exprs))
    record_llm("ok", 0.1, 1, 1)  # a histogram exposes its `_bucket` children once observed
    port = _free_port()
    server = MetricsServer(port)
    server.start()
    try:
        body = _scrape(port)
    finally:
        server.stop()
    assert {"notekeeper_bot_updates_total", "notekeeper_bot_reviews_total"} <= names
    for name in sorted(names):
        assert name in body, name
