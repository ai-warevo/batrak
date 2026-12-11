"""`notekeeper_bot` bridge and tracing tests (task 015).

The bridge cases run without a network: the transport is a stub and only the
bridge's own logic is under test. The `llm_traces` cases are DB-gated on
`NK_TEST_DB_DSN` and use the bot's real `psycopg_pool` configuration
(`autocommit`, `prepare_threshold=0`, `dict_row`), never `asyncpg`.
"""

import json
import os
import re
from collections.abc import AsyncIterator, Sequence
from types import SimpleNamespace
from typing import Any, cast

import psycopg
import pytest
from mcp.types import CallToolResult, ImageContent, TextContent, Tool
from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool
from pydantic import ValidationError

from mcp import ClientSession
from notekeeper_bot.config import BotSettings
from notekeeper_bot.mcp_bridge import (
    TRUNCATION_MARKER,
    UNAVAILABLE,
    McpBridgeError,
    NotekeeperBridge,
    openai_tool,
)
from notekeeper_bot.tracing import TraceStats, TraceStore, new_trace_id, render_stats

DSN = os.getenv("NK_TEST_DB_DSN", "")
db_required = pytest.mark.skipif(not DSN, reason="NK_TEST_DB_DSN is not set")

SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {"query": {"type": "string"}, "limit": {"type": "integer", "default": 5}},
    "required": ["query"],
}


def _tool(name: str = "search_vault", description: str = "Search the vault.") -> Tool:
    return Tool(name=name, description=description, input_schema=SCHEMA)


def _result(*texts: str, is_error: bool = False) -> CallToolResult:
    return CallToolResult(
        content=[TextContent(type="text", text=text) for text in texts], is_error=is_error
    )


class _FakeSession:
    """Stands in for `ClientSession`: the transport is not what these tests cover."""

    def __init__(
        self,
        responses: Sequence[CallToolResult | Exception],
        tools: Sequence[Tool] = (),
    ) -> None:
        self._responses = list(responses)
        self._tools = list(tools)
        self.tool_calls = 0
        self.list_calls = 0

    async def call_tool(self, name: str, arguments: dict[str, Any]) -> CallToolResult:
        self.tool_calls += 1
        # The last response repeats, so "always fails" needs one element only.
        response = self._responses.pop(0) if len(self._responses) > 1 else self._responses[0]
        if isinstance(response, Exception):
            raise response
        return response

    async def list_tools(self) -> Any:
        self.list_calls += 1
        return SimpleNamespace(tools=self._tools)


def _bridge(fake: _FakeSession) -> NotekeeperBridge:
    # `secret` in the URL userinfo is the leak this test file hunts for.
    bridge = NotekeeperBridge("http://notekeeper:secret@127.0.0.1:4242/mcp")
    bridge._session = cast(ClientSession, fake)
    return bridge


async def test_bridge_schema_adapter_is_passthrough() -> None:
    tool = _tool()

    adapted = openai_tool(tool)

    assert adapted["type"] == "function"
    assert adapted["function"]["name"] == "search_vault"
    assert adapted["function"]["description"] == "Search the vault."
    assert adapted["function"]["parameters"] == tool.input_schema
    # Byte-identical: a rewritten schema would invalidate the `llama.cpp` KV-cache.
    assert json.dumps(adapted["function"]["parameters"], sort_keys=True) == json.dumps(
        SCHEMA, sort_keys=True
    )


async def test_schema_cache_is_stable_across_calls() -> None:
    fake = _FakeSession([], tools=[_tool("search_vault"), _tool("read_note")])
    bridge = _bridge(fake)

    first = await bridge.tool_schemas()
    second = await bridge.tool_schemas()

    assert json.dumps(first) == json.dumps(second)
    assert [item["function"]["name"] for item in first] == ["search_vault", "read_note"]
    assert fake.list_calls == 1  # cached, not re-listed between turns


