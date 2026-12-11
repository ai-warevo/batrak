"""Unit tests for the heading-aware Markdown chunker (task 004)."""

from __future__ import annotations

from notekeeper_core.chunk_split import MAX_CHUNK_CHARS
from notekeeper_core.markdown_ast import chunk_markdown, note_title
from notekeeper_core.models import compute_content_hash


def test_root_chunk_uses_file_stem_as_breadcrumb() -> None:
    chunks = chunk_markdown("Daily/2026-12-11.md", "Loose text before any heading\n")

    assert len(chunks) == 1
    assert chunks[0].heading_path == "2026-12-11"
    assert chunks[0].chunk_index == 0
    assert note_title("Daily/2026-12-11.md") == "2026-12-11"


def test_h1_to_h3_each_start_a_chunk() -> None:
    chunks = chunk_markdown("note.md", "intro\n# A\na\n## B\nb\n### C\nc\n")

    assert [chunk.chunk_index for chunk in chunks] == [0, 1, 2, 3]
    assert [chunk.heading_path for chunk in chunks] == ["note", "A", "A > B", "A > B > C"]


def test_breadcrumb_format_is_title_gt_h2_gt_h3() -> None:
    chunks = chunk_markdown("note.md", "# Project\n## Status\n### Now\nbody\n")

    assert chunks[-1].heading_path == "Project > Status > Now"


def test_h4_does_not_start_a_new_chunk() -> None:
    chunks = chunk_markdown("note.md", "### C\n#### Deep\ndeep body\n")

    assert len(chunks) == 1
    assert chunks[0].heading_path == "C"
    assert "#### Deep" in chunks[0].content


def test_hash_inside_fenced_code_block_is_not_a_heading() -> None:
    text = "## Real\n```python\n# Section\nprint(1)\n```\n"

    chunks = chunk_markdown("note.md", text)

    assert len(chunks) == 1
    assert "# Section" in chunks[0].content
    assert "```python" in chunks[0].content


def test_hash_inside_fenced_block_is_not_a_tag() -> None:
    chunks = chunk_markdown("note.md", "## A\n```\n#fake\n```\n")

    assert chunks[0].tags == []


def test_tilde_fence_behaves_like_backtick_fence() -> None:
    chunks = chunk_markdown("note.md", "## A\n~~~\n# NotHeading\n#fake\n~~~\n")

    assert len(chunks) == 1
    assert "# NotHeading" in chunks[0].content
    assert chunks[0].tags == []


def test_four_backtick_fence_survives_nested_three_backtick_block() -> None:
    chunks = chunk_markdown("note.md", "## A\n````\n```\nnested\n```\n````\n")

    assert len(chunks) == 1
    assert "```\nnested\n```" in chunks[0].content


def test_frontmatter_is_excluded_from_chunk_bodies() -> None:
    text = "---\ntags: [idea]\ntitle: X\n---\nbody\n"

    chunks = chunk_markdown("note.md", text)

    assert len(chunks) == 1
    assert "tags:" not in chunks[0].content
    assert "title:" not in chunks[0].content
    assert chunks[0].content == "body"


def test_frontmatter_inline_tags_appear_on_every_chunk() -> None:
    text = "---\ntags: [idea, python]\n---\nbody\n# One\na\n# Two\nb\n"

    chunks = chunk_markdown("note.md", text)

    assert len(chunks) == 3
    assert all(chunk.tags == ["idea", "python"] for chunk in chunks)


def test_frontmatter_block_list_tags_parsed() -> None:
    chunks = chunk_markdown("note.md", "---\ntags:\n- idea\n- python\n---\nbody\n")

    assert chunks[0].tags == ["idea", "python"]


def test_unclosed_frontmatter_is_treated_as_body() -> None:
    chunks = chunk_markdown("note.md", "---\ntags: [x]\nbody\n")

    assert len(chunks) == 1
    assert chunks[0].content.startswith("---")


def test_inline_tags_extracted() -> None:
    chunks = chunk_markdown("note.md", "text #python #mcp\n")

    assert chunks[0].tags == ["python", "mcp"]


def test_tag_dedupe_case_insensitive_preserves_first_spelling() -> None:
    text = "---\ntags: [Python]\n---\n#python and #PYTHON and #python\n"

    chunks = chunk_markdown("note.md", text)

    assert chunks[0].tags == ["Python"]


def test_digit_first_hash_is_not_a_tag() -> None:
    chunks = chunk_markdown("note.md", "#2024 and #123 are not tags\n")

    assert chunks[0].tags == []


def test_url_fragment_is_not_a_tag() -> None:
    chunks = chunk_markdown("note.md", "see https://example.com/#frag for more\n")

    assert chunks[0].tags == []


def test_wikilink_with_heading_and_alias_stores_bare_target() -> None:
    chunks = chunk_markdown("note.md", "Link [[Note#Heading|alias]] and [[Other]]\n")

    assert chunks[0].outgoing_links == ["Note", "Other"]
    assert chunks[0].tags == []


def test_wikilink_inside_fence_is_ignored() -> None:
    chunks = chunk_markdown("note.md", "## A\n```\n[[Hidden]]\n```\n")

    assert chunks[0].outgoing_links == []


def test_inline_code_span_hash_is_not_a_tag() -> None:
    chunks = chunk_markdown("note.md", "text `#secret` here\n")

    assert chunks[0].tags == []


def test_setext_heading_is_not_split() -> None:
    chunks = chunk_markdown("note.md", "Title\n=====\nbody\n")

    assert len(chunks) == 1
    assert chunks[0].heading_path == "note"
    assert "=====" in chunks[0].content


