"""Vault indexer: startup reconciliation plus the debounced `watchdog` watcher.

`docs/ARCHITECTURE.md` §6 Flow A. `VaultIndexer` is pure async and is the only thing
that writes the note index; `WatcherService` bridges `watchdog`'s OS thread into the
loop — its handler may never `await`, only `call_soon_threadsafe` a vault-relative
path, and the debounce timers live inside the loop.

Call `reconcile_startup()` **before** `WatcherService.start()` (task 012 wires this):
otherwise the observer's events race a half-populated index and chunks embed twice.
"""

import asyncio
import logging
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path

import asyncpg
from watchdog.events import FileSystemEvent, FileSystemEventHandler
from watchdog.observers import Observer
from watchdog.observers.api import BaseObserver

from notekeeper_core.markdown_ast import chunk_markdown
from notekeeper_core.models import PathEscapeError, ToolError
from notekeeper_core.path_jail import MD_SUFFIX, to_vault_relative
from notekeeper_mcp.observability import CHUNKS_EMBEDDED, INDEXER_RUNS
from notekeeper_mcp.storage.embedder import EmbeddingClient
from notekeeper_mcp.storage.repository import (
    delete_file,
    file_sha256,
    get_file_sha256,
    list_indexed_files,
    purge_missing_files,
    select_chunks_to_embed,
    upsert_file_chunks,
)

log = logging.getLogger(__name__)

# `.trash` must never be indexed: `delete_note` moves files there, and trash would
# resurface deleted notes in search.
EXCLUDED_DIR_NAMES: frozenset[str] = frozenset({".git", ".obsidian", ".trash"})
# Flow A step 4: git checkouts and Syncthing bursts collapse into one re-index.
DEBOUNCE_SEC: float = 0.3


def _read_bytes_and_mtime(abs_path: Path) -> tuple[bytes, int]:
    """Sync on purpose: callers hand it to `asyncio.to_thread` (one hop, no blocking)."""
    data = abs_path.read_bytes()
    return data, abs_path.stat().st_mtime_ns


def _is_excluded(rel_path: str) -> bool:
    """True when any *ancestor* segment is a blocked dot-directory."""
    return not EXCLUDED_DIR_NAMES.isdisjoint(Path(rel_path).parts[:-1])


def iter_vault_files(vault_root: Path) -> Iterator[Path]:
    """Yield every `*.md` file under `vault_root`, skipping `EXCLUDED_DIR_NAMES`."""
    for path in vault_root.rglob(f"*{MD_SUFFIX}"):
        if not path.is_file():
            continue
        try:
            rel = to_vault_relative(vault_root, path)
        except PathEscapeError:
            continue  # a symlink pointing outside the vault
        if _is_excluded(rel):
            continue
        yield path


@dataclass(frozen=True)
class ScanReport:
    """Outcome of one `reconcile_startup()` pass."""

    scanned: int
    reindexed: int
    unchanged: int
    purged: int
    # Notes the embedding server refused: skipped, absent from search, next pass retries.
    failed: int = 0


class VaultIndexer:
    """Chunk, embed and upsert one vault file at a time (`docs/DATABASE.md` §3)."""

    def __init__(
        self,
        pool: asyncpg.Pool,
        embedder: EmbeddingClient,
        vault_root: Path,
        *,
        wikilinks: bool = False,
    ) -> None:
        self._pool = pool
        self._embedder = embedder
        self._vault_root = vault_root
        self._wikilinks = wikilinks

    async def reindex_file(self, abs_path: Path, *, trigger: str = "watch") -> bool:
        """Run Flow A steps 1-4 for one file. Returns `False` when it is unchanged."""
        try:
            changed = await self._reindex_file(abs_path)
        except BaseException:
            INDEXER_RUNS.labels(trigger=trigger, status="error").inc()
            raise
        INDEXER_RUNS.labels(trigger=trigger, status="ok").inc()
        return changed

    async def _reindex_file(self, abs_path: Path) -> bool:
        rel = to_vault_relative(self._vault_root, abs_path)
        try:
            data, mtime_ns = await asyncio.to_thread(_read_bytes_and_mtime, abs_path)
        except FileNotFoundError:
            log.warning("Vanished before it could be read: %s", rel)
            return False

        sha = file_sha256(data)
        # The line that makes "only changed chunks are re-embedded" true at file level.
        if await get_file_sha256(self._pool, rel) == sha:
            return False

        # `errors="replace"`: one corrupt byte must not abort a whole startup scan.
        text = data.decode("utf-8", errors="replace")
        chunks = chunk_markdown(rel, text, wikilinks=self._wikilinks)
        to_embed = await select_chunks_to_embed(self._pool, rel, chunks)
        try:
            vectors = await self._embedder.embed_documents([chunk.content for chunk in to_embed])
        except ToolError:
            # Leave the previous index in place rather than writing half a file.
            log.exception("Embedding failed for %s; its index is unchanged.", rel)
            raise
        CHUNKS_EMBEDDED.inc(len(to_embed))
        await upsert_file_chunks(self._pool, rel, sha, mtime_ns, len(chunks), to_embed, vectors)
        return True

    async def remove_file(self, rel_path: str) -> None:
        """Drop a deleted or moved-away note; chunks go with it via `ON DELETE CASCADE`."""
        await delete_file(self._pool, rel_path)

    async def reconcile_startup(self) -> ScanReport:
        """Reconcile the index with the disk once, before the watcher starts."""
        on_disk: dict[str, str] = {}
        for path in iter_vault_files(self._vault_root):
            try:
                data, _ = await asyncio.to_thread(_read_bytes_and_mtime, path)
                on_disk[to_vault_relative(self._vault_root, path)] = file_sha256(data)
            except (OSError, PathEscapeError):
                log.warning("Unreadable note skipped during the startup scan: %s", path)

        indexed = await list_indexed_files(self._pool)
        purged = len(await purge_missing_files(self._pool, on_disk))

        reindexed = 0
        unchanged = 0
        failed = 0
        for rel, sha in on_disk.items():
            if indexed.get(rel) == sha:
                unchanged += 1
                continue
            try:
                reindexed += int(await self.reindex_file(self._vault_root / rel, trigger="startup"))
            except ToolError:
                failed += 1  # one unreachable file must not abort the scan

        return ScanReport(
            scanned=len(on_disk),
            reindexed=reindexed,
            unchanged=unchanged,
            purged=purged,
            failed=failed,
        )


