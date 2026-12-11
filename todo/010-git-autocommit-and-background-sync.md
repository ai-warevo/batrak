# 010 — `notekeeper_mcp`: local Git auto-commit + background remote sync worker

## Goal & Phase Reference
**Phase 2** (`docs/ROADMAP.md` — *Phase 2*, bullet 5 second half + bullet 6), implementing **FR-A5** and `AGENTS.md §3` *"Per-File & Global Git Locking"*.
Single outcome: every mutation lands as a local commit attributed to the calling client, and remote `pull --rebase` / `push` happens only in a serialized background task.

## Dependencies
`006-mcp-settings-compose-and-schema.md` (needs `vault_git_sync_interval_sec` from `Settings`; remote name, branch and author stay module constants)

## Files to Create / Modify
* Create: `src/notekeeper_mcp/vault/git_sync.py` (≤ 240 lines)
* Create: `tests/mcp/test_010_git_sync.py`

## Step-by-Step Implementation Guide (Junior-Friendly)

### 1. Public API
```python
@dataclass(frozen=True)
class SyncOutcome:
    status: Literal["skipped", "clean", "pushed", "conflict", "error"]
    detail: str = ""


class GitSync:
    def __init__(
        self,
        vault_root: Path,
        *,
        interval_sec: int = 300,
        remote_name: str = "origin",
        branch: str = "main",
        author_name: str = "notekeeper-mcp",
        author_email: str = "notekeeper@localhost",
    ) -> None: ...

    @property
    def lock(self) -> asyncio.Lock: ...                     # THE global git_lock
    async def ensure_repository(self) -> None: ...
    async def commit_paths(self, paths: Sequence[str], message: str) -> str | None: ...
    async def has_remote(self) -> bool: ...
    async def sync_once(self) -> SyncOutcome: ...
    async def run_forever(self, stop: asyncio.Event) -> None: ...
```

### 2. Every git call goes through one helper, under one lock
```python
async def _run(self, *args: str, timeout: float = 30.0) -> tuple[int, str, str]:
    proc = await asyncio.create_subprocess_exec(
        "git", "-C", str(self._root), *args,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
    )
    try:
        out, err = await asyncio.wait_for(proc.communicate(), timeout)
    except TimeoutError:
        proc.kill()
        raise ToolError(f"git {' '.join(args)} timed out", code=ToolErrorCode.UNEXPECTED)
    return proc.returncode or 0, out.decode("utf-8", "replace"), err.decode("utf-8", "replace")
```
Then **every** mutating command runs as `async with self._lock:` — the point of `git_lock` is to stop two coroutines racing on `.git/index.lock`. `GitSync` owns all git invocations, so its internal `asyncio.Lock` *is* the global lock; expose it via the `lock` property so tests can assert serialisation.

Do **not** use `subprocess.run` (blocks the event loop) and do **not** use `git add .` / commit-everything (it would sweep in unrelated files and break attribution). Always pass explicit pathspecs.

### 3. `ensure_repository`
`git rev-parse --is-inside-work-tree` → if non-zero, run `git init -q -b main`. Required for tests and for a first-run vault; without it every commit fails.

### 4. Identity flags — required, not optional
Prefix mutating commands with `-c user.name=<author_name> -c user.email=<author_email>`. A container with no `~/.gitconfig` otherwise fails with *"Please tell me who you are"*, and committing as `root@hostname` loses attribution.

### 5. `commit_paths` (the only synchronous-in-handler git call)
```python
async def commit_paths(self, paths: Sequence[str], message: str) -> str | None:
    async with self._lock:
        if paths:
            await self._run("-c", f"user.name={self._author_name}", "-c",
                            f"user.email={self._author_email}", "add", "-A", "--", *paths)
        code, _, _ = await self._run("diff", "--cached", "--quiet")
        if code == 0:
            return None                      # nothing staged → no empty commit
        await self._run("-c", ..., "commit", "-q", "-m", message)
        _, sha, _ = await self._run("rev-parse", "HEAD")
        return sha.strip()
```
* `git add -A -- <path>` stages modifications **and** deletions — needed by `trash_note` (task 011).
* `git diff --cached --quiet` exits 0 when nothing is staged; returning `None` instead of failing keeps tool calls idempotent.
* **`commit_paths` must never touch the network.** `AGENTS.md §3`: *"Never run network `git push` synchronously inside an MCP `call_tool` handler."* Commit only; push in `run_forever`.
* Message format is fixed by FR-A5: `mcp(<X-Client>): <action> <path>` (the caller builds it; `GitSync` just receives `message`).
* Empty `paths` → skip `add`, but still allow committing already-staged work.

