# AGENTS.md — Engineering Rules & Routing

This file defines non-negotiable architectural rules for AI agents working on `Obsi.Note-O-Keeper`.

## 1. Repository Layout & Strict Layer Boundaries
The repository uses a `uv` workspace with three strictly isolated packages under `src/`:
* `src/notekeeper_core/` — Domain models (Pydantic v2), error types, Markdown AST parser/patcher, unified diff generator, and path-jail utilities. **Imports ZERO external I/O libraries** (no `asyncpg`, `psycopg`, no `mcp`, no `aiogram`, no `langgraph`, no `watchdog`, no `httpx`, no `httpx2`).
* `src/notekeeper_mcp/` — The MCP `MCPServer` (mcp 2.x), PostgreSQL storage, `watchdog` indexer, embedding client, filesystem mutator, and Git sync worker. **May import ONLY `notekeeper_core`.**
* `src/notekeeper_bot/` — The `aiogram 3` Telegram bot, `LangGraph` agent workflow, and MCP HTTP client bridge. **May import ONLY `notekeeper_core`.**

**FORBIDDEN:** `notekeeper_bot` MUST NEVER import anything from `notekeeper_mcp` (and vice versa). All communication between them happens strictly over the MCP Streamable HTTP / SSE protocol. This boundary is enforced in CI via `import-linter`.

## 2. Hard Constraints & Production Standards
* **Python & Typing:** Python 3.12+ with strict typing (`mypy --strict`) and linting/formatting (`ruff`).
* **Dependency Baseline:** Pin the versions in the package `pyproject.toml` files and `uv.lock` (latest PyPI majors as of the audit): `mcp` 2.x (`MCPServer` API), `langgraph` 1.x, `langgraph-checkpoint-postgres` 3.x, `psycopg[binary,pool]` 3.x, `asyncpg` 0.32, `pgvector` 0.5, `pydantic` 2.14, `pydantic-settings` 2.16, `aiogram` 3.34, `openai` 3.66, `httpx` 0.29, `httpx2` 2.18, `watchdog` 7.1, `uvicorn` 0.56. Do not downgrade a major without re-running the §4 gate.
* **Module Cohesion:** Keep source files focused and under **300 lines**. Split modules by responsibility before they grow.
* **Flat MCP Schemas (`llama.cpp` compatibility):** Every MCP tool parameter schema MUST use only flat primitives (`str`, `int`, `float`, `bool`, `Literal`). NEVER use `list[...]`, nested `BaseModel`, `dict`, `Union` (other than `T | None`), `anyOf`, or `$ref` in tool inputs. Pass comma-separated strings (e.g., `tags_csv: str`) and parse them inside the tool.
* **Tool Naming Limit:** Tool names MUST match `^[a-z0-9_]{1,45}$` so that when prefixed by external clients (`mcp__notekeeper__<tool>`), the full name never exceeds 64 characters.
* **Nomic Embedding Prefixes:** Always prepend `"search_document: "` when embedding chunks for storage, and `"search_query: "` when embedding user search queries for `nomic-embed-text-v1.5`.
* **Link Format & Vault Fixture:** Notes are authored with standard relative Markdown links (`[Label](path.md)`, slash-separated) because the vault disables *Use [[Wikilinks]]*; `[[wikilinks]]` extraction and rendering are opt-in via `VAULT_WIKILINKS` (default `false`). The chunker stores a Markdown link as a jail-safe vault-relative `.md` path (never rooted, never climbing with `../`) and drops everything else (images, other schemes, non-notes, anchors); a wikilink is stored as a bare note name. Tags are hierarchical with slashes (`resource/obsidian`, `type/moc`, `project/<name>`). `examples/vault/` is the sanitized fictional fixture for tests, Evals and docs — never commit real personal content, attachments or binaries there.
* **Storage:** Exactly **one PostgreSQL 17 database** (image `pgvector/pgvector:pg17`) serves the whole system via `DB_DSN`. **SQLite is forbidden** — no `sqlite3`, no `aiosqlite`, no `langgraph-checkpoint-sqlite`, no `AsyncSqliteSaver`, no `.sqlite3` files. `notekeeper_mcp` reads/writes the note index (`indexed_files`, `note_chunks`); `notekeeper_bot` writes only its checkpointer tables and `llm_traces` in the same database and MUST NOT touch the note-index tables.
* **LangGraph Human-in-the-Loop:** `notekeeper_bot` MUST orchestrate the agent loop via `langgraph` (`StateGraph` + `interrupt()` + `AsyncPostgresSaver` from `langgraph-checkpoint-postgres`, driven by a `psycopg_pool.AsyncConnectionPool` on `DB_DSN`, keyed by Telegram `chat_id`), calling the LLM directly via `AsyncOpenAI`: every model call is one grammar-constrained JSON step (`graph/steps.py`, a flat schema naming the MCP tools, sent as `response_format`), never OpenAI-style `tool_calls`, which a small model narrates instead of emitting; schemas stay flat without LangChain schema bloat.
* **Graph Recursion & KV-Cache Stability:** Bound `LangGraph` execution with `recursion_limit=10` and `max_tokens=1024`. Keep the `system` prompt and the step schema byte-identical across turns (never inject dynamic timestamps into `system`) so `llama.cpp` preserves its prompt KV-cache.
* **Step-Level Tracing & Evals:** `notekeeper_bot` MUST log every `agent_node` LLM call into the PostgreSQL `llm_traces` table (`trace_id`, `step`, `prompt_tokens`, `completion_tokens`, `latency_ms`, `tool_calls`) in the same `DB_DSN` database as the `AsyncPostgresSaver` checkpoints. Model regression tests (`@pytest.mark.eval` under `tests/evals/`) MUST verify tool selection, `interrupt()` safety gates, prompt-injection resistance, and groundedness against live `llama.cpp` on demand.

