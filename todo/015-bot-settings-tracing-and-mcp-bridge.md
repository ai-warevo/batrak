# 015 — `notekeeper_bot`: settings, SQLite `llm_traces`, and the MCP HTTP bridge

## Goal & Phase Reference
**Phase 4** (`docs/ROADMAP.md` — *Phase 4*, bullets 1–2 and 5: MCP client bridge with `X-Client: notekeeper`, and step-level tracing `llm_traces` co-located with the checkpointer).
Single outcome: the bot can talk to `notekeeper_mcp` over Streamable HTTP and can persist per-step token/latency telemetry.

## Dependencies
`001-uv-workspace-scaffold.md`, `002-core-models-and-errors.md`, `013-mcp-server-mutation-tools.md` (the tools the bridge calls must exist)

## Files to Create / Modify
* Create: `src/notekeeper_bot/config.py` (≤ 70 lines)
* Create: `src/notekeeper_bot/tracing.py` (≤ 150 lines)
* Create: `src/notekeeper_bot/mcp_bridge.py` (≤ 170 lines)
* Create: `tests/bot/test_015_bridge_tracing.py`

## Step-by-Step Implementation Guide (Junior-Friendly)

### 1. Layer rule for this package
`notekeeper_bot` may import `notekeeper_core` and its own modules, plus `aiogram`, `langgraph`, `langgraph_checkpoints`, `openai`, `mcp`, `pydantic-settings`.
**Forbidden:** `notekeeper_mcp` (any import of it fails the `bot and mcp are isolated` contract), `asyncpg`, `pgvector`, `watchdog`, `httpx`. All vault access goes over the MCP protocol, never over the database or the filesystem.

### 2. `config.py`
```python
from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class BotSettings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    bot_token: str
    allowed_user_id: int
    llm_base_url: str = Field(default="http://127.0.0.1:6969/v1")
    llm_model: str = Field(default="local-model")
    mcp_url: str = Field(default="http://127.0.0.1:7700/mcp")
    checkpoint_db: str = Field(default="./data/notekeeper_bot.sqlite3")

    recursion_limit: int = Field(default=10)     # AGENTS.md §2
    max_tokens: int = Field(default=1024)        # AGENTS.md §2
    max_tool_output_chars: int = Field(default=16000)   # NFR-01
    max_message_chars: int = Field(default=4096)        # Telegram limit
    log_level: str = Field(default="INFO")


def load_bot_settings() -> BotSettings: ...
```
`bot_token` and `allowed_user_id` have **no defaults** — the bot must refuse to start without them (`pydantic-settings` raises a clear `ValidationError`). Never log `bot_token` (`AGENTS.md §3`). Add `checkpoint_db`'s parent directory creation in the bot entrypoint (task 018), not here.

### 3. `tracing.py` — the table from `docs/DATABASE.md` §2, verbatim
```python
TRACE_DDL = """
CREATE TABLE IF NOT EXISTS llm_traces (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    trace_id          TEXT NOT NULL,
    chat_id           INTEGER NOT NULL,
    step              INTEGER NOT NULL,
    prompt_tokens     INTEGER NOT NULL,
    completion_tokens INTEGER NOT NULL,
    latency_ms        INTEGER NOT NULL,
    tool_calls        TEXT NOT NULL DEFAULT '',
    created_at        TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_llm_traces_trace_id ON llm_traces(trace_id);
"""
```
API:
```python
class TraceStore:
    def __init__(self, db_path: str | Path) -> None: ...
    async def open(self) -> None: ...          # aiosqlite connection created by the checkpointer's driver
    async def close(self) -> None: ...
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
* `llm_traces` lives **in the same SQLite file** as the LangGraph checkpoints (`checkpoint_db`) — `docs/DATABASE.md` §2 says "co-located". Do not create a second database file.
* `langgraph-checkpoint-sqlite` uses `aiosqlite`. Import `aiosqlite` for the tracing connection (it is already a transitive dependency of the pinned checkpointer package; add it explicitly to `notekeeper-bot`'s dependencies so the import is honest).
* `tool_calls` is a single TEXT column: store `",".join(names)`, e.g. `"search_vault,update_section"`. Empty string when the step returned text only.
* `stats()` aggregates with SQL (`COUNT`, `SUM`, `AVG`, and `tool_calls` split in Python) — no pandas, no ORM.
* `render_stats` returns short plain text (no Markdown tables; Telegram renders them badly). Keep it under 1000 chars.
* Guard every write with `except sqlite3.Error` → log a WARNING with the trace_id only; telemetry must never crash a user-facing turn.

### 4. `mcp_bridge.py`
```python
from mcp import ClientSession
from mcp.client.streamable_http import streamablehttp_client   # mcp 1.x path

