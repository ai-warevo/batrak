# Implementation Roadmap

Execute phases sequentially. Do not start the next phase until all tests and linters (`ruff`, `mypy`, `import-linter`, `pytest`) pass for the current phase.

## Phase 1: Workspace Scaffold & `notekeeper_core`
* **Deliverables:**
  * `pyproject.toml` (`uv` workspace with `notekeeper_core`, `notekeeper_mcp`, `notekeeper_bot`), `ruff`, `mypy`, `pytest`, and `.importlinter` contract enforcing package isolation.
  * `notekeeper_core`:
    * Path-jail validator (`resolve_vault_path`).
    * Markdown AST chunker (splits by `H1`–`H3`, tracks heading breadcrumbs, extracts YAML `tags`, inline `#tags`, and `[[wikilinks]]`, ignores `#` inside fenced code blocks).
    * Deterministic section reader/patcher (`extract_section`, `append_to_section`, `replace_section`).
* **Acceptance Criteria:** 100% unit test coverage on Markdown chunking, code-block edge cases, section patching, and path-traversal attempts (`../`).

## Phase 2: Storage, Embeddings & Live Indexer (`notekeeper_mcp` Core)
* **Deliverables:**
  * `docker-compose.yml` with `pgvector/pgvector:pg17`.
  * SQL migration runner (`migrations/001_init.sql`) and `asyncpg` repository implementing incremental SHA-256 sync and RRF hybrid search.
  * Async HTTP client for `nomic-embed-text-v1.5` (`:6970`) with `"search_document: "` / `"search_query: "` prefixes.
  * `watchdog` filesystem observer with debouncing + startup full-vault reconciliation scan.
  * Vault mutator with per-file `asyncio.Lock`, atomic writes, `.trash/` moves, and `asyncio.create_subprocess_exec` Git auto-commits.
* **Acceptance Criteria:** Integration tests verifying startup scan, live file modification re-indexing (only changed chunks re-embedded), Git commit authorship, and RRF search ranking.

## Phase 3: MCP Server Interface (`notekeeper_mcp` Transport)
* **Deliverables:**
  * `FastMCP` server exposing all 6 tools from `docs/MCP_CONTRACT.md` over Streamable HTTP / SSE.
  * Header extraction middleware reading `X-Client` (defaulting to `"unknown"`) for Git commit attribution.
  * Schema validation test asserting every tool's `inputSchema` conforms strictly to the flat primitive subset required by `smlq_sfw` / `llama.cpp`.
* **Acceptance Criteria:** End-to-end test connecting an official Python `mcp` HTTP client, listing tools, calling all 6 tools, and verifying Postgres + Git state.

## Phase 4: Telegram Bot Wrapper (`notekeeper_bot`)
* **Deliverables:**
  * `aiogram 3` bot with outer auth middleware silently dropping any `user.id != ALLOWED_USER_ID`.
  * MCP HTTP client bridge connecting to `notekeeper_mcp` with `X-Client: notekeeper`.
  * OpenAI-compatible async tool-calling loop against `llama.cpp` (`:6969`).
  * Confirmation Gate intercepting `delete_note` and `update_section`, storing pending tool calls with a 5-minute TTL, and rendering `[Confirm] / [Cancel]` inline buttons with a diff/target preview.
  * `Dockerfile`s and full `docker-compose.yml` wiring.
* **Acceptance Criteria:** Unit/mock tests covering unauthorized silent drop, normal tool execution (`search_vault`, `create_note`), and the two-step inline confirmation flow (`Confirm` executes MCP call; `Cancel` aborts without mutation).
