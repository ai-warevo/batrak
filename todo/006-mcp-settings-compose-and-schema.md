# 006 — `notekeeper_mcp`: settings, `pgvector` compose service, SQL migration + repository core

## Goal & Phase Reference
**Phase 2** (`docs/ROADMAP.md` — *Phase 2*, bullets 1–2: `docker-compose.yml` with `pgvector/pgvector:pg17`, SQL migration runner, `asyncpg` repository).
Single outcome: a running Postgres with the exact schema from `docs/DATABASE.md`, loaded by code, plus typed settings.

## Dependencies
`001-uv-workspace-scaffold.md`, `002-core-models-and-errors.md`

## Files to Create / Modify
* Create: `src/notekeeper_mcp/config.py` (≤ 90 lines)
* Create: `src/notekeeper_mcp/storage/repository.py` (≤ 250 lines; tasks 007 and 008 extend this same file)
* Create: `migrations/001_init.sql`
* Create: `docker-compose.yml`
* Create: `.env.example`
* Create: `tests/mcp/test_006_config.py`, `tests/mcp/test_006_schema.py`

## Step-by-Step Implementation Guide (Junior-Friendly)

### 1. Forbidden imports in `notekeeper_mcp`
`notekeeper_mcp` may import **only** `notekeeper_core` from inside the repo. Importing `notekeeper_bot`, `aiogram`, `langgraph`, or `openai` breaks the `import-linter` contract from task 001. Allowed third-party: `mcp`, `asyncpg`, `pgvector`, `httpx`, `watchdog`, `pydantic-settings`, `uvicorn`. `psycopg`/`psycopg_pool` are bot-only drivers and are forbidden here.

### 2. `src/notekeeper_mcp/config.py`
```python
from pathlib import Path

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    vault_root: Path = Field(default=Path("./vault"))
    vault_git_sync_interval_sec: int = Field(default=300)

    db_dsn: str = Field(default="postgresql://notekeeper:notekeeper_secret_change_me@127.0.0.1:5432/notekeeper")

    ai_embed_url: str = Field(default="http://127.0.0.1:6970/v1/embeddings")
    embed_timeout_sec: float = Field(default=30.0)

    mcp_host: str = Field(default="0.0.0.0")
    mcp_port: int = Field(default=4242)


def load_settings() -> Settings:
    return Settings()
```
Notes:
* Field names are lower-case because `pydantic-settings` matches env names case-insensitively: `VAULT_ROOT` → `vault_root`, `DB_DSN` → `db_dsn`, `AI_EMBED_URL` → `ai_embed_url`, `VAULT_GIT_SYNC_INTERVAL_SEC` → `vault_git_sync_interval_sec`, `VAULT_WIKILINKS` → `vault_wikilinks` (default `false`, added by task 022). These are exactly the names in `.env.example`; do not invent extra env vars.
* `extra="ignore"` prevents a stray env var from crashing the service.
* **Secret hygiene (`AGENTS.md §3`):** never `print()` or `logger.info()` the whole `Settings` object and never log `db_dsn`. Do not add a `__repr__` hack — just never log it.

### 3. `migrations/001_init.sql`
Use the schema from `docs/DATABASE.md` §1 verbatim, with `IF NOT EXISTS` added to every statement so re-running is safe (this was verified against a real `pgvector/pgvector:pg17`):
* `CREATE EXTENSION IF NOT EXISTS vector;`
* `CREATE TABLE IF NOT EXISTS indexed_files (...)` — `file_path TEXT PRIMARY KEY`, `file_sha256 CHAR(64) NOT NULL`, `mtime_ns BIGINT NOT NULL`, `chunk_count INT NOT NULL`, `indexed_at TIMESTAMPTZ NOT NULL DEFAULT now()`
* `CREATE TABLE IF NOT EXISTS note_chunks (...)` — including `REFERENCES indexed_files(file_path) ON DELETE CASCADE`, `UNIQUE (file_path, chunk_index)`, `embedding VECTOR(768) NOT NULL`, and the three-weight generated `fts_vector` (`russian` on `heading_path` = A, `russian` on `content` = B, `english` on `content` = C) marked `STORED`
* the four indexes (`hnsw` cosine on `embedding`, `gin` on `fts_vector`, `gin` on `tags`, `gin` on `outgoing_links`) — wrap each in `CREATE INDEX IF NOT EXISTS`

