# Database Schema & Hybrid Retrieval

Both processes share a single PostgreSQL 17 database (`pgvector/pgvector:pg17`) addressed by `DB_DSN`.
`notekeeper_mcp` owns §1; `notekeeper_bot` owns §2 in the same database. SQLite is not used anywhere.
The names are the same in every environment: database `notekeeper_db`, role `notekeeper_user` (the
role owns the database and applies both schemas; it is not a superuser). In production that database
is one of several on the `vpsqa` stack's Postgres, created by the stack's own init scripts.

## 1. PostgreSQL Schema (`migrations/001_init.sql`)

```sql
CREATE EXTENSION IF NOT EXISTS vector;

CREATE TABLE indexed_files (
    file_path       TEXT PRIMARY KEY,
    file_sha256     CHAR(64) NOT NULL,
    mtime_ns        BIGINT NOT NULL,
    chunk_count     INT NOT NULL,
    indexed_at      TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE note_chunks (
    id              UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    file_path       TEXT NOT NULL REFERENCES indexed_files(file_path) ON DELETE CASCADE,
    heading_path    TEXT NOT NULL,
    chunk_index     INT NOT NULL,
    content         TEXT NOT NULL,
    content_hash    CHAR(64) NOT NULL,
    tags            TEXT[] NOT NULL DEFAULT '{}',
    outgoing_links  TEXT[] NOT NULL DEFAULT '{}',
    embedding       VECTOR(768) NOT NULL,
    fts_vector      TSVECTOR GENERATED ALWAYS AS (
                        setweight(to_tsvector('russian', coalesce(heading_path, '')), 'A') ||
                        setweight(to_tsvector('russian', coalesce(content, '')), 'B') ||
                        setweight(to_tsvector('english', coalesce(content, '')), 'C')
                    ) STORED,
    updated_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (file_path, chunk_index)
);

CREATE INDEX idx_chunks_embedding ON note_chunks USING hnsw (embedding vector_cosine_ops);
CREATE INDEX idx_chunks_fts       ON note_chunks USING gin (fts_vector);
CREATE INDEX idx_chunks_tags      ON note_chunks USING gin (tags);
CREATE INDEX idx_chunks_links     ON note_chunks USING gin (outgoing_links);
```

## 2. Bot Tracing Schema (`notekeeper_bot`, same `DB_DSN` database)

`AsyncPostgresSaver.setup()` (from `langgraph-checkpoint-postgres`) creates the LangGraph
checkpoint tables (`checkpoints`, `checkpoint_blobs`, `checkpoint_writes`, `checkpoint_migrations`)
in this database at bot startup. The bot's own `llm_traces` table lives in the same database:

```sql
CREATE TABLE IF NOT EXISTS llm_traces (
    id                BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    trace_id          TEXT NOT NULL,
    chat_id           BIGINT NOT NULL,
    step              INTEGER NOT NULL,
    prompt_tokens     INTEGER NOT NULL,
    completion_tokens INTEGER NOT NULL,
    latency_ms        INTEGER NOT NULL,
    tool_calls        TEXT NOT NULL DEFAULT '',
    created_at        TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_llm_traces_trace_id ON llm_traces(trace_id);
```

## 3. Incremental Sync Strategy
1. Compute `file_sha256`. If it matches `indexed_files.file_sha256`, skip immediately.
2. Parse note into chunks via `notekeeper_core`. Compute `content_hash = sha256(heading_path + "\n" + content)` for each chunk. No chunk is longer than 1,200 characters (`MAX_CHUNK_CHARS`): a longer section is cut at paragraph boundaries into chunks that share its breadcrumb, because the embedding server rejects an input over its batch (llama.cpp: `--ubatch-size`, 2048 tokens) and would leave the whole note unindexed.
3. Load existing `(chunk_index, content_hash, embedding)` rows for `file_path`.
4. Call the embedding server (`:6970`, prefix `"search_document: "`) **only** for chunks whose `content_hash` changed or is new.
5. Upsert all chunks in a single transaction and delete trailing rows where `chunk_index >= new_chunk_count`.

## 4. Hybrid Search Query (Reciprocal Rank Fusion)
* Run two candidate CTEs (`LIMIT 20` each), optionally pre-filtered by `tags @> ARRAY[$tag]` and `file_path LIKE $folder || '%'`:
  1. **Vector CTE:** `ORDER BY embedding <=> $query_vec ASC`
  2. **Full-Text CTE:** `WHERE fts_vector @@ (websearch_to_tsquery('russian', $q) || websearch_to_tsquery('english', $q)) ORDER BY ts_rank_cd(...) DESC`
* Merge using RRF with `k = 60`: `score = COALESCE(1.0 / (60 + vec_rank), 0) + COALESCE(1.0 / (60 + fts_rank), 0)`.
* Return top `limit` (default `5`, max `10`) chunks wrapped in `<vault_note path="..." heading="...">...</vault_note>` tags, truncated to max 1,500 chars per chunk (a chunk is at most 1,200 characters, so nothing is cut).
