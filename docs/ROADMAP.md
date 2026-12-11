# Implementation Roadmap

Execute phases sequentially. Do not start the next phase until all checks in `AGENTS.md § Verification Gate` (`ruff`, `mypy`, `lint-imports`, `pytest -m "not eval"`) pass for the current phase.

## Phase 1: Workspace Scaffold & `notekeeper_core`
* **Deliverables:**
  * `pyproject.toml` (`uv` workspace with `notekeeper_core`, `notekeeper_mcp`, `notekeeper_bot`), `ruff`, `mypy`, `pytest`, and `.importlinter` contract enforcing strict package isolation.
  * `notekeeper_core`:
    * Path-jail validator (`resolve_vault_path`).
    * Markdown AST chunker (splits by `H1`–`H3`, tracks heading breadcrumbs, extracts YAML `tags`, inline `#tags`, relative Markdown links and optional `[[wikilinks]]` behind `VAULT_WIKILINKS`, ignores `#` inside fenced code blocks).
    * Deterministic section reader/patcher (`extract_section`, `append_to_section`, `replace_section`) and unified diff formatter (`build_unified_diff`).
    * Hypothesis property suite (`tests/core/test_005b_property_based.py`): totality and round-trip invariants for the path jail, chunker, section patcher and diff formatter. `hypothesis` is a dev-group dependency only — `notekeeper_core` keeps importing pydantic + stdlib.
    * Sanitized fictional `examples/vault/` (relative Markdown links, wikilinks off) as the format contract for the core tests and the Evals.
* **Acceptance Criteria:** 100% unit test coverage on Markdown chunking, code-block edge cases, section patching, unified diff generation, and path-traversal attempts (`../`); plus property tests proving every pure parser/validator above never raises on arbitrary input, never resolves outside the vault, and never loses bytes on a patch → extract round trip. Link extraction normalizes `../` and `%20` into vault-relative `.md` paths, wikilinks sit behind a flag, and the `examples/vault/` contract test passes.

## Phase 2: Storage, Embeddings, Live Indexer & Git Sync (`notekeeper_mcp` Core)
* **Deliverables:**
  * `docker-compose.yml` with `pgvector/pgvector:pg17`.
  * SQL migration runner (`migrations/001_init.sql`) and `asyncpg` repository implementing incremental SHA-256 sync and RRF hybrid search.
  * Async HTTP client for `nomic-embed-text-v1.5` (`:6970`) with `"search_document: "` / `"search_query: "` prefixes.
  * `watchdog` filesystem observer with debouncing + startup full-vault reconciliation scan.
  * Vault mutator with per-file `asyncio.Lock`, atomic writes, `.trash/` moves, and fast local Git auto-commits serialized via a global `git_lock`.
  * Built-in async background Git remote sync task (`VAULT_GIT_SYNC_INTERVAL_SEC`, default `300s`, disabled if no remote is configured) acquiring `git_lock` to run `git pull --rebase --autostash` followed by `git push`, running `git rebase --abort` + error logging on merge conflict.
* **Acceptance Criteria:** Integration tests verifying startup scan, live file modification re-indexing (only changed chunks re-embedded), Git commit authorship, serialized `git_lock` behavior, `git rebase --abort` conflict recovery, and RRF search ranking.

## Phase 3: MCP Server Interface (`notekeeper_mcp` Transport)
* **Deliverables:**
  * `MCPServer` (mcp 2.x) exposing all 6 tools from `docs/MCP_CONTRACT.md` over Streamable HTTP / SSE, wrapping note outputs in `<vault_note>` tags.
  * Header extraction middleware reading `X-Client` (defaulting to `"unknown"`) for Git commit attribution.
  * Schema validation test asserting every tool's `inputSchema` conforms strictly to the flat primitive subset required by `smlq_sfw` / `llama.cpp`.
* **Acceptance Criteria:** End-to-end test connecting an official Python `mcp` HTTP client, listing tools, calling all 6 tools, and verifying Postgres + Git state.

## Phase 4: Telegram Bot Wrapper with LangGraph, Tracing & Evals (`notekeeper_bot`)
* **Deliverables:**
  * `aiogram 3` bot with outer auth middleware silently dropping any `user.id not in TG_ALLOWED_USER_IDS`.
  * MCP HTTP client bridge connecting to `notekeeper_mcp` with `X-Client: notekeeper`.
  * `LangGraph` (`StateGraph` + `AsyncPostgresSaver` on the shared PostgreSQL 17 `DB_DSN`, `recursion_limit=10`) orchestrator calling `llama.cpp` (`:6969`) via `AsyncOpenAI` (`max_tokens=1024`) with a static system prompt + a static JSON step schema (`response_format`) for KV-cache stability.
  * Human-in-the-Loop `review_node` using `langgraph.types.interrupt()` for `delete_note` and `update_section`: fetches current note content, renders a unified diff preview with `[✅ Approve]`, `[✏️ Request Changes]`, and `[❌ Cancel]` inline buttons, and resumes via `Command(resume=...)` to execute, loop back with user critique, or abort cleanly.
  * Step-level PostgreSQL tracing table (`llm_traces` recording `trace_id`, `step`, token counts, latency in ms, and requested `tool_calls`) plus a `/stats` command.
  * On-demand model regression suite (`tests/evals/`, marked `@pytest.mark.eval`) verifying tool selection accuracy, destructive `interrupt()` enforcement, prompt-injection resistance, and answer groundedness against `:6969`.
  * Production `Dockerfile`s and full `docker-compose.yml` wiring.
* **Acceptance Criteria:** Unit/mock tests covering unauthorized silent drop, safe tool execution (`search_vault`, `create_note`), tracing persistence, and all three branches of the `LangGraph` interrupt review flow (`Approve`, `Request Changes` regeneration loop, and `Cancel`).

## Phase 5: Observability (Prometheus + Grafana, `X-Trace-Id`)
* **Deliverables:**
  * `prometheus-client` metrics on both services, no OpenTelemetry: `notekeeper_mcp` mounts `make_asgi_app()` at `/metrics` on port `4242` (`tool_calls_total`, `tool_latency_seconds`, `indexer_runs_total`, `indexer_chunks_embedded_total`, `git_sync_total`); `notekeeper_bot` serves `/metrics` next to `/health` on its single port `8080` (`updates_total`, `llm_requests_total`, `llm_latency_seconds`, `llm_tokens_total`, `reviews_total`).
  * End-to-end `X-Trace-Id`: the bot assigns one trace id per Telegram update in a `ContextVar`, forwards it on every MCP request via an `httpx2` request event hook, and the MCP server extracts it into its own `ContextVar` for structured logs and echoes it in the response.
  * Optional `profiles: ["observability"]` compose profile with Prometheus scraping `notekeeper-mcp:4242/metrics` and `notekeeper-bot:8080/metrics`, plus a provisioned Grafana dashboard covering tool latency, LLM token/latency stats, indexer activity, and Git sync status.
* **Acceptance Criteria:** `/metrics` returns HTTP 200 with the expected metric names on both services; an `X-Trace-Id` sent to the MCP server is visible in the request context and echoed on the response; the observability profile validates and the Grafana dashboard loads from provisioning.
