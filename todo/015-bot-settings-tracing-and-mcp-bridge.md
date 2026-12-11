# 015 — `notekeeper_bot`: settings, PostgreSQL `llm_traces`, and the MCP HTTP bridge

## Goal & Phase Reference
**Phase 4** (`docs/ROADMAP.md` — *Phase 4*, bullets 1–2 and 5: MCP client bridge with `X-Client: notekeeper`, and step-level tracing `llm_traces` in the same PostgreSQL database as the checkpointer).
Single outcome: the bot can talk to `notekeeper_mcp` over Streamable HTTP and persist per-step token/latency telemetry in PostgreSQL.

## Dependencies
`001-uv-workspace-scaffold.md`, `002-core-models-and-errors.md`, `013-mcp-server-mutation-tools.md` (the tools the bridge calls must exist), `006-mcp-settings-compose-and-schema.md` (`DB_DSN`, single database)

## Files to Create / Modify
* Create: `src/notekeeper_bot/config.py` (≤ 70 lines)
* Create: `src/notekeeper_bot/tracing.py` (≤ 150 lines)
* Create: `src/notekeeper_bot/mcp_bridge.py` (≤ 170 lines)
* Create: `tests/bot/test_015_bridge_tracing.py`

## Step-by-Step Implementation Guide (Junior-Friendly)

### 1. Layer rule for this package
`notekeeper_bot` may import `notekeeper_core` and its own modules, plus `aiogram`, `langgraph`, `langgraph-checkpoint-postgres`, `psycopg`, `psycopg_pool`, `httpx2`, `openai`, `mcp`, `pydantic-settings`.
**Forbidden:** `notekeeper_mcp` (any import of it fails the `bot and mcp are isolated` contract), `asyncpg`, `pgvector`, `watchdog`, `httpx`. All vault access goes over the MCP protocol, never over the note-index tables or the filesystem. `psycopg`/`psycopg_pool` are allowed **only** for the bot's own checkpointer and `llm_traces` tables — never `indexed_files` / `note_chunks`.

### 2. `config.py`
```python
from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class BotSettings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    tg_bot_token: str
    tg_allowed_user_ids: list[int]
    ai_llm_url: str = Field(default="http://localhost:6969/v1")
    ai_llm_model: str = Field(default="gemma-3-12b-it")
    mcp_url: str = Field(default="http://localhost:4242/mcp")
    db_dsn: str = Field(
        default="postgresql://notekeeper:notekeeper_secret_change_me@127.0.0.1:5432/notekeeper"
    )

    recursion_limit: int = Field(default=10)     # AGENTS.md §2
    max_tokens: int = Field(default=1024)        # AGENTS.md §2
    max_tool_output_chars: int = Field(default=16000)   # NFR-01
    max_message_chars: int = Field(default=4096)        # Telegram limit


def load_bot_settings() -> BotSettings:
    return BotSettings()
```
`tg_bot_token` and `tg_allowed_user_ids` have **no defaults** — the bot must refuse to start without them (`pydantic-settings` raises a clear `ValidationError`). `TG_ALLOWED_USER_IDS` is a JSON array in `.env.example` (`[123456789,987654321]`), which pydantic-settings parses directly into `list[int]`. Never log `tg_bot_token` (`AGENTS.md §3`). There is no `checkpoint_db`, no `log_level`, and no extra env var: the port for the bot health endpoint is a module constant in `__main__.py` (task 018), and logging level is fixed at `INFO`.

