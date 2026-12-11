# Obsi.Note-O-Keeper

> **Personal AI Knowledge Manager** — an autonomous Python-based manager for a local Obsidian Markdown vault, split into a core MCP server (`notekeeper_mcp`) and a thin Telegram Bot API wrapper (`notekeeper_bot`).

## Project Concept (STAR)

### **S — Situation**
A local Obsidian Markdown vault (`.md` files) is ideal for personal knowledge management because it stays under full user ownership and syncs cleanly via Git or Syncthing. However, managing it on the go from a phone is clunky: the mobile app is heavy for quick captures, and searching a growing knowledge base turns into manual file browsing. Furthermore, an existing AI assistant (`smlq_sfw`) lacks safe, structured access to these notes to ground its conversations in personal context.

### **T — Task**
Design and build an autonomous, Python-based AI knowledge manager split into two decoupled components:
1. **A core MCP server (`notekeeper_mcp`)** that indexes the Markdown vault in real time, keeps it synced with a remote Git repository, and exposes safe, typed tools for semantic retrieval and granular note mutations.
2. **A thin Telegram client (`notekeeper_bot`)** built on Bot API and `LangGraph` for fast mobile management with Human-in-the-Loop diff reviews, while allowing the exact same MCP server to plug into external agents (including the `smlq_sfw` userbot and local coding IDEs).

### **A — Action**
* **Hybrid Search Index (Single Source of Truth + `pgvector`):** Plain `.md` files remain the canonical storage on disk (preserving YAML frontmatter, hierarchical `/`-tags and relative Markdown links; `[[wikilinks]]` only when `VAULT_WIKILINKS=true`). A background file watcher (`watchdog`) tracks changes by content hash, splits notes by headings (`H1`–`H3`), embeds chunks via a local embedding server (`nomic-embed-text-v1.5`), and syncs them into PostgreSQL (`pgvector` + full-text `tsvector`).
* **Safe Mutations & Git Synchronization:** Typed MCP tools (`search_vault`, `read_note`, `create_note`, `append_to_note`, `update_section`, `delete_note`) enforce strict vault-root path confinement, per-file write locks, soft deletion into `.trash/`, immediate local Git commits tagged with the calling client's identity, and a serialized background Git remote sync worker.
* **Two-Component Architecture (FastMCP + LangGraph Telegram Bot):**
  * The server runs over MCP (Streamable HTTP / SSE) using flat, grammar-safe JSON Schemas compatible with `llama.cpp`.
  * The `aiogram 3` + `LangGraph` Telegram bot acts as a thin MCP client locked to `ALLOWED_USER_ID`, using native graph `interrupt()` checkpoints to pause before destructive mutations and run an `[✅ Approve] / [✏️ Request Changes] / [❌ Cancel]` review loop.

### **R — Result**
* **Frictionless Mobile Capture & Review:** Any thought can be sent to Telegram on the go—the bot locates the right note, renders a unified diff for edits, lets the user iteratively refine changes, and commits them cleanly to Git.
* **Shared Knowledge Backbone:** A single live index simultaneously serves the personal Telegram bot, the C++23 `smlq_sfw` userbot, and desktop AI agents without duplicate watchers or write conflicts.
* **Full Privacy & Recoverability:** The entire stack (LLM, embeddings, vector DB, and Markdown vault) runs locally, with every AI mutation reversible via Git or `.trash/`.

## Documentation
* [AGENTS.md](AGENTS.md) — Non-negotiable engineering rules, layer boundaries, and verification gate.
* [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) — Requirements (BR/FR/NFR), component diagrams, and LangGraph state machine.
* [docs/DATABASE.md](docs/DATABASE.md) — PostgreSQL + `pgvector` schema, incremental SHA-256 sync, and RRF hybrid query.
* [docs/MCP_CONTRACT.md](docs/MCP_CONTRACT.md) — Flat JSON Schemas and edge-case rules for all MCP tools.
* [docs/ROADMAP.md](docs/ROADMAP.md) — Phased implementation plan with acceptance criteria.
* [docs/TEST_SCENARIOS.md](docs/TEST_SCENARIOS.md) — End-to-end user journeys (UC-01…UC-05) mapped to concrete acceptance and live eval tests.
* [examples/vault/](examples/vault/) — Sanitized fictional PARA vault (relative Markdown links, wikilinks off): the format contract for the indexer, the core tests and the Evals.

## CI / Verification
The `AGENTS.md §4` gate is defined once in the [Makefile](Makefile) and enforced by GitHub Actions on every PR and push to `main` (`check-python` and `smoke-compose`; logic in `ai-warevo/.github`, this repo only passes inputs).

* `make ci-fast` — ruff, mypy, import-linter, the 300-line cap and the test suite; DB-backed tests skip offline.
* `make ci-deep` — the same against a live database; this is what CI runs. Needs `docker compose up -d postgres` and `export NK_TEST_DB_DSN=postgresql://notekeeper:notekeeper_secret_change_me@127.0.0.1:5432/notekeeper`. `make test-live` exits non-zero when the variable is unset, so a missing database can never look like a green suite.
* `make smoke && make smoke-down` — what `smoke-compose` runs: build both images, start `postgres` + `notekeeper-mcp` on an empty vault, wait for `GET /health` = 200 on `:4242`, then list the six registered MCP tools.
* Evals (`uv run pytest -m eval`) stay local: they need live llama.cpp on `:6969`/`:6970`.
