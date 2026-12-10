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
    if not raw or not raw.strip():
        raise PathEscapeError("Path must not be empty.")
    # A NUL byte makes Path.resolve() raise a bare ValueError, which the tool layer
    # would surface as UNEXPECTED instead of a path-escape (found by task 005b).
    if "\x00" in raw:
        raise PathEscapeError("Path must not contain NUL bytes.", path=raw)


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
                f"Refusing path targeting blocked directory segment: {segment}",
                path=raw,
            )
        if segment == "..":
            raise PathEscapeError(f"Path traversal is not allowed: {raw}", path=raw)

    if require_md and candidate.suffix.lower() != MD_SUFFIX:
        raise PathEscapeError(f"Path must end in {MD_SUFFIX}: {raw}", path=raw)

    # resolve() follows symlinks, so a link pointing outside the vault fails
    # the relative-to check. It must NOT be strict: create_note passes paths
    # that do not exist yet.
    resolved = (root / candidate).resolve()
    if not resolved.is_relative_to(root):
        raise PathEscapeError(f"Resolved path escapes the vault root: {raw}", path=raw)
    return resolved


def to_vault_relative(vault_root: Path, absolute: Path) -> str:
    """POSIX forward-slash path relative to the vault root (the PG/Git key)."""
    root = normalize_vault_root(vault_root)
    try:
        rel = absolute.resolve().relative_to(root)
    except ValueError:
        raise PathEscapeError(
            f"Path is outside the vault root: {absolute}", path=str(absolute)
        ) from None
    return rel.as_posix()
