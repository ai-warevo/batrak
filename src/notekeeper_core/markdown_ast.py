"""Heading-aware Markdown parsing: chunker plus the shared ATX heading scanner.

Layer 0 - stdlib only, no filesystem access.

ponytail: ATX headings only; upgrade path = handle setext `=`/`-` underline lines
if users start authoring setext notes.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path

from notekeeper_core.models import NoteChunk

_HEADING_RE = re.compile(r"^( {0,3})(#{1,6})[ \t]+(.*?)[ \t]*#*[ \t]*$")
_FENCE_RE = re.compile(r"^( {0,3})(`{3,}|~{3,})(.*)$")
_TAG_RE = re.compile(r"(?<![\w/#])#([^\W\d_][\w\-/]*)")
# `[` is excluded too: without it `[[[[x]]` yields the link target `[[x` (task 005b).
_WIKILINK_RE = re.compile(r"\[\[([^\[\]|#]+)(?:[#|][^\]]*)?\]\]")
_CODE_SPAN_RE = re.compile(r"`+[^`]*`+")
_MAX_SPLIT_LEVEL = 3


@dataclass
class _Section:
    heading_path: str
    lines: list[str] = field(default_factory=list)
    scan_lines: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class HeadingLine:
    """One ATX heading occurrence, positioned by 0-based line index."""

    index: int
    level: int
    text: str


def normalise_lines(text: str) -> list[str]:
    """Strip a BOM and split on any line ending, so callers share line indices."""
    if text.startswith("\ufeff"):
        text = text[1:]
    return text.replace("\r\n", "\n").replace("\r", "\n").split("\n")


def iter_heading_lines(text: str) -> list[HeadingLine]:
    """Fence-aware ATX heading scan. Shared by the chunker and the section patcher."""
    return _scan_headings(normalise_lines(text))


def _scan_headings(lines: list[str]) -> list[HeadingLine]:
    """`iter_heading_lines` over already-normalised lines; fenced lines never match."""
    headings: list[HeadingLine] = []
    fence: tuple[str, int] | None = None
    for index, line in enumerate(lines):
        fence_match = _FENCE_RE.match(line)
        if fence is not None:
            fence = _closing_fence(fence, fence_match)
            continue
        if fence_match is not None:
            fence = (fence_match.group(2)[0], len(fence_match.group(2)))
            continue
        heading = _HEADING_RE.match(line)
        if heading is not None:
            headings.append(
                HeadingLine(index=index, level=len(heading.group(2)), text=heading.group(3))
            )
    return headings


def _closing_fence(fence: tuple[str, int], match: re.Match[str] | None) -> tuple[str, int] | None:
    """A closing run must use the same char and be at least as long as the opener."""
    if match is None or match.group(2)[0] != fence[0] or len(match.group(2)) < fence[1]:
        return fence
    return None


def note_title(file_path: str) -> str:
    """Breadcrumb root: the file stem without the .md suffix."""
    return Path(file_path).stem


def chunk_markdown(file_path: str, text: str) -> list[NoteChunk]:
    """Split a note into H1-H3 sections with breadcrumbs, tags and links."""
    lines = normalise_lines(text)
    frontmatter, body = _split_frontmatter(lines)
    file_tags = _frontmatter_tags(frontmatter)
    title = note_title(file_path)
    # `_scan_headings` is fence-aware, so a `#` line inside a code block never splits.
    headings = {h.index: h for h in _scan_headings(body) if h.level <= _MAX_SPLIT_LEVEL}

    stack: list[tuple[int, str]] = []
    sections: list[_Section] = []
    current = _Section(heading_path=title)
    fence: tuple[str, int] | None = None

    for index, line in enumerate(body):
        heading = headings.get(index)
        if heading is not None:
            if _has_content(current):
                sections.append(current)
            while stack and stack[-1][0] >= heading.level:
                stack.pop()
            stack.append((heading.level, heading.text))
            current = _Section(heading_path=" > ".join(title for _, title in stack))
            current.lines.append(line)
            current.scan_lines.append(line)
            continue

        current.lines.append(line)
        fence_match = _FENCE_RE.match(line)
        if fence is not None:
            fence = _closing_fence(fence, fence_match)
            continue
        if fence_match is not None:
            fence = (fence_match.group(2)[0], len(fence_match.group(2)))
            continue
        current.scan_lines.append(line)

    if _has_content(current):
        sections.append(current)

    chunks: list[NoteChunk] = []
    for section in sections:
        content = _render(section.lines)
        if not content:
            continue
        inline_tags, links = _extract(section.scan_lines)
        chunks.append(
            NoteChunk(
                file_path=file_path,
                heading_path=section.heading_path,
                chunk_index=len(chunks),
                content=content,
                tags=_dedupe([*file_tags, *inline_tags]),
                outgoing_links=links,
            )
        )
    return chunks


def _has_content(section: _Section) -> bool:
    return any(line.strip() for line in section.lines)


def _render(lines: list[str]) -> str:
    start, end = 0, len(lines)
    while start < end and not lines[start].strip():
        start += 1
    while end > start and not lines[end - 1].strip():
        end -= 1
    return "\n".join(lines[start:end])


def has_frontmatter(text: str) -> bool:
    """True when `text` opens with a closed YAML frontmatter block."""
    return _frontmatter_end(normalise_lines(text)) is not None


def _frontmatter_end(lines: list[str]) -> int | None:
    """Index of the closing delimiter, or None when there is no closed block."""
    if not lines or lines[0].strip() != "---":
        return None
    for index in range(1, len(lines)):
        if lines[index].strip() in {"---", "..."}:
            return index
    return None


def _split_frontmatter(lines: list[str]) -> tuple[list[str], list[str]]:
    """Return (frontmatter block, body lines). Unclosed frontmatter is body."""
    end = _frontmatter_end(lines)
    if end is None:
        return [], lines
    return lines[1:end], lines[end + 1 :]


def _clean_tag(value: str) -> str:
    value = value.strip().strip("'\"").strip()
    return value.removeprefix("#").strip()


def _split_tag_list(raw: str) -> list[str]:
    raw = raw.strip()
    if raw.startswith("[") and raw.endswith("]"):
        raw = raw[1:-1]
    return [tag for part in raw.split(",") if (tag := _clean_tag(part))]


def _frontmatter_tags(block: list[str]) -> list[str]:
    """Hand-rolled `tags:` reader: inline list or block list. Nothing else."""
    tags: list[str] = []
    index = 0
    while index < len(block):
        line = block[index].strip()
        if not line.startswith("tags:"):
            index += 1
            continue
        inline = line[len("tags:") :].strip()
        if inline:
            tags.extend(_split_tag_list(inline))
        else:
            index += 1
            while index < len(block) and block[index].strip().startswith("- "):
                tags.append(_clean_tag(block[index].strip()[2:]))
                index += 1
            continue
        index += 1
    return _dedupe(tags)


def _dedupe(values: Iterable[str]) -> list[str]:
    seen: set[str] = set()
    result: list[str] = []
    for value in values:
        key = value.casefold()
        if key and key not in seen:
            seen.add(key)
            result.append(value)
    return result


def _extract(text_lines: list[str]) -> tuple[list[str], list[str]]:
    tags: list[str] = []
    links: list[str] = []
    for line in text_lines:
        scrubbed = _CODE_SPAN_RE.sub("", line)
        tags.extend(_TAG_RE.findall(scrubbed))
        links.extend(link.strip() for link in _WIKILINK_RE.findall(scrubbed))
    return _dedupe(tags), _dedupe(link for link in links if link)
