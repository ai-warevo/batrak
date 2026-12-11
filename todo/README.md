# Obsi.Note-O-Keeper — Implementation Task Index

Every task in this directory is a single, sequential, atomic unit of work derived from
`docs/ROADMAP.md` (Phase 1 → Phase 5) and sized so that **one task = 1–3 files**.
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

Tasks 006–016 and 020 have PostgreSQL integration tests. They are **skipped** (with a clear reason)
when `NK_TEST_DB_DSN` is unset, so the default gate stays green without Docker. To run them:

```bash
docker compose up -d postgres
export NK_TEST_DB_DSN=postgresql://notekeeper:notekeeper_secret_change_me@127.0.0.1:5432/notekeeper
```

Tasks 014 and 020 additionally need a live MCP server; task 020 also needs a live `llama.cpp` at `:6969`. Task 014 uses a stub embedding server.
Task 021's tests need no Docker except one DB-gated indexer-counter test; its compose/Grafana smoke needs the `observability` profile.

## Granularity note

The brief suggested "10–14 tasks"; this plan has **22**. The extra tasks come from the same
1–3-file atomicity rule the brief itself imposes: Phases 3 and 4 contain deliverables that
exceed 300 lines if merged (`AGENTS.md §2` caps source files at 300 lines), so splitting them
keeps each unit implementable without a guess.

Verified shape of this breakdown: **every task touches at most 3 application source modules**,
plus its test file. A few exceptions are deliberate:

* **001** is the scaffold — it creates the workspace, the three package manifests, and the
  tooling config, which cannot be split into a smaller meaningful unit.
* **006** creates 5 config artifacts (`config.py`, `repository.py`, `migrations/001_init.sql`,
  `docker-compose.yml`, `.env.example`) but only **2 source modules**; the SQL, compose service
  and example env are part of one "database is up and loading" deliverable.
* **005b** is test-only: zero source modules, but four files (Hypothesis dev dependency,
  `.hypothesis/` in `.gitignore`, one test module, the new `AGENTS.md §5` rule). It must land
  after **005**, because the most valuable properties (replace→extract round trip, diff
  reversibility) need `section_patcher.py` to exist — writing them earlier means writing them twice.
* **019** touches 4 deployment files (`Dockerfile.mcp`, `Dockerfile.bot`, `docker-compose.yml`,
  `.dockerignore`) and no application source at all.
* **021** is cross-cutting by nature: one `observability.py` per package plus one-line hooks in
  the modules that own the counters, compose profile, and Grafana assets. Splitting it would ship
  metrics that are declared but never incremented.

No other task touches more than 3 *source* modules, and no task mixes two unrelated responsibilities.

## Phase 1 — Workspace scaffold & `notekeeper_core`

| Task | File | Status | Dependencies | Summary |
| :-- | :-- | :-- | :-- | :-- |
| 001 | [001-uv-workspace-scaffold.md](001-uv-workspace-scaffold.md) | [x] | — | `uv` workspace, ruff/mypy/pytest/import-linter config, three isolated packages under `src/`. |
| 002 | [002-core-models-and-errors.md](002-core-models-and-errors.md) | [x] | 001 | Pydantic domain models and the `ToolError` hierarchy (Layer 0, zero I/O). |
| 003 | [003-core-path-jail.md](003-core-path-jail.md) | [x] | 002 | `resolve_vault_path`: `.resolve()` + `is_relative_to`, dot-dir blocklist, symlink safety. |
| 004 | [004-core-markdown-chunker.md](004-core-markdown-chunker.md) | [x] | 002 | Fence-aware H1–H3 chunker, heading breadcrumbs, frontmatter/`#tags`/`[[wikilinks]]`. |
| 005 | [005-core-section-patcher-and-diff.md](005-core-section-patcher-and-diff.md) | [x] | 002, 004 | `extract/append/replace_section` + `build_unified_diff`; explicit ambiguity rule. |
| 005b | [005b-core-property-based-tests.md](005b-core-property-based-tests.md) | [x] | 002, 003, 004, 005 | Hypothesis property suite: totality + round-trip invariants for the chunker, path jail, patcher and diff; adds the `AGENTS.md §5` rule. |

## Phase 2 — Storage, embeddings, indexer & Git sync (`notekeeper_mcp` core)

| Task | File | Status | Dependencies | Summary |
| :-- | :-- | :-- | :-- | :-- |
| 006 | [006-mcp-settings-compose-and-schema.md](006-mcp-settings-compose-and-schema.md) | [x] | 001, 002 | `Settings`, `pgvector/pg17` compose service, `migrations/001_init.sql`, `asyncpg` pool. |
| 007 | [007-embedding-client-and-incremental-sync.md](007-embedding-client-and-incremental-sync.md) | [x] | 002, 004, 006 | OpenAI-compatible embedder with `search_document:`/`search_query:` prefixes; SHA-256 delta upsert. |
| 008 | [008-hybrid-rrf-search.md](008-hybrid-rrf-search.md) | [x] | 002, 006, 007 | RRF fusion of `pgvector` cosine + `tsvector` full text, `k=60`, filters and truncation. |
| 009 | [009-indexer-startup-scan-and-watcher.md](009-indexer-startup-scan-and-watcher.md) | [x] | 004, 006, 007 | Startup reconciliation + debounced `watchdog` observer with a correct thread→asyncio bridge. |
| 010 | [010-git-autocommit-and-background-sync.md](010-git-autocommit-and-background-sync.md) | [x] | 006 | Global `git_lock`, local commits with client attribution, background `pull --rebase`/`push` with conflict abort. |
| 011 | [011-vault-mutator-atomic-writes.md](011-vault-mutator-atomic-writes.md) | [x] | 003, 005, 006, 010 | Per-file locks, temp+`os.replace` writes, `.trash/` soft delete, note mutation methods. |

