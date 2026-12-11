# 004 — `notekeeper_core`: heading-aware Markdown chunker

## Goal & Phase Reference
**Phase 1** (`docs/ROADMAP.md` — *Phase 1*, `notekeeper_core` bullet 2) implementing **FR-A2** from `docs/ARCHITECTURE.md`.
Single outcome: `chunk_markdown(file_path, text) -> list[NoteChunk]` that splits by `H1`–`H3`, builds `Title > H2 > H3` breadcrumbs, extracts YAML + inline `#tags` and `[[wikilinks]]`, and ignores `#` inside fenced code blocks.
*Task 022 amendment:* Markdown links `[Label](target)` are now always extracted and stored as jail-safe vault-relative `.md` paths; `[[wikilinks]]` apply only with `chunk_markdown(..., wikilinks=True)` (the core default — the deployment default is `VAULT_WIKILINKS=false`).

## Dependencies
`002-core-models-and-errors.md` (for `NoteChunk`, `compute_content_hash`)

## Files to Create / Modify
* Create: `src/notekeeper_core/markdown_ast.py` (target ≤ 260 lines — `AGENTS.md` caps files at 300)
* Create: `tests/core/test_004_markdown_chunker.py`

## Step-by-Step Implementation Guide (Junior-Friendly)

### 1. Forbidden imports (this is where juniors break the rules)
`markdown_ast.py` may import **stdlib only**: `re`, `pathlib`, `dataclasses`, `typing`, plus `notekeeper_core.models`.
**Forbidden:** `yaml` / `pyyaml` (core may only pull `pydantic`), `markdown`, `commonmark`, `mistune`, anything networked. The frontmatter parser must therefore be hand-written and deliberately tiny — it only needs `tags:`.

### 2. Public API — implement exactly these signatures
```python
def chunk_markdown(file_path: str, text: str) -> list[NoteChunk]:
    """Split a note into H1-H3 sections with breadcrumbs, tags and links."""

def note_title(file_path: str) -> str:
    """Breadcrumb root: the file stem without the .md suffix."""
```

### 3. Module constants
```python
_HEADING_RE = re.compile(r"^( {0,3})(#{1,6})[ \t]+(.*?)[ \t]*#*[ \t]*$")
_FENCE_RE = re.compile(r"^( {0,3})(`{3,}|~{3,})(.*)$")
_TAG_RE = re.compile(r"(?<![\w/#])#([^\W\d_][\w\-/]*)")
_WIKILINK_RE = re.compile(r"\[\[([^\]\|#]+)(?:[#\|][^\]]*)?\]\]")
_CODE_SPAN_RE = re.compile(r"`+[^`]*`+")
_MAX_SPLIT_LEVEL = 3
```

### 4. Algorithm — implement in this order
1. **Normalise input.** Strip a leading BOM (`\ufeff`), then `text.replace("\r\n", "\n").replace("\r", "\n")`. Split into lines.
2. **Frontmatter.** If the first line is exactly `---`, scan for a closing line that is exactly `---` or `...`. If found, the block between them is frontmatter and is **excluded from every chunk body**; if not found, treat the whole file as body (do not crash).
3. **Frontmatter tags.** Hand-rolled, two supported shapes only:
   * inline: `tags: [idea, python]` or `tags: idea, python`
   * block: `tags:` followed by lines starting with `- `
   Strip quotes, strip a leading `#`, drop empties. Preserve the first spelling seen; dedupe by `casefold()`.
