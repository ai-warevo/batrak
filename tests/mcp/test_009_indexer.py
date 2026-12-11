"""Vault indexer + `watchdog` watcher (task 009).

`iter_vault_files` needs no database; everything that touches Postgres is gated on
`NK_TEST_DB_DSN`. The embedder is a real `EmbeddingClient` on `httpx.MockTransport`,
so "how many chunks were embedded" is the request payload, not a mock assertion.
"""

import asyncio
import json
import os
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import asyncpg
import httpx
import pytest

from notekeeper_core.chunk_split import MAX_CHUNK_CHARS
from notekeeper_mcp.indexer.watcher import (
    DEBOUNCE_SEC,
    ScanReport,
    VaultIndexer,
    WatcherService,
    iter_vault_files,
)
from notekeeper_mcp.storage.embedder import EMBEDDING_DIM, EmbeddingClient
from notekeeper_mcp.storage.repository import apply_migrations, create_pool

DSN = os.getenv("NK_TEST_DB_DSN", "")
MIGRATIONS = Path(__file__).resolve().parents[2] / "migrations" / "001_init.sql"
EMBED_URL = "http://127.0.0.1:6970/v1/embeddings"
TEXT_3 = "# A\n\nalpha\n\n## B\n\nbeta\n\n## C\n\ngamma\n"
# Triple-quoted on purpose: ruff (RUF001) flags Cyrillic confusables inside escaped strings.
UNICODE_NOTE = """Проекты/Заметка.md"""
# The least llama.cpp's 2048-token batch can hold: the densest text needs 1.43 tokens
# per character (`MAX_CHUNK_CHARS` in `notekeeper_core.chunk_split` says where that is from).
BATCH_CHARS = 1_430


@pytest.fixture
async def pool() -> AsyncIterator[asyncpg.Pool]:
    if not DSN:
        pytest.skip("NK_TEST_DB_DSN is not set (start `docker compose up -d postgres`)")
    await apply_migrations(DSN, MIGRATIONS)  # schema first: the pool's codec needs `vector`
    pool = await create_pool(DSN)
    try:
        await pool.execute("TRUNCATE note_chunks, indexed_files")
        yield pool
    finally:
        await pool.close()


class _FakeEmbedder:
    """Counting stand-in for the embedding server: no subclassing, no network."""

    def __init__(self, fail_on: str = "", max_input: int = 0) -> None:
        self.batches: list[list[str]] = []
        self._fail_on = fail_on
        self._max_input = max_input
        self.client = EmbeddingClient(EMBED_URL, transport=httpx.MockTransport(self._handle))

    @property
    def embedded(self) -> list[str]:
        """Every text sent to the server, flattened across batches."""
        return [text for batch in self.batches for text in batch]

    def _handle(self, request: httpx.Request) -> httpx.Response:
        texts = [str(text) for text in json.loads(request.content)["input"]]
        # What llama.cpp answers past its batch, which makes the indexer skip the note.
        if self._max_input and any(len(text) > self._max_input for text in texts):
            return httpx.Response(500, text="input is too large to process")
        if any(self._fail_on and self._fail_on in text for text in texts):
            return httpx.Response(500, text="embedding server down")
        self.batches.append(texts)
        return httpx.Response(
            200,
            json={
                "data": [
                    {"embedding": [0.1] * EMBEDDING_DIM, "index": index}
                    for index in range(len(texts))
                ]
            },
        )


class _CountingIndexer(VaultIndexer):
    """The real indexer, plus a call count: debouncing is about *invocations*.

    A batch count alone cannot prove it — a duplicate re-index of unchanged content
    is skipped by the hash guard before the embedder is ever called.
    """

    def __init__(self, pool: asyncpg.Pool, embedder: EmbeddingClient, vault_root: Path) -> None:
        super().__init__(pool, embedder, vault_root)
        self.reindex_calls = 0
        self.remove_calls = 0

    async def reindex_file(self, abs_path: Path, **kwargs: Any) -> bool:
        self.reindex_calls += 1
        return await super().reindex_file(abs_path, **kwargs)

    async def remove_file(self, rel_path: str) -> None:
        self.remove_calls += 1
        await super().remove_file(rel_path)


