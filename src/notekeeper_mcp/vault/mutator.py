"""The only code path allowed to modify note files (`AGENTS.md` §3).

Each mutation is jail-checked, per-file locked, written through a sibling temp file +
`os.replace`, and committed locally while holding `GitSync.lock` (the global
`git_lock`). Nothing here touches the network: publishing belongs to `run_forever`.
"""

from __future__ import annotations

import asyncio
import os
import re
import shutil
from datetime import UTC, datetime
from pathlib import Path

from notekeeper_core.markdown_ast import has_frontmatter
from notekeeper_core.models import (
    HeadingNotFoundError,
    NoteAlreadyExistsError,
    NoteNotFoundError,
)
from notekeeper_core.path_jail import resolve_vault_path, to_vault_relative
from notekeeper_core.section_patcher import append_at_end, append_to_section, replace_section
from notekeeper_mcp.vault.git_sync import GitSync

TRASH_DIR = ".trash"
# A YAML flow-sequence item cannot carry these unquoted, and a newline would splice a
# caller-supplied `tags_csv` value into the frontmatter document itself.
_UNSAFE_TAG = re.compile(r"[\s\[\]{},]")


def atomic_write_text(target: Path, text: str) -> None:
    """Write `text` via a sibling temp file + `os.replace`: a crash keeps the old note."""
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(f".{target.name}.tmp-{os.getpid()}-{os.urandom(4).hex()}")
    try:
        with tmp.open("w", encoding="utf-8", newline="\n") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, target)  # atomic within one filesystem, hence the same directory
    except BaseException:
        tmp.unlink(missing_ok=True)  # our temp file, never a note §3 protects those
        raise


def _frontmatter(content: str, tags: list[str]) -> str:
    created = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    clean = [tag.strip() for tag in tags if tag.strip() and not _UNSAFE_TAG.search(tag)]
    return f"---\ncreated: {created}\ntags: [{', '.join(clean)}]\n---\n\n{content}"


def _trash_target(trash_dir: Path, name: str) -> Path:
    """`.trash/<name>`, timestamp-prefixed on collision, never overwriting a trashed note."""
    target = trash_dir / name
    if not target.exists():
        return target
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    candidate = trash_dir / f"{stamp}_{name}"
    index = 1
    while candidate.exists():
        candidate = trash_dir / f"{stamp}-{index}_{name}"
        index += 1
    return candidate


class VaultMutator:
    """Owns every note read/write for one vault: jail, per-file lock, commit."""

    def __init__(self, vault_root: Path, git: GitSync) -> None:
        self._root = vault_root.resolve()
        self._git = git
        self._locks: dict[str, asyncio.Lock] = {}
        # ponytail: lock map grows unbounded (one Lock per path ever touched);
        # upgrade = LRU-cap it if the vault ever exceeds ~50k notes.

    def _lock_for(self, rel: str) -> asyncio.Lock:
        lock = self._locks.get(rel)
        if lock is None:
            lock = self._locks[rel] = asyncio.Lock()
        return lock

    def _resolve(self, rel_path: str) -> tuple[Path, str]:
        abs_path = resolve_vault_path(self._root, rel_path, require_md=True)
        return abs_path, to_vault_relative(self._root, abs_path)

    async def read_text(self, rel_path: str) -> str:
        """Return the note's text; `NoteNotFoundError` for a missing file or a directory."""
        abs_path, rel = self._resolve(rel_path)
        return await self._read(abs_path, rel)

    async def create_note(self, rel_path: str, content: str, tags: list[str], client: str) -> str:
        """Create a note, adding frontmatter only when the caller supplied none."""
        abs_path, rel = self._resolve(rel_path)
        async with self._lock_for(rel):
            if abs_path.exists():
                raise NoteAlreadyExistsError(f"Note already exists: {rel}", path=rel)
            body = content if has_frontmatter(content) else _frontmatter(content, tags)
            atomic_write_text(abs_path, body)
            await self._commit(rel, "create", client)
        return f"Created {rel}"

    async def append_text(self, rel_path: str, content: str, heading: str, client: str) -> str:
        """Append under `heading`, or at EOF when `heading` is empty."""
        abs_path, rel = self._resolve(rel_path)
        async with self._lock_for(rel):
            text = await self._read(abs_path, rel)
            if heading.strip():
                new_text = append_to_section(text, heading, content, path=rel)
            else:
                new_text = append_at_end(text, content)
            atomic_write_text(abs_path, new_text)
            await self._commit(rel, "append", client)
        where = f" under '{heading}'" if heading.strip() else ""
        return f"Appended to {rel}{where}"

    async def update_section(
        self, rel_path: str, heading: str, new_content: str, client: str
    ) -> str:
        """Replace one section body; a missing or ambiguous heading writes nothing."""
        abs_path, rel = self._resolve(rel_path)
        if not heading.strip():
            raise HeadingNotFoundError("heading is required", path=rel)
        async with self._lock_for(rel):
            text = await self._read(abs_path, rel)
            new_text = replace_section(text, heading, new_content, path=rel)
            atomic_write_text(abs_path, new_text)
            await self._commit(rel, "update", client)
        return f"Updated section '{heading}' in {rel}"

    async def trash_note(self, rel_path: str, client: str) -> str:
        """Move a note into `.trash/` and commit the removal - never a hard delete."""
        abs_path, rel = self._resolve(rel_path)
        async with self._lock_for(rel):
            if not abs_path.is_file():
                raise NoteNotFoundError(f"Note not found: {rel}", path=rel)
            trash_dir = self._root / TRASH_DIR
            trash_dir.mkdir(parents=True, exist_ok=True)
            target = _trash_target(trash_dir, abs_path.name)
            shutil.move(str(abs_path), str(target))  # move, so another device still works
            await self._commit(rel, "delete", client)
        return f"Moved {rel} to {target.relative_to(self._root).as_posix()}"

    @staticmethod
    async def _read(abs_path: Path, rel: str) -> str:
        try:
            return await asyncio.to_thread(abs_path.read_text, encoding="utf-8")
        except (FileNotFoundError, IsADirectoryError):
            raise NoteNotFoundError(f"Note not found: {rel}", path=rel) from None

    async def _commit(self, rel: str, action: str, client: str) -> None:
        """`mcp(<client>): <action> <path>`, the FR-A5 attribution format."""
        label = " ".join(client.split())[:40] or "unknown"
        await self._git.commit_paths([rel], f"mcp({label}): {action} {rel}")