### 6. `sync_once` + `run_forever` (network side)
```python
async def sync_once(self) -> SyncOutcome:
    if not await self.has_remote():
        return SyncOutcome("skipped", "no remote configured")
    async with self._lock:
        code, _, err = await self._run("pull", "--rebase", "--autostash",
                                       self._remote_name, self._branch, timeout=60.0)
        if code != 0:
            await self._run("rebase", "--abort")       # best effort, ignore its return code
            logger.error("git sync aborted after rebase conflict: %s", err.strip()[:200])
            return SyncOutcome("conflict", err.strip()[:200])
        _, ahead, _ = await self._run(
            "rev-list", "--count", f"{self._remote_name}/{self._branch}..HEAD")
        if int(ahead.strip() or "0") == 0:
            return SyncOutcome("clean")                # nothing local to publish
        code, _, err = await self._run("push", self._remote_name, self._branch, timeout=60.0)
        if code != 0:
            logger.error("git push failed: %s", err.strip()[:200])
            return SyncOutcome("error", err.strip()[:200])
        return SyncOutcome("pushed")
```
The `rev-list --count` guard is what makes `"clean"` reachable and keeps a pushless loop silent, instead of reporting `"pushed"` when the remote was already up to date.
* `git rebase --abort` is **mandatory** on conflict: `FR-A5` requires no conflict markers left in `.md` files, and an abandoned rebase would also wedge every later `git add` with `index.lock`/`MERGE_HEAD` state.
* `has_remote()` = `git remote get-url <name>` return code.
* `run_forever`:
  ```python
  async def run_forever(self, stop: asyncio.Event) -> None:
      if not await self.has_remote():
          logger.info("git remote sync disabled: no '%s' remote", self._remote_name)
          return
      while not stop.is_set():
          try:
              await asyncio.wait_for(stop.wait(), timeout=self._interval)
          except TimeoutError:
              pass
          if stop.is_set():
              return
          try:
              await self.sync_once()
          except Exception:
              logger.exception("git sync iteration failed")   # never kill the loop
  ```
  Sleep-then-work (the first iteration must not race the startup index reconciliation), and a bare `except Exception` so one failed push never kills the worker. `CancelledError` must propagate (it is a `BaseException`, so `except Exception` does not swallow it).
* Truncate every logged git stderr (`[:200]`) — `AGENTS.md §3` forbids leaking note contents into logs.

### 7. Forbidden
No `mcp`, no `aiogram`, no `langgraph`. `asyncio`, `logging`, `dataclasses`, `pathlib`, `typing` and `notekeeper_core.models.ToolError` only.

## Unit / Integration Tests to Write
`tests/mcp/test_010_git_sync.py` — real repos under `tmp_path` (git is a hard test dependency; `skipif` on missing `git`).

1. `test_ensure_repository_initializes_when_missing` — `/.git` exists afterwards; calling twice is safe.
2. `test_commit_paths_creates_commit_with_message` — assert subject equals what was passed.
3. `test_commit_paths_records_author_identity` — `git log -1 --format=%an <%ae>` equals the configured author.
4. `test_commit_paths_returns_none_when_nothing_changed` — no empty commit is created (`git rev-list --count HEAD` unchanged).
5. `test_commit_paths_stages_deletions` — delete a file, pass its path, assert the commit removes it (`git show --name-status` contains `D`).
6. `test_commit_paths_only_touches_given_paths` — modify `a.md` and `b.md`, commit only `a.md`; `b.md` stays unstaged (`git status --porcelain` lists `b.md`).
7. `test_concurrent_commits_are_serialized` — 10 concurrent `commit_paths` via `asyncio.gather` → 10 commits, zero failures, no `.git/index.lock` error text in any log. This is the `git_lock` acceptance criterion.
8. `test_sync_once_skips_without_remote` — status `"skipped"`.
9. `test_run_forever_returns_immediately_without_remote` — the task finishes without `stop` being set (the `VAULT_GIT_SYNC_INTERVAL_SEC`-disabled case from FR-A5).
10. `test_push_after_remote_commit` — clone workflow: local commit + `sync_once` → remote HEAD contains the sha (status `"pushed"`).
11. **`test_rebase_conflict_aborts_and_leaves_no_markers`** — the conflict recovery acceptance criterion:
    * `git init --bare remote.git` in `tmp_path`; clone it twice (`A`, `B`).
    * In `A`: write `note.md` = `"base\n"`, commit, push.
    * In `B`: `git pull`, then write `note.md` = `"B version\n"`, commit, **do not push**.
    * Back in `A`: write `note.md` = `"A version\n"`, commit, push.
    * Now `GitSync(B_root).sync_once()` → status `"conflict"`.
    * Assert: `"<<<<<<<" not in (B_root / "note.md").read_text()`, `not (B_root / ".git" / "rebase-apply").exists()` and `not (B_root / ".git" / "MERGE_HEAD").exists()` (rebase actually aborted), the ERROR was logged (use `caplog`), and B's own local commit is still reachable at HEAD.
