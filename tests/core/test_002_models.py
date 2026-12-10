"""Unit tests for the Layer-0 domain models and error taxonomy (task 002)."""

import hashlib

import pytest

from notekeeper_core.models import (
    AmbiguousHeadingError,
    DiffPreview,
    HeadingNotFoundError,
    NoteAlreadyExistsError,
    NoteChunk,
    NoteNotFoundError,
    PathEscapeError,
    SearchHit,
    ToolError,
    ToolErrorCode,
    compute_content_hash,
)

HEADING = "Note#Section"
CONTENT = "Some body text."


def test_content_hash_matches_database_rule() -> None:
    expected = hashlib.sha256(f"{HEADING}\n{CONTENT}".encode()).hexdigest()
    assert compute_content_hash(HEADING, CONTENT) == expected


def test_content_hash_changes_when_content_changes() -> None:
    assert compute_content_hash(HEADING, CONTENT) != compute_content_hash(HEADING, CONTENT + "!")


def test_content_hash_changes_when_heading_changes() -> None:
    assert compute_content_hash(HEADING, CONTENT) != compute_content_hash("Note#Other", CONTENT)


def test_content_hash_handles_unicode_and_empty_content() -> None:
    empty = compute_content_hash(HEADING, "")
    assert len(empty) == 64
    assert empty == empty.lower()
    int(empty, 16)  # raises if not valid lowercase hex

    russian = compute_content_hash("Заметка#Раздел", "Привет, мир!")
    assert len(russian) == 64
    assert russian != empty


def test_note_chunk_backfills_hash() -> None:
    chunk = NoteChunk(file_path="a.md", heading_path=HEADING, chunk_index=0, content=CONTENT)
    assert chunk.content_hash == compute_content_hash(HEADING, CONTENT)


def test_note_chunk_keeps_explicit_hash() -> None:
    chunk = NoteChunk(
        file_path="a.md",
        heading_path=HEADING,
        chunk_index=0,
        content=CONTENT,
        content_hash="deadbeef",
    )
    assert chunk.content_hash == "deadbeef"


def test_note_chunk_default_lists_are_not_shared() -> None:
    a = NoteChunk(file_path="a.md", heading_path=HEADING, chunk_index=0, content=CONTENT)
    b = NoteChunk(file_path="b.md", heading_path=HEADING, chunk_index=0, content=CONTENT)
    a.tags.append("x")
    assert b.tags == []
    assert a.outgoing_links is not b.outgoing_links


def test_search_hit_defaults() -> None:
    hit = SearchHit(file_path="a.md", heading_path=HEADING, score=0.5, snippet="snip")
    assert hit.tags == []
    assert hit.outgoing_links == []


@pytest.mark.parametrize(
    ("error_cls", "code"),
    [
        (PathEscapeError, ToolErrorCode.PATH_ESCAPE),
        (NoteNotFoundError, ToolErrorCode.NOTE_NOT_FOUND),
        (HeadingNotFoundError, ToolErrorCode.HEADING_NOT_FOUND),
        (AmbiguousHeadingError, ToolErrorCode.AMBIGUOUS_HEADING),
        (NoteAlreadyExistsError, ToolErrorCode.NOTE_EXISTS),
    ],
)
def test_tool_error_codes_and_path(error_cls: type[ToolError], code: ToolErrorCode) -> None:
    err = error_cls("boom", path="vault/x.md")
    assert isinstance(err, ToolError)
    assert err.code is code
    assert err.path == "vault/x.md"
    text = str(err)
    assert str(code) in text
    assert "vault/x.md" in text


def test_tool_error_defaults_to_unexpected() -> None:
    err = ToolError("boom")
    assert err.code is ToolErrorCode.UNEXPECTED
    assert str(err) == "[unexpected] boom"


def test_tool_error_is_exception_subclass() -> None:
    assert issubclass(PathEscapeError, Exception)


def test_models_are_json_serializable() -> None:
    chunk = NoteChunk(
        file_path="a.md",
        heading_path=HEADING,
        chunk_index=0,
        content=CONTENT,
        tags=["t"],
        outgoing_links=["b.md"],
    )
    restored = NoteChunk.model_validate_json(chunk.model_dump_json())
    assert restored == chunk

    preview = DiffPreview(path="a.md", heading=HEADING, diff="-a\n+b", section_found=True)
    assert DiffPreview.model_validate_json(preview.model_dump_json()) == preview