4. **Line scan with fence state.** Maintain `fence_char: str | None` and `fence_len: int`. A line matching `_FENCE_RE` while `fence_char is None` opens a fence (`char`, `len`); while inside, a line whose fence char matches and whose length is `>= fence_len` closes it. `~~~` and ```` ``` ```` never close each other. **While inside a fence, never treat a line as a heading and never scan it for tags or links.**
5. **Heading boundaries.** Outside fences, `_HEADING_RE` gives `level = len(hashes)`.
   * `level <= 3` → close the current section and start a new chunk.
   * `level >= 4` → keep the line as ordinary body content (no new chunk).
   * Update the breadcrumb stack: drop stack entries with `level >= current level`, then append `(level, heading_text)`.
6. **Breadcrumb string.** `" > ".join(text for _, text in stack)`. If the stack is empty (content before any heading), the breadcrumb is `note_title(file_path)`.
7. **Chunk body.** Each chunk's `content` includes the section's own heading line plus its body lines. This guarantees a chunk is never empty, so the embedding call always has non-empty input.
8. **Tags per chunk.** `file frontmatter tags ∪ inline _TAG_RE matches from that chunk's body`, with fence content excluded (step 4) and `_CODE_SPAN_RE` matches removed before tag/link scanning. Dedupe preserving order.
9. **Links per chunk.** `_WIKILINK_RE` capture groups, stored **bare** (no `[[ ]]`, no `#heading`, no `|alias`) — e.g. `[[Project X>Status]]` stores `"Project X"`. The server re-renders them as `[[...]]` later (task 012).
   *Task 022:* `_MDLINK_RE` captures `[Label](target)`; `_resolve_md_link` unquotes `%20`, strips `#fragment`/`?query`, drops schemes (a `:` in the first segment), non-`.md` targets, rooted or `../`-climbing results, and resolves the rest against the containing note's folder (`[MCP](../mcp.md)` in `Areas/it/README.md` → `"Areas/mcp.md"`). A link's label and target are opaque to the tag scanner (`[top](#heading)` is no `#heading` tag). Both syntaxes are dropped when rooted or climbing (`_jail_safe`).
10. **Finish.** Assign `chunk_index` `0..N-1` in document order; build `NoteChunk(file_path=..., heading_path=..., chunk_index=..., content=..., tags=..., outgoing_links=...)` (the hash is backfilled by `NoteChunk`).
11. A file whose body is entirely blank yields `[]` — nothing to index.

### 5. Edge cases that MUST be honoured (each is a test in step 6)
* `#` inside a fenced block is **not** a heading and **not** a tag: `# Not a heading` inside ```` ```python ````.
* A 4-backtick fence may contain a 3-backtick block; the inner fence must not close the outer one (length comparison in step 4).
* `~~~` fences behave identically to ```` ``` ````.
* **Setext headings** (`Title` followed by `=====`) are deliberately **not** supported: they stay as body text. Add a `# ponytail:` comment stating the ceiling: *"ATX headings only; upgrade path = handle `=`,`-` underline lines if users author setext notes."*
* Lines indented 4+ spaces are treated as body, not headings (`_HEADING_RE` allows at most 3 leading spaces).
* `[[Note#Heading|alias]]` contributes the link `"Note"` and must not produce a `#Heading` tag (the `(?<![\w/#])` lookbehind is what makes this work).
* `#2024` and `#123` are not tags (`[^\W\d_]` forbids a digit first).
* `https://example.com/#frag` must not yield a `#frag` tag.
* Inline code `` `#secret` `` yields no tag.
* Russian headings and tags (`#проект`, `## Статус`) must survive unchanged.

## Unit / Integration Tests to Write
`tests/core/test_004_markdown_chunker.py` — pure unit tests, no DB, no files. Feed strings; assert on the returned `NoteChunk` list.

