"""Unit tests for the section patcher and unified diff (task 005)."""

from __future__ import annotations

import pytest

from notekeeper_core.markdown_ast import iter_heading_lines
from notekeeper_core.models import (
    AmbiguousHeadingError,
    HeadingNotFoundError,
    ToolErrorCode,
)
from notekeeper_core.section_patcher import (
    append_at_end,
    append_to_section,
    build_unified_diff,
    extract_section,
    replace_section,
)

SIBLINGS = "# One\na\n\n# Two\nb\n\n# Three\nc\n"
NESTED = "## A\na\n### B\nb\n## C\nc\n"


def test_extract_returns_level_body_and_indices() -> None:
    section = extract_section(SIBLINGS, "Two")

    assert section.level == 1
    assert section.start == 3
    assert section.end == 6
    assert section.body == "b\n"
    assert section.heading_line == "# Two"


def test_extract_includes_deeper_subsections() -> None:
    section = extract_section(NESTED, "A")

    assert section.start == 0
    assert section.end == 4
    assert section.body == "a\n### B\nb"
    assert section.full_text == "## A\na\n### B\nb"


def test_extract_last_section_runs_to_eof() -> None:
    section = extract_section(NESTED, "C")

    assert section.start == 4
    assert section.end == 7
    assert section.body == "c\n"


def test_extract_normalizes_leading_hashes_in_query() -> None:
    assert extract_section(NESTED, "## A").body == "a\n### B\nb"
    assert extract_section(NESTED, "  # A  ").level == 2


def test_extract_missing_heading_raises() -> None:
    with pytest.raises(HeadingNotFoundError) as excinfo:
        extract_section(NESTED, "Nope", path="Projects/Demo.md")

    assert excinfo.value.code == ToolErrorCode.HEADING_NOT_FOUND
    assert excinfo.value.path == "Projects/Demo.md"


def test_extract_duplicate_headings_raise_ambiguous() -> None:
    with pytest.raises(AmbiguousHeadingError) as excinfo:
        extract_section("## Status\na\n## Status\nb\n", "Status")

    assert excinfo.value.code == ToolErrorCode.AMBIGUOUS_HEADING


def test_extract_headings_at_different_levels_are_ambiguous() -> None:
    with pytest.raises(AmbiguousHeadingError):
        extract_section("# Status\na\n## Status\nb\n", "Status")


def test_heading_inside_fenced_block_is_not_matched() -> None:
    text = "## A\na\n```\n# Status\n```\n"

    with pytest.raises(HeadingNotFoundError):
        extract_section(text, "Status")

    assert extract_section(text, "A").body == "a\n```\n# Status\n```\n"


def test_replace_preserves_heading_line_and_frontmatter() -> None:
    text = "---\ntags: [idea]\n---\n## Status\nold\n"

    patched = replace_section(text, "Status", "new")

    assert patched == "---\ntags: [idea]\n---\n## Status\nnew\n"


def test_replace_does_not_touch_sibling_sections() -> None:
    text = "# One\na\n# Two\nb\n# Three\nc\n"

    patched = replace_section(text, "Two", "B")

    assert patched == "# One\na\n# Two\nB\n# Three\nc\n"


def test_replace_with_empty_content_keeps_heading_and_valid_document() -> None:
    patched = replace_section("## A\nold\n## B\nb\n", "A", "")

    assert patched == "## A\n\n## B\nb\n"
    assert extract_section(patched, "A").body == ""
    assert extract_section(patched, "B").body == "b\n"


def test_append_to_section_inserts_before_next_sibling_heading() -> None:
    patched = append_to_section("## Log\nentry1\n## Next\nx\n", "Log", "entry2")

    assert patched == "## Log\nentry1\n\nentry2\n## Next\nx\n"
    assert extract_section(patched, "Next").body == "x\n"


def test_append_to_section_last_section_appends_at_eof() -> None:
    patched = append_to_section("## Log\nentry1\n", "Log", "entry2")

    assert patched == "## Log\nentry1\n\nentry2\n"


def test_append_to_section_missing_heading_raises() -> None:
    with pytest.raises(HeadingNotFoundError):
        append_to_section(NESTED, "Nope", "x")


def test_append_at_end_adds_blank_line_and_trailing_newline() -> None:
    assert append_at_end("body", "more") == "body\n\nmore\n"
    assert append_at_end("body\n\n\n", "more") == "body\n\nmore\n"
    assert append_at_end("", "more") == "more\n"


def test_build_unified_diff_contains_minus_plus_and_hunk_headers() -> None:
    diff = build_unified_diff("## A\nold\n", "## A\nnew\n", "Projects/Demo.md", "A")
    lines = diff.splitlines()

    assert "--- a/Projects/Demo.md" in lines
    assert "+++ b/Projects/Demo.md" in lines
    assert any(line.startswith("@@") for line in lines)
    # A real unified diff puts exactly one marker char before the line: "-old"/"+new".
    assert "-old" in lines
    assert "+new" in lines


def test_build_unified_diff_identical_returns_empty_string() -> None:
    assert build_unified_diff("same\n", "same\n", "a.md", "A") == ""


def test_build_unified_diff_respects_context() -> None:
    old = "a\nb\nc\nd\ne\nf\ng\nh\n"
    new = "a\nb\nc\nD\ne\nf\ng\nh\n"

    narrow = build_unified_diff(old, new, "n.md", "A", context=1)
    wide = build_unified_diff(old, new, "n.md", "A", context=3)

    assert len(narrow.splitlines()) < len(wide.splitlines())
    assert " b" not in narrow.splitlines()
    assert " b" in wide.splitlines()


def test_round_trip_extract_replace_extract() -> None:
    patched = replace_section(NESTED, "A", "a2")
    section = extract_section(patched, "A")

    assert section.body == "a2"
    assert section.full_text == "## A\na2"
    assert extract_section(patched, "C").body == "c\n"


def test_unicode_content_round_trip() -> None:
    # Deliberately Cyrillic: RUF001's confusable-char warning is the point here.
    text = "## Статус\nстарый текст\n"  # noqa: RUF001

    patched = replace_section(text, "Статус", "новый текст")
    diff = build_unified_diff(text, patched, "Заметки.md", "Статус")

    assert extract_section(patched, "Статус").body == "новый текст\n"
    assert "-старый текст" in diff.splitlines()
    assert "+новый текст" in diff.splitlines()


def test_crlf_input_is_normalised_consistently_with_chunker() -> None:
    assert extract_section("## A\r\nbody\r\n", "A").body == "body\n"
    assert replace_section("## A\r\nold\r\n", "A", "new") == "## A\nnew\n"


def test_iter_heading_lines_skips_fenced_hashes() -> None:
    headings = iter_heading_lines("## A\n```\n# B\n```\n~~~\n### C\n~~~\n#### D\n")

    assert [(h.index, h.level, h.text) for h in headings] == [(0, 2, "A"), (7, 4, "D")]
