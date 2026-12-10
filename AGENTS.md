# AGENTS.md — Engineering Rules & Routing

This file defines non-negotiable architectural rules for AI agents working on `Obsi.Note-O-Keeper`.

## 1. Repository Layout & Strict Layer Boundaries
The repository uses a `uv` workspace with three strictly isolated packages under `src/`:
* `src/notekeeper_core/` — Domain models (Pydantic v2), error types, Markdown AST parser/patcher, and pure utilities. **Imports ZERO external I/O libraries** (no `asyncpg`, no `mcp`, no `aiogram`, no `watchdog`, no `httpx`).
* `src/notekeeper_mcp/` — The MCP server, PostgreSQL storage, `watchdog` indexer, embedding client, and filesystem/Git mutator. **May import ONLY `notekeeper_core`.**
* `src/notekeeper_bot/` — The `aiogram 3` Telegram bot, LLM tool-calling loop, and inline-keyboard confirmation gate. **May import ONLY `notekeeper_core`.**

**FORBIDDEN:** `notekeeper_bot` MUST NEVER import anything from `notekeeper_mcp` (and vice versa). All communication between them happens strictly over the MCP HTTP/SSE protocol. This boundary is enforced in CI via `import-linter`.

## 2. Hard Constraints & Limits
* **Python Version:** Python 3.12+ with strict typing (`mypy --strict` and `ruff`).
* **File Size Limit:** Keep source files focused and under **300 lines**. Split modules by responsibility before they grow.
* **Flat MCP Schemas (`llama.cpp` compatibility):** Every MCP tool parameter schema MUST use only flat primitives (`str`, `int`, `float`, `bool`, `Literal`). NEVER use `list[...]`, nested `BaseModel`, `dict`, `Union` (other than `T | None`), `anyOf`, or `$ref` in tool inputs. Pass comma-separated strings (e.g., `tags_csv: str`) and parse them inside the tool.
* **Tool Naming Limit:** Tool names MUST match `^[a-z0-9_]{1,45}$` so that when prefixed by external clients (`mcp__notekeeper__<tool>`), the full name never exceeds 64 characters.
* **Nomic Embedding Prefixes:** Always prepend `"search_document: "` when embedding chunks for storage, and `"search_query: "` when embedding user search queries for `nomic-embed-text-v1.5`.

## 3. Security & Data Safety
* **Path Jail:** Every file path passed to any tool MUST be resolved via `Path.resolve()` and verified with `.is_relative_to(vault_root)`. Reject paths targeting `.git`, `.obsidian`, or `.trash`.
* **No Raw Deletions:** `delete_note` MUST move files into `<vault_root>/.trash/` (preserving relative subfolders or timestamping collisions), NEVER `os.remove()` or `Path.unlink()`.
* **Per-File Locking:** Every filesystem write/move operation MUST acquire an `asyncio.Lock` keyed by the normalized relative file path.
* **Telegram Silent Drop:** Unauthorized Telegram updates (`user.id != ALLOWED_USER_ID`) MUST be dropped silently in middleware with zero reply.
* **No Secrets in Logs:** Never log `BOT_TOKEN`, DB passwords, or full note contents at `INFO` level.

## 4. Verification Gate
Before considering any phase complete, run:
1. `uv run ruff check . && uv run ruff format --check .`
2. `uv run mypy src tests`
3. `uv run lint-imports`
4. `uv run pytest`
