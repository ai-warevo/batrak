"""Hypothesis property suite for the pure Layer-0 modules (task 005b).

Every property asserts something a user could observe: no crash, no escape, no lost
bytes. Implementation details are deliberately out of scope - see `AGENTS.md` §5.
"""

from __future__ import annotations

import re

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from notekeeper_core.markdown_ast import chunk_markdown, has_frontmatter, iter_heading_lines
from notekeeper_core.models import NoteChunk, PathEscapeError, compute_content_hash
from notekeeper_core.path_jail import BLOCKED_SEGMENTS, resolve_vault_path, to_vault_relative
from notekeeper_core.section_patcher import (
    append_to_section,
    build_unified_diff,
    extract_section,
    replace_section,
)

settings.register_profile("notekeeper", max_examples=200, deadline=None, print_blob=True)
settings.load_profile("notekeeper")

NOTE_PATH = "notes/property.md"

_ANY_TEXT = st.text(max_size=400)
# Line 0 is never `---`, so the frontmatter reader cannot swallow the text.
_BODY_TEXT = _ANY_TEXT.map(lambda text: "intro\n" + text)
_SEGMENT = st.text(
    alphabet="abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_-",
    min_size=1,
    max_size=10,
)
_REL_PATH = st.lists(_SEGMENT, min_size=1, max_size=3).map(lambda parts: "/".join(parts) + ".md")
# No `#`, no blanks: a word can never open a heading or an empty section.
_WORD = st.text(alphabet="abcdefghijklmnopqrstuvwxyz0123456789_-", min_size=1, max_size=12)
_HEADING = st.text(alphabet="ABCXYZ", min_size=1, max_size=6)
# No backtick, `~`, `#`, `[` or `|`, so only the explicit fence can hide content.
_FENCE_SAFE = st.text(alphabet="abcdefghijklmnopqrstuvwxyz 0123456789_-.,:;", max_size=30)


