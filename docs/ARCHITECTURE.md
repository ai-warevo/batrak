# System Architecture

## 1. Requirements

### Business Requirements (BR)
* **BR-01 (Mobile Capture & Review):** Capture thoughts, daily notes, and edits via Telegram Bot API with visual diff confirmation before overwriting existing content.
* **BR-02 (Semantic Recall):** Answer fuzzy natural-language questions grounded in the local Markdown vault.
* **BR-03 (Shared Agent Backbone):** Expose the exact same vault index and mutation tools over MCP to both `notekeeper_bot` and external agents (`smlq_sfw` C++23 userbot, desktop IDEs).
* **BR-04 (Data Sovereignty):** Plain `.md` files remain the Single Source of Truth; fully compatible with Git and Syncthing.

### Functional Requirements (FR)
* **FR-A1 (Live & Startup Indexing):** Sync `.md` files on startup (via `sha256` diff) and in real time via `watchdog`.
* **FR-A2 (Heading-Aware Chunking):** Split `.md` files by `H1`–`H3` headings while preserving heading breadcrumbs (`Title > H2 > H3`), YAML frontmatter, `#tags`, and relative Markdown links; `[[wikilinks]]` are opt-in via `VAULT_WIKILINKS` (default off), ignoring `#` inside fenced code blocks. No chunk exceeds 1,200 characters: a longer section is cut at paragraph boundaries into chunks that share its breadcrumb, so every chunk fits one embedding input. Storage is asymmetric on purpose: a Markdown link is stored as a jail-safe vault-relative `.md` path (`[MCP](../mcp.md)` in `Areas/it/README.md` → `Areas/mcp.md`, ready for `read_note`), a wikilink as a bare note name only Obsidian's index can resolve; images, other schemes, non-`.md` targets, anchors and links that would climb out of the vault contribute nothing.
* **FR-A3 (Hybrid Retrieval):** Combine `pgvector` cosine similarity (768d) and PostgreSQL `tsvector` full-text search (Russian + English) via Reciprocal Rank Fusion (RRF).
* **FR-A4 (Granular Markdown Mutations):** Provide `search_vault`, `read_note`, `create_note`, `append_to_note`, `update_section`, and `delete_note`, framing all returned note content in `<vault_note>` tags against prompt injection.
* **FR-A5 (Local Git Commit + Built-in Background Sync):** Auto-commit every tool mutation locally with caller attribution (`mcp(<X-Client>): <action> <path>`). Run a single async background task inside `notekeeper_mcp` (`VAULT_GIT_SYNC_INTERVAL_SEC`, default `300s`, disabled if no remote is configured) that acquires `git_lock` and executes `git pull --rebase --autostash` followed by `git push`. On rebase conflict, immediately run `git rebase --abort` and log an `ERROR` without leaving conflict markers in `.md` files.
* **FR-B1 (Single-User Auth):** Lock `notekeeper_bot` strictly to the `TG_ALLOWED_USER_IDS` allow-list.
* **FR-B2 (LangGraph Human-in-the-Loop Review):** Intercept destructive tool calls (`delete_note`, `update_section`) in `notekeeper_bot` using `LangGraph` `interrupt()`. Fetch current section content via `read_note` to render a readable unified diff (`- old` / `+ new`), and present `[✅ Approve]`, `[✏️ Request Changes]`, and `[❌ Cancel]` inline buttons. Resuming with user critique feeds a rejection `ToolMessage` back to `agent_node` to regenerate the diff.
* **FR-B3 (Step-Level Tracing & Stats):** Record per-step token usage, latency, and tool calls in PostgreSQL (`llm_traces`) and expose a `/stats` summary command in Telegram.

### Non-Functional Requirements (NFR)
* **NFR-01 (Latency & Context Budget):** `search_vault` P95 response time < 150 ms; `tools/call` text output capped at ≤ 16 KB to fit an 8,192-token LLM context. Keep `system` prompt and tool definitions static across turns to preserve `llama.cpp` KV-cache hits.
* **NFR-02 (Concurrency & Persistence):** Safe concurrent access from `notekeeper_bot` and `smlq_sfw` via per-file locks and `git_lock`. `LangGraph` checkpoints persist in PostgreSQL (`AsyncPostgresSaver`) so pending reviews survive bot restarts.
* **NFR-03 (Observability):** Structured logs with `trace_id` and `/health` endpoints on both services.

---

## 2. Component Diagram

