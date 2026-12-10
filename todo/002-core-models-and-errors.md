# 002 — `notekeeper_core`: Pydantic domain models and error taxonomy

## Goal & Phase Reference
**Phase 1** (`docs/ROADMAP.md` — *Phase 1*, `notekeeper_core` bullet).
Single outcome: the shared vocabulary every other layer speaks — `NoteChunk`, `SearchHit`, `DiffPreview`, and a `ToolError` hierarchy — with no I/O dependencies.

## Dependencies
`001-uv-workspace-scaffold.md`

## Files to Create / Modify
* Create: `src/notekeeper_core/models.py` (target ≤ 200 lines)
* Create: `tests/core/test_002_models.py`

## Step-by-Step Implementation Guide (Junior-Friendly)

### 1. Layer rule (memorize before writing code)
`src/notekeeper_core/` is **Layer 0**. It may import `pydantic` and Python **stdlib only**.
* **Forbidden here:** `asyncpg`, `psycopg`, `psycopg_pool`, `mcp`, `aiogram`, `langgraph`, `watchdog`, `httpx`, `httpx2`, `openai`, `uvicorn`. The `import-linter` contract from task 001 fails the build if any of these appear.
* **Important distinction:** `AGENTS.md §2` bans non-flat schemas **only for MCP tool inputs**. These internal Pydantic models are free to use `list[str]`. Do not "fix" them into flat shapes.

### 2. `src/notekeeper_core/models.py`
```python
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
    return hashlib.sha256(f"{heading_path}\n{content}".encode("utf-8")).hexdigest()


class ToolError(Exception):
    """Base error for every vault-tool failure. Carries a machine-readable code."""

    def __init__(self, message: str, *, code: ToolErrorCode = ToolErrorCode.UNEXPECTED,
                 path: str = "") -> None:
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
    """One H1–H3 section of a note, as it is stored in PostgreSQL."""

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
```
**Edge cases to respect:**
* `content_hash` is `CHAR(64)` in Postgres and must be lowercase hex — `hashlib` already guarantees that.
* `model_post_init` runs on *every* instantiation, including when `content_hash` is supplied; the `if not self.content_hash` guard is what preserves a caller-supplied hash.
* `ToolError.__str__` is the single string the MCP server will surface. Never put secrets or full note text in an error message.

## Unit / Integration Tests to Write
`tests/core/test_002_models.py`:

1. `test_content_hash_matches_database_rule` — for a fixed `heading_path`/`content`, compare against a hand-computed `hashlib.sha256(f"{h}\n{c}".encode("utf-8")).hexdigest()`. Guards the exact `\n` join from `docs/DATABASE.md`.
2. `test_content_hash_changes_when_content_changes` — differing content → differing hash.
3. `test_content_hash_changes_when_heading_changes` — same content, different heading → differing hash (a breadcrumb-only edit must re-embed).
4. `test_content_hash_handles_unicode_and_empty_content` — `""` content yields a valid 64-char lowercase hex string; non-ASCII (Russian) does not raise.
5. `test_note_chunk_backfills_hash` — omitting `content_hash` fills it in.
6. `test_note_chunk_keeps_explicit_hash` — an explicit hash is never overwritten.
7. `test_note_chunk_default_lists_are_not_shared` — two instances have independent `tags` lists (guards `Field(default_factory=list)`, not a mutable class default).
8. `test_search_hit_defaults` — constructing with only the 4 required fields leaves empty lists.
9. `test_tool_error_codes_and_path` — each subclass carries the right `ToolErrorCode`; `str(err)` contains the code and the path.
10. `test_tool_error_is_exception_subclass` — `assert issubclass(PathEscapeError, Exception)`.
11. `test_models_are_json_serializable` — `NoteChunk.model_validate_json(chunk.model_dump_json())` round-trips.

## Definition of Done (Verification Commands)
```bash
uv run ruff check . && uv run ruff format --check .
uv run mypy src tests
uv run lint-imports
uv run pytest tests/core/test_002_models.py -v
uv run pytest -m "not eval"
```
All must pass. `mypy` must be clean under `--strict`, including the `model_post_init(self, __context: Any)` override.

## Result

Completed. `notekeeper_core` now owns the shared vocabulary: `ToolErrorCode`, the `ToolError`
hierarchy (`PathEscapeError`, `NoteNotFoundError`, `HeadingNotFoundError`, `AmbiguousHeadingError`,
`NoteAlreadyExistsError`), `compute_content_hash`, `NoteChunk`, `SearchHit`, `DiffPreview`.

* `src/notekeeper_core/models.py` — 128 lines, imports only `hashlib`, `enum`, `typing` and
  `pydantic`. The "core has no I/O dependencies" contract stays KEPT.
* `encode("utf-8")` became `encode()` in both source and test: `str.encode` defaults to UTF-8, and
  ruff `UP012` rejects the redundant argument. The hashed byte string and the `\n` join are
  unchanged, so the `docs/DATABASE.md §3` rule still holds byte-for-byte.
* `tests/core/test_002_models.py` — 16 tests covering all 11 required cases plus two extras:
  the `ToolErrorCode.UNEXPECTED` default for a bare `ToolError`, and a `DiffPreview` JSON
  round-trip alongside the `NoteChunk` one. Empty-content hashing is proven by `int(hash, 16)`
  (raises on any non-hex or uppercase character) rather than a length check alone.
* No I/O imports were needed and no tool schemas were flattened here: these are internal models,
  so `list[str]` stays (the flat-schema rule in `AGENTS.md §2` applies to MCP tool inputs only).

```text
$ uv run ruff check . && uv run ruff format --check .
All checks passed!
18 files already formatted
$ uv run mypy src tests
Success: no issues found in 11 source files
$ uv run lint-imports
core has no I/O dependencies KEPT
bot and mcp are isolated KEPT
Contracts: 2 kept, 0 broken.
$ uv run pytest tests/core/test_002_models.py -v
16 passed
$ uv run pytest -m "not eval"
20 passed
```
