"""Unit tests for the path jail (task 003)."""

from pathlib import Path

import pytest

from notekeeper_core.models import PathEscapeError, ToolErrorCode
from notekeeper_core.path_jail import (
    normalize_vault_root,
    resolve_vault_path,
    to_vault_relative,
)


@pytest.fixture
def vault(tmp_path: Path) -> Path:
    """A vault containing one nested, one Cyrillic directory, and one escaping symlink."""
    root = tmp_path / "vault"
    (root / "Daily").mkdir(parents=True)
    (root / "Проекты").mkdir()
    outside = tmp_path / "outside.md"
    outside.write_text("secret", encoding="utf-8")
    (root / "link.md").symlink_to(outside)
    return root


def _expect_escape(vault: Path, raw: str, *, require_md: bool = True) -> PathEscapeError:
    with pytest.raises(PathEscapeError) as exc_info:
        resolve_vault_path(vault, raw, require_md=require_md)
    error = exc_info.value
    assert error.code == ToolErrorCode.PATH_ESCAPE
    return error


def test_resolves_relative_nested_path(vault: Path) -> None:
    resolved = resolve_vault_path(vault, "Daily/Note.md")
    assert resolved == (vault / "Daily" / "Note.md").resolve()
    assert resolved.is_absolute()


@pytest.mark.parametrize("raw", ["./Daily/Note.md", "Daily//Note.md", ".//Daily/Note.md"])
def test_accepts_dot_prefix_and_trailing_slash(vault: Path, raw: str) -> None:
    assert resolve_vault_path(vault, raw) == (vault / "Daily" / "Note.md").resolve()


def test_accepts_unicode_and_russian_path(vault: Path) -> None:
    resolved = resolve_vault_path(vault, "Проекты/Заметка.md")
    assert resolved == (vault / "Проекты" / "Заметка.md").resolve()
    assert resolved.name == "Заметка.md"


def test_accepts_windows_backslashes(vault: Path) -> None:
    assert resolve_vault_path(vault, "Daily\\Note.md") == (vault / "Daily" / "Note.md").resolve()


def test_to_vault_relative_uses_posix_separators(vault: Path) -> None:
    result = to_vault_relative(vault, vault / "Daily" / "Note.md")
    assert result == "Daily/Note.md"
    assert "\\" not in result

    with pytest.raises(PathEscapeError) as exc_info:
        to_vault_relative(vault, vault.parent / "outside.md")
    assert exc_info.value.code == ToolErrorCode.PATH_ESCAPE


def test_rejects_parent_traversal(vault: Path) -> None:
    assert _expect_escape(vault, "../escape.md").path == "../escape.md"


def test_rejects_nested_traversal(vault: Path) -> None:
    assert _expect_escape(vault, "a/../../escape.md").path == "a/../../escape.md"


def test_rejects_absolute_path(vault: Path) -> None:
    assert _expect_escape(vault, "/etc/passwd.md").path == "/etc/passwd.md"


def test_rejects_git_directory(vault: Path) -> None:
    assert _expect_escape(vault, ".git/config").path == ".git/config"


def test_rejects_obsidian_directory(vault: Path) -> None:
    assert _expect_escape(vault, ".obsidian/workspace.json", require_md=False)
    # The blocked-segment check fires before the `.md` suffix rule.
    assert _expect_escape(vault, ".obsidian/workspace.json")


def test_rejects_trash_directory(vault: Path) -> None:
    assert _expect_escape(vault, ".trash/Note.md").path == ".trash/Note.md"


def test_rejects_symlink_escape(vault: Path) -> None:
    error = _expect_escape(vault, "link.md")
    assert error.path == "link.md"
    assert "escapes the vault root" in error.message


@pytest.mark.parametrize("raw", ["", "   "])
def test_rejects_empty_and_whitespace_paths(vault: Path, raw: str) -> None:
    _expect_escape(vault, raw)


def test_rejects_non_md_path(vault: Path) -> None:
    assert _expect_escape(vault, "notes.txt").path == "notes.txt"


def test_allows_non_md_when_require_md_false(vault: Path) -> None:
    assert (
        resolve_vault_path(vault, "notes.txt", require_md=False) == (vault / "notes.txt").resolve()
    )


def test_normalize_vault_root_requires_existing_directory(tmp_path: Path) -> None:
    with pytest.raises(PathEscapeError) as exc_info:
        normalize_vault_root(tmp_path / "missing")
    assert exc_info.value.code == ToolErrorCode.PATH_ESCAPE

    plain_file = tmp_path / "file.txt"
    plain_file.write_text("x", encoding="utf-8")
    with pytest.raises(PathEscapeError) as exc_info:
        normalize_vault_root(plain_file)
    assert exc_info.value.code == ToolErrorCode.PATH_ESCAPE


def test_resolves_nonexistent_path_without_error(vault: Path) -> None:
    resolved = resolve_vault_path(vault, "New/Draft.md")
    assert resolved == (vault / "New" / "Draft.md").resolve()
    assert not resolved.exists()
