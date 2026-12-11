"""Local Git autocommit + background remote sync (task 010).

Every test builds a real repository under `tmp_path`: the behaviour under test *is*
git's, so mocking `_run` would assert nothing. The module is skipped only when the
`git` binary itself is missing.
"""

import asyncio
import logging
import shutil
import subprocess
from pathlib import Path

import pytest

from notekeeper_mcp.vault.git_sync import GitSync

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="git is not installed")

MAX_DETAIL = 200


def _git(repo: Path, *args: str) -> str:
    """Run git synchronously in `repo` and return stdout (tests may block)."""
    proc = subprocess.run(
        ["git", "-C", str(repo), *args], capture_output=True, text=True, check=True
    )
    return proc.stdout


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _bare_remote(tmp_path: Path) -> Path:
    remote = tmp_path / "remote.git"
    subprocess.run(
        ["git", "init", "--bare", "-q", "-b", "main", str(remote)], check=True, capture_output=True
    )
    return remote


def _clone(remote: Path, dest: Path) -> Path:
    subprocess.run(["git", "clone", "-q", str(remote), str(dest)], check=True, capture_output=True)
    # The container may have no global config; commits must still work.
    _git(dest, "config", "user.name", "seed")
    _git(dest, "config", "user.email", "seed@localhost")
    return dest


def _commit_all(repo: Path, message: str, *, push: bool = False) -> None:
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", message)
    if push:
        _git(repo, "push", "-q", "origin", "main")


async def _vault(tmp_path: Path) -> tuple[Path, GitSync]:
    root = tmp_path / "vault"
    root.mkdir()
    sync = GitSync(root)
    await sync.ensure_repository()
    return root, sync


def _seed_remote(tmp_path: Path) -> tuple[Path, Path]:
    """Bare remote that already has a `main` branch, so the first `pull` can succeed."""
    remote = _bare_remote(tmp_path)
    seed = _clone(remote, tmp_path / "seed")
    _write(seed / "README.md", "seed\n")
    _commit_all(seed, "seed", push=True)
    return remote, seed


async def _conflicted(tmp_path: Path) -> tuple[Path, GitSync]:
    """Clone `b` whose local commit conflicts with a newer commit on the remote."""
    remote, seed = _seed_remote(tmp_path)
    _write(seed / "note.md", "base\n")
    _commit_all(seed, "base", push=True)
    b = _clone(remote, tmp_path / "b")
    _write(b / "note.md", "B version\n")
    _commit_all(b, "B version")
    _write(seed / "note.md", "A version\n")  # conflicting change, published first
    _commit_all(seed, "A version", push=True)
    return b, GitSync(b)


async def test_ensure_repository_initializes_when_missing(tmp_path: Path) -> None:
    root = tmp_path / "vault"
    root.mkdir()
    sync = GitSync(root)
    await sync.ensure_repository()
    assert (root / ".git").is_dir()
    await sync.ensure_repository()  # second call must be a no-op, not a re-init
    assert (root / ".git").is_dir()


async def test_commit_paths_creates_commit_with_message(tmp_path: Path) -> None:
    root, sync = await _vault(tmp_path)
    _write(root / "a.md", "# A\n")
    sha = await sync.commit_paths(["a.md"], "mcp(claude): create a.md")
    assert sha is not None
    assert len(sha) == 40
    assert _git(root, "log", "-1", "--format=%s").strip() == "mcp(claude): create a.md"


async def test_commit_paths_records_author_identity(tmp_path: Path) -> None:
    root, sync = await _vault(tmp_path)
    _write(root / "a.md", "# A\n")
    await sync.commit_paths(["a.md"], "mcp(claude): create a.md")
    assert (
        _git(root, "log", "-1", "--format=%an <%ae>").strip()
        == "notekeeper-mcp <notekeeper@localhost>"
    )


async def test_commit_paths_returns_none_when_nothing_changed(tmp_path: Path) -> None:
    root, sync = await _vault(tmp_path)
    _write(root / "a.md", "# A\n")
    await sync.commit_paths(["a.md"], "mcp(claude): create a.md")
    before = _git(root, "rev-list", "--count", "HEAD").strip()
    assert await sync.commit_paths(["a.md"], "mcp(claude): touch a.md") is None
    assert await sync.commit_paths([], "mcp(claude): no-op") is None
    assert _git(root, "rev-list", "--count", "HEAD").strip() == before


