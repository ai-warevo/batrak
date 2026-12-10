"""Schema and repository integration tests against a live `pgvector/pg17` (task 006)."""

import os
from collections.abc import AsyncIterator
from pathlib import Path

import asyncpg
import pytest

from notekeeper_mcp.storage.repository import (
    apply_migrations,
    create_pool,
    delete_file,
    file_sha256,
    get_file_sha256,
    list_indexed_files,
)

DSN = os.getenv("NK_TEST_DB_DSN", "")
pytestmark = pytest.mark.skipif(
    not DSN, reason="NK_TEST_DB_DSN is not set (start `docker compose up -d postgres`)"
)

MIGRATIONS = Path(__file__).resolve().parents[2] / "migrations" / "001_init.sql"
EMBEDDING = [0.5] * 768
FILE_PATH = "note.md"


@pytest.fixture
async def pool() -> AsyncIterator[asyncpg.Pool]:
    await apply_migrations(DSN, MIGRATIONS)  # schema first: the pool's codec needs `vector`
    pool = await create_pool(DSN)
    try:
        await pool.execute("TRUNCATE note_chunks, indexed_files")
        yield pool
    finally:
        await pool.close()


async def _insert_file(pool: asyncpg.Pool, file_path: str, chunk_count: int = 1) -> str:
    digest = file_sha256(file_path.encode())
    await pool.execute(
        "INSERT INTO indexed_files (file_path, file_sha256, mtime_ns, chunk_count)"
        " VALUES ($1, $2, $3, $4)",
        file_path,
        digest,
        1_700_000_000_000_000_000,
        chunk_count,
    )
    return digest


async def _insert_chunk(
    pool: asyncpg.Pool,
    *,
    file_path: str = FILE_PATH,
    chunk_index: int = 0,
    heading_path: str = "Заметка",
    content: str = "Привет, мир!",
    embedding: list[float] | None = None,
) -> None:
    await pool.execute(
        "INSERT INTO note_chunks (file_path, heading_path, chunk_index, content,"
        " content_hash, embedding) VALUES ($1, $2, $3, $4, $5, $6)",
        file_path,
        heading_path,
        chunk_index,
        content,
        file_sha256(f"{heading_path}\n{content}".encode()),
        EMBEDDING if embedding is None else embedding,
    )


async def test_apply_migrations_is_idempotent(pool: asyncpg.Pool) -> None:
    await apply_migrations(DSN, MIGRATIONS)  # second run on top of the fixture's first
    tables = await pool.fetch(
        "SELECT to_regclass('indexed_files') AS files, to_regclass('note_chunks') AS chunks"
    )
    assert tables[0]["files"] is not None
    assert tables[0]["chunks"] is not None
    version = await pool.fetchval("SELECT extversion FROM pg_extension WHERE extname = 'vector'")
    assert version


async def test_generated_fts_vector_is_populated(pool: asyncpg.Pool) -> None:
    await _insert_file(pool, FILE_PATH)
    await _insert_chunk(pool)
    row = await pool.fetchrow(
        "SELECT fts_vector IS NOT NULL AS populated,"
        " fts_vector @@ plainto_tsquery('russian', 'привет') AS matches_russian,"
        " fts_vector @@ plainto_tsquery('english', 'hello') AS matches_english"
        " FROM note_chunks"
    )
    assert row is not None
    assert row["populated"] is True
    assert row["matches_russian"] is True
    assert row["matches_english"] is False  # it is Russian, not English, vocabulary


async def test_delete_file_cascades_to_chunks(pool: asyncpg.Pool) -> None:
    await _insert_file(pool, FILE_PATH)
    await _insert_chunk(pool, chunk_index=0)
    await _insert_chunk(pool, chunk_index=1)

    await delete_file(pool, FILE_PATH)

    remaining = await pool.fetchval(
        "SELECT count(*) FROM note_chunks WHERE file_path = $1", FILE_PATH
    )
    assert remaining == 0


async def test_file_registry_helpers_track_hashes(pool: asyncpg.Pool) -> None:
    digest = await _insert_file(pool, FILE_PATH)
    assert await get_file_sha256(pool, FILE_PATH) == digest
    assert await list_indexed_files(pool) == {FILE_PATH: digest}

    await delete_file(pool, FILE_PATH)

    assert await get_file_sha256(pool, FILE_PATH) is None
    assert await list_indexed_files(pool) == {}


async def test_vector_column_accepts_list_of_floats(pool: asyncpg.Pool) -> None:
    await _insert_file(pool, FILE_PATH)
    await _insert_chunk(pool)
    embedding = await pool.fetchval("SELECT embedding FROM note_chunks")
    assert embedding.to_list() == EMBEDDING


async def test_embedding_dimension_is_enforced(pool: asyncpg.Pool) -> None:
    await _insert_file(pool, FILE_PATH)
    with pytest.raises(asyncpg.PostgresError, match="768 dimensions"):
        await _insert_chunk(pool, embedding=[0.5] * 767)


async def test_unique_file_path_chunk_index_constraint(pool: asyncpg.Pool) -> None:
    await _insert_file(pool, FILE_PATH, chunk_count=2)
    await _insert_chunk(pool, chunk_index=0)
    with pytest.raises(asyncpg.UniqueViolationError):
        await _insert_chunk(pool, chunk_index=0)
