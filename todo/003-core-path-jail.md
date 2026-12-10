# 003 — `notekeeper_core`: path-jail confinement (`resolve_vault_path`)

## Goal & Phase Reference
**Phase 1** (`docs/ROADMAP.md` — *Phase 1*, `notekeeper_core` bullet 1: *"Path-jail validator (`resolve_vault_path`)"*).
Single outcome: every path a tool touches is proven to live inside `VAULT_ROOT` and never targets `.git`, `.obsidian`, or `.trash`.

## Dependencies
`002-core-models-and-errors.md` (for `PathEscapeError`)

## Files to Create / Modify
* Create: `src/notekeeper_core/path_jail.py` (target ≤ 120 lines)
* Create: `tests/core/test_003_path_jail.py`

## Step-by-Step Implementation Guide (Junior-Friendly)

### 1. Why two checks, not one
`AGENTS.md §3` requires `Path.resolve()` **and** `.is_relative_to(vault_root)`. Do not implement only the string check on the raw input — that misses symlinks and `..` sequences that normalise to something harmless-looking. Do not implement only `resolve()` + `is_relative_to` — that misses nothing, but you still need the explicit dot-dir blocklist and the `.md` suffix rule. Implement all of it.

### 2. `src/notekeeper_core/path_jail.py`
```python
"""Path confinement. Layer 0 — stdlib only."""

from __future__ import annotations

from pathlib import Path

from notekeeper_core.models import PathEscapeError

# AGENTS.md §3 — any path segment equal to one of these is refused outright.
BLOCKED_SEGMENTS: frozenset[str] = frozenset({".git", ".obsidian", ".trash"})

MD_SUFFIX = ".md"


def normalize_vault_root(raw: str | Path) -> Path:
    """Resolve the vault root itself and require it to be an existing directory."""
    root = Path(raw).expanduser().resolve()
    if not root.is_dir():
        raise PathEscapeError(f"Vault root is not a directory: {root}", path=str(root))
    return root


def _reject_raw(raw: str) -> None:
    if raw is None or not raw.strip():
        raise PathEscapeError("Path must not be empty.")


def resolve_vault_path(vault_root: Path, raw: str, *, require_md: bool = True) -> Path:
    """Resolve `raw` inside `vault_root`, refusing anything that escapes it.

    Raises PathEscapeError for: empty input, absolute paths, `..` traversal,
    symlink escapes, blocked dot-directories, and non-`.md` paths when
    `require_md` is True. Returns an absolute resolved Path.
    """
    _reject_raw(raw)
    root = normalize_vault_root(vault_root)

    # Windows-style separators are common from agents; normalise once.
    candidate = Path(raw.replace("\\", "/").strip())
    if candidate.is_absolute():
        raise PathEscapeError(f"Absolute paths are not allowed: {raw}", path=raw)

    for segment in candidate.parts:
        if segment in BLOCKED_SEGMENTS:
            raise PathEscapeError(
                f"Refusing path targeting blocked directory segment: {segment}", path=raw)
        if segment == "..":
            raise PathEscapeError(f"Path traversal is not allowed: {raw}", path=raw)

    if require_md and candidate.suffix.lower() != MD_SUFFIX:
        raise PathEscapeError(
            f"Path must end in {MD_SUFFIX}: {raw}", path=raw)

    # resolve() follows symlinks, so a link pointing outside the vault fails
    # the relative-to check below. It must NOT be strict: create_note passes
    # paths that do not exist yet.
    resolved = (root / candidate).resolve()
    if not resolved.is_relative_to(root):
        raise PathEscapeError(f"Resolved path escapes the vault root: {raw}", path=raw)
    return resolved


def to_vault_relative(vault_root: Path, absolute: Path) -> str:
    """POSIX forward-slash path relative to the vault root (used as the PG/Git key)."""
    root = normalize_vault_root(vault_root)
    rel = absolute.resolve().relative_to(root.resolve())
    return rel.as_posix()
```

### 3. Edge cases you must handle and test
* **Symlink escape.** A vault-internal symlink whose target is outside the vault must be rejected. `resolve()` is what catches it — never use `os.path.abspath` here (it does not follow symlinks).
* **Non-existent paths.** `create_note` resolves paths that do not exist. That is why `Path.resolve()` is called without `strict=True`. If you see "file not found" errors here, the bug is a `strict=` argument, not the fixture.
* **`..` that stays inside.** `"a/../b.md"` normalises inside the root; it is *allowed*. Only traversal that actually escapes (or the explicit `segment == ".."` rule) fails. Choose one: the explicit rule above rejects all `..`, which is the stricter and simpler contract — keep it and document it.
* **Trailing slashes / `./` prefixes** are normalised by `Path` and must not raise.
* **Unicode and Russian filenames** must work unchanged (`"Проекты/Заметка.md"`).
* **`require_md`** is `True` for all six MCP tools (all operate on `.md` files).
* **Never raise a bare `ValueError`** for path problems — the MCP server catches `ToolError` subclasses and converts them into a clean tool error response.

