"""`asyncpg` access layer for the note index (`docs/DATABASE.md` §1).

The `asyncpg` pool registers the `vector` codec in its `init` callback; without
that every `VECTOR` parameter fails with *unsupported parameter with unknown
type*. `psycopg` is the bot-side driver and is deliberately not used here.
"""

import asyncio
import hashlib
from pathlib import Path

import asyncpg
from pgvector.asyncpg import register_vector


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