12. `test_error_logged_on_push_failure` — remove the bare remote directory, then `sync_once` → status `"error"` and `caplog` has an ERROR record.
13. `test_commit_after_failed_sync_still_works` — after test 11's abort, `commit_paths` still succeeds (proves the repo is not wedged).
14. `test_log_output_is_truncated` — make git emit a long stderr; assert the logged detail is ≤ 200 chars.

## Definition of Done (Verification Commands)
```bash
uv run ruff check . && uv run ruff format --check .
uv run mypy src tests
uv run lint-imports
uv run pytest tests/mcp/test_010_git_sync.py -v
uv run pytest -m "not eval"
```
Manual sanity check: after tests 7 and 11, `git -C <repo> status` must report a clean working tree with no in-progress rebase.

## Result

**Status:** DONE — new `src/notekeeper_mcp/vault/` package (`__init__.py` + `git_sync.py`, 177 lines,
inside the ≤ 240 budget) and `tests/mcp/test_010_git_sync.py` (16 real-git tests). `SyncOutcome`,
`GitSync` (`lock`, `ensure_repository`, `commit_paths`, `has_remote`, `sync_once`, `run_forever`) all
live in `git_sync.py`; no `subprocess.run` and no `git add .` anywhere.

**Gate (all green):**
```
uv run ruff check . && uv run ruff format --check .   All checks passed! / 40 files already formatted
uv run mypy src tests                                Success: no issues found in 33 source files
uv run lint-imports                                  Contracts: 2 kept, 0 broken.
uv run pytest tests/mcp/test_010_git_sync.py -v      16 passed
uv run pytest -m "not eval"                          134 passed, 49 skipped   (no NK_TEST_DB_DSN)
```
Task 010 never touches Postgres, so the DB-gated suites were not re-run against a container.

**Decisions / deviations worth knowing:**
* **Pull failure is split into two outcomes, unlike the guide's snippet.** The guide returns
  `"conflict"` for *any* non-zero `pull`, which contradicts its own test 12 (remove the bare remote →
  expect `"error"`) and logs "aborted after rebase conflict" when nothing was rebased. `sync_once` now
  aborts only when `.git/rebase-merge` / `rebase-apply` exists; otherwise the failure is logged as
  `git pull failed:` and reported as `"error"`. Both paths are tested: `test_error_logged_on_remote_outage`
  (remote directory deleted) and `test_rejected_push_returns_error` (a `pre-receive` hook rejects the
  push, so `pull` succeeds, `rev-list --count` says 1 ahead, and the push branch fails).
* **Identity flags are applied to every command, not just mutating ones.** `_run` always passes
  `-c user.name=... -c user.email=...`; one place to get right instead of four duplicated prefixes.
  Covered by `test_commit_paths_records_author_identity`.
* `interval_sec` is clamped to `>= 1`: `0` would turn `run_forever` into a busy loop. The worker's
  sleep-then-work contract is tested (`test_run_forever_syncs_after_one_interval`): at 0.4 s the remote
  has not received the local commit, after one interval it has. Mutation check: dropping the
  `wait_for(stop.wait(), ...)` block makes that test fail; source restored byte-identically.
* The 10-way concurrency test uses `asyncio.gather(..., return_exceptions=True)` and asserts every
  result is a sha. Without it, a failing `gather` leaves 9 detached tasks and pytest-asyncio's loop
  teardown hangs instead of reporting a failure — a failing test must not wedge CI. Mutation check:
  removing `async with self._lock` yields 9 `ToolError: git commit failed` results and the test fails
  cleanly.
* Guide test 13 (`commit_after_failed_sync_still_works`) reuses the shared `_conflicted()` fixture rather
  than repeating the four-repo clone setup; test 11 additionally asserts B's local commit is still HEAD
  and that no conflict markers survive.
* Packaging fix outside the listed files: added `src/notekeeper_mcp/vault/__init__.py` (the subpackage
  cannot exist otherwise) and listed `notekeeper_mcp.vault` in `src/notekeeper_mcp/pyproject.toml`
  `[tool.setuptools] packages`, mirroring the 009 fix — verified `uv build --package notekeeper-mcp` now
  ships `notekeeper_mcp/vault/{__init__,git_sync}.py`.
* `run_forever` swallows per-cycle exceptions with `log.exception`; `CancelledError` propagates because
  it is a `BaseException`. All logged stderr is truncated to 200 chars
  (`test_log_output_is_truncated` asserts the detail is exactly 200 with a 400-char URL), so note
  contents or credentials in a remote URL never reach the logs.