async def test_commit_paths_stages_deletions(tmp_path: Path) -> None:
    root, sync = await _vault(tmp_path)
    _write(root / "a.md", "# A\n")
    await sync.commit_paths(["a.md"], "mcp(claude): create a.md")
    (root / "a.md").unlink()
    sha = await sync.commit_paths(["a.md"], "mcp(claude): trash a.md")
    assert sha is not None
    assert "D\ta.md" in _git(root, "show", "--name-status", "--format=", sha)


async def test_commit_paths_tolerates_a_gone_untracked_path(tmp_path: Path) -> None:
    """A note created outside the MCP was never committed: trashing it is a no-op commit.

    `git add -A -- Gone.md` alone exits 128 ("did not match any files"), which used to
    fail `trash_note` after the file had already moved into `.trash/`.
    """
    root, sync = await _vault(tmp_path)
    _write(root / "a.md", "# A\n")
    await sync.commit_paths(["a.md"], "mcp(claude): create a.md")
    before = _git(root, "rev-list", "--count", "HEAD").strip()

    assert await sync.commit_paths(["Gone.md"], "mcp(claude): delete Gone.md") is None
    assert _git(root, "rev-list", "--count", "HEAD").strip() == before


async def test_commit_paths_only_touches_given_paths(tmp_path: Path) -> None:
    root, sync = await _vault(tmp_path)
    _write(root / "a.md", "# A\n")
    _write(root / "b.md", "# B\n")
    await sync.commit_paths(["a.md", "b.md"], "mcp(claude): create two notes")
    _write(root / "a.md", "# A2\n")
    _write(root / "b.md", "# B2\n")
    await sync.commit_paths(["a.md"], "mcp(claude): update a.md")
    status = _git(root, "status", "--porcelain")
    assert "b.md" in status
    assert "a.md" not in status


async def test_concurrent_commits_are_serialized(tmp_path: Path) -> None:
    root, sync = await _vault(tmp_path)
    for i in range(10):
        _write(root / f"n{i}.md", f"# {i}\n")
    shas = await asyncio.gather(
        *(sync.commit_paths([f"n{i}.md"], f"mcp(claude): add n{i}") for i in range(10)),
        return_exceptions=True,
    )
    assert all(isinstance(sha, str) for sha in shas)  # zero failures
    assert _git(root, "rev-list", "--count", "HEAD").strip() == "10"
    assert _git(root, "status", "--porcelain") == ""
    assert not (root / ".git" / "index.lock").exists()


async def test_sync_once_skips_without_remote(tmp_path: Path) -> None:
    _, sync = await _vault(tmp_path)
    outcome = await sync.sync_once()
    assert outcome.status == "skipped"
    assert outcome.detail


async def test_run_forever_returns_immediately_without_remote(tmp_path: Path) -> None:
    _, sync = await _vault(tmp_path)
    stop = asyncio.Event()  # never set: the worker must exit on its own
    await asyncio.wait_for(sync.run_forever(stop), timeout=2.0)


async def test_run_forever_syncs_after_one_interval(tmp_path: Path) -> None:
    remote, _ = _seed_remote(tmp_path)
    root = _clone(remote, tmp_path / "vault")
    sync = GitSync(root, interval_sec=1)
    _write(root / "a.md", "# A\n")
    await sync.commit_paths(["a.md"], "mcp(claude): create a.md")
    local = _git(root, "rev-parse", "HEAD").strip()
    stop = asyncio.Event()
    worker = asyncio.create_task(sync.run_forever(stop))
    await asyncio.sleep(0.4)  # sleep-then-work: startup reconciliation must win the race
    assert _git(remote, "rev-parse", "main").strip() != local
    await asyncio.sleep(1.0)
    stop.set()
    await asyncio.wait_for(worker, timeout=2.0)
    assert _git(remote, "rev-parse", "main").strip() == local