async def test_call_joins_text_parts() -> None:
    fake = _FakeSession(
        [
            CallToolResult(
                content=[
                    TextContent(type="text", text="first "),
                    ImageContent(type="image", data="ignored", mime_type="image/png"),
                    TextContent(type="text", text="second"),
                ]
            )
        ]
    )

    assert await _bridge(fake).call("read_note", {"path": "a.md"}) == "first second"


async def test_call_truncates_over_16000_chars() -> None:
    bridge = _bridge(_FakeSession([_result("x" * 20_000)]))

    text = await bridge.call("read_note", {"path": "a.md"})

    assert len(text) == 16_000 + len(TRUNCATION_MARKER)
    assert text.endswith(TRUNCATION_MARKER)


async def test_call_returns_error_text_when_is_error() -> None:
    result = await _bridge(_FakeSession([_result("[note_not_found] gone", is_error=True)])).call(
        "read_note", {"path": "gone.md"}
    )

    assert result.startswith("ERROR: ")
    assert "[note_not_found]" in result


async def test_call_retries_once_then_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _FakeSession([ConnectionError("transport died")])
    bridge = _bridge(fake)

    async def reconnect() -> None:
        bridge._session = cast(ClientSession, fake)

    monkeypatch.setattr(bridge, "connect", reconnect)

    with pytest.raises(McpBridgeError):
        await bridge.call("read_note", {"path": "a.md"})

    assert fake.tool_calls == 2  # one attempt, one retry, no third