~~~mermaid
graph TB
    User([Owner in Telegram]) -->|Bot API HTTPS| Bot
    Wife[smlq_sfw C++23 Userbot] -->|MCP Streamable HTTP / SSE| MCP

    subgraph DockerHost [Docker Compose Network]
        subgraph Bot [notekeeper_bot — aiogram 3 + LangGraph]
            Auth[Outer Middleware: TG_ALLOWED_USER_IDS]
            Graph[LangGraph StateGraph + AsyncPostgresSaver]
            Traces[(PostgreSQL 17: checkpoints + llm_traces)]
            McpClient[MCP HTTP Client]
            Auth --> Graph --> McpClient
            Graph --> Traces
        end

        subgraph MCP [notekeeper_mcp — mcp 2.x MCPServer]
            Transport[Streamable HTTP / SSE Endpoint]
            Tools[Safe Mutation & Search Tools]
            Locks[Per-File Locks + Global git_lock]
            GitSync[Background Git Pull/Push Task]
            Watcher[Watchdog FS Monitor]
            Chunker[notekeeper_core Markdown AST]
            Transport --> Tools --> Locks
            GitSync --> Locks
            Watcher --> Chunker
        end

        DB[(PostgreSQL 17 + pgvector)]
        Vault[(Obsidian Vault .md + .git)]
        Traces -->|checkpoints + llm_traces| DB

        McpClient -->|MCP JSON-RPC 2.0| Transport
        Locks -->|Atomic Write / .trash / Git| Vault
        Watcher -->|inotify events| Vault
        Tools -->|Hybrid RRF Query| DB
        Chunker -->|Upsert Chunks| DB
    end

    subgraph LocalAI [Local Inference Endpoints]
        LLM[llama.cpp :6969]
        Embed[nomic-embed-text-v1.5 :6970]
    end

    Graph -->|AsyncOpenAI Chat Completions| LLM
    Chunker -->|search_document: ...| Embed
    Tools -->|search_query: ...| Embed
~~~

---

## 3. Destructive Mutation & Review Loop (Sequence Diagram)

~~~mermaid
sequenceDiagram
    actor U as Owner
    participant B as notekeeper_bot (LangGraph)
    participant L as llama.cpp (:6969)
    participant M as notekeeper_mcp
    participant G as Obsidian Vault + Git

    U->>B: "Update Status section in Project.md to Done"
    B->>L: Messages + JSON step schema
    L-->>B: tool_call[id=1]: update_section(path="Project.md", heading="Status", content="Done")

    Note over B: REVIEW_GATE intercepts destructive mutation
    B->>M: read_note(path="Project.md", heading="Status")
    M-->>B: Current section body
    B->>B: LangGraph interrupt() -> persist checkpoint in PostgreSQL
    B-->>U: Unified Diff (- old / + new)<br/>[✅ Approve] [✏️ Request Changes] [❌ Cancel]

    alt Branch 1: Request Changes (iterative refinement)
        U->>B: Clicks [✏️ Request Changes]
        B-->>U: "What should be changed in the diff?"
        U->>B: "Include a note about >90% test coverage"
        B->>B: Command(resume={"action": "revise", "feedback": ...})
        Note over B: Inject synthetic rejection ToolMessage into graph state
        B->>L: Updated Messages + JSON step schema
        L-->>B: tool_call[id=2]: update_section(..., content="Done (>90% test coverage)")
        B->>B: REVIEW_GATE -> LangGraph interrupt() with new diff
        B-->>U: Updated Unified Diff<br/>[✅ Approve] [✏️ Request Changes] [❌ Cancel]
    else Branch 2: Approve
        U->>B: Clicks [✅ Approve]
        B->>B: Command(resume={"action": "approve"})
        B->>M: MCP tools/call (Header: X-Client: notekeeper)
        M->>G: Acquire file_lock -> AST patch -> git commit (git_lock)
        G-->>M: Commit SHA
        M-->>B: ToolResult("Section updated")
        B->>L: ToolResult -> generate final response
        L-->>B: "Updated Status to Done."
        B-->>U: "Updated Status to Done."
    else Branch 3: Cancel
        U->>B: Clicks [❌ Cancel]
        B->>B: Command(resume={"action": "cancel"})
        B-->>U: "Cancelled. File was not modified."
    end
~~~

---

## 4. LangGraph State Machine (`notekeeper_bot`)