1. `test_root_chunk_uses_file_stem_as_breadcrumb` — body before any heading → `heading_path == "Daily/2026-12-11"` stem, `chunk_index == 0`.
2. `test_h1_to_h3_each_start_a_chunk` — 3-level note → 4 chunks (root + H1 + H2 + H3), `chunk_index` contiguous `0..3`.
3. `test_breadcrumb_format_is_title_gt_h2_gt_h3` — assert exact string `"Project > Status > Now"`.
4. `test_h4_does_not_start_a_new_chunk` — `####` body stays in the H3 chunk.
5. `test_hash_inside_fenced_code_block_is_not_a_heading` — a ```` ```python ```` block containing `# Section` produces no extra chunk and the fence content is present in the chunk body.
6. `test_hash_inside_fenced_block_is_not_a_tag` — `#fake` inside a fence yields no tag.
7. `test_tilde_fence_behaves_like_backtick_fence`.
8. `test_four_backtick_fence_survives_nested_three_backtick_block`.
9. `test_frontmatter_is_excluded_from_chunk_bodies` and `test_frontmatter_inline_tags_appear_on_every_chunk`.
10. `test_frontmatter_block_list_tags_parsed` — `tags:` + `- idea` lines.
11. `test_unclosed_frontmatter_is_treated_as_body` — no exception, first line `---` present in content.
12. `test_inline_tags_extracted` — `#python #mcp` → `["python", "mcp"]`.
13. `test_tag_dedupe_case_insensitive_preserves_first_spelling`.
14. `test_digit_first_hash_is_not_a_tag` — `#2024`.
15. `test_url_fragment_is_not_a_tag`.
16. `test_wikilink_with_heading_and_alias_stores_bare_target`.
17. `test_wikilink_inside_fence_is_ignored`.
18. `test_inline_code_span_hash_is_not_a_tag`.
19. `test_setext_heading_is_not_split` — documents the unsupported case explicitly.
20. `test_heading_with_empty_body_yields_heading_line_only` — content equals the heading line.
21. `test_content_hash_matches_compute_content_hash` — assert equality with the helper from task 002.
22. `test_crlf_input_normalised` and `test_bom_stripped`.
23. `test_blank_document_returns_no_chunks` — `""` and `"   \n\n"`.
24. `test_unicode_headings_and_tags_preserved` — `## Статус`, `#проект`.
25. `test_indented_hash_is_not_a_heading` — four-space-indented `# x`.
26. *Task 022* — `test_relative_link_stored_as_vault_path`, `test_relative_link_same_folder_is_prefixed`, `test_percent_encoded_space_target_is_decoded`, `test_image_and_non_md_targets_are_ignored`, `test_anchor_only_link_is_ignored`, `test_link_escaping_the_vault_is_dropped`, `test_wikilink_ignored_when_flag_disabled`, `test_markdown_link_extracted_in_both_modes`, `test_link_inside_fence_is_ignored`, `test_link_and_tag_do_not_cross_contaminate`.

## Definition of Done (Verification Commands)
```bash
uv run ruff check . && uv run ruff format --check .
uv run mypy src tests
uv run lint-imports
uv run pytest tests/core/test_004_markdown_chunker.py -v
uv run pytest -m "not eval"
```
`AGENTS.md` requires 100% unit coverage of chunking in Phase 1 — every list above must exist and pass before task 005 starts.

## Result

**Status:** DONE — `chunk_markdown` / `note_title` implemented in `src/notekeeper_core/markdown_ast.py`
(183 lines, stdlib + `notekeeper_core.models` only) with `tests/core/test_004_markdown_chunker.py`
(27 tests). All 25 test cases from the guide are present (cases 9, 22 and 23 are split in two, giving 27).

**Gate (all green):**
```
uv run ruff check . && uv run ruff format --check .   All checks passed! / 22 files already formatted
uv run mypy src tests                                Success: no issues found in 15 source files
uv run lint-imports                                  Contracts: 2 kept, 0 broken. (core has no I/O: KEPT)
uv run pytest tests/core/test_004_markdown_chunker.py -q   27 passed
uv run pytest -m "not eval"                                67 passed
```

**Decisions / deviations worth knowing:**
* Fence closing follows step 4 literally: same fence char and closing run length `>=` opening run length.
  The info string on a *closing* line is not required to be empty, so a fence line inside a shorter fence
  never closes it and outer fences survive nested inner blocks.
* `####`+ lines are body: appended verbatim and they do **not** push onto the breadcrumb stack, so an
  `H4` cannot leak into a later `H3` breadcrumb. The guide was ambiguous here; the test locks the sane reading.
* The section's own heading line is part of `scan_lines`, so `## #tag` contributes a tag; fence lines are
  excluded from tag/link scanning but are kept in the chunk body.
* Frontmatter detection uses `.strip()` on the `---`/`...` sentinels (tolerant of trailing whitespace);
  an unclosed block is treated as body, never raises.
* Tags dedupe by `casefold()` keeping the first spelling; empty tags are dropped. Wikilinks are stored bare
  with whitespace trimmed and deduped preserving first occurrence.
* `tests/…/test_unicode_headings_and_tags_preserved` carries `# noqa: RUF001` — the Cyrillic body text is the
  subject of the test, so ruff's confusable-character warning is a false positive there.