async def test_error_message_has_no_url_secrets(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _FakeSession([ConnectionError("transport died")])
    bridge = _bridge(fake)

    async def reconnect() -> None:
        bridge._session = cast(ClientSession, fake)

    monkeypatch.setattr(bridge, "connect", reconnect)

    with pytest.raises(McpBridgeError) as excinfo:
        await bridge.call("read_note", {"path": "a.md"})

    assert str(excinfo.value) == UNAVAILABLE
    assert "secret" not in str(excinfo.value)
    assert "127.0.0.1" not in str(excinfo.value)


def test_bot_settings_require_token_and_allowed_users(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("TG_BOT_TOKEN", raising=False)
    monkeypatch.delenv("TG_ALLOWED_USER_IDS", raising=False)

    with pytest.raises(ValidationError):
        BotSettings(_env_file=None)  # type: ignore[call-arg]


def test_bot_settings_parse_allowed_user_ids(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TG_BOT_TOKEN", "123:abc")
    monkeypatch.setenv("TG_ALLOWED_USER_IDS", "[1, 2]")

    settings = BotSettings(_env_file=None)  # type: ignore[call-arg]

    assert settings.tg_allowed_user_ids == [1, 2]
    assert settings.recursion_limit == 10
    assert settings.max_tokens == 1024
    assert settings.max_tool_output_chars == 16000


async def _fetch(pool: AsyncConnectionPool, sql: str) -> list[dict[str, Any]]:
    """Rows as dicts: the pool supplies `dict_row`, which psycopg's types cannot see."""
    async with pool.connection() as conn:
        cursor = await conn.execute(sql)
        return cast(list[dict[str, Any]], await cursor.fetchall())


@pytest.fixture()
async def pool() -> AsyncIterator[AsyncConnectionPool]:
    """The bot's real pool configuration, on an empty `llm_traces` table."""
    pool = AsyncConnectionPool(
        DSN,
        min_size=1,
        max_size=2,
        open=False,
        kwargs={"autocommit": True, "prepare_threshold": 0, "row_factory": dict_row},
    )
    await pool.open()
    try:
        async with pool.connection() as conn:
            await conn.execute("DROP TABLE IF EXISTS llm_traces")
        yield pool
    finally:
        await pool.close()


@pytest.fixture()
async def store(pool: AsyncConnectionPool) -> TraceStore:
    """Unopened on purpose: `open()` is what several cases assert."""
    return TraceStore(pool)


@db_required
async def test_trace_table_created(pool: AsyncConnectionPool, store: TraceStore) -> None:
    await store.open()
    await store.open()  # idempotent, like every other DDL in this project

    (row,) = await _fetch(
        pool,
        "SELECT to_regclass('llm_traces') AS table_name,"
        " to_regclass('idx_llm_traces_trace_id') AS index_name",
    )

    assert row["table_name"] is not None
    assert row["index_name"] is not None


@db_required
async def test_record_and_read_back(pool: AsyncConnectionPool, store: TraceStore) -> None:
    await store.open()
    await store.record(
        trace_id="trace-1",
        chat_id=42,
        step=3,
        prompt_tokens=120,
        completion_tokens=30,
        latency_ms=250,
        tool_calls=["search_vault", "update_section"],
    )

    (row,) = await _fetch(
        pool,
        "SELECT trace_id, chat_id, step, prompt_tokens, completion_tokens,"
        " latency_ms, tool_calls, created_at FROM llm_traces",
    )

    assert row["trace_id"] == "trace-1"
    assert row["chat_id"] == 42
    assert row["step"] == 3
    assert row["prompt_tokens"] == 120
    assert row["completion_tokens"] == 30
    assert row["latency_ms"] == 250
    assert row["tool_calls"] == "search_vault,update_section"
    assert row["created_at"] is not None  # set by the DB default


@db_required
async def test_stats_aggregates_multiple_steps(store: TraceStore) -> None:
    await store.open()
    for step, (latency, prompt, completion) in enumerate(
        [(100, 10, 1), (200, 20, 2), (300, 30, 3)]
    ):
        await store.record(
            trace_id="t",
            chat_id=1,
            step=step,
            prompt_tokens=prompt,
            completion_tokens=completion,
            latency_ms=latency,
            tool_calls=[],
        )

    stats = await store.stats()

    assert stats.calls == 3
    assert stats.prompt_tokens == 60
    assert stats.completion_tokens == 6
    assert stats.avg_latency_ms == 200.0


@db_required
async def test_stats_tool_call_counts(store: TraceStore) -> None:
    await store.open()
    for tool_calls in (["search_vault", "update_section"], ["search_vault"], []):
        await store.record(
            trace_id="t",
            chat_id=1,
            step=0,
            prompt_tokens=1,
            completion_tokens=1,
            latency_ms=1,
            tool_calls=tool_calls,
        )

    stats = await store.stats()

    assert stats.tool_call_counts == {"search_vault": 2, "update_section": 1}


@db_required
async def test_stats_empty_table_returns_zeroes(store: TraceStore) -> None:
    await store.open()  # the fixture dropped the table: this is a genuinely empty one

    stats = await store.stats()

    assert stats == TraceStats(
        calls=0,
        prompt_tokens=0,
        completion_tokens=0,
        avg_latency_ms=0.0,
        tool_call_counts={},
    )


def test_render_stats_is_short_plain_text() -> None:
    text = render_stats(
        TraceStats(
            calls=123,
            prompt_tokens=45_678,
            completion_tokens=9_012,
            avg_latency_ms=1234.5,
            tool_call_counts={"search_vault": 40, "update_section": 12, "delete_note": 1},
        )
    )

    assert len(text) < 1000
    assert "|" not in text  # no Markdown table: Telegram renders it badly
    assert "LLM steps: 123" in text
    assert "search_vault" in text


@db_required
async def test_trace_failure_does_not_raise(caplog: pytest.LogCaptureFixture) -> None:
    store = TraceStore(cast(AsyncConnectionPool, _BrokenPool()))

    with caplog.at_level("WARNING"):
        await store.record(
            trace_id="trace-broken",
            chat_id=1,
            step=0,
            prompt_tokens=0,
            completion_tokens=0,
            latency_ms=0,
            tool_calls=[],
        )

    assert "trace-broken" in caplog.text


def test_new_trace_id_is_unique_and_hex() -> None:
    ids = {new_trace_id() for _ in range(100)}

    assert len(ids) == 100
    assert all(re.fullmatch(r"[0-9a-f]{32}", value) for value in ids)


class _BrokenPool:
    """A pool whose every `connection()` fails, as a downed database looks to the caller."""

    def connection(self) -> Any:
        raise psycopg.OperationalError("db is down")
