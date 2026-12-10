# System Architecture

## 1. Requirements

### Business Requirements (БТ)
* **BR-01 (Mobile Capture):** Capture thoughts, daily notes, and edits via Telegram Bot API without opening Obsidian.
* **BR-02 (Semantic Recall):** Answer fuzzy natural-language questions grounded in the local Markdown vault.
* **BR-03 (Shared Agent Backbone):** Expose the exact same vault index and mutation tools over MCP to both `notekeeper_bot` and external agents (`smlq_sfw` C++23 userbot, desktop IDEs).
* **BR-04 (Data Sovereignty):** Plain `.md` files remain the Single Source of Truth; compatible with Git and Syncthing.

### Functional Requirements (ФТ)
* **FR-A1 (Live & Startup Indexing):** Sync `.md` files on startup (via `sha256` diff) and in real time via `watchdog`.
* **FR-A2 (Heading-Aware Chunking):** Split `.md` files by `H1`–`H3` headings while preserving heading breadcrumbs (`Title > H2 > H3`), YAML frontmatter, `#tags`, and `[[wikilinks]]`, ignoring `#` inside fenced code blocks (` ``` `).
* **FR-A3 (Hybrid Retrieval):** Combine `pgvector` cosine similarity (768d) and PostgreSQL `tsvector` full-text search (Russian + English) via Reciprocal Rank Fusion (RRF).
* **FR-A4 (Granular Markdown Mutations):** Provide `search_vault`, `read_note`, `create_note`, `append_to_note`, `update_section`, and `delete_note`.
* **FR-A5 (Git Audit Trail):** Auto-commit every mutation with the caller identity from the `X-Client` HTTP header (e.g., `mcp(notekeeper): ...` or `mcp(samantha): ...`).
* **FR-B1 (Single-User Auth):** Lock `notekeeper_bot` strictly to `ALLOWED_USER_ID`.
* **FR-B2 (Confirmation Gate):** Intercept destructive tool calls (`delete_note`, `update_section`) in `notekeeper_bot` and require inline keyboard confirmation (`[Confirm] / [Cancel]`) before invoking MCP.

### Non-Functional Requirements (НФТ)
* **NFR-01 (Latency):** `search_vault` P95 response time < 150 ms; `tools/call` payload capped at ≤ 16 KB to fit an 8,192-token LLM context.
* **NFR-02 (Concurrency):** Safe concurrent access from `notekeeper_bot` and `smlq_sfw` via per-file `asyncio.Lock` and atomic file writes (write temp + `os.replace`).
* **NFR-03 (Observability):** Structured logs with `trace_id` and `/health` HTTP endpoints on both services.

## 2. Component Diagram

```mermaid
graph TB
    User([Owner in Telegram]) -->|Bot API HTTPS| Bot
    Wife[smlq_sfw C++23 Userbot] -->|MCP Streamable HTTP / SSE| MCP

    subgraph DockerHost [Docker Compose Network]
        subgraph Bot [notekeeper_bot — aiogram 3]
            Auth[Middleware: ALLOWED_USER_ID]
            Agent[LLM Orchestrator + Confirmation Gate]
            McpClient[MCP HTTP Client]
            Auth --> Agent --> McpClient
        end

        subgraph MCP [notekeeper_mcp — FastMCP]
            Transport[Streamable HTTP / SSE Endpoint]
            Tools[Safe Mutation & Search Tools]
            Locks[Per-File AsyncIO Locks + Git Committer]
            Watcher[Watchdog FS Monitor]
            Chunker[notekeeper_core Markdown AST]
            Transport --> Tools --> Locks
            Watcher --> Chunker
        end

        DB[(PostgreSQL 17 + pgvector)]
        Vault[(Obsidian Vault .md + .git)]

        McpClient -->|MCP JSON-RPC 2.0| Transport
        Locks -->|Atomic Write / .trash| Vault
        Watcher -->|inotify events| Vault
        Tools -->|Hybrid RRF Query| DB
        Chunker -->|Upsert Chunks| DB
    end

    subgraph LocalAI [Local Inference Endpoints]
        LLM[llama.cpp :6969]
        Embed[nomic-embed-text-v1.5 :6970]
    end

    Agent -->|Chat Completions + Tools| LLM
    Chunker -->|search_document: ...| Embed
    Tools -->|search_query: ...| Embed
```

## 3. Destructive Mutation Sequence

```mermaid
sequenceDiagram
    actor U as Owner
    participant B as notekeeper_bot
    participant L as llama.cpp (:6969)
    participant M as notekeeper_mcp
    participant G as Obsidian Vault + Git

    U->>B: "Replace Status section in Project.md with Done"
    B->>L: Prompt + MCP tool schemas
    L-->>B: tool_call: update_section(path="Project.md", heading="Status", content="Done")
    Note over B: Confirmation Gate intercepts destructive tool
    B->>B: Store PendingToolCall[uuid] (TTL 5m)
    B-->>U: Preview diff + InlineKeyboard [Confirm] [Cancel]
    U->>B: Clicks [Confirm]
    B->>M: MCP tools/call (Header: X-Client: notekeeper)
    M->>G: Acquire Lock("Project.md") -> AST patch -> git commit
    G-->>M: Commit SHA
    M-->>B: ToolResult("Section updated")
    B->>L: ToolResult -> final natural response
    L-->>B: "Updated Status to Done."
    B-->>U: "Updated Status to Done."
    Note over M,G: Watchdog detects mtime/hash change -> re-embeds only modified chunk
```
