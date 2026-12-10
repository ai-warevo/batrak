"""Deterministic section reader/patcher and unified diff. Layer 0 - stdlib only.

Every function normalises line endings through `normalise_lines`, so patched output
uses `\\n` regardless of what was read from disk.

ponytail: ambiguity is level-agnostic; upgrade path = add `heading_occurrence:int`
to `update_section` if users ever need to target one of several duplicates.
"""

from __future__ import annotations

import difflib
from dataclasses import dataclass

from notekeeper_core.markdown_ast import HeadingLine, iter_heading_lines, normalise_lines
from notekeeper_core.models import AmbiguousHeadingError, HeadingNotFoundError


@dataclass(frozen=True)
class Section:
    """One heading plus the lines below it, up to the next heading of level <= its own."""

    heading_line: str
    level: int
    body: str
    start: int
    end: int

    @property
    def full_text(self) -> str:
        """Heading line + body - what `read_note(heading=...)` returns."""
        return f"{self.heading_line}\n{self.body}" if self.body else self.heading_line


def extract_section(text: str, heading: str, *, path: str = "") -> Section:
    """Return the one section matching `heading` (leading `#`s and padding ignored)."""
    lines = normalise_lines(text)
    headings = iter_heading_lines(text)
    return _section(lines, headings, _find_heading(headings, heading, path))


def replace_section(text: str, heading: str, new_content: str, *, path: str = "") -> str:
    """Replace the body under `heading`; the heading line and every other section stay."""
    lines = normalise_lines(text)
    headings = iter_heading_lines(text)
    match = _find_heading(headings, heading, path)
    end = _section_end(headings, match, len(lines))
    body = new_content.splitlines() if new_content.strip() else []
    # An empty body keeps one blank line, so the heading never swallows the next one.
    lines[match.index : end] = [lines[match.index], *(body or [""])]
    return _render(lines)


def append_to_section(text: str, heading: str, content: str, *, path: str = "") -> str:
    """Append `content` to the end of the section under `heading`, before its sibling."""
    lines = normalise_lines(text)
    headings = iter_heading_lines(text)
    match = _find_heading(headings, heading, path)
    if not content.strip():
        return _render(lines)
    end = _section_end(headings, match, len(lines))
    body = lines[match.index + 1 : end]
    while body and not body[-1].strip():
        body.pop()
    lines[match.index : end] = [
        lines[match.index],
        *body,
        *([""] if body else []),
        *content.splitlines(),
    ]
    return _render(lines)


def append_at_end(text: str, content: str) -> str:
    """Append `content` at EOF, one blank line apart, with exactly one trailing newline."""
    lines = normalise_lines(text)
    if not content.strip():
        return _render(lines)
    block = content.strip("\n").splitlines()
    while lines and not lines[-1].strip():
        lines.pop()
    lines.extend(["", *block] if lines else block)
    return _render(lines)


def build_unified_diff(old: str, new: str, path: str, heading: str, context: int = 3) -> str:
    """Plain unified diff for the bot's review gate. Empty string when nothing changed.

    `heading` is carried for the call site (the review preview labels the hunk); the
    diff itself is plain, unfenced text - trimming and code fences are the bot's job.
    """
    if old == new:
        return ""
    diff = difflib.unified_diff(
        old.splitlines(),
        new.splitlines(),
        fromfile=f"a/{path}",
        tofile=f"b/{path}",
        lineterm="",
        n=context,
    )
    return "\n".join(diff)


def _normalize_heading(raw: str) -> str:
    return raw.strip().lstrip("#").strip().rstrip("#").strip()


def _find_heading(headings: list[HeadingLine], heading: str, path: str) -> HeadingLine:
    target = _normalize_heading(heading)
    matches = [h for h in headings if _normalize_heading(h.text) == target]
    if not matches:
        raise HeadingNotFoundError(f"heading not found: {heading!r}", path=path)
    if len(matches) > 1:
        raise AmbiguousHeadingError(
            f"heading {heading!r} matches {len(matches)} headings; add surrounding text",
            path=path,
        )
    return matches[0]


def _section_end(headings: list[HeadingLine], match: HeadingLine, total: int) -> int:
    """Index of the next heading at the same or a higher level, else EOF."""
    for candidate in headings:
        if candidate.index > match.index and candidate.level <= match.level:
            return candidate.index
    return total


def _section(lines: list[str], headings: list[HeadingLine], match: HeadingLine) -> Section:
    end = _section_end(headings, match, len(lines))
    return Section(
        heading_line=lines[match.index],
        level=match.level,
        body="\n".join(lines[match.index + 1 : end]),
        start=match.index,
        end=end,
    )


def _render(lines: list[str]) -> str:
    """Join lines and leave exactly one trailing newline."""
    return "\n".join(lines).rstrip("\n") + "\n"
