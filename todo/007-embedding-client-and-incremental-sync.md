# 007 — `notekeeper_mcp`: embedding client and incremental SHA-256 chunk sync

## Goal & Phase Reference
**Phase 2** (`docs/ROADMAP.md` — *Phase 2*, bullets 2–3: async embedding client with `search_document:`/`search_query:` prefixes, and `asyncpg` incremental SHA-256 sync).
Single outcome: changed files are delta-embedded (only new/modified chunks hit the embedding server) and upserted into `note_chunks` in one transaction.

## Dependencies
`002-core-models-and-errors.md` (`NoteChunk`, `compute_content_hash`), `004-core-markdown-chunker.md`, `006-mcp-settings-compose-and-schema.md`

## Files to Create / Modify
* Create: `src/notekeeper_mcp/storage/embedder.py` (≤ 130 lines)
* Modify: `src/notekeeper_mcp/storage/repository.py` (append the sync functions, target ≤ 300 lines total)
* Create: `tests/mcp/test_007_embedder.py`
* Create: `tests/mcp/test_007_sync.py`

## Step-by-Step Implementation Guide (Junior-Friendly)

### 1. `src/notekeeper_mcp/storage/embedder.py`
The embedding server is an OpenAI-compatible `/v1/embeddings` endpoint (that is what `llama.cpp --embedding` and Ollama both expose on `:6970`). `httpx` is the only HTTP dependency this package may use.

```python
from collections.abc import Sequence

import httpx

from notekeeper_core.models import ToolError, ToolErrorCode

DOCUMENT_PREFIX = "search_document: "
QUERY_PREFIX = "search_query: "
EMBED_MODEL = "nomic-embed-text-v1.5"
EMBEDDING_DIM = 768
EMBED_BATCH_SIZE = 64


class EmbeddingClient:
    def __init__(self, embed_url: str, timeout_sec: float = 30.0) -> None:
        self._embed_url = embed_url
        self._timeout = httpx.Timeout(timeout_sec)

    async def embed_documents(self, texts: Sequence[str]) -> list[list[float]]:
        """Embed chunk texts for storage. Empty input -> [] (never calls the server)."""
        if not texts:
            return []
        out: list[list[float]] = []
        async with httpx.AsyncClient(timeout=self._timeout) as client:
            for batch in _chunks(list(texts), EMBED_BATCH_SIZE):
                out.extend(await self._request(client, batch, DOCUMENT_PREFIX))
        return out

    async def embed_query(self, text: str) -> list[float]:
        """Embed a user search query. Always a single text."""
        async with httpx.AsyncClient(timeout=self._timeout) as client:
            vecs = await self._request(client, [text], QUERY_PREFIX)
        return vecs[0]

    async def _request(self, client: httpx.AsyncClient, texts: list[str], prefix: str) -> list[list[float]]:
        resp = await client.post(
            self._embed_url,
            json={"model": EMBED_MODEL, "input": [f"{prefix}{t}" for t in texts]},
        )
        if resp.status_code != 200:
            raise ToolError(
                f"Embedding request failed with HTTP {resp.status_code}: {resp.text[:200]}",
                code=ToolErrorCode.UNEXPECTED,
            )
        data = resp.json()
        vecs = [item["embedding"] for item in data["data"]]
        if len(vecs) != len(texts):
            raise ToolError("Embedding response length mismatch.", code=ToolErrorCode.UNEXPECTED)
        for vec in vecs:
            if len(vec) != EMBEDDING_DIM:
                raise ToolError(
                    f"Unexpected embedding dimension {len(vec)}, expected {EMBEDDING_DIM}.",
                    code=ToolErrorCode.UNEXPECTED,
                )
        return vecs
```
**Rules:**
* **Prefixes are mandatory and centralised here** (`AGENTS.md §2`). Storing and querying must both be prefixed — nomic-embed-text is trained with these and scores degrade badly without them. They must appear in exactly one place each, never at the call sites in the repository or the server.
* **Never `import httpx` in `notekeeper_core`** — core has no I/O.
* Use a fresh `AsyncClient` per call (simple, connection-pool lifetime matches the call). Keep the API to three methods: `embed_documents`, `embed_query`.
* `embed_documents([])` returns `[]` without touching the network. Test it.

### 2. `repository.py` — incremental sync (append these functions)
Implement `docs/DATABASE.md` §3 exactly, in this order.

```python
async def select_chunks_to_embed(
    pool: asyncpg.Pool, file_path: str, chunks: Sequence[NoteChunk]
) -> list[NoteChunk]:
    """Chunks whose content_hash is new or changed — the only ones worth embedding."""

async def upsert_file_chunks(
    pool: asyncpg.Pool,
    file_path: str,
    file_sha256: str,
    mtime_ns: int,
    total_chunk_count: int,
    chunks: Sequence[NoteChunk],
    embeddings: Sequence[list[float]],
) -> None:
    """Upsert indexed_files + the CHANGED chunks in ONE transaction; drop trailing chunks."""
```

