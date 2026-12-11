"""Local Git autocommit plus the serialized background remote sync (FR-A5).

`commit_paths` is the only git call a tool handler may make and never touches the
network; `run_forever` owns `pull --rebase`/`push`. Every command runs under `lock`,
the single global `git_lock` from `AGENTS.md` §3: two coroutines racing on
`.git/index.lock` is the failure mode this file exists to prevent.
"""

import asyncio
import logging
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from notekeeper_core.models import ToolError, ToolErrorCode
from notekeeper_mcp.observability import GIT_SYNC

log = logging.getLogger(__name__)

SyncStatus = Literal["skipped", "clean", "pushed", "conflict", "error"]


@dataclass(frozen=True)
class SyncOutcome:
    """Result of one `sync_once()`; `detail` is git stderr, truncated for logs."""

    status: SyncStatus
    detail: str = ""


class GitSync:
    """Owns every git invocation for one vault, so its lock *is* the global git lock."""

    def __init__(
        self,
        vault_root: Path,
        *,
        interval_sec: int = 300,
        remote_name: str = "origin",
        branch: str = "main",
        author_name: str = "notekeeper-mcp",
        author_email: str = "notekeeper@localhost",
    ) -> None:
        self._root = vault_root.resolve()
        self._interval = max(interval_sec, 1)  # 0 would busy-loop the worker
        self._remote_name = remote_name
        self._branch = branch
        self._author_name = author_name
        self._author_email = author_email
        self._lock = asyncio.Lock()

    @property
    def lock(self) -> asyncio.Lock:
        """THE global `git_lock`: hold it around any other git command you add."""
        return self._lock

    async def _run(self, *args: str, timeout_sec: float = 30.0) -> tuple[int, str, str]:
        """Run one git command under the vault root; returns (code, stdout, stderr).

        Identity flags are always passed: a container without `~/.gitconfig` otherwise
        fails every commit with "Please tell me who you are", and `root@host` loses
        the calling-client attribution FR-A5 asks for.
        """
        proc = await asyncio.create_subprocess_exec(
            "git",
            "-C",
            str(self._root),
            "-c",
            f"user.name={self._author_name}",
            "-c",
            f"user.email={self._author_email}",
            *args,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            out, err = await asyncio.wait_for(proc.communicate(), timeout_sec)
        except TimeoutError:
            proc.kill()
            await proc.wait()
            raise ToolError(
                f"git {' '.join(args)} timed out after {timeout_sec:g}s",
                code=ToolErrorCode.UNEXPECTED,
            ) from None
        return (
            proc.returncode or 0,
            out.decode("utf-8", "replace"),
            err.decode("utf-8", "replace"),
        )

    async def ensure_repository(self) -> None:
        """`git init` the vault when it is not a work tree yet; safe to call repeatedly."""
        async with self._lock:
            code, _, _ = await self._run("rev-parse", "--is-inside-work-tree")
            if code == 0:
                return
            code, _, err = await self._run("init", "-q", "-b", self._branch)
            if code != 0:
                raise ToolError(f"git init failed: {err.strip()[:200]}")

    async def _stageable(self, paths: Sequence[str]) -> list[str]:
        """Keep the pathspecs that match the index or the worktree.

        `git add -A -- <gone and never committed>` exits 128 ("did not match any
        files"). That is normal for `trash_note`: a note the user created outside the
        MCP was never committed, so there is no removal to record. Ignored files stay
        listed here, so `git add` still reports those instead of silently dropping one.
        """
        code, out, _ = await self._run("ls-files", "--cached", "--others", "--", *paths)
        if code != 0:
            return list(paths)  # let `git add` surface the real failure
        known = set(out.splitlines())
        return [path for path in paths if path in known]

    async def commit_paths(self, paths: Sequence[str], message: str) -> str | None:
        """Stage exactly `paths` (deletions included) and commit; `None` = nothing to do.

        `git add -A -- <path>` is what makes `trash_note` commits record the removal.
        Never commits everything: that would sweep unrelated files into one client's
        commit and break attribution.
        """
        async with self._lock:
            stageable = await self._stageable(paths) if paths else []
            if stageable:
                code, _, err = await self._run("add", "-A", "--", *stageable)
                if code != 0:
                    raise ToolError(f"git add failed: {err.strip()[:200]}")
            code, _, _ = await self._run("diff", "--cached", "--quiet")
            if code == 0:
                return None  # nothing staged → idempotent tool calls stay green
            code, _, err = await self._run("commit", "-q", "-m", message)
            if code != 0:
                raise ToolError(f"git commit failed: {err.strip()[:200]}")
            _, sha, _ = await self._run("rev-parse", "HEAD")
            return sha.strip()

    async def has_remote(self) -> bool:
        code, _, _ = await self._run("remote", "get-url", self._remote_name)
        return code == 0

    async def sync_once(self) -> SyncOutcome:
        """One `pull --rebase --autostash` + `push` cycle. Called only by `run_forever`."""
        if not await self.has_remote():
            return SyncOutcome("skipped", "no remote configured")
        async with self._lock:
            code, _, err = await self._run(
                "pull", "--rebase", "--autostash", self._remote_name, self._branch, timeout_sec=60.0
            )
            detail = err.strip()[:200]
            if code != 0:
                # A conflicted rebase wedges every later `git add` and leaves conflict
                # markers in `.md` files: abort it, then report the two cases apart so a
                # network outage is not logged as a note conflict.
                if self._rebase_in_progress():
                    await self._run("rebase", "--abort")  # best effort
                    log.error("git sync aborted conflicting rebase: %s", detail)
                    return SyncOutcome("conflict", detail)
                log.error("git pull failed: %s", detail)
                return SyncOutcome("error", detail)
            _, ahead, _ = await self._run(
                "rev-list", "--count", f"{self._remote_name}/{self._branch}..HEAD"
            )
            if int(ahead.strip() or "0") == 0:
                return SyncOutcome("clean")  # returncode 0 would say nothing to do
            code, _, err = await self._run(
                "push", self._remote_name, self._branch, timeout_sec=60.0
            )
            if code != 0:
                log.error("git push failed: %s", err.strip()[:200])
                return SyncOutcome("error", err.strip()[:200])
            return SyncOutcome("pushed")

    def _rebase_in_progress(self) -> bool:
        git_dir = self._root / ".git"  # a worktree's `.git` file simply reports False
        return (git_dir / "rebase-merge").exists() or (git_dir / "rebase-apply").exists()

    async def run_forever(self, stop: asyncio.Event) -> None:
        """Publish on an interval: sleep first, so startup reconciliation wins the race."""
        if not await self.has_remote():
            log.info("git remote sync disabled: no '%s' remote", self._remote_name)
            return
        while not stop.is_set():
            try:
                await asyncio.wait_for(stop.wait(), timeout=self._interval)
            except TimeoutError:
                pass
            if stop.is_set():
                return
            try:
                outcome = await self.sync_once()
                GIT_SYNC.labels(status=outcome.status).inc()
            except Exception:  # one failed cycle must never kill the worker
                GIT_SYNC.labels(status="error").inc()
                log.exception("git sync iteration failed")