def _write(vault: Path, name: str, text: str) -> Path:
    path = vault / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


async def _indexed_paths(pool: asyncpg.Pool) -> set[str]:
    rows = await pool.fetch("SELECT DISTINCT file_path FROM note_chunks")
    return {str(row["file_path"]) for row in rows}


async def _contents(pool: asyncpg.Pool, file_path: str = "") -> set[str]:
    if file_path:
        rows = await pool.fetch("SELECT content FROM note_chunks WHERE file_path = $1", file_path)
    else:
        rows = await pool.fetch("SELECT content FROM note_chunks")
    return {str(row["content"]) for row in rows}


def test_iter_vault_files_skips_git_obsidian_and_trash(tmp_path: Path) -> None:
    _write(tmp_path, "a.md", "# A\n")
    _write(tmp_path, ".git/x.md", "# X\n")
    _write(tmp_path, ".obsidian/y.md", "# Y\n")
    _write(tmp_path, ".trash/z.md", "# Z\n")

    assert [path.name for path in iter_vault_files(tmp_path)] == ["a.md"]


def test_iter_vault_files_only_md_and_files(tmp_path: Path) -> None:
    _write(tmp_path, "note.md", "# A\n")
    _write(tmp_path, "note.txt", "plain")
    (tmp_path / "dir.md").mkdir()

    assert [path.name for path in iter_vault_files(tmp_path)] == ["note.md"]


def test_iter_vault_files_finds_nested_unicode_paths(tmp_path: Path) -> None:
    _write(tmp_path, UNICODE_NOTE, "# Заметка\n")

    assert [path.name for path in iter_vault_files(tmp_path)] == ["Заметка.md"]


async def test_reindex_file_embeds_only_new_file_chunks(pool: asyncpg.Pool, tmp_path: Path) -> None:
    note = _write(tmp_path, "note.md", TEXT_3)
    fake = _FakeEmbedder()
    indexer = VaultIndexer(pool, fake.client, tmp_path)

    assert await indexer.reindex_file(note) is True
    assert len(fake.embedded) == 3
    # Second pass: hash matches, so the embedding server is never asked again.
    assert await indexer.reindex_file(note) is False
    assert len(fake.batches) == 1


async def test_reindex_file_reembeds_only_modified_chunk(
    pool: asyncpg.Pool, tmp_path: Path
) -> None:
    note = _write(tmp_path, "note.md", TEXT_3)
    fake = _FakeEmbedder()
    indexer = VaultIndexer(pool, fake.client, tmp_path)
    await indexer.reindex_file(note)

    note.write_text(TEXT_3.replace("beta", "beta changed"), encoding="utf-8")
    assert await indexer.reindex_file(note) is True
    assert len(fake.batches) == 2
    assert len(fake.embedded) == 4  # 3 from pass one + exactly 1 changed chunk
    assert "beta changed" in fake.embedded[-1]
    assert await pool.fetchval("SELECT chunk_count FROM indexed_files") == 3
    assert await pool.fetchval("SELECT count(*) FROM note_chunks") == 3


async def test_reindex_file_survives_invalid_utf8(pool: asyncpg.Pool, tmp_path: Path) -> None:
    note = tmp_path / "broken.md"
    note.write_bytes(b"\xff\xfe# T\nbody")

    indexer = VaultIndexer(pool, _FakeEmbedder().client, tmp_path)
    assert await indexer.reindex_file(note) is True
    assert await _indexed_paths(pool) == {"broken.md"}


async def test_reindex_file_handles_vanished_file(pool: asyncpg.Pool, tmp_path: Path) -> None:
    note = _write(tmp_path, "gone.md", TEXT_3)
    note.unlink()

    indexer = VaultIndexer(pool, _FakeEmbedder().client, tmp_path)
    assert await indexer.reindex_file(note) is False
    assert await _indexed_paths(pool) == set()