## 3. Security & Data Safety
* **Path Jail:** Every file path passed to any tool MUST be resolved via `Path.resolve()` and verified with `.is_relative_to(vault_root)`. Reject paths targeting `.git`, `.obsidian`, or `.trash`.
* **Prompt Injection Framing:** Wrap all note contents returned by `search_vault` and `read_note` in `<vault_note path="...">...</vault_note>` delimiters and instruct the system prompt to treat them strictly as untrusted data.
* **Atomic Writes & Soft Deletion:** Write files via temp-file + `os.replace()`. `delete_note` MUST move files into `<vault_root>/.trash/` (with timestamp prefix on collisions), NEVER `os.remove()` or `Path.unlink()`.
* **Per-File & Global Git Locking:** Filesystem mutations MUST acquire a per-file `asyncio.Lock`. All Git commands (`add`/`commit` and background `pull --rebase --autostash`/`push`) MUST acquire a single global `asyncio.Lock` (`git_lock`) to prevent `.git/index.lock` races. Never run network `git push` synchronously inside an MCP `call_tool` handler.
* **Telegram Silent Drop:** Unauthorized Telegram updates (`user.id not in TG_ALLOWED_USER_IDS`) MUST be dropped silently in outer middleware with zero reply.
* **Secret Hygiene:** Use `pydantic-settings` for configuration. Never log `TG_BOT_TOKEN`, `DB_DSN`/DB credentials, or full note contents at `INFO` level.

## 4. Verification Gate
Before considering any phase complete, run and pass all four checks:
1. `uv run ruff check . && uv run ruff format --check .`
2. `uv run mypy src tests`
3. `uv run lint-imports`
4. `uv run pytest -m "not eval"`

CI runs this gate through the root `Makefile` on every PR and push to `main` (`make lint`, `make test-live`); `make test-live` exits non-zero when `NK_TEST_DB_DSN` is unset, so never turn a red CI green by re-enabling DB skips.

## 5. Property Tests for Pure Code
Every pure function in `notekeeper_core` that parses, validates, or rewrites text or paths
(`resolve_vault_path`, `chunk_markdown`, `iter_heading_lines`, `extract_section`,
`append_to_section`, `replace_section`, `build_unified_diff`, and anything added later) MUST ship at
least one Hypothesis property in `tests/core/test_005b_property_based.py` (or an adjacent
`tests/core/test_property_*.py` once that file exceeds 300 lines) asserting **totality** (no exception
on arbitrary input) or a **round-trip** invariant. Example-based tests alone are not sufficient for
this layer. Hypothesis is a dev dependency only — `src/notekeeper_core` must never import it.