@st.composite
def _notes(draw: st.DrawFn) -> tuple[str, str, str]:
    """A note of 1-4 unique H2 sections, the heading to target, and new content."""
    headings = draw(st.lists(_HEADING, min_size=1, max_size=4, unique=True))
    bodies = draw(
        st.lists(
            st.lists(_WORD, min_size=1, max_size=4),
            min_size=len(headings),
            max_size=len(headings),
        )
    )
    content = "\n".join(draw(st.lists(_WORD, min_size=1, max_size=3)))
    note = "".join(
        f"## {heading}\n" + "\n".join(body) + "\n"
        for heading, body in zip(headings, bodies, strict=True)
    )
    # The middle section exercises "not the last one" as soon as there are 3+.
    return note, headings[len(headings) // 2], content


def _other_headings(note: str, target: str) -> list[str]:
    return [heading.text for heading in iter_heading_lines(note) if heading.text != target]


def _fields(
    chunks: list[NoteChunk],
) -> list[tuple[str, int, str, tuple[str, ...], tuple[str, ...], str]]:
    return [
        (
            chunk.heading_path,
            chunk.chunk_index,
            chunk.content,
            tuple(chunk.tags),
            tuple(chunk.outgoing_links),
            chunk.content_hash,
        )
        for chunk in chunks
    ]


# --- markdown_ast.chunk_markdown (tasks 002 + 004) ---


@given(_ANY_TEXT)
def test_chunk_markdown_never_raises(text: str) -> None:
    assert isinstance(chunk_markdown(NOTE_PATH, text), list)


@given(_BODY_TEXT)
def test_chunk_invariants_hold(text: str) -> None:
    for index, chunk in enumerate(chunk_markdown(NOTE_PATH, text)):
        assert chunk.chunk_index == index
        assert chunk.content.strip()
        assert chunk.heading_path
        assert chunk.file_path == NOTE_PATH
        assert chunk.content_hash == compute_content_hash(chunk.heading_path, chunk.content)
        assert all(not tag.startswith("#") for tag in chunk.tags)
        assert all(not any(char.isspace() for char in tag) for tag in chunk.tags)
        assert all(
            "[[" not in link and "]]" not in link and "|" not in link and "#" not in link
            for link in chunk.outgoing_links
        )


@given(_BODY_TEXT, st.integers(min_value=1, max_value=80))
def test_every_chunk_fits_one_embedding_input(text: str, max_chars: int) -> None:
    """A chunk is what the indexer sends the embedding server as one input.

    The limit is a character count the server never sees, so the guarantee is twofold:
    no run exceeds it, and the cutting drops nothing but line breaks and blank lines.
    """
    chunks = chunk_markdown(NOTE_PATH, text, max_chars=max_chars)

    assert all(len(chunk.content) <= max_chars for chunk in chunks)
    joined = "".join(chunk.content for chunk in chunks)
    assert "".join(joined.split()) == "".join(text.split())


@given(_BODY_TEXT)
def test_links_are_vault_relative_in_both_modes(text: str) -> None:
    plain = chunk_markdown(NOTE_PATH, text, wikilinks=False)
    both = chunk_markdown(NOTE_PATH, text, wikilinks=True)
    for plain_chunk, both_chunk in zip(plain, both, strict=True):
        assert all(link.endswith(".md") for link in plain_chunk.outgoing_links)
        # The flag only adds wikilinks; it never changes or removes a Markdown link.
        plain_links = {link.casefold() for link in plain_chunk.outgoing_links}
        assert plain_links <= {link.casefold() for link in both_chunk.outgoing_links}
        for link in (*plain_chunk.outgoing_links, *both_chunk.outgoing_links):
            assert not link.startswith(("/", "../"))


# Schemes, anchors, escapes, percent-encoding and path segments a link target can carry.
_LINK_TARGET = st.text(alphabet="abc./:\\%?#- ", max_size=12)


@given(_ANY_TEXT, _LINK_TARGET)
def test_markdown_links_never_escape_the_vault(text: str, target: str) -> None:
    # `NOTE_PATH` sits one folder down: `../` stays inside, `../../` must be dropped.
    chunks = chunk_markdown(NOTE_PATH, f"[x]({target})\n{text}", wikilinks=False)
    for chunk in chunks:
        for link in chunk.outgoing_links:
            assert link.endswith(".md")
            assert not link.startswith(("/", "../"))


@given(_ANY_TEXT)
def test_chunking_is_deterministic_and_crlf_equivalent(text: str) -> None:
    lf = text.replace("\r\n", "\n").replace("\r", "\n")
    first = _fields(chunk_markdown(NOTE_PATH, lf))
    assert first == _fields(chunk_markdown(NOTE_PATH, lf))
    assert first == _fields(chunk_markdown(NOTE_PATH, lf.replace("\n", "\r\n")))


@given(_ANY_TEXT)
def test_frontmatter_is_never_indexed_and_tags_propagate(text: str) -> None:
    chunks = chunk_markdown(NOTE_PATH, f"---\ntags: [alpha]\n---\n# H\n{text}")
    assert chunks
    assert "tags: [alpha]" not in {line for chunk in chunks for line in chunk.content.splitlines()}
    assert all("alpha" in {tag.casefold() for tag in chunk.tags} for chunk in chunks)


@given(_BODY_TEXT)
def test_has_frontmatter_requires_a_closed_leading_block(body: str) -> None:
    assert has_frontmatter(body) is False  # `_BODY_TEXT` never opens with the delimiter
    assert has_frontmatter(f"---\ntags: [alpha]\n---\n{body}") is True


@given(_ANY_TEXT)
def test_unclosed_frontmatter_stays_body_text(text: str) -> None:
    opener = "---\n" + text.replace("---", "").replace("...", "")
    assert has_frontmatter(opener) is False


@given(st.lists(_FENCE_SAFE, max_size=5))
def test_fenced_content_is_opaque(lines: list[str]) -> None:
    body = "\n".join(lines)
    chunks = chunk_markdown(NOTE_PATH, f"## H\n\n```\n{body}\n```\n")

    assert chunks
    assert all(not chunk.tags for chunk in chunks)
    assert all(not chunk.outgoing_links for chunk in chunks)


# --- path_jail (task 003) ---


@given(raw=_ANY_TEXT)
def test_resolve_vault_path_never_escapes(
    raw: str, tmp_path_factory: pytest.TempPathFactory
) -> None:
    root = tmp_path_factory.mktemp("vault").resolve()
    try:
        resolved = resolve_vault_path(root, raw)
    except PathEscapeError:
        return
    assert resolved.is_relative_to(root)
    assert not set(resolved.relative_to(root).parts) & BLOCKED_SEGMENTS


@given(rel=_REL_PATH)
def test_vault_relative_round_trip(rel: str, tmp_path_factory: pytest.TempPathFactory) -> None:
    root = tmp_path_factory.mktemp("vault")
    resolved = resolve_vault_path(root, rel)

    assert resolve_vault_path(root, to_vault_relative(root, resolved)) == resolved


@given(segment=st.sampled_from(sorted(BLOCKED_SEGMENTS)), rel=_REL_PATH)
def test_blocked_segments_are_always_rejected(
    segment: str, rel: str, tmp_path_factory: pytest.TempPathFactory
) -> None:
    with pytest.raises(PathEscapeError):
        resolve_vault_path(tmp_path_factory.mktemp("vault"), f"{segment}/{rel}")


# --- section_patcher + diff (task 005) ---


@given(_notes())
def test_replace_then_extract_round_trip(note_target_content: tuple[str, str, str]) -> None:
    note, target, content = note_target_content
    before = extract_section(note, target)
    patched = replace_section(note, target, content)
    after = extract_section(patched, target)

    assert after.body.splitlines() == content.splitlines()
    assert after.heading_line == before.heading_line
    for other in _other_headings(note, target):
        assert extract_section(patched, other).full_text == extract_section(note, other).full_text


@given(_notes())
def test_append_to_section_preserves_existing_content(
    note_target_content: tuple[str, str, str],
) -> None:
    note, target, content = note_target_content
    before = extract_section(note, target)
    old_lines = before.body.splitlines()
    patched = append_to_section(note, target, content)
    body = extract_section(patched, target).body.splitlines()

    assert body[: len(old_lines)] == old_lines
    assert body[-len(content.splitlines()) :] == content.splitlines()
    assert patched.splitlines()[: before.start] == note.splitlines()[: before.start]


_HUNK = re.compile(r"^@@ -\d+(?:,\d+)? \+\d+(?:,\d+)? @@")


def _replay(diff: str, *, keep: str) -> list[str]:
    """Rebuild one side of a unified diff: keep context and `keep` (`-` or `+`) lines."""
    out: list[str] = []
    for line in diff.splitlines()[2:]:  # skip the --- / +++ headers
        if _HUNK.match(line):
            continue
        if line[:1] in {" ", keep}:
            out.append(line[1:])
    return out


@given(_ANY_TEXT, _ANY_TEXT)
def test_unified_diff_is_reversible(old: str, new: str) -> None:
    # One full-context hunk: a diff alone cannot rebuild lines outside its context.
    context = len(old.splitlines()) + len(new.splitlines()) + 1
    diff = build_unified_diff(old, new, "p.md", "H", context=context)

    assert bool(diff) == (old.splitlines() != new.splitlines())
    if not diff:
        return
    assert diff.splitlines()[0].startswith("--- a/")
    assert diff.splitlines()[1].startswith("+++ b/")
    assert _replay(diff, keep="-") == old.splitlines()
    assert _replay(diff, keep="+") == new.splitlines()
