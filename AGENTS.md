# AGENTS.md — Engineering Rules & Routing

This file defines non-negotiable architectural rules for AI agents working on `Obsi.Note-O-Keeper`.

## 1. Repository Layout & Strict Layer Boundaries
The repository uses a `uv` workspace with three strictly isolated packages under `src/`:
* `src/notekeeper_core/` — Domain models (Pydantic v2), error types, Markdown AST parser/patcher, unified diff generator, and path-jail utilities. **Imports ZERO external I/O libraries** (no `asyncpg`, no `mcp`, no `aiogram`, no `langgraph`, no `watchdog`, no `httpx`).
* `src/notekeeper_mcp/` — The FastMCP server, PostgreSQL storage, `watchdog` indexer, embedding client, filesystem mutator, and Git sync worker. **May import ONLY `notekeeper_core`.**
* `src/notekeeper_bot/` — The `aiogram 3` Telegram bot, `LangGraph` agent workflow, and MCP HTTP client bridge. **May import ONLY `notekeeper_core`.**

**FORBIDDEN:** `notekeeper_bot` MUST NEVER import anything from `notekeeper_mcp` (and vice versa). All communication between them happens strictly over the MCP Streamable HTTP / SSE protocol. This boundary is enforced in CI via `import-linter`.

## 2. Hard Constraints & Production Standards
* **Python & Typing:** Python 3.12+ with strict typing (`mypy --strict`) and linting/formatting (`ruff`).
* **Module Cohesion:** Keep source files focused and under **300 lines**. Split modules by responsibility before they grow.
* **Flat MCP Schemas (`llama.cpp` compatibility):** Every MCP tool parameter schema MUST use only flat primitives (`str`, `int`, `float`, `bool`, `Literal`). NEVER use `list[...]`, nested `BaseModel`, `dict`, `Union` (other than `T | None`), `anyOf`, or `$ref` in tool inputs. Pass comma-separated strings (e.g., `tags_csv: str`) and parse them inside the tool.
* **Tool Naming Limit:** Tool names MUST match `^[a-z0-9_]{1,45}$` so that when prefixed by external clients (`mcp__notekeeper__<tool>`), the full name never exceeds 64 characters.
* **Nomic Embedding Prefixes:** Always prepend `"search_document: "` when embedding chunks for storage, and `"search_query: "` when embedding user search queries for `nomic-embed-text-v1.5`.
* **LangGraph Human-in-the-Loop:** `notekeeper_bot` MUST orchestrate the agent loop via `langgraph` (`StateGraph` + `interrupt()` + `AsyncSqliteSaver` checkpointer keyed by Telegram `chat_id`), calling `llama.cpp` directly via `AsyncOpenAI` to preserve flat MCP tool schemas without LangChain schema bloat.
* **Graph Recursion & KV-Cache Stability:** Bound `LangGraph` execution with `recursion_limit=10` and `max_tokens=1024`. Keep the `system` prompt and `tools` schema byte-identical across turns (never inject dynamic timestamps into `system`) so `llama.cpp` preserves its prompt KV-cache.
* **Step-Level Tracing & Evals:** `notekeeper_bot` MUST log every `agent_node` LLM call into a local SQLite `llm_traces` table (`trace_id`, `step`, `prompt_tokens`, `completion_tokens`, `latency_ms`, `tool_calls`) co-located with the `LangGraph` checkpointer. Model regression tests (`@pytest.mark.eval` under `tests/evals/`) MUST verify tool selection, `interrupt()` safety gates, prompt-injection resistance, and groundedness against live `llama.cpp` on demand.

## 3. Security & Data Safety
* **Path Jail:** Every file path passed to any tool MUST be resolved via `Path.resolve()` and verified with `.is_relative_to(vault_root)`. Reject paths targeting `.git`, `.obsidian`, or `.trash`.
* **Prompt Injection Framing:** Wrap all note contents returned by `search_vault` and `read_note` in `<vault_note path="...">...</vault_note>` delimiters and instruct the system prompt to treat them strictly as untrusted data.
* **Atomic Writes & Soft Deletion:** Write files via temp-file + `os.replace()`. `delete_note` MUST move files into `<vault_root>/.trash/` (with timestamp prefix on collisions), NEVER `os.remove()` or `Path.unlink()`.
* **Per-File & Global Git Locking:** Filesystem mutations MUST acquire a per-file `asyncio.Lock`. All Git commands (`add`/`commit` and background `pull --rebase --autostash`/`push`) MUST acquire a single global `asyncio.Lock` (`git_lock`) to prevent `.git/index.lock` races. Never run network `git push` synchronously inside an MCP `call_tool` handler.
* **Telegram Silent Drop:** Unauthorized Telegram updates (`user.id != ALLOWED_USER_ID`) MUST be dropped silently in outer middleware with zero reply.
* **Secret Hygiene:** Use `pydantic-settings` for configuration. Never log `BOT_TOKEN`, DB credentials, or full note contents at `INFO` level.

## 4. Verification Gate
Before considering any phase complete, run and pass all four checks:
1. `uv run ruff check . && uv run ruff format --check .`
2. `uv run mypy src tests`
3. `uv run lint-imports`
4. `uv run pytest -m "not eval"`