### 4. Forbidden imports
`path_jail.py` may import `pathlib`, `os`, and `notekeeper_core.models` only. No `asyncio`, no `subprocess`.

## Unit / Integration Tests to Write
`tests/core/test_003_path_jail.py`. Build a vault with `tmp_path` (e.g. `vault = tmp_path / "vault"`, `mkdir`, add `Daily/` and `Проекты/` subdirs, plus a symlink `link.md -> tmp_path / "outside.md"` where `outside.md` is created outside the vault).

Happy path:
1. `test_resolves_relative_nested_path` — `resolve_vault_path(vault, "Daily/Note.md")` returns the expected absolute path.
2. `test_accepts_dot_prefix_and_trailing_slash` — `"./Daily/Note.md"` and `"Daily//Note.md"` resolve.
3. `test_accepts_unicode_and_russian_path` — `"Проекты/Заметка.md"` resolves.
4. `test_accepts_windows_backslashes` — `"Daily\\Note.md"` resolves.
5. `test_to_vault_relative_uses_posix_separators` — returns `"Daily/Note.md"` (assert `"\\" not in result`).

Failure path (each must raise `PathEscapeError`, and assert `.code == ToolErrorCode.PATH_ESCAPE`):
6. `test_rejects_parent_traversal` — `"../escape.md"`.
7. `test_rejects_nested_traversal` — `"a/../../escape.md"`.
8. `test_rejects_absolute_path` — `"/etc/passwd.md"`.
9. `test_rejects_git_directory` — `".git/config"`.
10. `test_rejects_obsidian_directory` — `".obsidian/workspace.json"` (note: requires `require_md=False`, since the blocked-segment check fires first regardless).
11. `test_rejects_trash_directory` — `".trash/Note.md"`.
12. `test_rejects_symlink_escape` — the symlink from the fixture.
13. `test_rejects_empty_and_whitespace_paths` — `""` and `"   "`.
14. `test_rejects_non_md_path` — `"notes.txt"` with `require_md=True`.
15. `test_allows_non_md_when_require_md_false` — `"notes.txt"` with `require_md=False`.
16. `test_normalize_vault_root_requires_existing_directory` — a non-existent root raises.
17. `test_resolves_nonexistent_path_without_error` — `"New/Draft.md"` (not on disk) resolves fine, proving `strict=True` was not used.

## Definition of Done (Verification Commands)
```bash
uv run ruff check . && uv run ruff format --check .
uv run mypy src tests
uv run lint-imports
uv run pytest tests/core/test_003_path_jail.py -v
uv run pytest -m "not eval"
```

## Result

Completed. `resolve_vault_path` now proves any tool path lives inside `VAULT_ROOT`:
raises `PathEscapeError` (`code == PATH_ESCAPE`) for empty input, absolute paths, any `..`
segment, blocked `.git`/`.obsidian`/`.trash` segments, symlink escapes, and non-`.md` input when
`require_md=True`; returns an absolute resolved `Path`. `normalize_vault_root` resolves and
requires an existing directory; `to_vault_relative` returns the POSIX forward-slash PG/Git key.

* `src/notekeeper_core/path_jail.py` — 75 lines, imports `pathlib` and `notekeeper_core.models`
  only. The "core has no I/O dependencies" contract stays KEPT.
* Rejection order is raw → absolute → segments → suffix → resolve/is_relative_to; the blocked
  segment check therefore fires before the `.md` rule (asserted in both `require_md` modes).
* `to_vault_relative` converts the `relative_to()` `ValueError` into `PathEscapeError`, honouring
  the task's "never raise a bare `ValueError` for path problems" rule (the guide's snippet let it
  escape). `resolve()` is never `strict=True`, so `create_note` can resolve not-yet-existing paths.
* `tests/core/test_003_path_jail.py` — all 17 required cases (3 of them parametrized → 20 test
  runs): nested/`.`-prefixed/`//`/backslash/Cyrillic happy paths, both traversal forms, absolute,
  the three blocked segments, a real symlink pointing outside the vault, empty+whitespace,
  `notes.txt` (rejected) vs `require_md=False` (allowed), non-existent root and plain-file root,
  and a non-existent `New/Draft.md` that must resolve.

```text
$ uv run ruff check . && uv run ruff format --check .
All checks passed!
20 files already formatted
$ uv run mypy src tests
Success: no issues found in 13 source files
$ uv run lint-imports
core has no I/O dependencies KEPT
bot and mcp are isolated KEPT
Contracts: 2 kept, 0 broken.
$ uv run pytest tests/core/test_003_path_jail.py -v
20 passed
$ uv run pytest -m "not eval"
40 passed
```