Facts you can rely on (verified, don't "improve" them): `gen_random_uuid()` needs **no** `pgcrypto` on PG 13+; the generated column is valid as written; `VECTOR(768)` matches `nomic-embed-text-v1.5`.

### 4. `src/notekeeper_mcp/storage/repository.py` (part 1)
```python
import hashlib
from pathlib import Path

import asyncpg
from pgvector.asyncpg import register_vector


async def _init_connection(conn: asyncpg.Connection) -> None:
    await register_vector(conn)


async def create_pool(dsn: str) -> asyncpg.Pool:
    return await asyncpg.create_pool(dsn, init=_init_connection, min_size=1, max_size=10)


async def apply_migrations(pool: asyncpg.Pool, sql_path: Path) -> None:
    """Execute migrations/001_init.sql. Idempotent: safe to call on every startup."""
    sql = sql_path.read_text(encoding="utf-8")
    async with pool.acquire() as conn:
        await conn.execute(sql)


def file_sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


async def get_file_sha256(pool: asyncpg.Pool, file_path: str) -> str | None:
    row = await pool.fetchrow("SELECT file_sha256 FROM indexed_files WHERE file_path = $1", file_path)
    return None if row is None else str(row["file_sha256"])


async def list_indexed_files(pool: asyncpg.Pool) -> dict[str, str]:
    rows = await pool.fetch("SELECT file_path, file_sha256 FROM indexed_files")
    return {str(r["file_path"]): str(r["file_sha256"]) for r in rows}


async def delete_file(pool: asyncpg.Pool, file_path: str) -> None:
    """Removing the parent row cascades to note_chunks (ON DELETE CASCADE)."""
    async with pool.acquire() as conn:
        await conn.execute("DELETE FROM indexed_files WHERE file_path = $1", file_path)
```
The note index uses `asyncpg`; `register_vector` in the pool `init` callback is what makes `VECTOR` params work — without it every insert fails with `unsupported parameter with unknown type`. `psycopg` is only the bot-side driver for `AsyncPostgresSaver`/`llm_traces` (tasks 015–016), never the note-index path.

### 5. `docker-compose.yml` (Postgres only for now)
```yaml
services:
  postgres:
    image: pgvector/pgvector:pg17
    environment:
      POSTGRES_USER: ${DB_USER:-notekeeper}
      POSTGRES_PASSWORD: ${DB_PASSWORD:-notekeeper_secret_change_me}
      POSTGRES_DB: ${DB_NAME:-notekeeper}
    ports: ["${DB_PORT:-5432}:5432"]
    volumes: ["nk_pg:/var/lib/postgresql/data"]
    healthcheck:
      test: ["CMD-SHELL", "pg_isready -U ${DB_USER:-notekeeper} -d ${DB_NAME:-notekeeper}"]
      interval: 5s
      timeout: 5s
      retries: 10

volumes:
  nk_pg:
```
Task 019 adds the `notekeeper-mcp` and `notekeeper-bot` services to this same file — leave the file open-ended, do not invent them here.

### 6. `.env.example`
```
# --- Telegram Bot (TG_*) ---
TG_BOT_TOKEN=1234567890:AAF_replace_with_botfather_token
TG_ALLOWED_USER_IDS=[123456789,987654321]

# --- Local Inference (AI_*) ---
# Inside Docker Compose, replace localhost with host.docker.internal
AI_LLM_URL=http://localhost:6969/v1
AI_LLM_MODEL=gemma-3-12b-it
AI_EMBED_URL=http://localhost:6970/v1/embeddings

# --- MCP Server & Transport (MCP_*) ---
MCP_HOST=0.0.0.0
MCP_PORT=4242
MCP_URL=http://localhost:4242/mcp

# --- Obsidian Vault & Git Sync (VAULT_*) ---
VAULT_ROOT=/path/to/your/obsidian/vault
VAULT_GIT_SYNC_INTERVAL_SEC=300
VAULT_WIKILINKS=false
# --- Single PostgreSQL 17 + pgvector Database (DB_*) ---
DB_USER=notekeeper
DB_PASSWORD=notekeeper_secret_change_me
DB_NAME=notekeeper
DB_HOST=localhost
DB_PORT=5432
DB_DSN=postgresql://notekeeper:notekeeper_secret_change_me@localhost:5432/notekeeper
```
Copy to `.env` locally. `.env` is already git-ignored by task 001.

### 7. Run it
```bash
docker compose up -d postgres
export NK_TEST_DB_DSN=postgresql://notekeeper:notekeeper_secret_change_me@127.0.0.1:5432/notekeeper
```
All PostgreSQL-dependent tests in tasks 006–016 and 020 use `NK_TEST_DB_DSN` and **skip with a clear reason when it is unset**, so `uv run pytest -m "not eval"` still passes on a machine without Docker.

Test gating pattern (use it verbatim in every DB test file):
```python
import os
import pytest

DSN = os.getenv("NK_TEST_DB_DSN", "")
pytestmark = pytest.mark.skipif(not DSN, reason="NK_TEST_DB_DSN is not set (start `docker compose up -d postgres`)")
```

## Unit / Integration Tests to Write
`tests/mcp/test_006_config.py` (no DB):
1. `test_settings_read_env_vars` — set `VAULT_ROOT`/`DB_DSN`/`MCP_PORT` via monkeypatch, assert values.
2. `test_settings_ignore_unknown_env` — an unrelated env var does not raise.
3. `test_defaults_match_documented_values` — `ai_embed_url.endswith("/v1/embeddings")`, `vault_git_sync_interval_sec == 300`, `mcp_port == 4242`.
4. `test_file_sha256_matches_hashlib` — known vector.

`tests/mcp/test_006_schema.py` (DB-gated):
5. `test_apply_migrations_is_idempotent` — call `apply_migrations` twice, no error.
6. `test_generated_fts_vector_is_populated` — insert a file + chunk with Russian content and assert `fts_vector` is not null (proves the `STORED` generated column works).
7. `test_delete_file_cascades_to_chunks` — after `delete_file`, `SELECT count(*) FROM note_chunks WHERE file_path=$1` is 0 (verified behaviour).
8. `test_vector_column_accepts_list_of_floats` — insert `list[float]` of length 768 through `asyncpg` and read it back.
9. `test_embedding_dimension_is_enforced` — a 767-length list raises (documents `VECTOR(768)`).
10. `test_unique_file_path_chunk_index_constraint` — duplicate `(file_path, chunk_index)` raises `asyncpg.UniqueViolationError`.

## Definition of Done (Verification Commands)
```bash
docker compose up -d postgres
uv run ruff check . && uv run ruff format --check .
uv run mypy src tests
uv run lint-imports
export NK_TEST_DB_DSN=postgresql://notekeeper:notekeeper_secret_change_me@127.0.0.1:5432/notekeeper
uv run pytest tests/mcp/test_006_config.py tests/mcp/test_006_schema.py -v
uv run pytest -m "not eval"
```

## Result

**Status:** DONE — `src/notekeeper_mcp/config.py` (38 lines), `src/notekeeper_mcp/storage/repository.py`
(73 lines), `migrations/001_init.sql`, `docker-compose.yml`, `tests/mcp/test_006_config.py` (5 tests),
`tests/mcp/test_006_schema.py` (7 DB-gated tests). `.env.example` already existed from task 001 with
exactly the documented variables, so it was left untouched.

**Gate (all green, with a live `pgvector/pgvector:pg17` on `127.0.0.1:5432`):**
```
uv run ruff check . && uv run ruff format --check .   All checks passed! / 30 files already formatted
uv run mypy src tests                                Success: no issues found in 23 source files
uv run lint-imports                                  Contracts: 2 kept, 0 broken.
NK_TEST_DB_DSN=... uv run pytest tests/mcp -v        12 passed
uv run pytest -m "not eval"                          105 passed, 7 skipped   (no NK_TEST_DB_DSN)
NK_TEST_DB_DSN=... uv run pytest -m "not eval"       112 passed
```

**Decisions / deviations worth knowing:**
* **Bug found in the guide's snippet (fixed at the root):** `apply_migrations` took the pool, but the
  pool's `init` callback registers the `vector` codec, which does not exist on a fresh database — so
  `create_pool()` fails with `ValueError: unknown type: public.vector` *before* the migration that
  creates the extension can run. Registering lazily inside `init` is not a fix either: connections
  opened before the extension exists keep missing the codec (`unsupported parameter with unknown
  type` on the first insert). `apply_migrations(dsn, sql_path)` therefore opens its own plain
  connection and must run **before** `create_pool(dsn)`; the DDL passes no `vector` parameter.
  Verified from scratch on an empty database, and the second call is a no-op.
* `asyncpg` ships no `py.typed`, so `asyncpg.*` was added to the existing `[[tool.mypy.overrides]]`
  `ignore_missing_imports` list (same place `pgvector.*` already lived).
* `ASYNC240` (ruff `ASYNC` set) fires on `sql_path.read_text()` inside the async function; the script
  read goes through `asyncio.to_thread(...)`.
* The "defaults" test cannot use `Settings.model_validate({})`: `pydantic-settings` merges env/`.env`
  even there, and this machine's `.env` sets `VAULT_ROOT=../__vault`. The test deletes the documented
  env names via `monkeypatch.delenv` and passes `_env_file=None`, so it really asserts the defaults
  (and `# type: ignore[call-arg]` covers the private pydantic-settings kwarg).
* **Environment deviation:** this sandbox's Docker has no `compose` CLI plugin, so verification used
  the same `pgvector/pgvector:pg17` image via `docker run` (joined to the workspace network so
  `127.0.0.1:5432` matches the documented `DB_DSN`). `docker-compose.yml` was validated by parsing it
  and by inspecting the resulting live schema (`\d note_chunks`: generated `STORED` `fts_vector` with
  A/B/C weights, `vector(768)`, cascade FK, all four indexes).
