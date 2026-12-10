# 005 — `notekeeper_core`: section reader/patcher and unified diff

## Goal & Phase Reference
**Phase 1** (`docs/ROADMAP.md` — *Phase 1*, `notekeeper_core` bullet 3: *"Deterministic section reader/patcher … and unified diff formatter"*).
Single outcome: `extract_section`, `append_to_section`, `append_at_end`, `replace_section`, `build_unified_diff` — the exact functions `docs/MCP_CONTRACT.md` §2/§4/§5 and the bot's diff preview depend on.

## Dependencies
`002-core-models-and-errors.md`, `004-core-markdown-chunker.md`

## Files to Create / Modify
* Create: `src/notekeeper_core/section_patcher.py` (target ≤ 220 lines)
* Modify: `src/notekeeper_core/markdown_ast.py` — expose a fence-aware heading scanner (see step 2)
* Create: `tests/core/test_005_section_patcher.py`

## Step-by-Step Implementation Guide (Junior-Friendly)

### 1. Reuse before you write (do not duplicate fence logic)
The fence-aware `#` rule from task 004 must not be re-implemented here. Extract it into `markdown_ast.py` as a public helper:

```python
@dataclass(frozen=True)
class HeadingLine:
    index: int   # 0-based line index of the heading line
    level: int   # 1..6
    text: str    # heading text with leading/trailing '#' stripped

def iter_heading_lines(text: str) -> list[HeadingLine]:
    """Fence-aware ATX heading scan. Shared by chunker and patcher."""
```
**Procedure:** first refactor `chunk_markdown` to consume `iter_heading_lines` for its section boundaries, then run `uv run pytest tests/core/test_004_markdown_chunker.py -v`. Those tests are your safety net — if any fail, fix the refactor before writing `section_patcher.py`. Tag/link scanning stays inside `chunk_markdown` (it needs the fence state, which `HeadingLine` does not carry).

### 2. Public API of `section_patcher.py`
```python
from dataclasses import dataclass

@dataclass(frozen=True)
class Section:
    heading_line: str   # the raw heading line, e.g. "## Status"
    level: int
    body: str           # everything after the heading line, up to the next heading of
                        # level <= self.level (or EOF)
    start: int          # 0-based index of the heading line
    end: int            # 0-based EXCLUSIVE index: last body line index + 1

    @property
    def full_text(self) -> str:
        """Heading line + body — what `read_note(heading=...)` returns."""

def extract_section(text: str, heading: str, *, path: str = "") -> Section: ...
def replace_section(text: str, heading: str, new_content: str, *, path: str = "") -> str: ...
def append_to_section(text: str, heading: str, content: str, *, path: str = "") -> str: ...
def append_at_end(text: str, content: str) -> str: ...
def build_unified_diff(old: str, new: str, path: str, heading: str, context: int = 3) -> str: ...
```
* The keyword-only `path` argument exists purely so errors carry the vault-relative path (`PathEscapeError`/`HeadingNotFoundError` take `path=` from task 002).
* Import the error types: `HeadingNotFoundError`, `AmbiguousHeadingError`. **Forbidden imports:** `asyncio`, `difflib` is fine (stdlib), anything from `notekeeper_mcp`/`notekeeper_bot`.

### 3. Heading normalisation and the ambiguity rule
```python
def _normalize_heading(raw: str) -> str:
    return raw.strip().lstrip("#").strip().rstrip("#").strip()
```
Match by exact normalised equality (case-sensitive — Obsidian headings are case-sensitive, and silent case folding can overwrite the wrong section).

**Ambiguity rule (deliberately stricter than the literal contract text):** if the normalised heading matches **more than one heading line in the document — at any level** — raise `AmbiguousHeadingError`. `docs/MCP_CONTRACT.md` §5 only forbids multiple matches *at the same level*, but the tool signature passes no level or ordinal, so a "best guess" would silently edit the wrong section. Add the ceiling comment:
`# ponytail: ambiguity is level-agnostic; upgrade path = add heading_occurrence:int to update_section`

### 4. Section boundary algorithm
1. Normalise line endings (`\r\n` → `\n`) exactly like `chunk_markdown` so indices agree.
2. `headings = iter_heading_lines(text)` — fenced `#` lines are already excluded, so `# Status` inside a code block never matches.
3. Find matches on `_normalize_heading(h.text) == _normalize_heading(heading)`. Zero → `HeadingNotFoundError`; more than one → `AmbiguousHeadingError`.
4. `start = match.index`; `end = index of the next heading whose level <= match.level`, else `len(lines)`.
5. `body = "\n".join(lines[start + 1 : end])`.

### 5. Patch rules (each of these is a test)
* **`replace_section`** replaces `lines[start + 1 : end]` with `new_content.splitlines()`, keeping `lines[start]` (the heading line) byte-identical. Frontmatter and all other sections are untouched because they are outside `[start+1, end)`.
* **`append_to_section`** inserts `content` at index `end` — i.e. *before* the next sibling/parent heading, never inside the following section. Separate with a blank line when the existing body does not already end with one.
* **`append_at_end`** appends at EOF (used when `append_to_note` is called with `heading == ""` per `docs/MCP_CONTRACT.md` §4) and guarantees exactly one trailing newline.
* Never collapse a file into zero-length output: replacing a section with `""` must leave the heading line and a single blank line, not a corrupted document.
* All functions return text with a trailing newline, matching what was read from disk.