## Phase 3 — MCP server interface (`notekeeper_mcp` transport)

| Task | File | Status | Dependencies | Summary |
| :-- | :-- | :-- | :-- | :-- |
| 012 | [012-mcp-server-read-tools.md](012-mcp-server-read-tools.md) | [x] | 003, 005, 008, 009, 010, 011 | `MCPServer` lifespan wiring, `X-Client`, `<vault_note>` framing, `search_vault` + `read_note`. |
| 013 | [013-mcp-server-mutation-tools.md](013-mcp-server-mutation-tools.md) | [ ] | 011, 012 | `create_note`, `append_to_note`, `update_section`, `delete_note` with commit attribution. |
| 014 | [014-mcp-flat-schema-contract-and-e2e.md](014-mcp-flat-schema-contract-and-e2e.md) | [ ] | 013, 006 | Flat-schema contract test + real Streamable HTTP e2e for all six tools. |

## Phase 4 — Telegram bot, LangGraph, tracing, evals

| Task | File | Status | Dependencies | Summary |
| :-- | :-- | :-- | :-- | :-- |
| 015 | [015-bot-settings-tracing-and-mcp-bridge.md](015-bot-settings-tracing-and-mcp-bridge.md) | [ ] | 001, 002, 013 | Bot settings, PostgreSQL `llm_traces` store, MCP client bridge with `X-Client: notekeeper`. |
| 016 | [016-langgraph-agent-and-review-gate.md](016-langgraph-agent-and-review-gate.md) | [ ] | 005, 015 | `StateGraph` with `agent`/`tools`/`review` nodes, `interrupt()` payload and `Command(resume=…)` branches. |
| 017 | [017-telegram-auth-keyboards-handlers.md](017-telegram-auth-keyboards-handlers.md) | [ ] | 016 | Silent-drop auth middleware, `[Approve/Request Changes/Cancel]` keyboards, resume handlers. |
| 018 | [018-entrypoints-and-health-endpoints.md](018-entrypoints-and-health-endpoints.md) | [ ] | 012, 014, 017 | `python -m` entrypoints for both services and `/health` on each (NFR-03). |
| 019 | [019-dockerfiles-and-compose-wiring.md](019-dockerfiles-and-compose-wiring.md) | [ ] | 006, 010, 018 | Production Dockerfiles, full compose wiring, healthchecks, Git-safe-directory setup. |
| 020 | [020-eval-suite.md](020-eval-suite.md) | [ ] | 013, 014, 016, 019 | `@pytest.mark.eval` live-model suite: tool selection, gate enforcement, injection, grounding. |

## Phase 5 — Observability (Prometheus + Grafana, `X-Trace-Id`)

| Task | File | Status | Dependencies | Summary |
| :-- | :-- | :-- | :-- | :-- |
| 021 | [021-observability-prometheus-grafana.md](021-observability-prometheus-grafana.md) | [ ] | 018, 019 | `/metrics` on both services, `X-Trace-Id` correlation, optional `observability` compose profile with provisioned Grafana dashboard. |

## Cross-cutting rules that every task encodes

* **Layer isolation** — `notekeeper_core`: pydantic + stdlib only. `notekeeper_mcp` and
  `notekeeper_bot`: never import each other; all cross-talk is MCP Streamable HTTP. Enforced by
  `uv run lint-imports` (task 001).
* **Flat MCP schemas** — tool parameters are `str`/`int`/`float`/`bool`/`Literal` only;
  use `""` sentinels and `tags_csv` strings, never `list[...]`, `dict`, or `X | None`.
  Pinned to `mcp>=2.3,<3` with the `MCPServer` API (task 001).
* **File length** — every source file ≤ 300 lines; split before you exceed it.
* **Observability** — Prometheus only, no OpenTelemetry. Every log record carries `trace_id` from
  a `ContextVar`; the bot forwards one `X-Trace-Id` per Telegram update to the MCP server (task 021).
* **Safety boundaries** — path jail, `<vault_note>` framing, atomic writes, `.trash/` soft delete,
  `git_lock`, silent Telegram drop, secret hygiene. Never trade these for a smaller diff.

## Completion checklist for the whole project

```bash
uv run ruff check . && uv run ruff format --check .
uv run mypy src tests
uv run lint-imports
uv run pytest -m "not eval"
uv run pytest -m eval -v      # requires live :6969/:6970/:4242 + PostgreSQL
curl -sf localhost:4242/metrics >/dev/null && curl -sf localhost:9091/metrics >/dev/null
docker compose --profile observability config --quiet
```