async def test_push_after_remote_commit(tmp_path: Path) -> None:
    remote, _ = _seed_remote(tmp_path)
    root = _clone(remote, tmp_path / "vault")
    sync = GitSync(root)
    _write(root / "a.md", "# A\n")
    await sync.commit_paths(["a.md"], "mcp(claude): create a.md")
    outcome = await sync.sync_once()
    assert outcome.status == "pushed"
    assert _git(remote, "rev-parse", "main").strip() == _git(root, "rev-parse", "HEAD").strip()
    assert (await sync.sync_once()).status == "clean"  # second cycle posts nothing


async def test_rebase_conflict_aborts_and_leaves_no_markers(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    b, sync = await _conflicted(tmp_path)
    caplog.set_level(logging.ERROR)
    outcome = await sync.sync_once()
    assert outcome.status == "conflict"
    assert outcome.detail
    assert "<<<<<<<" not in (b / "note.md").read_text(encoding="utf-8")
    assert (b / "note.md").read_text(encoding="utf-8") == "B version\n"
    assert not (b / ".git" / "rebase-merge").exists()
    assert not (b / ".git" / "rebase-apply").exists()
    assert not (b / ".git" / "MERGE_HEAD").exists()
    assert any(record.levelno == logging.ERROR for record in caplog.records)
    assert _git(b, "log", "-1", "--format=%s").strip() == "B version"


async def test_error_logged_on_remote_outage(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    remote, _ = _seed_remote(tmp_path)
    root = _clone(remote, tmp_path / "vault")
    sync = GitSync(root)
    shutil.rmtree(remote)
    caplog.set_level(logging.ERROR)
    outcome = await sync.sync_once()
    # The outage surfaces at the pull; nothing was rebased, so it is not a conflict.
    assert outcome.status == "error"
    assert any(record.levelno == logging.ERROR for record in caplog.records)


async def test_rejected_push_returns_error(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    remote, _ = _seed_remote(tmp_path)
    root = _clone(remote, tmp_path / "vault")
    hook = remote / "hooks" / "pre-receive"
    hook.write_text("#!/bin/sh\necho 'rejected: policy' >&2\nexit 1\n", encoding="utf-8")
    hook.chmod(0o755)
    sync = GitSync(root)
    _write(root / "a.md", "# A\n")
    await sync.commit_paths(["a.md"], "mcp(claude): create a.md")
    caplog.set_level(logging.ERROR)
    outcome = await sync.sync_once()
    assert outcome.status == "error"
    assert "rejected" in outcome.detail
    assert any(record.levelno == logging.ERROR for record in caplog.records)


async def test_commit_after_failed_sync_still_works(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    b, sync = await _conflicted(tmp_path)
    caplog.set_level(logging.ERROR)
    assert (await sync.sync_once()).status == "conflict"
    _write(b / "after.md", "# After\n")
    sha = await sync.commit_paths(["after.md"], "mcp(claude): create after.md")
    assert sha is not None
    assert _git(b, "status", "--porcelain") == ""


async def test_log_output_is_truncated(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    root, sync = await _vault(tmp_path)
    long_url = "file:///nonexistent/" + "x" * 400
    _git(root, "remote", "add", "origin", long_url)
    caplog.set_level(logging.ERROR)
    outcome = await sync.sync_once()
    assert outcome.status == "error"
    assert len(outcome.detail) == MAX_DETAIL  # 400+ chars of stderr, cut to the limit
    errors = [record for record in caplog.records if record.levelno == logging.ERROR]
    assert errors
    assert all(outcome.detail in record.getMessage() for record in errors)


async def test_git_ssh_command_reaches_the_subprocess(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The vault remote is an SSH URL and the deploy key travels in `GIT_SSH_COMMAND`.

    `_run` passes no `env=`, so the variable is inherited as-is. Verified without a
    network: a fake `ssh` prints a marker and fails, and the marker must come back in
    git's stderr — the same path a real "Permission denied (publickey)" takes.
    """
    root, sync = await _vault(tmp_path)
    _git(root, "remote", "add", "origin", "git@git.example:owner/vault.git")
    marker = tmp_path / "fake_ssh"
    marker.write_text("#!/bin/sh\necho SSHCMD-RAN >&2\nexit 42\n", encoding="utf-8")
    marker.chmod(0o755)
    monkeypatch.setenv("GIT_SSH_COMMAND", f"{marker} -i /vault-ssh/id_ed25519")
    outcome = await sync.sync_once()
    assert outcome.status == "error"
    assert "SSHCMD-RAN" in outcome.detail