### 6. `build_unified_diff`
```python
import difflib

def build_unified_diff(old: str, new: str, path: str, heading: str, context: int = 3) -> str:
    if old == new:
        return ""
    diff = difflib.unified_diff(
        old.splitlines(), new.splitlines(),
        fromfile=f"a/{path}", tofile=f"b/{path}", lineterm="", n=context,
    )
    return "\n".join(diff)
```
* Output must contain `- ` and `+ ` prefixed lines, `--- a/<path>` / `+++ b/<path>`, and `@@` hunk headers. The bot wraps it in a Telegram code fence later (task 016/017) — do **not** add markdown fences here.
* Keep it pure: no line-count truncation, no colour codes. Truncation is the bot's job.

## Unit / Integration Tests to Write
`tests/core/test_005_section_patcher.py` — pure unit tests over string fixtures.

1. `test_extract_returns_level_body_and_indices` — assert `level`, `start`, `end`, and `body` for a known 3-section note.
2. `test_extract_includes_deeper_subsections` — an `## A` section contains its `### B` body; the next `## C` is excluded.
3. `test_extract_last_section_runs_to_eof`.
4. `test_extract_normalizes_leading_hashes_in_query` — passing `"## Status"` matches `## Status`.
5. `test_extract_missing_heading_raises` — `HeadingNotFoundError`, `.code == HEADING_NOT_FOUND`.
6. `test_extract_duplicate_headings_raise_ambiguous` — two `## Status` → `AmbiguousHeadingError`.
7. `test_extract_headings_at_different_levels_are_ambiguous` — `# Status` + `## Status` → `AmbiguousHeadingError` (documents the stricter rule).
8. `test_heading_inside_fenced_block_is_not_matched` — `# Status` inside a fence must not satisfy the query.
9. `test_replace_preserves_heading_line_and_frontmatter` — assert `---` block and the heading line are unchanged.
10. `test_replace_does_not_touch_sibling_sections`.
11. `test_replace_with_empty_content_keeps_heading_and_valid_document`.
12. `test_append_to_section_inserts_before_next_sibling_heading`.
13. `test_append_to_section_last_section_appends_at_eof`.
14. `test_append_to_section_missing_heading_raises`.
15. `test_append_at_end_adds_blank_line_and_trailing_newline`.
16. `test_build_unified_diff_contains_minus_plus_and_hunk_headers` — assert `"--- a/"`, `"+++ b/"`, `"@@"`, a line starting `"- "`, a line starting `"+ "`.
17. `test_build_unified_diff_identical_returns_empty_string`.
18. `test_build_unified_diff_respects_context` — with `context=1` fewer unchanged lines appear than with `context=3`.
19. `test_round_trip_extract_replace_extract` — patch then re-extract yields the new content.
20. `test_unicode_content_round_trip` — Russian text survives extract → replace → diff.
21. `test_crlf_input_is_normalised_consistently_with_chunker`.
22. `test_iter_heading_lines_skips_fenced_hashes` (regression guard for the refactor in step 1).

## Definition of Done (Verification Commands)
```bash
uv run pytest tests/core/test_004_markdown_chunker.py -v   # refactor guard, run FIRST
uv run ruff check . && uv run ruff format --check .
uv run mypy src tests
uv run lint-imports
uv run pytest tests/core/test_005_section_patcher.py -v
uv run pytest -m "not eval"
```
Phase 1 is complete only when all four `AGENTS.md §4` checks pass **and** the chunker tests from task 004 are still green.

## Result

**Status:** DONE — `src/notekeeper_core/section_patcher.py` (143 lines, stdlib + `notekeeper_core`)
with `tests/core/test_005_section_patcher.py` (22 tests, all 22 cases from the guide).
`markdown_ast.py` grew 183 → 220 lines: it now exports `HeadingLine`, `normalise_lines` and
`iter_heading_lines`, and `chunk_markdown` consumes the shared fence-aware scan.

**Gate (all green):**
```
uv run ruff check . && uv run ruff format --check .   All checks passed! / 24 files already formatted
uv run mypy src tests                                Success: no issues found in 17 source files
uv run lint-imports                                  Contracts: 2 kept, 0 broken. (core has no I/O: KEPT)
uv run pytest tests/core/test_004_markdown_chunker.py -v    27 passed   (refactor guard, run first)
uv run pytest tests/core/test_005_section_patcher.py -v     22 passed
uv run pytest -m "not eval"                                 89 passed
```

**Decisions / deviations worth knowing:**
* `normalise_lines` became public (was `_normalise`) because the patcher must agree with the
  chunker on line indices; `iter_heading_lines(text)` is the documented wrapper, while the chunker
  calls the private `_scan_headings(lines)` so it can reuse indices relative to the frontmatter-stripped
  body instead of normalising twice. Fence closing moved into `_closing_fence` and is now shared by
  all three call sites.
* Diff markers carry no space: `difflib` emits `-old` / `+new`, not `- old`. The task text said
  "`- ` prefixed lines"; emitting a space would produce output that `patch`/`git apply` cannot read,
  so the real format wins and the test asserts `-old` / `+new`.
* `Section.body` is literal (guide step 4): everything between the heading line and the next
  heading, blank separator lines included. `full_text` is therefore `"## Status\n\n- item"`-shaped,
  which is exactly what `read_note(heading=...)` should return.
* Ambiguity is level-agnostic and case-sensitive as decided in step 3, with the `ponytail:` ceiling
  comment. Empty/whitespace-only `content` is a no-op for both append functions and clears the body
  (leaving one blank line) for `replace_section`; no `EmptyContentError` is raised here — that is the
  MCP layer's call (task 012).
* `append_to_section` strips the blank separator before the next heading, then re-adds exactly one,
  so repeated appends never accumulate blank lines.