def test_heading_with_empty_body_yields_heading_line_only() -> None:
    chunks = chunk_markdown("note.md", "# Only\n")

    assert len(chunks) == 1
    assert chunks[0].content == "# Only"


def test_content_hash_matches_compute_content_hash() -> None:
    chunk = chunk_markdown("note.md", "## A\nbody\n")[0]

    assert chunk.content_hash == compute_content_hash(chunk.heading_path, chunk.content)


def test_crlf_input_normalised() -> None:
    chunks = chunk_markdown("note.md", "# A\r\nbody\r\n")

    assert chunks[0].content == "# A\nbody"


def test_bom_stripped() -> None:
    chunks = chunk_markdown("note.md", "\ufeff# A\nbody\n")

    assert chunks[0].heading_path == "A"
    assert chunks[0].content == "# A\nbody"


def test_blank_document_returns_no_chunks() -> None:
    assert chunk_markdown("note.md", "") == []
    assert chunk_markdown("note.md", "   \n\n") == []


def test_unicode_headings_and_tags_preserved() -> None:
    # Deliberately Cyrillic: RUF001's confusable-char warning is the point here.
    chunks = chunk_markdown("note.md", "## Статус\nтекст #проект\n")  # noqa: RUF001

    assert chunks[0].heading_path == "Статус"
    assert chunks[0].tags == ["проект"]


def test_indented_hash_is_not_a_heading() -> None:
    chunks = chunk_markdown("note.md", "    # not heading\nbody\n")

    assert len(chunks) == 1
    assert chunks[0].heading_path == "note"
    assert "    # not heading" in chunks[0].content


# --- Relative Markdown links and the `wikilinks` flag (task 022) ---


def test_relative_link_stored_as_vault_path() -> None:
    chunks = chunk_markdown("Areas/it/README.md", "[MCP](../mcp.md)\n")

    assert chunks[0].outgoing_links == ["Areas/mcp.md"]


def test_relative_link_same_folder_is_prefixed() -> None:
    chunks = chunk_markdown("Projects/README.md", "[x](status.md)\n")

    assert chunks[0].outgoing_links == ["Projects/status.md"]


def test_percent_encoded_space_target_is_decoded() -> None:
    chunks = chunk_markdown("Areas/README.md", "[Home Office](Home%20Office.md)\n")

    assert chunks[0].outgoing_links == ["Areas/Home Office.md"]


def test_image_and_non_md_targets_are_ignored() -> None:
    text = "![alt](a.png) [csv](a.csv) [ext](https://x.md) [mail](mailto:a@b.md)\n"

    assert chunk_markdown("note.md", text)[0].outgoing_links == []


def test_anchor_only_link_is_ignored() -> None:
    chunks = chunk_markdown("note.md", "[top](#heading)\n")

    assert chunks[0].outgoing_links == []
    assert chunks[0].tags == []  # the fragment is not a `#heading` tag either


def test_link_escaping_the_vault_is_dropped() -> None:
    assert chunk_markdown("note.md", "[out](../../../../etc/passwd.md)\n")[0].outgoing_links == []


def test_wikilink_ignored_when_flag_disabled() -> None:
    assert chunk_markdown("note.md", "[[Note]]", wikilinks=False)[0].outgoing_links == []


def test_markdown_link_extracted_in_both_modes() -> None:
    text = "[Label](b.md)\n"

    assert chunk_markdown("note.md", text, wikilinks=True)[0].outgoing_links == ["b.md"]
    assert chunk_markdown("note.md", text, wikilinks=False)[0].outgoing_links == ["b.md"]


def test_link_inside_fence_is_ignored() -> None:
    chunks = chunk_markdown("note.md", "## A\n```\n[a](b.md)\n[[c]]\n```\nbody\n")

    assert chunks[0].outgoing_links == []


def test_link_and_tag_do_not_cross_contaminate() -> None:
    chunks = chunk_markdown("note.md", "[Tagged](a.md) #mcp\n")

    assert chunks[0].outgoing_links == ["a.md"]
    assert chunks[0].tags == ["mcp"]


# --- one chunk = one embedding input ----------------------------------------------------------------


def test_section_over_the_limit_is_cut_at_paragraphs_and_loses_nothing() -> None:
    paragraph = "word " * 199 + "word"  # 1,000 characters: two never fit one run
    note = f"# Long\n\n{paragraph}\n\n{paragraph}\n\n{paragraph} #later\n"

    chunks = chunk_markdown("note.md", note)

    # Same breadcrumb on every run; whole paragraphs; tags stay with their own run.
    assert [chunk.heading_path for chunk in chunks] == ["Long"] * 3
    assert [chunk.content for chunk in chunks] == [
        f"# Long\n\n{paragraph}",
        paragraph,
        f"{paragraph} #later",
    ]
    assert [chunk.tags for chunk in chunks] == [[], [], ["later"]]
    assert "".join("".join(c.content for c in chunks).split()) == "".join(note.split())


def test_line_over_the_limit_is_cut_where_it_falls() -> None:
    chunks = chunk_markdown("note.md", "# Huge\n\n" + "z" * 2_500 + "\n")

    assert [chunk.content for chunk in chunks] == [
        "# Huge",
        "z" * MAX_CHUNK_CHARS,
        "z" * MAX_CHUNK_CHARS,
        "z" * 100,
    ]


def test_section_within_the_limit_is_untouched() -> None:
    head = "# Fits\n\n"  # the heading line is part of the section it starts
    body = "x" * (MAX_CHUNK_CHARS - len(head))
    chunks = chunk_markdown("note.md", f"{head}{body}\n")

    assert len(chunks) == 1
    assert chunks[0].content == f"# Fits\n\n{body}"
