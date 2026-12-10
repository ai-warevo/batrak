"""Heading-aware Markdown chunker. Layer 0 - stdlib only, no filesystem access.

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
_WIKILINK_RE = re.compile(r"\[\[([^\]|#]+)(?:[#|][^\]]*)?\]\]")
_CODE_SPAN_RE = re.compile(r"`+[^`]*`+")
_MAX_SPLIT_LEVEL = 3


@dataclass
class _Section:
    heading_path: str
    lines: list[str] = field(default_factory=list)
    scan_lines: list[str] = field(default_factory=list)


def note_title(file_path: str) -> str:
    """Breadcrumb root: the file stem without the .md suffix."""
    return Path(file_path).stem


def chunk_markdown(file_path: str, text: str) -> list[NoteChunk]:
    """Split a note into H1-H3 sections with breadcrumbs, tags and links."""
    lines = _normalise(text)
    frontmatter, body = _split_frontmatter(lines)
    file_tags = _frontmatter_tags(frontmatter)
    title = note_title(file_path)

    stack: list[tuple[int, str]] = []
    sections: list[_Section] = []
    current = _Section(heading_path=title)
    fence: tuple[str, int] | None = None

    for line in body:
        fence_match = _FENCE_RE.match(line)
        if fence is not None:
            current.lines.append(line)
            if (
                fence_match is not None
                and fence_match.group(2)[0] == fence[0]
                and len(fence_match.group(2)) >= fence[1]
            ):
                fence = None
            continue
        if fence_match is not None:
            fence = (fence_match.group(2)[0], len(fence_match.group(2)))
            current.lines.append(line)
            continue

        heading = _HEADING_RE.match(line)
        if heading is None or len(heading.group(2)) > _MAX_SPLIT_LEVEL:
            current.lines.append(line)
            current.scan_lines.append(line)
            continue

        if _has_content(current):
            sections.append(current)
        level = len(heading.group(2))
        while stack and stack[-1][0] >= level:
            stack.pop()
        stack.append((level, heading.group(3)))
        current = _Section(heading_path=" > ".join(title for _, title in stack))
        current.lines.append(line)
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


def _normalise(text: str) -> list[str]:
    if text.startswith("\ufeff"):
        text = text[1:]
    return text.replace("\r\n", "\n").replace("\r", "\n").split("\n")


def _split_frontmatter(lines: list[str]) -> tuple[list[str], list[str]]:
    """Return (frontmatter block, body lines). Unclosed frontmatter is body."""
    if not lines or lines[0].strip() != "---":
        return [], lines
    for index in range(1, len(lines)):
        if lines[index].strip() in {"---", "..."}:
            return lines[1:index], lines[index + 1 :]
    return [], lines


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
