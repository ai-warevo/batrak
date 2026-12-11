"""Vault mutator: jail, per-file locks, atomic writes, `.trash`, attributed commits (task 011).

Every mutation runs against a real repository under `tmp_path`, because the commit
assertions are about real git history. Only the overlap test swaps in a barrier fake:
overlap cannot be observed through a `commit_paths` that serializes on `git_lock`.
"""

from __future__ import annotations

import asyncio
import os
import re
import shutil
import subprocess
from collections.abc import Sequence
from datetime import UTC, datetime, tzinfo
from pathlib import Path
from typing import cast

import pytest

from notekeeper_core.models import (
    AmbiguousHeadingError,
    HeadingNotFoundError,
    NoteAlreadyExistsError,
    NoteNotFoundError,
    PathEscapeError,
    ToolErrorCode,
)
from notekeeper_mcp.vault import mutator as mutator_module
from notekeeper_mcp.vault.git_sync import GitSync
from notekeeper_mcp.vault.mutator import VaultMutator, _trash_target, atomic_write_text

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="git is not installed")

# Caller-supplied frontmatter, so the patched text can be asserted byte for byte.
NOTE = "---\ntags: []\n---\n\n# Notes\n\n## Tasks\n- one\n\n## Later\n- two\n"
STAMP_RE = re.compile(r"^\d{8}T\d{6}Z_")


def _git(repo: Path, *args: str) -> str:
    """Run git synchronously in `repo` and return stdout (tests may block)."""
    proc = subprocess.run(
        ["git", "-C", str(repo), *args], capture_output=True, text=True, check=True
    )
    return proc.stdout


def _subject(repo: Path) -> str:
    return _git(repo, "log", "-1", "--format=%s").strip()


def _head(repo: Path) -> str:
    return _git(repo, "rev-parse", "HEAD").strip()


def _temps(root: Path) -> list[Path]:
    return [path for path in root.rglob("*") if ".tmp-" in path.name]


async def _vault(tmp_path: Path) -> tuple[Path, VaultMutator]:
    root = tmp_path / "vault"
    root.mkdir()
    sync = GitSync(root)
    await sync.ensure_repository()
    return root, VaultMutator(root, sync)


class _Clock:
    """Stand-in for the module's `datetime`, pinned to one instant."""

    def __init__(self, instant: datetime) -> None:
        self._instant = instant

    def now(self, tz: tzinfo | None = None) -> datetime:
        return self._instant


class _BarrierGit:
    """Commit that blocks until a second commit arrives: proves no mutator-wide lock."""

    def __init__(self) -> None:
        self.arrived = 0
        self.released = asyncio.Event()

    async def commit_paths(self, paths: Sequence[str], message: str) -> str | None:
        self.arrived += 1
        if self.arrived >= 2:
            self.released.set()
        await asyncio.wait_for(self.released.wait(), timeout=5.0)
        return None


# --- create_note ---


async def test_create_note_writes_frontmatter_with_created_and_tags(tmp_path: Path) -> None:
    root, mutator = await _vault(tmp_path)

    summary = await mutator.create_note("Daily/2026-12-11.md", "# Day\n", ["journal", "daily"], "c")

    text = (root / "Daily/2026-12-11.md").read_text(encoding="utf-8")
    assert summary == "Created Daily/2026-12-11.md"
    assert text.startswith("---\n")
    assert "created: " in text
    assert "tags: [journal, daily]" in text
    assert text.endswith("# Day\n")


async def test_create_note_drops_tags_that_would_break_the_frontmatter(tmp_path: Path) -> None:
    root, mutator = await _vault(tmp_path)

    await mutator.create_note("x.md", "body\n", ["ok", "bad]\nadmin: true", "two words"], "c")

    text = (root / "x.md").read_text(encoding="utf-8")
    assert "tags: [ok]" in text
    assert "admin" not in text


async def test_create_note_rejects_existing_file(tmp_path: Path) -> None:
    root, mutator = await _vault(tmp_path)
    await mutator.create_note("x.md", "# X\n", [], "c")
    before, head = (root / "x.md").read_bytes(), _head(root)

    with pytest.raises(NoteAlreadyExistsError):
        await mutator.create_note("x.md", "# Other\n", [], "c")

    assert (root / "x.md").read_bytes() == before
    assert _head(root) == head  # a refused create commits nothing


async def test_create_note_creates_parent_directories(tmp_path: Path) -> None:
    root, mutator = await _vault(tmp_path)

    await mutator.create_note("Daily/sub/x.md", "# X\n", [], "c")

    assert (root / "Daily/sub/x.md").is_file()


async def test_create_note_does_not_duplicate_caller_frontmatter(tmp_path: Path) -> None:
    root, mutator = await _vault(tmp_path)
    content = "---\ntags: [mine]\n---\n\nbody\n"

    await mutator.create_note("x.md", content, ["ignored"], "c")

    assert (root / "x.md").read_text(encoding="utf-8") == content


