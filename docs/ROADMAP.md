# Implementation Roadmap

Execute phases sequentially. Do not start the next phase until all checks in `AGENTS.md § Verification Gate` (`ruff`, `mypy`, `lint-imports`, `pytest -m "not eval"`) pass for the current phase.

## Phase 1: Workspace Scaffold & `notekeeper_core`
* **Deliverables:**
  * `pyproject.toml` (`uv` workspace with `notekeeper_core`, `notekeeper_mcp`, `notekeeper_bot`), `ruff`, `mypy`, `pytest`, and `.importlinter` contract enforcing strict package isolation.
  * `notekeeper_core`:
    * Path-jail validator (`resolve_vault_path`).
    * Markdown AST chunker (splits by `H1`–`H3`, tracks heading breadcrumbs, extracts YAML `tags`, inline `#tags`, and `[[wikilinks]]`, ignores `#` inside fenced code blocks).
    * Deterministic section reader/patcher (`extract_section`, `append_to_section`, `replace_section`) and unified diff formatter (`build_unified_diff`).
* **Acceptance Criteria:** 100% unit test coverage on Markdown chunking, code-block edge cases, section patching, unified diff generation, and path-traversal attempts (`../`).

## Phase 2: Storage, Embeddings, Live Indexer & Git Sync (`notekeeper_mcp` Core)
* **Deliverables:**
  * `docker-compose.yml` with `pgvector/pgvector:pg17`.
  * SQL migration runner (`migrations/001_init.sql`) and `asyncpg` repository implementing incremental SHA-256 sync and RRF hybrid search.
  * Async HTTP client for `nomic-embed-text-v1.5` (`:6970`) with `"search_document: "` / `"search_query: "` prefixes.
  * `watchdog` filesystem observer with debouncing + startup full-vault reconciliation scan.
  * Vault mutator with per-file `asyncio.Lock`, atomic writes, `.trash/` moves, and fast local Git auto-commits serialized via a global `git_lock`.
  * Built-in async background Git remote sync task (`GIT_SYNC_INTERVAL_SEC`, default `300s`, disabled if no remote is configured) acquiring `git_lock` to run `git pull --rebase --autostash` followed by `git push`, running `git rebase --abort` + error logging on merge conflict.
* **Acceptance Criteria:** Integration tests verifying startup scan, live file modification re-indexing (only changed chunks re-embedded), Git commit authorship, serialized `git_lock` behavior, `git rebase --abort` conflict recovery, and RRF search ranking.

## Phase 3: MCP Server Interface (`notekeeper_mcp` Transport)
* **Deliverables:**
  * `FastMCP` server exposing all 6 tools from `docs/MCP_CONTRACT.md` over Streamable HTTP / SSE, wrapping note outputs in `<vault_note>` tags.
  * Header extraction middleware reading `X-Client` (defaulting to `"unknown"`) for Git commit attribution.
  * Schema validation test asserting every tool's `inputSchema` conforms strictly to the flat primitive subset required by `smlq_sfw` / `llama.cpp`.
* **Acceptance Criteria:** End-to-end test connecting an official Python `mcp` HTTP client, listing tools, calling all 6 tools, and verifying Postgres + Git state.

## Phase 4: Telegram Bot Wrapper with LangGraph, Tracing & Evals (`notekeeper_bot`)
* **Deliverables:**
  * `aiogram 3` bot with outer auth middleware silently dropping any `user.id != ALLOWED_USER_ID`.
  * MCP HTTP client bridge connecting to `notekeeper_mcp` with `X-Client: notekeeper`.
  * `LangGraph` (`StateGraph` + `AsyncSqliteSaver`, `recursion_limit=10`) orchestrator calling `llama.cpp` (`:6969`) via `AsyncOpenAI` (`max_tokens=1024`) with static system prompt + flat MCP tool schemas for KV-cache stability.
  * Human-in-the-Loop `review_node` using `langgraph.types.interrupt()` for `delete_note` and `update_section`: fetches current note content, renders a unified diff preview with `[✅ Approve]`, `[✏️ Request Changes]`, and `[❌ Cancel]` inline buttons, and resumes via `Command(resume=...)` to execute, loop back with user critique, or abort cleanly.
  * Step-level SQLite tracing table (`llm_traces` recording `trace_id`, `step`, token counts, latency in ms, and requested `tool_calls`) plus a `/stats` command.
  * On-demand model regression suite (`tests/evals/`, marked `@pytest.mark.eval`) verifying tool selection accuracy, destructive `interrupt()` enforcement, prompt-injection resistance, and answer groundedness against `:6969`.
  * Production `Dockerfile`s and full `docker-compose.yml` wiring.
* **Acceptance Criteria:** Unit/mock tests covering unauthorized silent drop, safe tool execution (`search_vault`, `create_note`), tracing persistence, and all three branches of the `LangGraph` interrupt review flow (`Approve`, `Request Changes` regeneration loop, and `Cancel`).