CLIENT_NAME = "notekeeper"


class NotekeeperBridge:
    def __init__(self, mcp_url: str, *, max_output_chars: int = 16000) -> None: ...
    async def connect(self) -> None: ...
    async def close(self) -> None: ...
    async def tool_schemas(self) -> list[dict[str, Any]]: ...
    async def call(self, name: str, arguments: dict[str, Any]) -> str: ...
```
* Connect once: open the `streamablehttp_client` context, enter `ClientSession`, `await session.initialize()`, keep them as instance attributes. `headers={"X-Client": "notekeeper"}` — that header is what the commit-attribution tests in tasks 013/014 assert.
* **Build the OpenAI tool dicts without touching the schemas** (`AGENTS.md §2` "no LangChain schema bloat"):
  ```python
  [{"type": "function", "function": {
        "name": t.name,
        "description": t.description or t.name,
        "parameters": t.inputSchema}} for t in tools]
  ```
  Cache the result after the first `list_tools()` — a `tools` array that changes bytes between turns destroys the `llama.cpp` KV-cache prefix (`NFR-01`, `AGENTS.md §2`). Do not sort, rename, annotate, or "improve" the schemas.
* `call()`: single text part extraction — `"".join(part.text for part in result.content if part.type == "text")`; if `result.isError`, return the error text prefixed with `"ERROR: "` rather than raising (the model must see the failure and can retry). Truncate to `max_output_chars` and append `"\n[…truncated]"`.
* Reconnect policy: on `any` transport exception, `close()` then `connect()` once and retry the call **one** time; a second failure raises `McpBridgeError(RuntimeError)` with a message safe to show the user (no URL credentials).
* Timeouts: pass `timeout=30` and `sse_read_timeout=120` to `streamablehttp_client`.

### 5. Do not build the graph here
`graph/state.py` and `graph/workflow.py` are task 016. This task ends with a working bridge and a working trace store.

## Unit / Integration Tests to Write
`tests/bot/test_015_bridge_tracing.py` (no live MCP server, no LLM):

1. `test_bridge_schema_adapter_is_passthrough` — feed a fake `Tool`-like object with a flat `inputSchema` and assert the emitted dict is `{"type":"function","function":{name,description,parameters}}` with `parameters` byte-identical to the input schema (`assert adapter(tool) ["function"]["parameters"] == tool.inputSchema`).
2. `test_schema_cache_is_stable_across_calls` — two `tool_schemas()` calls return identical JSON (`json.dumps(a) == json.dumps(b)`) — the KV-cache stability guarantee.
3. `test_call_joins_text_parts`.
4. `test_call_truncates_over_16000_chars` — output length ≤ 16000 + marker.
5. `test_call_returns_error_text_when_is_error` — `isError=True` yields a string starting `ERROR:`, not an exception.
6. `test_call_retries_once_then_raises` — fake transport fails twice ⇒ `McpBridgeError` after exactly 2 attempts.
7. `test_error_message_has_no_url_secrets` — the raised message does not contain the DSN-like fragment of the MCP URL userinfo.
8. `test_trace_table_created` — after `open()`, `sqlite_master` contains `llm_traces` and `idx_llm_traces_trace_id`.
9. `test_record_and_read_back` — inserted row round-trips with all 7 fields.
10. `test_stats_aggregates_multiple_steps` — 3 records → `calls == 3`, sums correct, `avg_latency_ms` correct.
11. `test_stats_tool_call_counts` — `"search_vault,update_section"` counts each tool.
12. `test_stats_empty_db_returns_zeroes` — no division-by-zero on `AVG`.
13. `test_render_stats_is_short_plain_text` — length < 1000, no Markdown table pipes.
14. `test_trace_failure_does_not_raise` — force a sqlite error (close the connection first) ⇒ `record()` logs a warning and does not propagate.
15. `test_new_trace_id_is_unique_and_hex` — 100 ids unique, all match `^[0-9a-f]{32}$`.

## Definition of Done (Verification Commands)
```bash
uv run ruff check . && uv run ruff format --check .
uv run mypy src tests
uv run lint-imports
uv run pytest tests/bot/test_015_bridge_tracing.py -v
uv run pytest -m "not eval"
```
`uv run lint-imports` must still print `Contracts: 2 kept, 0 broken` — this is the first Phase-4 task where a forbidden `notekeeper_mcp` import is tempting. It stays forbidden.