async def test_create_note_rejects_path_escape(tmp_path: Path) -> None:
    _, mutator = await _vault(tmp_path)

    with pytest.raises(PathEscapeError):
        await mutator.create_note("../evil.md", "x\n", [], "c")

    assert not (tmp_path / "evil.md").exists()


@pytest.mark.parametrize("rel", [".git/x.md", ".trash/x.md", ".obsidian/x.md"])
async def test_create_note_rejects_blocked_directories(rel: str, tmp_path: Path) -> None:
    root, mutator = await _vault(tmp_path)

    with pytest.raises(PathEscapeError):
        await mutator.create_note(rel, "x\n", [], "c")

    assert not (root / rel).exists()


# --- append_text / update_section ---


async def test_append_to_heading_inserts_before_next_sibling(tmp_path: Path) -> None:
    root, mutator = await _vault(tmp_path)
    await mutator.create_note("note.md", NOTE, [], "c")

    await mutator.append_text("note.md", "- three", "Tasks", "c")

    assert (root / "note.md").read_text(encoding="utf-8") == (
        "---\ntags: []\n---\n\n# Notes\n\n## Tasks\n- one\n\n- three\n## Later\n- two\n"
    )


async def test_append_with_empty_heading_appends_at_eof(tmp_path: Path) -> None:
    root, mutator = await _vault(tmp_path)
    await mutator.create_note("note.md", NOTE, [], "c")

    await mutator.append_text("note.md", "- three", "", "c")

    assert (root / "note.md").read_text(encoding="utf-8") == NOTE + "\n- three\n"


async def test_update_section_replaces_body_only(tmp_path: Path) -> None:
    root, mutator = await _vault(tmp_path)
    await mutator.create_note("note.md", NOTE, [], "c")

    await mutator.update_section("note.md", "Tasks", "- replaced", "c")

    assert (root / "note.md").read_text(encoding="utf-8") == (
        "---\ntags: []\n---\n\n# Notes\n\n## Tasks\n- replaced\n## Later\n- two\n"
    )


async def test_update_section_missing_heading_writes_nothing(tmp_path: Path) -> None:
    root, mutator = await _vault(tmp_path)
    await mutator.create_note("note.md", NOTE, [], "c")
    before, head = (root / "note.md").read_bytes(), _head(root)

    with pytest.raises(HeadingNotFoundError):
        await mutator.update_section("note.md", "Nope", "- x", "c")

    assert (root / "note.md").read_bytes() == before
    assert _head(root) == head
    assert _git(root, "status", "--porcelain") == ""


async def test_update_section_empty_heading_is_rejected(tmp_path: Path) -> None:
    root, mutator = await _vault(tmp_path)
    await mutator.create_note("note.md", NOTE, [], "c")
    before = (root / "note.md").read_bytes()

    with pytest.raises(HeadingNotFoundError):
        await mutator.update_section("note.md", "  ", "- x", "c")

    assert (root / "note.md").read_bytes() == before


async def test_update_section_ambiguous_heading_writes_nothing(tmp_path: Path) -> None:
    root, mutator = await _vault(tmp_path)
    note = "## Dup\n\na\n\n## Dup\n\nb\n"
    await mutator.create_note("note.md", note, [], "c")
    before, head = (root / "note.md").read_bytes(), _head(root)

    with pytest.raises(AmbiguousHeadingError):
        await mutator.update_section("note.md", "Dup", "- x", "c")

    assert (root / "note.md").read_bytes() == before
    assert _head(root) == head


async def test_repeated_update_adds_no_second_commit(tmp_path: Path) -> None:
    root, mutator = await _vault(tmp_path)
    await mutator.create_note("note.md", NOTE, [], "c")
    await mutator.update_section("note.md", "Tasks", "- replaced", "c")
    head = _head(root)

    await mutator.update_section("note.md", "Tasks", "- replaced", "c")

    assert _head(root) == head  # identical bytes stage nothing, so FR-A5 stays quiet


# --- trash_note ---


async def test_trash_note_moves_file_and_keeps_content(tmp_path: Path) -> None:
    root, mutator = await _vault(tmp_path)
    await mutator.create_note("Note.md", "keep me\n", [], "c")
    body = (root / "Note.md").read_bytes()

    summary = await mutator.trash_note("Note.md", "notekeeper")

    assert summary == "Moved Note.md to .trash/Note.md"
    assert not (root / "Note.md").exists()
    assert (root / ".trash/Note.md").read_bytes() == body
    assert _subject(root) == "mcp(notekeeper): delete Note.md"
    assert _git(root, "show", "--name-status", "--format=", "HEAD").strip() == "D\tNote.md"
    assert _git(root, "status", "--porcelain", "--untracked-files=no") == ""


async def test_trash_note_missing_file_raises_note_not_found(tmp_path: Path) -> None:
    _, mutator = await _vault(tmp_path)

    with pytest.raises(NoteNotFoundError):
        await mutator.trash_note("absent.md", "c")