class _DebounceHandler(FileSystemEventHandler):
    """Forwards vault-relative paths into the loop. Runs on watchdog's OS thread."""

    def __init__(
        self, loop: asyncio.AbstractEventLoop, root: Path, fire: Callable[[str], None]
    ) -> None:
        self._loop = loop
        self._root = root
        self._fire = fire

    def on_moved(self, event: FileSystemEvent) -> None:
        # A rename is a delete of `src_path` plus a create of `dest_path` in one event.
        self._handle(event)
        self._emit(event.dest_path)

    def _handle(self, event: FileSystemEvent) -> None:
        if not event.is_directory:
            self._emit(event.src_path)

    def _emit(self, raw: bytes | str) -> None:
        # watchdog annotates paths as `bytes | str`; the inotify observer sends `str`.
        path = Path(raw.decode(errors="replace") if isinstance(raw, bytes) else raw)
        if path.suffix.lower() != MD_SUFFIX:
            return
        try:
            rel = to_vault_relative(self._root, path)
        except PathEscapeError:
            return
        if _is_excluded(rel):
            return
        self._loop.call_soon_threadsafe(self._fire, rel)

    # Created, modified and deleted events all carry the path in `src_path`.
    on_created = _handle
    on_modified = _handle
    on_deleted = _handle


class WatcherService:
    """Owns the observer thread and the per-path debounce timers."""

    def __init__(self, vault_root: Path, indexer: VaultIndexer) -> None:
        self._vault_root = vault_root
        self._indexer = indexer
        self._loop: asyncio.AbstractEventLoop | None = None
        self._observer: BaseObserver | None = None
        self._timers: dict[str, asyncio.TimerHandle] = {}
        self._tasks: set[asyncio.Task[None]] = set()

    def start(self) -> None:
        """Start watching. Must be called from inside a running event loop."""
        self._loop = asyncio.get_running_loop()
        observer = Observer()
        observer.schedule(
            _DebounceHandler(self._loop, self._vault_root, self._debounce),
            str(self._vault_root),
            recursive=True,
        )
        observer.daemon = True
        observer.start()
        self._observer = observer

    async def stop(self) -> None:
        """Stop the observer, drop pending timers and await the in-flight re-indexes."""
        observer, self._observer = self._observer, None
        if observer is not None:
            observer.stop()
            # `join` blocks up to 2 s: never do that on the loop thread.
            await asyncio.to_thread(observer.join, 2.0)

        for timer in self._timers.values():
            timer.cancel()
        self._timers.clear()
        self._loop = None

        tasks = list(self._tasks)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        self._tasks.clear()

    def _debounce(self, rel: str) -> None:
        """Runs in the loop thread; collapses a burst for one path into one call."""
        pending = self._timers.pop(rel, None)
        if pending is not None:
            pending.cancel()
        loop = self._loop
        if loop is None:  # already stopped
            return
        self._timers[rel] = loop.call_later(DEBOUNCE_SEC, self._fire, rel)

    def _fire(self, rel: str) -> None:
        self._timers.pop(rel, None)
        if self._loop is None:  # already stopped
            return
        task = asyncio.create_task(self._reindex(rel))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _reindex(self, rel: str) -> None:
        path = self._vault_root / rel
        try:
            # `exists()` is the authority: a debounced delete and a debounced write
            # arrive through the same path, and only the disk knows which it was.
            if path.is_file():
                await self._indexer.reindex_file(path)
            else:
                await self._indexer.remove_file(rel)
        except (OSError, PathEscapeError, ToolError):
            log.exception("Re-index failed for %s", rel)
