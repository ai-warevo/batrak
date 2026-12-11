"""Incremental chunk sync against a live `pgvector/pg17` (task 007).

DB-gated like `test_006_schema.py`: `NK_TEST_DB_DSN` must point at the real database.
"""

import os
from collections.abc import AsyncIterator
from pathlib import Path

import asyncpg
import pytest

from notekeeper_core.markdown_ast import chunk_markdown
from notekeeper_core.models import NoteChunk
from notekeeper_mcp.storage.embedder import EMBEDDING_DIM
from notekeeper_mcp.storage.repository import (
    apply_migrations,
    create_pool,
    file_sha256,
    get_file_sha256,
    purge_missing_files,
    select_chunks_to_embed,
    upsert_file_chunks,
)

DSN = os.getenv("NK_TEST_DB_DSN", "")
pytestmark = pytest.mark.skipif(
    not DSN, reason="NK_TEST_DB_DSN is not set (start `docker compose up -d postgres`)"
)

MIGRATIONS = Path(__file__).resolve().parents[2] / "migrations" / "001_init.sql"
FILE_PATH = "note.md"
MTIME = 1_700_000_000_000_000_000

TEXT_4 = "# A\n\nalpha\n\n## B\n\nbeta\n\n## C\n\ngamma\n\n## D\n\ndelta\n"
TEXT_3 = "# A\n\nalpha\n\n## B\n\nbeta\n\n## C\n\ngamma\n"
# Triple-quoted on purpose: ruff (RUF001) flags Cyrillic confusables in escaped strings.
# Both link syntaxes in one line: the wikilink stays a bare name, the Markdown link resolves.
TEXT_RU = """# Раздел

Привет, мир! #заметки [[Другая заметка]] и [заметка](Areas/заметка.md)
"""


def _embedding(chunk: NoteChunk) -> list[float]:
    """Deterministic per-chunk vector, so a replaced embedding is observable."""
    return [int(chunk.content_hash[:8], 16) / 0x100000000] * EMBEDDING_DIM


async def _sync(pool: asyncpg.Pool, text: str) -> list[NoteChunk]:
    """The documented per-file flow: hash -> select changed -> embed -> upsert."""
    chunks = chunk_markdown(FILE_PATH, text)
    changed = await select_chunks_to_embed(pool, FILE_PATH, chunks)
    await upsert_file_chunks(
        pool,
        FILE_PATH,
        file_sha256(text.encode()),
        MTIME,
        len(chunks),
        changed,
        [_embedding(chunk) for chunk in changed],
    )
    return chunks


@pytest.fixture
async def pool() -> AsyncIterator[asyncpg.Pool]:
    await apply_migrations(DSN, MIGRATIONS)  # schema first: the pool's codec needs `vector`
    pool = await create_pool(DSN)
    try:
        await pool.execute("TRUNCATE note_chunks, indexed_files")
        yield pool
    finally:
        await pool.close()


async def _rows(pool: asyncpg.Pool) -> list[asyncpg.Record]:
    rows: list[asyncpg.Record] = await pool.fetch(
        "SELECT chunk_index, content_hash, embedding FROM note_chunks"
        " WHERE file_path = $1 ORDER BY chunk_index",
        FILE_PATH,
    )
    return rows


async def test_unchanged_file_skips_embedding(pool: asyncpg.Pool) -> None:
    chunks = chunk_markdown(FILE_PATH, TEXT_4)
    assert await select_chunks_to_embed(pool, FILE_PATH, chunks) == chunks
    await _sync(pool, TEXT_4)
    assert await select_chunks_to_embed(pool, FILE_PATH, chunks) == []


async def test_changed_chunk_is_selected(pool: asyncpg.Pool) -> None:
    await _sync(pool, TEXT_4)
    edited = chunk_markdown(FILE_PATH, TEXT_4.replace("gamma", "gamma changed"))
    changed = await select_chunks_to_embed(pool, FILE_PATH, edited)
    assert [chunk.chunk_index for chunk in changed] == [2]
    assert changed[0].content_hash == edited[2].content_hash


async def test_new_chunk_index_is_selected(pool: asyncpg.Pool) -> None:
    await _sync(pool, TEXT_4)
    appended = chunk_markdown(FILE_PATH, TEXT_4 + "\n## E\n\nepsilon\n")
    changed = await select_chunks_to_embed(pool, FILE_PATH, appended)
    assert [chunk.chunk_index for chunk in changed] == [4]


async def test_upsert_creates_rows_for_new_file(pool: asyncpg.Pool) -> None:
    await _sync(pool, TEXT_4)
    assert await pool.fetchval("SELECT count(*) FROM indexed_files") == 1
    assert await pool.fetchval("SELECT chunk_count FROM indexed_files") == 4
    assert await pool.fetchval("SELECT count(*) FROM note_chunks") == 4


