"""Layer-0 domain models. Pure data, no I/O."""

from __future__ import annotations

import hashlib
from enum import StrEnum
from typing import Any

from pydantic import BaseModel, Field


class ToolErrorCode(StrEnum):
    PATH_ESCAPE = "path_escape"
    NOTE_NOT_FOUND = "note_not_found"
    HEADING_NOT_FOUND = "heading_not_found"
    AMBIGUOUS_HEADING = "ambiguous_heading"
    NOTE_EXISTS = "note_exists"
    EMPTY_CONTENT = "empty_content"
    UNEXPECTED = "unexpected"


def compute_content_hash(heading_path: str, content: str) -> str:
    """sha256(heading_path + "\\n" + content), per docs/DATABASE.md §3 step 2."""
    return hashlib.sha256(f"{heading_path}\n{content}".encode()).hexdigest()


class ToolError(Exception):
    """Base error for every vault-tool failure. Carries a machine-readable code."""

    def __init__(
        self,
        message: str,
        *,
        code: ToolErrorCode = ToolErrorCode.UNEXPECTED,
        path: str = "",
    ) -> None:
        super().__init__(message)
        self.message = message
        self.code = code
        self.path = path

    def __str__(self) -> str:
        return f"[{self.code}] {self.message}" + (f" (path={self.path})" if self.path else "")


class PathEscapeError(ToolError):
    def __init__(self, message: str, *, path: str = "") -> None:
        super().__init__(message, code=ToolErrorCode.PATH_ESCAPE, path=path)


class NoteNotFoundError(ToolError):
    def __init__(self, message: str, *, path: str = "") -> None:
        super().__init__(message, code=ToolErrorCode.NOTE_NOT_FOUND, path=path)


class HeadingNotFoundError(ToolError):
    def __init__(self, message: str, *, path: str = "") -> None:
        super().__init__(message, code=ToolErrorCode.HEADING_NOT_FOUND, path=path)


class AmbiguousHeadingError(ToolError):
    def __init__(self, message: str, *, path: str = "") -> None:
        super().__init__(message, code=ToolErrorCode.AMBIGUOUS_HEADING, path=path)


class NoteAlreadyExistsError(ToolError):
    def __init__(self, message: str, *, path: str = "") -> None:
        super().__init__(message, code=ToolErrorCode.NOTE_EXISTS, path=path)


class NoteChunk(BaseModel):
    """One H1-H3 section of a note, as it is stored in PostgreSQL."""

    file_path: str
    heading_path: str
    chunk_index: int
    content: str
    tags: list[str] = Field(default_factory=list)
    outgoing_links: list[str] = Field(default_factory=list)
    content_hash: str = ""

    def model_post_init(self, __context: Any) -> None:
        # pydantic v2 hook: backfill the hash so callers can never forget it.
        if not self.content_hash:
            self.content_hash = compute_content_hash(self.heading_path, self.content)


class SearchHit(BaseModel):
    """One RRF result row, already formatted for a tool response."""

    file_path: str
    heading_path: str
    score: float
    snippet: str
    tags: list[str] = Field(default_factory=list)
    outgoing_links: list[str] = Field(default_factory=list)


class DiffPreview(BaseModel):
    """Payload handed to the bot's LangGraph `interrupt()`."""

    path: str
    heading: str
    diff: str
    section_found: bool
    reason: str = ""