~~~mermaid
flowchart TD
    START([__START__]) --> AUTH[AUTH_GATE]
    AUTH -->|user_id not in TG_ALLOWED_USER_IDS<br/>silent drop| END([__END__])
    AUTH -->|authorized| MODEL[MODEL / PLAN<br/>llama.cpp :6969 + llm_traces]

    MODEL -->|final text reply| SEND[SEND_REPLY<br/>chunk >4096 chars]
    SEND --> END

    MODEL -->|safe tool_call<br/>search / read / create / append| TOOLS[TOOLS_EXEC<br/>MCP call + vault_note frame]
    TOOLS --> MODEL

    MODEL -->|destructive tool_call<br/>update_section / delete_note| REVIEW[REVIEW_GATE<br/>read_note + unified diff]
    REVIEW --> INTERRUPT{{"interrupt()<br/>PostgreSQL checkpoint + inline buttons"}}

    INTERRUPT -->|Approve| TOOLS
    INTERRUPT -->|Request Changes<br/>inject critique ToolMessage| MODEL
    INTERRUPT -->|Cancel| CANCEL[SEND_CANCELLED]
    CANCEL --> END
~~~

---

## 5. Directory Structure & Module Dependencies

The repository uses a `uv` workspace with three strictly isolated packages. Layer boundaries are enforced in CI via `import-linter`.

~~~text
Obsi.Note-O-Keeper/
├── pyproject.toml                     # Root uv workspace, ruff, mypy, pytest, import-linter config
├── docker-compose.yml                 # pgvector, notekeeper-mcp, notekeeper-bot (+ observability profile)
├── examples/vault/                    # Sanitized fictional PARA vault: format contract for tests, Evals and docs
├── migrations/
│   └── 001_init.sql                   # PostgreSQL + pgvector + tsvector DDL
├── src/
│   ├── notekeeper_core/               # Layer 0 (Pure domain & AST — zero external I/O)
│   │   ├── models.py                  # NoteChunk, SearchHit, DiffPreview, ToolError
│   │   ├── path_jail.py               # resolve_vault_path() confinement & dot-dir blocklist
│   │   ├── markdown_ast.py            # Heading-aware chunker (H1-H3), frontmatter, tags, links: relative Markdown (wikilinks behind VAULT_WIKILINKS)
│   │   └── section_patcher.py         # extract_section, append_to_section, replace_section, unified diff
│   ├── notekeeper_mcp/                # Layer 1 (Server — depends ONLY on notekeeper_core)
│   │   ├── config.py                  # Pydantic Settings (VAULT_ROOT, DB_DSN, AI_EMBED_URL, VAULT_GIT_SYNC_INTERVAL_SEC, VAULT_WIKILINKS)
│   │   ├── storage/
│   │   │   ├── repository.py          # asyncpg pool, SHA-256 incremental upsert, RRF hybrid query
│   │   │   └── embedder.py            # Async HTTP client to :6970 (search_document / search_query)
│   │   ├── vault/
│   │   │   ├── mutator.py             # Per-file asyncio.Lock, atomic temp+replace, .trash/ soft-delete
│   │   │   └── git_sync.py            # Global git_lock, local auto-commit, background pull --rebase / push
│   │   ├── indexer/
│   │   │   └── watcher.py             # Startup SHA-256 reconciliation + debounced watchdog monitor
│   │   └── server.py                  # MCPServer Streamable HTTP / SSE server, X-Client header middleware
│   └── notekeeper_bot/                # Layer 1 (Client — depends ONLY on notekeeper_core)
│       ├── config.py                  # Pydantic Settings (TG_BOT_TOKEN, TG_ALLOWED_USER_IDS, AI_LLM_URL, AI_LLM_MODEL, MCP_URL, DB_DSN)
│       ├── mcp_bridge.py              # Official MCP HTTP client
│       ├── tracing.py                 # PostgreSQL llm_traces writer & /stats query helper
│       ├── graph/
│       │   ├── state.py               # TypedDict LangGraph state (messages, trace_id, pending_diff)
│       │   └── workflow.py            # StateGraph: agent_node -> tools_node / review_node (interrupt)
│       └── telegram/
│           ├── middleware.py          # Outer auth gate (silent drop if user.id not in TG_ALLOWED_USER_IDS)
│           ├── keyboards.py           # Inline keyboards: [Approve] [Request Changes] [Cancel]
│           └── handlers.py            # Text/command routers + callback_query resume handlers
└── tests/
    ├── core/                          # 100% unit tests for AST chunker, patcher, diff, path_jail
    ├── mcp/                           # Integration tests for PG RRF, watcher, git_lock, MCP HTTP
    ├── bot/                           # Mocked LangGraph interrupt/resume & auth middleware tests
    └── evals/                         # @pytest.mark.eval live model tests against :6969