async def test_upsert_updates_existing_chunk_and_clears_stale(pool: asyncpg.Pool) -> None:
    await _sync(pool, TEXT_4)
    before = (await _rows(pool))[2]
    edited = TEXT_4.replace("gamma", "gamma changed")
    await _sync(pool, edited)
    rows = await _rows(pool)
    assert len(rows) == 4
    assert rows[2]["content_hash"] == chunk_markdown(FILE_PATH, edited)[2].content_hash
    assert rows[2]["content_hash"] != before["content_hash"]
    assert rows[2]["embedding"].to_list() != before["embedding"].to_list()


async def test_upsert_deletes_trailing_chunks_after_shrink(pool: asyncpg.Pool) -> None:
    await _sync(pool, TEXT_4)
    shrunk = "# A\n\nalpha changed\n\n## B\n\nbeta\n"
    assert len(chunk_markdown(FILE_PATH, shrunk)) == 2
    await _sync(pool, shrunk)
    # Chunk 1 is byte-identical, so exactly one changed chunk is written with total=2.
    assert await pool.fetchval("SELECT count(*) FROM note_chunks") == 2
    assert await pool.fetchval("SELECT count(*) FROM note_chunks WHERE chunk_index >= 2") == 0
    assert await pool.fetchval("SELECT chunk_count FROM indexed_files") == 2


async def test_partial_upsert_preserves_unchanged_chunks(pool: asyncpg.Pool) -> None:
    # Regression test for the total_chunk_count trap: `len(changed)` here is 1, and a
    # naive implementation would delete chunks 1 and 2 of a 3-chunk file.
    original = await _sync(pool, TEXT_3)
    edited = TEXT_3.replace("beta", "beta changed")
    chunks = chunk_markdown(FILE_PATH, edited)
    changed = await select_chunks_to_embed(pool, FILE_PATH, chunks)
    assert [chunk.chunk_index for chunk in changed] == [1]
    await upsert_file_chunks(
        pool,
        FILE_PATH,
        file_sha256(edited.encode()),
        MTIME,
        len(chunks),
        changed,
        [_embedding(chunk) for chunk in changed],
    )
    rows = await _rows(pool)
    assert [row["chunk_index"] for row in rows] == [0, 1, 2]
    assert rows[0]["content_hash"] == original[0].content_hash
    assert rows[2]["content_hash"] == original[2].content_hash
    # `VECTOR` is float4, so compare with a tolerance rather than bit-for-bit.
    assert rows[0]["embedding"].to_list() == pytest.approx(_embedding(original[0]), rel=1e-6)
    assert rows[2]["embedding"].to_list() == pytest.approx(_embedding(original[2]), rel=1e-6)
    assert rows[1]["content_hash"] == chunks[1].content_hash


async def test_upsert_is_atomic_on_bad_embedding(pool: asyncpg.Pool) -> None:
    chunks = chunk_markdown(FILE_PATH, TEXT_3)
    with pytest.raises(asyncpg.PostgresError, match="768 dimensions"):
        await upsert_file_chunks(
            pool,
            FILE_PATH,
            file_sha256(b"partial"),
            MTIME,
            len(chunks),
            chunks[:2],
            [[0.1] * EMBEDDING_DIM, [0.1] * (EMBEDDING_DIM - 1)],
        )
    assert await get_file_sha256(pool, FILE_PATH) is None
    assert await pool.fetchval("SELECT count(*) FROM note_chunks") == 0


async def test_purge_missing_files_removes_deleted_note(pool: asyncpg.Pool) -> None:
    await _sync(pool, TEXT_3)
    assert await purge_missing_files(pool, {}) == [FILE_PATH]
    assert await get_file_sha256(pool, FILE_PATH) is None
    assert await pool.fetchval("SELECT count(*) FROM note_chunks") == 0

    await _sync(pool, TEXT_3)
    assert await purge_missing_files(pool, {FILE_PATH: file_sha256(b"whatever")}) == []
    assert await get_file_sha256(pool, FILE_PATH) is not None


async def test_upsert_handles_unicode_and_tags(pool: asyncpg.Pool) -> None:
    await _sync(pool, TEXT_RU)
    row = await pool.fetchrow("SELECT heading_path, content, tags, outgoing_links FROM note_chunks")
    assert row is not None
    # The breadcrumb root is the file title only for content before the first heading.
    assert row["heading_path"] == "Раздел"
    assert row["content"].startswith("# Раздел")
    assert row["tags"] == ["заметки"]
    assert row["outgoing_links"] == ["Другая заметка", "Areas/заметка.md"]