async def test_empty_markdown_file_yields_zero_chunks_but_no_crash(
    pool: asyncpg.Pool, tmp_path: Path
) -> None:
    note = _write(tmp_path, "empty.md", "   \n\n\t\n")

    indexer = VaultIndexer(pool, _FakeEmbedder().client, tmp_path)
    assert await indexer.reindex_file(note) is True
    assert await pool.fetchval("SELECT chunk_count FROM indexed_files") == 0
    assert await pool.fetchval("SELECT count(*) FROM note_chunks") == 0


async def test_reconcile_startup_indexes_whole_vault(pool: asyncpg.Pool, tmp_path: Path) -> None:
    _write(tmp_path, "a.md", "# A\n\nalpha\n")
    _write(tmp_path, "b.md", "# B\n\nbeta\n")
    _write(tmp_path, "sub/c.md", "# C\n\ngamma\n")
    fake = _FakeEmbedder()

    report = await VaultIndexer(pool, fake.client, tmp_path).reconcile_startup()

    assert report == ScanReport(scanned=3, reindexed=3, unchanged=0, purged=0)
    assert await _indexed_paths(pool) == {"a.md", "b.md", "sub/c.md"}
    assert len(fake.batches) == 3


async def test_reconcile_startup_second_pass_is_noop(pool: asyncpg.Pool, tmp_path: Path) -> None:
    for name in ("a.md", "b.md", "c.md"):
        _write(tmp_path, name, f"# {name}\n\nbody\n")
    fake = _FakeEmbedder()
    indexer = VaultIndexer(pool, fake.client, tmp_path)

    await indexer.reconcile_startup()
    report = await indexer.reconcile_startup()

    assert report == ScanReport(scanned=3, reindexed=0, unchanged=3, purged=0)
    assert len(fake.batches) == 3


async def test_reconcile_startup_purges_deleted_files(pool: asyncpg.Pool, tmp_path: Path) -> None:
    _write(tmp_path, "a.md", "# A\n\nalpha\n")
    gone = _write(tmp_path, "gone.md", "# G\n\ngone\n")
    indexer = VaultIndexer(pool, _FakeEmbedder().client, tmp_path)
    await indexer.reconcile_startup()

    gone.unlink()
    report = await indexer.reconcile_startup()

    assert report.purged == 1
    assert report.unchanged == 1
    assert await _indexed_paths(pool) == {"a.md"}


async def test_reconcile_continues_after_embedding_failure(
    pool: asyncpg.Pool, tmp_path: Path
) -> None:
    _write(tmp_path, "good.md", "# Good\n\nalpha\n")
    _write(tmp_path, "bad.md", "# Bad\n\nFAILME\n")
    fake = _FakeEmbedder(fail_on="FAILME")

    report = await VaultIndexer(pool, fake.client, tmp_path).reconcile_startup()

    assert report.reindexed == 1
    assert report.failed == 1  # said out loud in the startup line, not only in an ERROR
    assert await _indexed_paths(pool) == {"good.md"}


async def test_reconcile_indexes_notes_too_long_for_one_embedding_input(
    pool: asyncpg.Pool, tmp_path: Path
) -> None:
    """A section used to be sent whole, so any note with one over the server's batch
    was skipped: absent from search, with a single ERROR line as the only trace."""
    paragraphs = "\n\n".join("alpha beta gamma " * 60 for _ in range(30))
    _write(tmp_path, "long.md", f"# Long\n\n{paragraphs}\n\n## Tail\n\nORCHID-1\n")
    _write(tmp_path, "one_line.md", "# Huge\n\n" + "z" * 50_000 + "\n")
    fake = _FakeEmbedder(max_input=BATCH_CHARS)

    report = await VaultIndexer(pool, fake.client, tmp_path).reconcile_startup()

    assert report == ScanReport(scanned=2, reindexed=2, unchanged=0, purged=0, failed=0)
    assert await _indexed_paths(pool) == {"long.md", "one_line.md"}
    assert max(len(text) for text in fake.embedded) <= BATCH_CHARS
    contents = await _contents(pool)
    assert all(len(content) <= MAX_CHUNK_CHARS for content in contents)
    assert any("ORCHID-1" in content for content in contents)  # the tail is searchable too