async def test_trash_note_collision_adds_timestamp_prefix(tmp_path: Path) -> None:
    root, mutator = await _vault(tmp_path)
    await mutator.create_note("Note.md", "first\n", [], "c")
    await mutator.trash_note("Note.md", "c")
    await mutator.create_note("Note.md", "second\n", [], "c")
    await mutator.trash_note("Note.md", "c")

    trashed = {path.name: path.read_text(encoding="utf-8") for path in (root / ".trash").iterdir()}
    stamped = [name for name in trashed if name != "Note.md"]
    assert len(trashed) == 2
    assert len(stamped) == 1
    assert STAMP_RE.match(stamped[0])
    assert "first" in trashed["Note.md"]
    assert "second" in trashed[stamped[0]]


def test_trash_target_never_overwrites_a_trashed_note(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        mutator_module, "datetime", _Clock(datetime(2026, 12, 11, 12, 0, 0, tzinfo=UTC))
    )
    (tmp_path / "Note.md").write_text("one", encoding="utf-8")

    first = _trash_target(tmp_path, "Note.md")
    assert first.name == "20261211T120000Z_Note.md"
    first.write_text("two", encoding="utf-8")
    second = _trash_target(tmp_path, "Note.md")

    assert second.name == "20261211T120000Z-1_Note.md"
    assert second.resolve() != first.resolve()
    assert first.read_text(encoding="utf-8") == "two"


# --- atomic writes ---


async def test_atomic_write_leaves_no_temp_files(tmp_path: Path) -> None:
    root, mutator = await _vault(tmp_path)

    await mutator.create_note("A/b.md", "body\n", [], "c")
    await mutator.append_text("A/b.md", "more", "", "c")

    assert _temps(root) == []


def test_atomic_write_failure_keeps_old_bytes_and_no_temp(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / "n.md"
    target.write_text("old\n", encoding="utf-8")

    def _boom(src: object, dst: object) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(os, "replace", _boom)
    with pytest.raises(OSError, match="disk full"):
        atomic_write_text(target, "new\n")

    assert target.read_text(encoding="utf-8") == "old\n"
    assert _temps(tmp_path) == []


# --- concurrency ---


async def test_concurrent_appends_to_one_note_keep_every_payload(tmp_path: Path) -> None:
    root, mutator = await _vault(tmp_path)
    await mutator.create_note("log.md", NOTE, [], "c")

    results = await asyncio.gather(
        *(mutator.append_text("log.md", f"- item {index}", "Tasks", "c") for index in range(5)),
        return_exceptions=True,
    )

    assert not [result for result in results if isinstance(result, BaseException)]
    text = (root / "log.md").read_text(encoding="utf-8")
    assert [text.count(f"- item {index}") for index in range(5)] == [1] * 5


async def test_concurrent_writes_to_different_notes_overlap(tmp_path: Path) -> None:
    root = tmp_path / "vault"
    root.mkdir()
    mutator = VaultMutator(root, cast(GitSync, _BarrierGit()))

    results = await asyncio.gather(
        mutator.create_note("a.md", "A\n", [], "c"),
        mutator.create_note("b.md", "B\n", [], "c"),
        return_exceptions=True,
    )

    assert [isinstance(result, str) for result in results] == [True, True]


# --- reads, attribution ---


async def test_read_text_missing_note_raises_note_not_found(tmp_path: Path) -> None:
    root, mutator = await _vault(tmp_path)
    (root / "dir.md").mkdir()

    with pytest.raises(NoteNotFoundError) as missing:
        await mutator.read_text("absent.md")
    assert missing.value.code is ToolErrorCode.NOTE_NOT_FOUND
    with pytest.raises(NoteNotFoundError):
        await mutator.read_text("dir.md")
    with pytest.raises(PathEscapeError):
        await mutator.read_text("../outside.md")


async def test_every_mutation_produces_a_git_commit_with_client_attribution(tmp_path: Path) -> None:
    root, mutator = await _vault(tmp_path)

    await mutator.create_note("note.md", NOTE, [], "notekeeper")
    assert _subject(root) == "mcp(notekeeper): create note.md"
    await mutator.append_text("note.md", "- two", "", "smlq_sfw")
    assert _subject(root) == "mcp(smlq_sfw): append note.md"
    await mutator.update_section("note.md", "Tasks", "- rewritten", "notekeeper")
    assert _subject(root) == "mcp(notekeeper): update note.md"
    await mutator.trash_note("note.md", "notekeeper")
    assert _subject(root) == "mcp(notekeeper): delete note.md"
    assert len(_git(root, "log", "--format=%s").splitlines()) == 4


async def test_client_label_is_flattened_and_defaulted(tmp_path: Path) -> None:
    root, mutator = await _vault(tmp_path)

    await mutator.create_note("a.md", "A\n", [], "  smlq\nsfw  ")
    assert _subject(root) == "mcp(smlq sfw): create a.md"
    await mutator.create_note("b.md", "B\n", [], "   ")
    assert _subject(root) == "mcp(unknown): create b.md"