### 3. `tracing.py` — the table from `docs/DATABASE.md` §2, verbatim
```python
import psycopg
from psycopg_pool import AsyncConnectionPool

TRACE_DDL = """
CREATE TABLE IF NOT EXISTS llm_traces (
    id                BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    trace_id          TEXT NOT NULL,
    chat_id           BIGINT NOT NULL,
    step              INTEGER NOT NULL,
    prompt_tokens     INTEGER NOT NULL,
    completion_tokens INTEGER NOT NULL,
    latency_ms        INTEGER NOT NULL,
    tool_calls        TEXT NOT NULL DEFAULT '',
    created_at        TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_llm_traces_trace_id ON llm_traces(trace_id);
"""
```
API:
```python
class TraceStore:
    def __init__(self, pool: AsyncConnectionPool) -> None: ...
    async def open(self) -> None: ...          # executes TRACE_DDL once
    async def record(self, *, trace_id: str, chat_id: int, step: int,
                     prompt_tokens: int, completion_tokens: int,
                     latency_ms: int, tool_calls: Sequence[str]) -> None: ...
    async def stats(self, *, limit_traces: int = 20) -> TraceStats: ...

@dataclass(frozen=True)
class TraceStats:
    calls: int
    prompt_tokens: int
    completion_tokens: int
    avg_latency_ms: float
    tool_call_counts: dict[str, int]

def render_stats(stats: TraceStats) -> str: ...   # plain text for the /stats Telegram reply
def new_trace_id() -> str: ...                    # uuid4().hex
```
**Implementation notes:**
* The shared `psycopg_pool.AsyncConnectionPool` is created by the bot entrypoint on `settings.db_dsn` (task 018) with `kwargs={"autocommit": True, "prepare_threshold": 0, "row_factory": dict_row}` and passed to both `TraceStore` and `AsyncPostgresSaver`. Do not create a second pool; `AsyncPostgresSaver` requires autocommit + `dict_row`.
* `llm_traces` lives in the **same PostgreSQL 17 database** as the LangGraph checkpoints (`docs/DATABASE.md` §2). Do not create a second database.
* `TraceStore` does not own the pool and must not close it; the entrypoint does.
* `tool_calls` is a single `TEXT` column: store `",".join(names)`, e.g. `"search_vault,update_section"`. Empty string when the step returned text only.
* `stats()` aggregates with SQL (`COUNT`, `COALESCE(SUM(...), 0)`, `COALESCE(AVG(...), 0)`) and splits `tool_calls` in Python — no pandas, no ORM.
* `render_stats` returns short plain text (no Markdown tables; Telegram renders them badly). Keep it under 1000 chars.
* Guard every write with `except Exception` (not `BaseException`/`CancelledError`) → log a WARNING with the trace_id only; telemetry must never crash a user-facing turn.

### 4. `mcp_bridge.py`
The MCP SDK is **2.3** (`mcp>=2.3,<3`): `streamable_http_client` replaces `streamablehttp_client` and yields two streams, `ClientSession` is unchanged, and `mcp`/`openai` use `httpx2` (not `httpx`). Pass headers by constructing an `httpx2.AsyncClient`:
```python
from contextlib import AsyncExitStack
from typing import Any

import httpx2
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

CLIENT_NAME = "notekeeper"


class McpBridgeError(RuntimeError):
    """Raised when the MCP server cannot be reached after one reconnect attempt."""


class NotekeeperBridge:
    def __init__(self, mcp_url: str, *, max_output_chars: int = 16000) -> None: ...
    async def connect(self) -> None: ...
    async def close(self) -> None: ...
    async def tool_schemas(self) -> list[dict[str, Any]]: ...
    async def call(self, name: str, arguments: dict[str, Any]) -> str: ...
```
* Connect once:
  ```python
  stack = AsyncExitStack()
  http = await stack.enter_async_context(
      httpx2.AsyncClient(headers={"X-Client": CLIENT_NAME},
                         timeout=httpx2.Timeout(30.0, read=120.0))
  )
  read, write = await stack.enter_async_context(
      streamable_http_client(self._mcp_url, http_client=http)
  )
  session = await stack.enter_async_context(ClientSession(read, write))
  await session.initialize()
  self._stack, self._session = stack, session
  ```
  `headers={"X-Client": "notekeeper"}` — that header is what the commit-attribution tests in tasks 013/014 assert.
* **Build the OpenAI tool dicts without touching the schemas** (`AGENTS.md §2` "no LangChain schema bloat"). In mcp 2.x the model attribute is `input_schema`:
  ```python
  [{"type": "function", "function": {
        "name": t.name,
        "description": t.description or t.name,
        "parameters": t.input_schema}} for t in (await self._session.list_tools()).tools]
  ```
  Cache the result after the first `list_tools()` — a `tools` array that changes bytes between turns destroys the `llama.cpp` KV-cache prefix (`NFR-01`, `AGENTS.md §2`). Do not sort, rename, annotate, or "improve" the schemas.
* `call()`: single text part extraction — `"".join(part.text for part in result.content if part.type == "text")`; if `result.is_error`, return the error text prefixed with `"ERROR: "` rather than raising (the model must see the failure and can retry). Truncate to `max_output_chars` and append `"\n[…truncated]"`.
* Reconnect policy: on any transport exception, `close()` then `connect()` once and retry the call **one** time; a second failure raises `McpBridgeError(RuntimeError)` with a message safe to show the user (no URL credentials).
* Timeouts: the `httpx2.AsyncClient` above carries `30s` total / `120s` read; do not pass v1-only `sse_read_timeout` kwargs to `streamable_http_client`.