~~~

### Dependency Matrix

| Package | Allowed Internal Imports | External Libraries |
| :--- | :--- | :--- |
| `notekeeper_core` | *(none)* | `pydantic` only |
| `notekeeper_mcp` | `notekeeper_core` | `mcp`, `asyncpg`, `pgvector`, `httpx`, `watchdog`, `pydantic-settings`, `uvicorn` |
| `notekeeper_bot` | `notekeeper_core` | `aiogram`, `langgraph`, `langgraph-checkpoint-postgres`, `psycopg[binary,pool]`, `openai`, `mcp`, `httpx2`, `pydantic-settings` |

---

## 6. End-to-End Data Flows

### Flow A: Indexing & File Synchronization (Disk -> PostgreSQL)
1. **Startup Reconciliation (`indexer/watcher.py`):** Scans all `*.md` files under `VAULT_ROOT` (excluding `.git`, `.obsidian`, `.trash`), computes `file_sha256`, and compares against `indexed_files`. Unchanged files are skipped; deleted files are purged via `ON DELETE CASCADE`.
2. **AST Chunking (`notekeeper_core/markdown_ast.py`):** Parses modified files into sections by `H1`–`H3` headings (ignoring `#` inside fenced code blocks), attaches heading breadcrumbs (`Note > H2 > H3`), extracts YAML/inline `#tags`, relative Markdown links (vault-resolved `.md` paths) and, when `VAULT_WIKILINKS` is on, `[[wikilinks]]`, computes per-chunk `content_hash`, and cuts a section over 1,200 characters (`chunk_split.py`) into runs that share its breadcrumb, so every chunk fits one embedding input.
3. **Delta Embedding (`storage/embedder.py`):** Fetches existing chunk hashes from Postgres and sends **only** new or modified chunks (prefixed with `"search_document: "`) to `nomic-embed-text-v1.5` (`:6970`).
4. **Live Watchdog & Git Pull:** `watchdog` listens for `inotify` events (including changes pulled from remote Git by `vault/git_sync.py`), debounces bursts for `300 ms`, and triggers steps 2–3.

### Flow B: Query & Safe Mutation (Telegram -> LangGraph -> MCP -> Disk)
1. **Auth Gate (`telegram/middleware.py`):** Every incoming Telegram update passes through outer middleware. If `from_user.id not in TG_ALLOWED_USER_IDS`, execution returns immediately with zero response.
2. **Graph Entry (`graph/workflow.py`):** Authorized messages invoke `StateGraph` (`recursion_limit=10`) with `thread_id = str(chat_id)` backed by `AsyncPostgresSaver`.
3. **LLM Step (`agent_node`):** Sends a static `system` prompt + message history to the LLM (`:6969`) via `AsyncOpenAI` (`max_tokens=1024`, `response_format` = the static JSON step schema of `graph/steps.py`: the model picks one action per call and the graph turns it into `tool_calls`), logging token counts and latency to `llm_traces`.
4. **Routing & Execution:**
   * *Safe tools (`search_vault`, `read_note`, `create_note`, `append_to_note`):* Routed to `tools_node` -> `mcp_bridge.py` (`X-Client: notekeeper`) -> `notekeeper_mcp` acquires per-file lock, writes atomically, commits locally under `git_lock`, and returns `<vault_note>`-framed text back to `agent_node`.
   * *Destructive tools (`update_section`, `delete_note`):* Routed to `review_node` -> fetches current note via `read_note` -> builds unified diff -> calls `langgraph.types.interrupt()`.
5. **Human-in-the-Loop Resume (`telegram/handlers.py`):**
   * `[✅ Approve]` -> `Command(resume={"action": "approve"})` -> `tools_node` executes mutation in MCP -> `agent_node` summarizes result.
   * `[✏️ Request Changes]` -> bot asks for critique -> next user text calls `Command(resume={"action": "revise", "feedback": text})` -> injects synthetic rejection `ToolMessage` -> `agent_node` regenerates diff.
   * `[❌ Cancel]` -> `Command(resume={"action": "cancel"})` -> graph terminates without touching disk.


