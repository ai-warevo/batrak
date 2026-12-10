# Obsi.Note-O-Keeper — Implementation Task Index

Every task in this directory is a single, sequential, atomic unit of work derived from
`docs/ROADMAP.md` (Phase 1 → Phase 4) and sized so that **one task = 1–3 files**.
Each file is written to be executable by a junior with no prior context: it states the goal,
its exact dependencies, the files to create/modify, a step-by-step guide with real signatures,
SQL, and edge cases, the tests to write, and the commands that prove completion.

## How to use this

1. Work **in file-number order**. Tasks are numbered in dependency order, so `002` before `003`,
   and `010` before `011`. If a numbered task's Dependencies column is not satisfied, do not start it.
2. Before finishing **any** task, run the full `AGENTS.md §4` verification gate:

   ```bash
   uv run ruff check . && uv run ruff format --check .
   uv run mypy src tests
   uv run lint-imports
   uv run pytest -m "not eval"
   ```

3. Mark a row as `[x]` in the table only after all four commands pass.
4. Do not start a new phase until the current phase's tasks are all `[x]`
   (`docs/ROADMAP.md` explicitly requires this).

## Prerequisites for Postgres-backed tasks

Tasks 006–014 and 020 have Postgres integration tests. They are **skipped** (with a clear reason)
when `NK_TEST_PG_DSN` is unset, so the default gate stays green without Docker. To run them:

```bash
docker compose up -d postgres
export NK_TEST_PG_DSN=postgresql://notekeeper:notekeeper@127.0.0.1:5432/notekeeper
```

Tasks 014 and 020 additionally need a live MCP server and LLM; see their own files.

## Granularity note

The brief suggested "10–14 tasks"; this plan has **20**. The extra tasks come from the same
1–3-file atomicity rule the brief itself imposes: Phases 3 and 4 contain deliverables that
exceed 300 lines if merged (`AGENTS.md §2` caps source files at 300 lines), so splitting them
keeps each unit implementable without a guess.

Verified shape of this breakdown: **every task touches at most 3 application source modules**,
plus its test file. Two exceptions are deliberate and configuration-only:

* **001** is the scaffold — it creates the workspace, the three package manifests, and the
  tooling config, which cannot be split into a smaller meaningful unit.
* **006** creates 5 config artifacts (`config.py`, `repository.py`, `migrations/001_init.sql`,
  `docker-compose.yml`, `.env.example`) but only **2 source modules**; the SQL, compose service
  and example env are part of one "database is up and loading" deliverable.
* **019** touches 4 deployment files (`Dockerfile.mcp`, `Dockerfile.bot`, `docker-compose.yml`,
  `.dockerignore`) and no application source at all.

No task touches more than 3 *source* modules, and no task mixes two unrelated responsibilities.

## Phase 1 — Workspace scaffold & `notekeeper_core`

| Task | File | Status | Dependencies | Summary |
| :-- | :-- | :-- | :-- | :-- |
| 001 | [001-uv-workspace-scaffold.md](001-uv-workspace-scaffold.md) | [ ] | — | `uv` workspace, ruff/mypy/pytest/import-linter config, three isolated packages under `src/`. |
| 002 | [002-core-models-and-errors.md](002-core-models-and-errors.md) | [ ] | 001 | Pydantic domain models and the `ToolError` hierarchy (Layer 0, zero I/O). |
| 003 | [003-core-path-jail.md](003-core-path-jail.md) | [ ] | 002 | `resolve_vault_path`: `.resolve()` + `is_relative_to`, dot-dir blocklist, symlink safety. |
| 004 | [004-core-markdown-chunker.md](004-core-markdown-chunker.md) | [ ] | 002 | Fence-aware H1–H3 chunker, heading breadcrumbs, frontmatter/`#tags`/`[[wikilinks]]`. |
| 005 | [005-core-section-patcher-and-diff.md](005-core-section-patcher-and-diff.md) | [ ] | 002, 004 | `extract/append/replace_section` + `build_unified_diff`; explicit ambiguity rule. |

## Phase 2 — Storage, embeddings, indexer & Git sync (`notekeeper_mcp` core)