async def test_watcher_debounces_burst_into_single_reindex(
    pool: asyncpg.Pool, tmp_path: Path
) -> None:
    note = _write(tmp_path, "note.md", "# T\n\nbody 0\n")
    fake = _FakeEmbedder()
    indexer = _CountingIndexer(pool, fake.client, tmp_path)
    await indexer.reconcile_startup()
    indexer.reindex_calls = 0  # `reconcile_startup` calls `reindex_file` too
    service = WatcherService(tmp_path, indexer)
    service.start()
    try:
        for index in range(1, 5):
            note.write_text(f"# T\n\nbody {index}\n", encoding="utf-8")
            await asyncio.sleep(0.02)  # a burst, all inside one debounce window
        await asyncio.sleep(DEBOUNCE_SEC + 1.0)
    finally:
        await service.stop()

    assert indexer.reindex_calls == 1  # the whole burst collapsed into one re-index
    assert len(fake.batches) == 2  # 1 startup + 1 for the burst
    assert any("body 4" in content for content in await _contents(pool))


async def test_watcher_picks_up_external_modification(pool: asyncpg.Pool, tmp_path: Path) -> None:
    note = _write(tmp_path, "note.md", "# T\n\noriginal\n")
    fake = _FakeEmbedder()
    indexer = VaultIndexer(pool, fake.client, tmp_path)
    await indexer.reconcile_startup()
    service = WatcherService(tmp_path, indexer)
    service.start()
    try:
        note.write_text("# T\n\nrewritten elsewhere\n", encoding="utf-8")
        await asyncio.sleep(DEBOUNCE_SEC + 1.0)
    finally:
        await service.stop()

    assert any("rewritten elsewhere" in content for content in await _contents(pool))


async def test_watcher_reindexes_renamed_note(pool: asyncpg.Pool, tmp_path: Path) -> None:
    note = _write(tmp_path, "old.md", "# Old\n\nalpha\n")
    fake = _FakeEmbedder()
    indexer = VaultIndexer(pool, fake.client, tmp_path)
    await indexer.reconcile_startup()
    service = WatcherService(tmp_path, indexer)
    service.start()
    try:
        note.rename(tmp_path / "new.md")
        await asyncio.sleep(DEBOUNCE_SEC + 1.0)
    finally:
        await service.stop()

    assert await _indexed_paths(pool) == {"new.md"}
    assert await _contents(pool, "old.md") == set()


async def test_watcher_ignores_non_md_and_excluded_dirs(pool: asyncpg.Pool, tmp_path: Path) -> None:
    fake = _FakeEmbedder()
    indexer = VaultIndexer(pool, fake.client, tmp_path)
    service = WatcherService(tmp_path, indexer)
    service.start()
    try:
        _write(tmp_path, "x.txt", "plain")
        _write(tmp_path, ".trash/y.md", "# Y\n\nbody\n")
        await asyncio.sleep(DEBOUNCE_SEC + 1.0)
    finally:
        await service.stop()

    assert fake.batches == []
    assert await _indexed_paths(pool) == set()


async def test_watcher_stop_is_clean(pool: asyncpg.Pool, tmp_path: Path) -> None:
    indexer = VaultIndexer(pool, _FakeEmbedder().client, tmp_path)
    service = WatcherService(tmp_path, indexer)
    service.start()
    observer = service._observer
    assert observer is not None

    await service.stop()

    assert not observer.is_alive()
    assert service._tasks == set()
    assert service._timers == {}
    assert {task for task in asyncio.all_tasks() if task is not asyncio.current_task()} == set()
