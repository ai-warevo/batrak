# 009 — `notekeeper_mcp`: startup reconciliation + debounced `watchdog` indexer

## Goal & Phase Reference
**Phase 2** (`docs/ROADMAP.md` — *Phase 2*, bullet 4: "`watchdog` filesystem observer with debouncing + startup full-vault reconciliation scan"), implementing **FR-A1** and Flow A of `docs/ARCHITECTURE.md` §6.
Single outcome: `VaultIndexer` (pure async, testable) + `WatcherService` (thread bridge), so disk changes reach Postgres without re-embedding unchanged chunks.

## Dependencies
`004-core-markdown-chunker.md`, `006-mcp-settings-compose-and-schema.md`, `007-embedding-client-and-incremental-sync.md`

## Files to Create / Modify
* Create: `src/notekeeper_mcp/indexer/watcher.py` (≤ 260 lines)
* Create: `tests/mcp/test_009_indexer.py`

## Step-by-Step Implementation Guide (Junior-Friendly)

### 1. Public API
```python
EXCLUDED_DIR_NAMES: frozenset[str] = frozenset({".git", ".obsidian", ".trash"})
DEBOUNCE_SEC: float = 0.3


def iter_vault_files(vault_root: Path) -> Iterator[Path]:
    """Yield every *.md under vault_root, skipping EXCLUDED_DIR_NAMES subtrees."""


@dataclass(frozen=True)
class ScanReport:
    scanned: int
    reindexed: int
    unchanged: int
    purged: int


class VaultIndexer:
    def __init__(self, pool: asyncpg.Pool, embedder: EmbeddingClient, vault_root: Path) -> None: ...
    async def reindex_file(self, abs_path: Path) -> bool: ...
    async def remove_file(self, rel_path: str) -> None: ...
    async def reconcile_startup(self) -> ScanReport: ...


class WatcherService:
    def __init__(self, vault_root: Path, indexer: VaultIndexer) -> None: ...
    def start(self) -> None: ...
    async def stop(self) -> None: ...
```

### 2. Walk rules (`iter_vault_files`)
Use `Path.rglob("*.md")` and prune excluded directories manually:
```python
for path in vault_root.rglob("*.md"):
    if not path.is_file():
        continue
    rel = path.relative_to(vault_root)
    if EXCLUDED_DIR_NAMES & set(rel.parts[:-1]):   # any ancestor dir is excluded
        continue
    yield path
```
**Do not rely on `rglob` alone** — without the parts check, `.trash/2026_note.md` and `.obsidian/*.md` get indexed. `.trash` in particular **must never be indexed**: `delete_note` moves files there (`AGENTS.md §3`), and indexing trash re-introduces deleted notes into search results.

### 3. `reindex_file` — follow Flow A / DATABASE.md §3 step by step
1. `rel = to_vault_relative(self._vault_root, abs_path)` (core helper from task 003).
2. Read bytes; `sha = file_sha256(data)` (task 006 helper).
3. **`if await get_file_sha256(pool, rel) == sha: return False`** — the single most important line in this task. Skipping here is what makes the Phase-2 acceptance criterion "only changed chunks re-embedded" true.
4. Decode with `data.decode("utf-8", errors="replace")`. Never let one corrupt file kill the whole scan; log a `WARNING` with the path only (never contents — `AGENTS.md §3` secret hygiene).
5. `chunks = chunk_markdown(rel, text)`.
6. `to_embed = await select_chunks_to_embed(pool, rel, chunks)`.
7. `vecs = await embedder.embed_documents([c.content for c in to_embed])`.
8. `await upsert_file_chunks(pool, rel, sha, mtime_ns, total_chunk_count=len(chunks), chunks=to_embed, embeddings=vecs)`.
   **`total_chunk_count` is `len(chunks)`, never `len(to_embed)`** — see the trap documented in task 007.
9. `return True`.
On `ToolError` from the embedding server, log an `ERROR` with the path and re-raise — the caller decides whether to abort the scan.

`mtime_ns`: `abs_path.stat().st_mtime_ns`, guarded against a file vanishing mid-scan (`FileNotFoundError` → return `False`).

### 4. `reconcile_startup`
```python
on_disk: dict[str, str] = {}          # rel_path -> sha256
for path in iter_vault_files(root):
    on_disk[to_vault_relative(root, path)] = file_sha256(path.read_bytes())
```
Then: purge every indexed file missing from `on_disk` via `purge_missing_files`, and `reindex_file` for each path whose sha differs from `list_indexed_files()`. Count into `ScanReport`.
Wrap each file in `try/except ToolError` so one bad file does not abort the startup scan; keep going and log.

### 5. `WatcherService` — the thread-bridge trap
`watchdog` delivers events on its **own OS thread**. You cannot `await` there and you must not touch asyncio objects from it. The correct pattern:

```python
class _DebounceHandler(FileSystemEventHandler):
    def __init__(self, loop: asyncio.AbstractEventLoop, root: Path, fire: Callable[[str], None]) -> None:
        self._loop = loop
        self._root = root
        self._fire = fire

    def on_created(self, event: FileSystemEvent) -> None: self._handle(event)
    def on_modified(self, event: FileSystemEvent) -> None: self._handle(event)
    def on_moved(self, event: FileSystemEvent) -> None:    self._handle(event, moved=True)
    def on_deleted(self, event: FileSystemEvent) -> None:  self._handle(event, deleted=True)

    def _handle(self, event: FileSystemEvent, *, moved: bool = False, deleted: bool = False) -> None:
        if event.is_directory:
            return
        path = Path(str(event.src_path))
        if path.suffix.lower() != ".md":
            return
        try:
            rel = to_vault_relative(self._root, path)
        except PathEscapeError:
            return
        self._loop.call_soon_threadsafe(self._fire, rel)
```
* Capture the loop in `start()` via `asyncio.get_running_loop()` **before** creating the `Observer`.
* Debounce inside the loop thread with a `dict[str, asyncio.TimerHandle]`: on each fire-request for a path, `handle.cancel()` any pending timer, then `self._pending[rel] = self._loop.call_later(DEBOUNCE_SEC, self._task_for, rel)`. `_task_for` creates an `asyncio.create_task(...)` and clears the entry.
* 300 ms is required by `docs/ARCHITECTURE.md` §6 Flow A step 4. Git checkouts and Syncthing produce event bursts; without debouncing you re-index the same file a dozen times and hammer the embedding server.
* Maintain a single `set[asyncio.Task]` of in-flight re-index tasks, discarding finished ones via `task.add_done_callback(pending.discard)` — otherwise you leak tasks and mypy complains about an unused result.
* `stop()`: `observer.stop()`, `observer.join(timeout=2)`, cancel pending debounce timers and in-flight tasks, and `await asyncio.gather(*tasks, return_exceptions=True)`.
* Start with `Observer(schedule=ObservedScheduler?)` → concretely:
  ```python
  self._observer = Observer()
  self._observer.schedule(handler, str(self._root), recursive=True)
  self._observer.daemon = True
  self._observer.start()
  ```

### 6. Ordering guarantee at startup
Call `reconcile_startup()` **before** `WatcherService.start()`. If you start the observer first, its events fire against a half-populated index and you double-embed. Document this in the docstring; task 012 wires the real order.

### 7. Imports
Allowed: `watchdog.events`, `watchdog.observers`, `asyncio`, `pathlib`, `asyncpg`, plus `notekeeper_core.*` and this package's own `storage`/`config` modules. **Forbidden:** `mcp`, `aiogram`, `langgraph`, `httpx` (HTTP belongs in `embedder.py`).

## Unit / Integration Tests to Write
`tests/mcp/test_009_indexer.py`. Use `tmp_path` as the vault. Mock the embedder with a fake class returning `[[0.1]*768 for _ in texts]` and counting calls (this is the cleanest way to prove "only changed chunks re-embedded"). DB-gate the Postgres-backed tests with the `NK_TEST_DB_DSN` pattern from task 006; `iter_vault_files` tests need no DB.

1. `test_iter_vault_files_skips_git_obsidian_and_trash` — create `a.md`, `.git/x.md`, `.obsidian/y.md`, `.trash/z.md`; only `a.md` is yielded.
2. `test_iter_vault_files_only_md_and_files` — add `note.txt` and a directory named `dir.md/`; neither is yielded.
3. `test_iter_vault_files_finds_nested_unicode_paths` — `Проекты/Заметка.md` is yielded.
4. `test_reindex_file_embeds_only_new_file_chunks` — first pass calls the fake embedder exactly once with the right count; second pass on unchanged content calls it **zero** times and returns `False`.
5. `test_reindex_file_reembeds_only_modified_chunk` — 3-section note; edit section 2 → exactly one chunk embedded, `chunk_count == 3` in the DB.
6. `test_reindex_file_survives_invalid_utf8` — write bytes `b"\xff\xfe# T\nbody"`; no exception, a row exists.
7. `test_reindex_file_handles_vanished_file` — delete the file between listing and reading → returns `False`, no row corruption.
8. `test_reconcile_startup_indexes_whole_vault` — 3 files → `ScanReport.scanned == 3`, `reindexed == 3`, `unchanged == 0`.
9. `test_reconcile_startup_second_pass_is_noop` — second run → `unchanged == 3`, `reindexed == 0`, embedder never called.
10. `test_reconcile_startup_purges_deleted_files` — delete a file, re-run → `purged == 1` and its chunk rows are gone.
11. `test_reconcile_continues_after_embedding_failure` — fake embedder raises `ToolError` for one path → other files still indexed.
12. `test_watcher_debounces_burst_into_single_reindex` — start `WatcherService`, write the same file 5 times in quick succession, `await asyncio.sleep(1.0)` → the fake indexer ran once.
13. `test_watcher_picks_up_external_modification` — modify a file from the test (not via the indexer), wait > debounce, assert the new content is queryable in `note_chunks`.
14. `test_watcher_ignores_non_md_and_excluded_dirs` — touch `x.txt` and `.trash/y.md`; no reindex calls.
15. `test_watcher_stop_is_clean` — `start()` then `await stop()`; assert the observer thread is no longer alive and no task is left pending.
16. `test_empty_markdown_file_yields_zero_chunks_but_no_crash` — file with only whitespace → `chunk_count == 0`, no chunk rows.