| Task | File | Status | Dependencies | Summary |
| :-- | :-- | :-- | :-- | :-- |
| 006 | [006-mcp-settings-compose-and-schema.md](006-mcp-settings-compose-and-schema.md) | [ ] | 001, 002 | `Settings`, `pgvector/pg17` compose service, `migrations/001_init.sql`, `asyncpg` pool. |
| 007 | [007-embedding-client-and-incremental-sync.md](007-embedding-client-and-incremental-sync.md) | [ ] | 002, 004, 006 | OpenAI-compatible embedder with `search_document:`/`search_query:` prefixes; SHA-256 delta upsert. |
| 008 | [008-hybrid-rrf-search.md](008-hybrid-rrf-search.md) | [ ] | 002, 006, 007 | RRF fusion of `pgvector` cosine + `tsvector` full text, `k=60`, filters and truncation. |
| 009 | [009-indexer-startup-scan-and-watcher.md](009-indexer-startup-scan-and-watcher.md) | [ ] | 004, 006, 007 | Startup reconciliation + debounced `watchdog` observer with a correct thread→asyncio bridge. |
| 010 | [010-git-autocommit-and-background-sync.md](010-git-autocommit-and-background-sync.md) | [ ] | 006 | Global `git_lock`, local commits with client attribution, background `pull --rebase`/`push` with conflict abort. |
| 011 | [011-vault-mutator-atomic-writes.md](011-vault-mutator-atomic-writes.md) | [ ] | 003, 005, 006, 010 | Per-file locks, temp+`os.replace` writes, `.trash/` soft delete, note mutation methods. |

## Phase 3 — MCP server interface (`notekeeper_mcp` transport)

| Task | File | Status | Dependencies | Summary |
| :-- | :-- | :-- | :-- | :-- |
| 012 | [012-mcp-server-read-tools.md](012-mcp-server-read-tools.md) | [ ] | 003, 005, 008, 009, 010, 011 | FastMCP lifespan wiring, `X-Client`, `<vault_note>` framing, `search_vault` + `read_note`. |
| 013 | [013-mcp-server-mutation-tools.md](013-mcp-server-mutation-tools.md) | [ ] | 011, 012 | `create_note`, `append_to_note`, `update_section`, `delete_note` with commit attribution. |
| 014 | [014-mcp-flat-schema-contract-and-e2e.md](014-mcp-flat-schema-contract-and-e2e.md) | [ ] | 013, 006 | Flat-schema contract test + real Streamable HTTP e2e for all six tools. |

## Phase 4 — Telegram bot, LangGraph, tracing, evals

| Task | File | Status | Dependencies | Summary |
| :-- | :-- | :-- | :-- | :-- |
| 015 | [015-bot-settings-tracing-and-mcp-bridge.md](015-bot-settings-tracing-and-mcp-bridge.md) | [ ] | 001, 002, 013 | Bot settings, SQLite `llm_traces` store, MCP client bridge with `X-Client: notekeeper`. |
| 016 | [016-langgraph-agent-and-review-gate.md](016-langgraph-agent-and-review-gate.md) | [ ] | 005, 015 | `StateGraph` with `agent`/`tools`/`review` nodes, `interrupt()` payload and `Command(resume=…)` branches. |
| 017 | [017-telegram-auth-keyboards-handlers.md](017-telegram-auth-keyboards-handlers.md) | [ ] | 016 | Silent-drop auth middleware, `[Approve/Request Changes/Cancel]` keyboards, resume handlers. |
| 018 | [018-entrypoints-and-health-endpoints.md](018-entrypoints-and-health-endpoints.md) | [ ] | 012, 014, 017 | `python -m` entrypoints for both services and `/health` on each (NFR-03). |
| 019 | [019-dockerfiles-and-compose-wiring.md](019-dockerfiles-and-compose-wiring.md) | [ ] | 006, 010, 018 | Production Dockerfiles, full compose wiring, healthchecks, Git-safe-directory setup. |
| 020 | [020-eval-suite.md](020-eval-suite.md) | [ ] | 013, 014, 016, 019 | `@pytest.mark.eval` live-model suite: tool selection, gate enforcement, injection, grounding. |

## Cross-cutting rules that every task encodes

* **Layer isolation** — `notekeeper_core`: pydantic + stdlib only. `notekeeper_mcp` and
  `notekeeper_bot`: never import each other; all cross-talk is MCP Streamable HTTP. Enforced by
  `uv run lint-imports` (task 001).
* **Flat MCP schemas** — tool parameters are `str`/`int`/`float`/`bool`/`Literal` only;
  use `""` sentinels and `tags_csv` strings, never `list[...]`, `dict`, or `X | None`.
  Pinned to `mcp>=1.3,<2` (task 001).
* **File length** — every source file ≤ 300 lines; split before you exceed it.
* **Safety boundaries** — path jail, `<vault_note>` framing, atomic writes, `.trash/` soft delete,
  `git_lock`, silent Telegram drop, secret hygiene. Never trade these for a smaller diff.

## Completion checklist for the whole project

```bash
uv run ruff check . && uv run ruff format --check .
uv run mypy src tests
uv run lint-imports
uv run pytest -m "not eval"
uv run pytest -m eval -v      # requires live :6969/:6970/:7700 + Postgres
```