### 5. Do not build the graph here
`graph/state.py` and `graph/workflow.py` are task 016. This task ends with a working bridge and a working trace store.

## Unit / Integration Tests to Write
`tests/bot/test_015_bridge_tracing.py` — bridge tests need no DB and no live MCP server; tracing tests are DB-gated:
```python
DSN = os.getenv("NK_TEST_DB_DSN", "")
db_required = pytest.mark.skipif(not DSN, reason="NK_TEST_DB_DSN is not set")
```

Bridge (fake `ClientSession`/transport, no network):
1. `test_bridge_schema_adapter_is_passthrough` — feed a fake `Tool`-like object with a flat `input_schema` and assert the emitted dict is `{"type":"function","function":{name,description,parameters}}` with `parameters` byte-identical to the input schema (`assert adapter(tool)["function"]["parameters"] == tool.input_schema`).
2. `test_schema_cache_is_stable_across_calls` — two `tool_schemas()` calls return identical JSON (`json.dumps(a) == json.dumps(b)`) — the KV-cache stability guarantee.
3. `test_call_joins_text_parts`.
4. `test_call_truncates_over_16000_chars` — output length ≤ 16000 + marker.
5. `test_call_returns_error_text_when_is_error` — `is_error=True` yields a string starting `ERROR:`, not an exception.
6. `test_call_retries_once_then_raises` — fake transport fails twice ⇒ `McpBridgeError` after exactly 2 attempts.
7. `test_error_message_has_no_url_secrets` — the raised message does not contain the DSN-like fragment of the MCP URL userinfo.

Tracing (`@db_required`, real PostgreSQL on `NK_TEST_DB_DSN`):
8. `test_trace_table_created` — after `open()`, `SELECT to_regclass('llm_traces')` is not null and `SELECT to_regclass('idx_llm_traces_trace_id')` is not null.
9. `test_record_and_read_back` — inserted row round-trips with all 8 fields (`created_at` is set by the DB).
10. `test_stats_aggregates_multiple_steps` — 3 records → `calls == 3`, sums correct, `avg_latency_ms` correct.
11. `test_stats_tool_call_counts` — `"search_vault,update_section"` counts each tool.
12. `test_stats_empty_table_returns_zeroes` — truncate the table first; no division-by-zero on `AVG`.
13. `test_render_stats_is_short_plain_text` — length < 1000, no Markdown table pipes.
14. `test_trace_failure_does_not_raise` — monkeypatch the pool's `connection()` to raise `psycopg.OperationalError` (or any `Exception`) ⇒ `record()` logs a warning and does not propagate.
15. `test_new_trace_id_is_unique_and_hex` — 100 ids unique, all match `^[0-9a-f]{32}$`.

## Definition of Done (Verification Commands)
```bash
uv run ruff check . && uv run ruff format --check .
uv run mypy src tests
uv run lint-imports
export NK_TEST_DB_DSN=postgresql://notekeeper:notekeeper_secret_change_me@127.0.0.1:5432/notekeeper
uv run pytest tests/bot/test_015_bridge_tracing.py -v
uv run pytest -m "not eval"
```
`uv run lint-imports` must still print `Contracts: 2 kept, 0 broken` — this is the first Phase-4 task where a forbidden `notekeeper_mcp` import is tempting. It stays forbidden. The bot imports `psycopg` for its own tables only; `asyncpg` stays banned.

## Result

**Status:** DONE — `src/notekeeper_bot/config.py` (42 lines), `tracing.py` (148 lines),
`mcp_bridge.py` (130 lines) and `tests/bot/test_015_bridge_tracing.py` (380 lines, 17 tests: 11
bridge/config cases with no network, 6 DB-gated `llm_traces` cases). `lint-imports` still prints
`Contracts: 2 kept, 0 broken`: nothing here imports `notekeeper_mcp`, `asyncpg`, `pgvector` or `httpx`.