**Read this before writing the SQL — it is the subtle part of this task.**
`chunks` here are **only the changed chunks** from `select_chunks_to_embed`, and `len(chunks) == len(embeddings)`. The unchanged chunks must **not** be written at all: their `embedding` already lives in Postgres, and re-writing them either requires re-embedding (the thing FR-A2/`docs/DATABASE.md` §3 step 4 forbids) or overwriting them with garbage. That is also why the upsert needs a separate `total_chunk_count` argument — it is `len(all_chunks)`, used for the `chunk_count` column and the trailing-row delete, and it is **not** `len(chunks)`. Passing the changed count where the total belongs silently deletes valid chunks whenever a file has any unchanged section.

**`select_chunks_to_embed`** — one query, then a pure comparison:
```sql
SELECT chunk_index, content_hash FROM note_chunks WHERE file_path = $1
```
Build a `dict[int, str]` and return `[c for c in chunks if existing.get(c.chunk_index) != c.content_hash]`. No SQL needed beyond the read.

**`upsert_file_chunks`** — one `pool.acquire()` + `async with conn.transaction():`, in this exact sequence. Three separate prepared statements, each with its own parameter list (asyncpg numbers parameters **per statement**, so reusing `$1` across statements is correct):

```sql
-- statement 1: parent row. args = (file_path, file_sha256, mtime_ns, total_chunk_count)
INSERT INTO indexed_files (file_path, file_sha256, mtime_ns, chunk_count)
VALUES ($1, $2, $3, $4)
ON CONFLICT (file_path) DO UPDATE
SET file_sha256 = EXCLUDED.file_sha256, mtime_ns = EXCLUDED.mtime_ns,
    chunk_count = EXCLUDED.chunk_count, indexed_at = now();

-- statement 2: executed once per CHANGED chunk.
-- args = (file_path, chunk.heading_path, chunk.chunk_index, chunk.content,
--         chunk.content_hash, chunk.tags, chunk.outgoing_links, embedding)
INSERT INTO note_chunks
    (file_path, heading_path, chunk_index, content, content_hash,
     tags, outgoing_links, embedding)
VALUES ($1, $2, $3, $4, $5, $6, $7, $8::vector)
ON CONFLICT (file_path, chunk_index) DO UPDATE
SET heading_path = EXCLUDED.heading_path, content = EXCLUDED.content,
    content_hash = EXCLUDED.content_hash, tags = EXCLUDED.tags,
    outgoing_links = EXCLUDED.outgoing_links, embedding = EXCLUDED.embedding,
    updated_at = now();

-- statement 3: args = (file_path, total_chunk_count)
DELETE FROM note_chunks WHERE file_path = $1 AND chunk_index >= $2;
```
`tags` and `outgoing_links` are `TEXT[]`, so pass Python `list[str]`; pass the embedding as `list[float]` with the `::vector` cast. **The parent insert must run first** or every child insert fails the `REFERENCES` check (`ON DELETE CASCADE` does not relax it).

**Statement 3 is mandatory**: when a file shrinks, trailing rows must go, and `UNIQUE (file_path, chunk_index)` means the upsert in statement 2 cannot clean them up itself. It deletes based on `total_chunk_count`, never `len(chunks)`.

Also add a helper for the startup/watcher path:
```python
async def purge_missing_files(pool: asyncpg.Pool, on_disk: Mapping[str, str]) -> list[str]:
    """Delete indexed_files whose file_path is absent from on_disk (cascades chunks)."""
```
Implement by listing indexed files and deleting each one not in `on_disk` — simple, and it makes the "deleted note is unindexed" case testable without a fancy query.

### 3. Wiring the three pieces together
Do **not** build a "reindex everything" orchestration here — that is task 009's job (`indexer/watcher.py`). This task's scope is the client plus the two SQL operations plus the delta selector.

## Unit / Integration Tests to Write
`tests/mcp/test_007_embedder.py` (httpx `MockTransport`, no network):
1. `test_embed_documents_sends_document_prefix` — assert the exact request body contains `"search_document: hello"` and the model name.
2. `test_embed_query_sends_query_prefix` — assert `"search_query: q"`.
3. `test_empty_document_batch_skips_network` — `embed_documents([])` returns `[]`; the mock transport is never called.
4. `test_batches_are_split_at_64` — 130 texts produce 3 requests (`64 + 64 + 2`); assert the mock received 3 calls.
5. `test_non_200_raises_tool_error` — 500 response → `ToolError` with `code == UNEXPECTED`.
6. `test_length_mismatch_raises` — server returns fewer vectors than texts → `ToolError`.
7. `test_wrong_dimension_raises` — 512-d vector → `ToolError` (guards the `VECTOR(768)` schema).
8. `test_error_message_is_truncated` — a huge error body does not leak long text into logs/tools (assert message length cap).