## Definition of Done (Verification Commands)
```bash
export NK_TEST_DB_DSN=postgresql://notekeeper:notekeeper_secret_change_me@127.0.0.1:5432/notekeeper
uv run ruff check . && uv run ruff format --check .
uv run mypy src tests
uv run lint-imports
uv run pytest tests/mcp/test_009_indexer.py -v
uv run pytest -m "not eval"
```
Phase-2 acceptance criterion to confirm by hand: after editing one section of one indexed note, the embedding server is called for **one** chunk only (observable via the fake-embedder call-count test #5).

## Result

**Status:** DONE — new `src/notekeeper_mcp/indexer/` package (`__init__.py` + `watcher.py`, 258 lines,
inside the ≤ 260 budget) and `tests/mcp/test_009_indexer.py` (17 tests: 3 pure + 14 DB-gated).
`iter_vault_files`, `ScanReport`, `VaultIndexer` (`reindex_file` / `remove_file` /
`reconcile_startup`) and `WatcherService` all live in `watcher.py`; no module split was needed.

**Gate (all green, live `pgvector/pgvector:pg17` on `127.0.0.1:5432`):**
```
uv run ruff check . && uv run ruff format --check .   All checks passed! / 37 files already formatted
uv run mypy src tests                                Success: no issues found in 30 source files
uv run lint-imports                                  Contracts: 2 kept, 0 broken.
NK_TEST_DB_DSN=... uv run pytest tests/mcp/test_009_indexer.py -v   17 passed
uv run pytest -m "not eval"                          118 passed, 49 skipped   (no NK_TEST_DB_DSN)
NK_TEST_DB_DSN=... uv run pytest -m "not eval"       167 passed
```

**Decisions / deviations worth knowing:**
* Debouncing is asserted on **`reindex_file` invocations**, not on embedder batches: a `_CountingIndexer`
  subclass counts calls. Mutation check: deleting the "cancel the pending timer" lines yields ~9 duplicate
  re-indexes but only one extra embedder call — the duplicates are skipped by the file-hash guard before
  the embedder is reached, so a batch count cannot see the bug. The test now fails on that mutation; the
  source was then restored byte-identically and re-ran green. Two more mutation checks: dropping the
  handler's exclusion check fails `test_watcher_ignores_non_md_and_excluded_dirs`, and dropping the
  `reindex_file` hash skip fails `test_reindex_file_embeds_only_new_file_chunks`.
* The watchdog handler shares `_is_excluded()` with `iter_vault_files`. The guide's handler has no
  exclusion check, so `delete_note`'s `.trash/y.md` (task 011) would have been indexed and resurrected in
  search results — exactly what §3/§2 forbids.
* Renames: `watchdog` reports a rename as a single `on_moved` event, so **both** `src_path` (→ delete) and
  `dest_path` (→ re-index) are emitted. Forwarding only `src_path` as sketched in the guide would drop a
  renamed note from the index until the next startup scan. Added `test_watcher_reindexes_renamed_note`
  (the 17th test, beyond the 16 listed).
* One re-index task decides reindex-vs-remove from `Path.is_file()` at fire time instead of from the event
  type: a 300 ms window can collapse a delete and a write for the same path, and only the disk knows which
  one won.
* `Path.read_bytes()` + `stat()` live in `_read_bytes_and_mtime` and are awaited via `asyncio.to_thread`
  (ruff `ASYNC240` rejects them inline); the startup scan reuses the helper, so a large vault never blocks
  the event loop.
* Packaging fix outside the listed files: `src/notekeeper_mcp/pyproject.toml` had
  `packages = ["notekeeper_mcp"]`, so `uv build` produced a wheel **without** `storage/` and would also
  have dropped the new `indexer/` — the artefact cannot import `notekeeper_mcp.storage`, which would break
  the task-019 image. The explicit list now names both subpackages; verified by listing the built wheel.
* Known ceiling, deliberately not fixed here: two fires for the same path more than `DEBOUNCE_SEC` apart
  (e.g. while a slow embedding request is in flight) can re-index that file twice concurrently. The later
  commit wins and the next event or startup scan heals it; a per-path lock belongs with the mutator locks
  in task 011, not in the indexer.
* `reconcile_startup` counts `reindexed += int(await reindex_file(...))`; a file that vanishes between the
  hash pass and its re-index lands in `scanned` only, so `reindexed + unchanged` need not equal `scanned`.
* Task 012 must call `reconcile_startup()` **before** `WatcherService.start()`: that ordering is what keeps
  the observer's first events from racing a half-populated index. It is documented in the module docstring.