**Gate (all green; the DB-gated ones with a live `pgvector/pgvector:pg17`):**
```
uv run ruff check . && uv run ruff format --check .   All checks passed! / 53 files already formatted
uv run mypy src tests                                Success: no issues found in 46 source files
uv run lint-imports                                  Contracts: 2 kept, 0 broken.
uv run pytest tests/bot/test_015_bridge_tracing.py   11 passed, 6 skipped   (no NK_TEST_DB_DSN)
NK_TEST_DB_DSN=... pytest tests/bot/test_015...      17 passed
uv run pytest -m "not eval"                          227 passed, 65 skipped
NK_TEST_DB_DSN=... uv run pytest -m "not eval"       292 passed
```

**Decisions / deviations worth knowing:**
* **Bug found in the guide's `TraceStore.open()` (fixed at the root).** The documented shared pool is
  built with `prepare_threshold=0` (required by `AsyncPostgresSaver`), so every statement is prepared —
  and `conn.execute(TRACE_DDL)` fails with `psycopg.errors.SyntaxError: cannot insert multiple commands
  into a prepared statement`, because `TRACE_DDL` holds the `CREATE TABLE` **and** the `CREATE INDEX`
  from `docs/DATABASE.md` §2. Fixed with `prepare=False` on that one call (simple query protocol),
  keeping the documented DDL verbatim; a regression mutation re-enables `prepare=True` and the test
  catches it.
* `BotSettings` keeps its two required fields defaultless, so mypy's `call-arg` cannot know
  `pydantic-settings` fills them from the env. `load_bot_settings()` carries one documented
  `# type: ignore[call-arg]`; the tests pass `_env_file=None` (same pattern as task 006) so the repo's
  real `.env` cannot mask a missing token.
* `stats()` casts rows to `dict[str, Any]`: the pool supplies `row_factory=dict_row`, which psycopg's
  static types cannot see through the pool's generic cursor. One helper in the tests does the same.
* `stats()` aggregates with SQL but **counts tool calls from a second query over the same
  `ORDER BY id` window**, because `tool_calls` is a flat `TEXT` column (`"a,b"`) and there is no
  array to unnest. `ORDER BY id` is the tie-breaker: `created_at` can repeat within a millisecond.
  `COALESCE(avg(...), 0)` is what makes an empty window report `0.0` instead of `NULL` (test 12).
* `record()` catches `Exception` (never `BaseException`), logs a WARNING with the `trace_id` and no
  `exc_info` text beyond it: a downed database must not fail a user's turn, and the DSN must not reach
  the logs (`AGENTS.md` §3).
* The bridge caches the OpenAI `tools` array after the first `list_tools()` and returns the *same*
  objects; `openai_tool()` passes `tool.input_schema` through by reference, never copying or annotating
  it, so the `llama.cpp` KV-cache prefix stays byte-identical between turns.
* `_recovering()` reconnects and retries **once**, then raises `McpBridgeError(UNAVAILABLE)` with
  `from None`. The chained transport error can carry the MCP URL's userinfo, and this exception is what
  reaches a Telegram handler; the failure is logged without `exc_info` for the same reason.
* A tool-level failure is a normal string (`"ERROR: ..."`), never an exception, so the model sees it and
  can retry. Truncation is a hard slice at `max_output_chars` plus `"\n[…truncated]"` — the marker is
  appended after the cap, exactly as the guide specifies.
* `httpx2` (not `httpx`) throughout: mcp 2.3 and openai 3.66 share `httpx2`, and mixing the two would
  create two transport stacks.
* `TraceStore` never owns the pool; `open()`, `record()` and `stats()` borrow connections and the
  entrypoint (task 018) closes it.

**Mutation checks (each expected failure observed with `-k`; sources restored and `cmp`-verified):**
| Mutation | Caught by |
| :--- | :--- |
| `openai_tool` rewrites `parameters` | `test_bridge_schema_adapter_is_passthrough` |
| schema cache disabled | `test_schema_cache_is_stable_across_calls` |
| `is_error` ignored | `test_call_returns_error_text_when_is_error` |
| truncation removed | `test_call_truncates_over_16000_chars` |
| error message interpolates the URL | `test_error_message_has_no_url_secrets` |
| retry removed | `test_call_retries_once_then_raises` |
| `tool_calls` counted without splitting | `test_stats_tool_call_counts` |
| `record()` stops guarding exceptions | `test_trace_failure_does_not_raise` |
| multi-statement DDL prepared again | `test_trace_table_created` |

**Environment deviation:** no `docker compose` plugin in this sandbox (as in 006/014), so the database was
a `pgvector/pgvector:pg17` container started with `docker run --network container:<self>`; removed after
verification.
