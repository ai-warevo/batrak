"""`asyncpg` access layer for the note index (`docs/DATABASE.md` §1).

The `asyncpg` pool registers the `vector` codec in its `init` callback; without
that every `VECTOR` parameter fails with *unsupported parameter with unknown
type*. `psycopg` is the bot-side driver and is deliberately not used here.
"""

import asyncio
import hashlib
from collections.abc import Mapping, Sequence
from pathlib import Path

import asyncpg
from pgvector.asyncpg import register_vector

from notekeeper_core.models import NoteChunk

_UPSERT_FILE_SQL = """
INSERT INTO indexed_files (file_path, file_sha256, mtime_ns, chunk_count)
VALUES ($1, $2, $3, $4)
ON CONFLICT (file_path) DO UPDATE
SET file_sha256 = EXCLUDED.file_sha256, mtime_ns = EXCLUDED.mtime_ns,
    chunk_count = EXCLUDED.chunk_count, indexed_at = now()
"""

_UPSERT_CHUNK_SQL = """
INSERT INTO note_chunks
    (file_path, heading_path, chunk_index, content, content_hash,
     tags, outgoing_links, embedding)
VALUES ($1, $2, $3, $4, $5, $6, $7, $8::vector)
ON CONFLICT (file_path, chunk_index) DO UPDATE
SET heading_path = EXCLUDED.heading_path, content = EXCLUDED.content,
    content_hash = EXCLUDED.content_hash, tags = EXCLUDED.tags,
    outgoing_links = EXCLUDED.outgoing_links, embedding = EXCLUDED.embedding,
    updated_at = now()
"""

_DELETE_TRAILING_SQL = "DELETE FROM note_chunks WHERE file_path = $1 AND chunk_index >= $2"


async def _init_connection(conn: asyncpg.Connection) -> None:
    await register_vector(conn)


async def create_pool(dsn: str) -> asyncpg.Pool:
    """Create the note-index pool (1-10 connections, `vector` codec enabled)."""
    return await asyncpg.create_pool(dsn, init=_init_connection, min_size=1, max_size=10)


async def apply_migrations(dsn: str, sql_path: Path) -> None:
    """Execute `migrations/001_init.sql`. Idempotent: safe to call on every startup.

    Uses its own connection and must run *before* `create_pool()`: the pool's
    `init` callback registers the `vector` codec, which does not exist yet on a
    fresh database (the DDL below does not pass any `vector` parameter).
    """
    sql = await asyncio.to_thread(sql_path.read_text, encoding="utf-8")
    conn = await asyncpg.connect(dsn)
    try:
        await conn.execute(sql)
    finally:
        await conn.close()


def file_sha256(data: bytes) -> str:
    """Content hash of a whole note file, used to skip unchanged files."""
    return hashlib.sha256(data).hexdigest()


async def get_file_sha256(pool: asyncpg.Pool, file_path: str) -> str | None:
    """Return the stored hash for `file_path`, or `None` when it is not indexed."""
    row = await pool.fetchrow(
        "SELECT file_sha256 FROM indexed_files WHERE file_path = $1", file_path
    )
    return None if row is None else str(row["file_sha256"])


async def list_indexed_files(pool: asyncpg.Pool) -> dict[str, str]:
    """Return `{file_path: file_sha256}` for every indexed file."""
    rows = await pool.fetch("SELECT file_path, file_sha256 FROM indexed_files")
    return {str(r["file_path"]): str(r["file_sha256"]) for r in rows}


async def delete_file(pool: asyncpg.Pool, file_path: str) -> None:
    """Removing the parent row cascades to `note_chunks` (ON DELETE CASCADE)."""
    async with pool.acquire() as conn:
        await conn.execute("DELETE FROM indexed_files WHERE file_path = $1", file_path)


async def select_chunks_to_embed(
    pool: asyncpg.Pool, file_path: str, chunks: Sequence[NoteChunk]
) -> list[NoteChunk]:
    """Chunks whose content_hash is new or changed: the only ones worth embedding.

    Step 4 of `docs/DATABASE.md` §3: unchanged chunks already have an embedding.
    """
    rows = await pool.fetch(
        "SELECT chunk_index, content_hash FROM note_chunks WHERE file_path = $1", file_path
    )
    existing = {int(row["chunk_index"]): str(row["content_hash"]) for row in rows}
    return [chunk for chunk in chunks if existing.get(chunk.chunk_index) != chunk.content_hash]


async def upsert_file_chunks(
    pool: asyncpg.Pool,
    file_path: str,
    file_sha256: str,
    mtime_ns: int,
    total_chunk_count: int,
    chunks: Sequence[NoteChunk],
    embeddings: Sequence[list[float]],
) -> None:
    """Upsert `indexed_files` plus the changed chunks in one transaction.

    `chunks` and `embeddings` hold *only* the changed chunks and must have equal
    length; unchanged rows are never rewritten, since their embeddings already live
    in Postgres. `total_chunk_count` is the length of *all* chunks of the file and
    drives both the `chunk_count` column and the trailing delete: passing
    `len(chunks)` here silently deletes valid chunks of any file with a stable part.
    """
    async with pool.acquire() as conn, conn.transaction():
        await conn.execute(_UPSERT_FILE_SQL, file_path, file_sha256, mtime_ns, total_chunk_count)
        for chunk, embedding in zip(chunks, embeddings, strict=True):
            await conn.execute(
                _UPSERT_CHUNK_SQL,
                file_path,
                chunk.heading_path,
                chunk.chunk_index,
                chunk.content,
                chunk.content_hash,
                chunk.tags,
                chunk.outgoing_links,
                embedding,
            )
        # A shrunk file leaves trailing rows behind; UNIQUE(file_path, chunk_index)
        # means the upsert above cannot remove them.
        await conn.execute(_DELETE_TRAILING_SQL, file_path, total_chunk_count)


async def purge_missing_files(pool: asyncpg.Pool, on_disk: Mapping[str, str]) -> list[str]:
    """Drop indexed files that are gone from disk; returns the purged paths."""
    indexed = await list_indexed_files(pool)
    stale = sorted(path for path in indexed if path not in on_disk)
    for path in stale:
        await delete_file(pool, path)
    return stale