`tests/mcp/test_007_sync.py` (DB-gated, real Postgres + real embedding mock):
9. `test_unchanged_file_skips_embedding` — run `select_chunks_to_embed` twice with the same content; second call returns `[]` (the acceptance criterion "only changed chunks re-embedded").
10. `test_changed_chunk_is_selected` — edit one chunk's body only → exactly that chunk is selected.
11. `test_new_chunk_index_is_selected` — appending a section selects only the new chunk.
12. `test_upsert_creates_rows_for_new_file` — count rows in `indexed_files` and `note_chunks` matches the chunk count.
13. `test_upsert_updates_existing_chunk_and_clears_stale` — change a chunk body → row count stays the same, `content_hash` updated, and `embedding` replaced.
14. `test_upsert_deletes_trailing_chunks_after_shrink` — file goes from 4 chunks to 2 (pass `total_chunk_count=2` while upserting 1 changed chunk) → rows `chunk_index >= 2` are gone, `indexed_files.chunk_count == 2`.
15. `test_partial_upsert_preserves_unchanged_chunks` — seed 3 chunks, then upsert only chunk 1 as changed: chunk 0 and chunk 2 keep their original `embedding` and `content_hash`, and the row count stays 3. **This is the regression test for the `total_chunk_count` trap** — a naive implementation using `len(chunks)` here silently destroys chunks 2+.
15. `test_upsert_is_atomic_on_bad_embedding` — force a bad dimension and assert **no** partial rows were written (`indexed_files` has no row for that path).
16. `test_purge_missing_files_removes_deleted_note` — seed a row, then call `purge_missing_files` without it → row gone, cascades.
17. `test_upsert_handles_unicode_and_tags` — Russian content, unicode tag and `[[wikilink]]` round-trip through the DB. *Task 022:* the same line also carries a relative Markdown link, and `outgoing_links` must come back as `["Другая заметка", "Areas/заметка.md"]` — wikilink bare, Markdown link resolved to a vault path.

## Definition of Done (Verification Commands)
```bash
export NK_TEST_DB_DSN=postgresql://notekeeper:notekeeper_secret_change_me@127.0.0.1:5432/notekeeper
uv run ruff check . && uv run ruff format --check .
uv run mypy src tests
uv run lint-imports
uv run pytest tests/mcp/test_007_embedder.py tests/mcp/test_007_sync.py -v
uv run pytest -m "not eval"
```
`repository.py` must stay under 300 lines (`AGENTS.md §2`). If appending these functions pushes it over, split the read-side queries into `src/notekeeper_mcp/storage/queries.py` and import them from `repository.py` — do **not** grow the file past the cap.

## Result

**Status:** DONE — `src/notekeeper_mcp/storage/embedder.py` (94 lines),
`src/notekeeper_mcp/storage/repository.py` (146 lines, under the 300 cap, so no `queries.py` split was
needed), `tests/mcp/test_007_embedder.py` (9 tests), `tests/mcp/test_007_sync.py` (10 DB-gated tests).

**Gate (all green, with a live `pgvector/pgvector:pg17` on `127.0.0.1:5432`):**
```
uv run ruff check . && uv run ruff format --check .   All checks passed! / 33 files already formatted
uv run mypy src tests                                Success: no issues found in 26 source files
uv run lint-imports                                  Contracts: 2 kept, 0 broken.
NK_TEST_DB_DSN=... uv run pytest tests/mcp/test_007_embedder.py tests/mcp/test_007_sync.py -v   19 passed
uv run pytest -m "not eval"                          114 passed, 17 skipped   (no NK_TEST_DB_DSN)
NK_TEST_DB_DSN=... uv run pytest -m "not eval"       131 passed
```

**Decisions / deviations worth knowing:**
* `EmbeddingClient.__init__` takes an optional `transport: httpx.AsyncBaseTransport | None` and builds
  its clients through a private `_client()`. The tests then use `httpx.MockTransport` directly instead
  of monkeypatching `httpx.AsyncClient`; production call sites pass nothing.
* The response body is parsed in one boundary helper, `_parse_vectors`. A malformed body (missing
  `data`/`embedding`, non-numeric values) raises `ToolError` with code `UNEXPECTED` rather than leaking
  `KeyError`/`TypeError` into the indexer worker — that is one extra test (`test_malformed_body_raises_tool_error`),
  beyond the eight the guide lists.
* `upsert_file_chunks` zips `chunks` with `embeddings` using `strict=True`: a mismatched pair fails
  loudly inside the transaction instead of silently dropping the tail rows.
* The `[:200]` error-body slice is a module constant `_ERROR_BODY_LIMIT`, next to the other tunables.
* Tests learned two DB facts the guide could not state: `VECTOR` is `float4`, so a preserved embedding
  compares with `pytest.approx(rel=1e-6)` (exact float64 equality fails); and the breadcrumb root is
  `"Раздел"`, not `"note > Раздел"` — the file-title prefix applies only to content before the first
  heading (`chunk_markdown` behaviour, already covered by task 004).
* `TEXT_RU` in the sync test is triple-quoted: ruff `RUF001` flags Cyrillic confusable characters
  inside strings that contain escapes (`\n`), but not inside plain/triple-quoted ones.
