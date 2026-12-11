# 005b — `notekeeper_core`: Hypothesis property tests for the pure layer

## Goal & Phase Reference
**Phase 1** (`docs/ROADMAP.md` — *Phase 1*, Acceptance Criteria: *"100% unit test coverage on Markdown
chunking, code-block edge cases, section patching, unified diff generation, and path-traversal attempts"*).
Single outcome: a Hypothesis property suite that proves **totality** (never raises on arbitrary input) and
**round-trip** invariants (never loses or escapes data) for the four pure modules written in 002–005.
No new source module: `notekeeper_core` gains no code, only a dev dependency and one test module.

Property tests are the cheap half of the Phase-1 acceptance criteria: the example tests from 003–005 lock
the cases we *thought of*, properties cover the ones we did not.

## Dependencies
`002-core-models-and-errors.md`, `003-core-path-jail.md`, `004-core-markdown-chunker.md`,
`005-core-section-patcher-and-diff.md` — **hard blocker**: `section_patcher.py` must exist, otherwise the
two most valuable properties (replace→extract round trip, diff reversibility) cannot be written and would
have to be rewritten later. That is why this task sits after 005 and not before it.

## Files to Create / Modify
* Modify: `pyproject.toml` — `[dependency-groups] dev` gains `hypothesis` (via `uv add --dev`, never hand-edited)
* Modify: `.gitignore` — one line, `.hypothesis/` (Hypothesis writes its example database in the project root)
* Create: `tests/core/test_005b_property_based.py` (target ≤ 280 lines)
* Modify: `AGENTS.md` — new §5 rule (step 6)

## Step-by-Step Implementation Guide (Junior-Friendly)

### 1. Add the dependency (dev only)
```bash
uv add --dev "hypothesis>=6.170,<7"
uv run python -c "import hypothesis; print(hypothesis.__version__)"
```
* Verified against PyPI on 2026-12-10: latest is **6.170.40**, `requires_python >=3.11` (fine on 3.12).
* **Do not** add it to `src/*/pyproject.toml`. Hypothesis is imported by `tests/` only; `notekeeper_core`
  still imports pydantic + stdlib and the `import-linter` contract "core has no I/O dependencies" stays KEPT.
* Add `.hypothesis/` to the `# Python / uv` block of `.gitignore`, then `git status` must show **no**
  `.hypothesis/` directory after a test run.

### 2. Suite settings — two lines at module top, no `conftest.py`
```python
from hypothesis import given, settings, strategies as st

settings.register_profile("notekeeper", max_examples=200, deadline=None, print_blob=True)
settings.load_profile("notekeeper")
```
* `deadline=None` — CI machines stall; a timing assertion is not what these tests check.
* `print_blob=True` — a failure prints a pasteable `@reproduce_failure` blob, so the example database is a
  convenience and not the only way to replay.
* Total runtime of this file must stay **under 5 s** (`uv run pytest tests/core/test_005b_property_based.py -q`
  is part of the default gate, `pytest -m "not eval"`).

### 3. Shared strategies (keep them at the top, reused by several properties)
```python
_ANY_TEXT = st.text(max_size=400)                     # excludes surrogates by default
_SEGMENT = st.text(alphabet="abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_-",
                   min_size=1, max_size=10)
_REL_PATH = st.lists(_SEGMENT, min_size=1, max_size=3).map(lambda parts: "/".join(parts) + ".md")
```
* `_SEGMENT` deliberately has **no space, no dot, no slash**: that keeps `..`, `.git` and blank names out of
  the "happy path" strategy, so the round-trip property tests the normaliser and not the blocklist.
* Use **plain `st.text()`**, not `st.characters(blacklist_categories=…)`: the `blacklist_*`/`whitelist_*`
  arguments are deprecated in Hypothesis ≥ 6.102 (renamed `exclude_*`/`include_*`) and raising a
  `HypothesisDeprecationWarning` would fail a future gate.

### 4. Properties — `markdown_ast.chunk_markdown` (files/tasks 002 + 004)

| # | Test name | Invariant |
| :- | :-- | :-- |
| 1 | `test_chunk_markdown_never_raises` | Totality: any `_ANY_TEXT` returns a list. A parser that throws on a lone `~` or a 3-heading deep fence is a crash in the indexer, not an "edge case". |
| 2 | `test_chunk_invariants_hold` | For the same input: `chunk_index` is exactly `0..N-1`; every `content` is non-empty; `heading_path` non-empty; `content_hash == compute_content_hash(heading_path, content)`; every `file_path` equals the input path; no tag starts with `#` or contains whitespace; no `outgoing_links` entry contains `[[`, `]]`, a pipe character or `#`. *Task 022:* in both modes no link starts with `/` or `../`, every Markdown-link value ends in `.md` or is a bare wikilink target, and a planted arbitrary link target never emits a path that escapes the vault. |
| 3 | `test_chunking_is_deterministic_and_crlf_equivalent` | `chunk_markdown(p, t)` twice → identical field tuples, **and** `chunk_markdown(p, t.replace("\n", "\r\n"))` → identical field tuples. Compare with a helper returning `[(c.heading_path, c.chunk_index, c.content, tuple(c.tags), tuple(c.outgoing_links), c.content_hash) for c in chunks]`. |
| 4 | `test_frontmatter_is_never_indexed_and_tags_propagate` | Prefix any text with `---\ntags: [alpha]\n---\n`: no chunk body contains the frontmatter lines, and every chunk has `alpha` in `{t.casefold() for t in chunk.tags}`. |
| 5 | `test_fenced_content_is_opaque` | For body lines built from an alphabet without backtick, `~`, `#`, `[`, `]` and pipe: build `"## H"`, a blank line, then `body` wrapped in a plain triple-backtick fence — the result has **only** empty tags and links, i.e. the fence hides headings, tags and wikilinks from the scanner. |

### 5. Properties — `path_jail` (task 003), `section_patcher` + diff (task 005)

| # | Test name | Invariant |
| :- | :-- | :-- |
| 6 | `test_resolve_vault_path_never_escapes` | For arbitrary `_ANY_TEXT`: either `PathEscapeError` is raised, or the result `is_relative_to(tmp_path.resolve())` **and** its relative parts contain none of `BLOCKED_SEGMENTS`. This is the security contract of `AGENTS.md §3` — assert the disjunction, never just "it returned something". |
| 7 | `test_vault_relative_round_trip` | For `_REL_PATH`: `resolve_vault_path(root, p)` → `to_vault_relative` → `resolve_vault_path` again returns the same absolute path. Catches normalisation drift (trailing spaces, `./`, backslashes) that would otherwise split one file into two DB rows. |
| 8 | `test_blocked_segments_are_always_rejected` | For each of `.git`, `.obsidian`, `.trash` and any `_REL_PATH` prefix: `resolve_vault_path(root, f"{segment}/{p}")` raises `PathEscapeError`. |
| 9 | `test_replace_then_extract_round_trip` | Build a note from 1–4 unique H2 headings with arbitrary bodies; pick one heading; `replace_section` it; then `extract_section` returns `body.splitlines() == new_content.splitlines()`, the heading line is byte-identical, and every **other** section's `full_text` is unchanged. |
| 10 | `test_append_to_section_preserves_existing_content` | Same generated note: `append_to_section` → re-extracted `body.splitlines()` **starts with** the old body lines and **ends with** `content.splitlines()`; the prefix of the document before the section is byte-identical (no silent reformat of the rest of the file). |
| 11 | `test_unified_diff_is_reversible` | For arbitrary `old`/`new`: `build_unified_diff(old, new, "p.md", "H") == ""` **iff** `old.splitlines() == new.splitlines()`; otherwise lines `[0]`/`[1]` start with `--- a/` / `+++ b/`, and replaying the diff reconstructs both sides exactly (helper below). |

Replay helper — write it once, ~10 lines, and keep it in the test module:
```python
_HUNK = re.compile(r"^@@ -\d+(?:,\d+)? \+\d+(?:,\d+)? @@")

def _replay(diff: str, *, keep: str) -> list[str]:
    """Rebuild one side of a unified diff: keep ' ' context and `keep` ('-' or '+') lines."""
    lines = diff.splitlines()[2:]  # skip --- / +++ headers, which a '+' content line could mimic
    out: list[str] = []
    for line in lines:
        if _HUNK.match(line):
            continue
        if line[:1] == " " or line[:1] == keep:
            out.append(line[1:])
    return out
```
Assert `_replay(diff, keep="-") == old.splitlines()` and `_replay(diff, keep="+") == new.splitlines()`.

**Known behaviour this property pins down (already true of task 005's `difflib` implementation):** a change
that only differs in the **trailing newline** produces `""`, because `build_unified_diff` compares
`splitlines()`. The `iff` above is written on `splitlines()` on purpose — do not "fix" it by asserting on raw
strings, and do not change 005 to satisfy a wrong assertion.

### 6. Rule of the suite (this is what `AGENTS.md §5` enforces)
A property must assert something a user could observe — *does not crash*, *does not escape*, *does not lose
bytes*. **Never** re-state the implementation (e.g. "the fence length comparison is `>=`"), and never assert
on internals such as `_Section` or `_normalise`. If a property only fails when a private variable changes,
delete it.

### 7. Add the standing rule to `AGENTS.md`
Append a new section after §4:

```markdown
## 5. Property Tests for Pure Code
Every pure function in `notekeeper_core` that parses, validates, or rewrites text or paths
(`resolve_vault_path`, `chunk_markdown`, `iter_heading_lines`, `extract_section`,
`append_to_section`, `replace_section`, `build_unified_diff`, and anything added later) MUST ship at
least one Hypothesis property in `tests/core/test_005b_property_based.py` (or an adjacent
`tests/core/test_property_*.py` once that file exceeds 300 lines) asserting **totality** (no exception
on arbitrary input) or a **round-trip** invariant. Example-based tests alone are not sufficient for
this layer. Hypothesis is a dev dependency only — `src/notekeeper_core` must never import it.
```

## Definition of Done (Verification Commands)
```bash
uv run pytest tests/core/test_005b_property_based.py -v      # 11 properties, < 5 s
uv run ruff check . && uv run ruff format --check .
uv run mypy src tests
uv run lint-imports
uv run pytest -m "not eval"
git status --short                                           # no .hypothesis/
```
`mypy --strict` applies to `tests/**`: every test def needs `-> None` and every helper a full annotation.
`ruff` runs `B`/`SIM`/`RUF` on this file too — a `lambda` inside `.map()` is fine, a bare `assert` is fine.

## Result

**Status:** DONE — 11 Hypothesis properties in `tests/core/test_005b_property_based.py` (225 lines,
one per case in steps 4–5), `hypothesis` 6.170.40 as a dev-only dependency, `.hypothesis/` ignored,
and the new `AGENTS.md` §5 rule. The whole file runs in **2.7 s** at `max_examples=200` with
`deadline=None` and `print_blob=True`.

**The properties earned their keep — two real defects found and fixed:**
1. `resolve_vault_path` on a path containing a NUL byte raised a bare `ValueError` out of
   `Path.resolve()` (`lstat: embedded null character in path`), which the tool layer would have
   reported as `UNEXPECTED` instead of a path-escape. `_reject_raw` now rejects it as
   `PathEscapeError` (`path_jail.py`, +4 lines).
2. `_WIKILINK_RE` allowed `[` inside a link target, so `[[[[x]]` produced the link `[[x` — delimiters
   included — in `outgoing_links`. The character class is now `[^\[\]|#]+` (`markdown_ast.py`, one
   line). The 89 pre-existing example tests (004/005) still pass unchanged.
3. *Task 022:* `_jail_safe` also drops rooted or climbing wikilink targets (`[[../x]]`, `[[/x]]`), so the
   same no-escape invariant holds for both link syntaxes — `test_links_are_vault_relative_in_both_modes`
   and `test_markdown_links_never_escape_the_vault` (a planted arbitrary target, `wikilinks=False`).

**Gate (all green):**
```
uv run pytest tests/core/test_005b_property_based.py -q   11 passed in 2.66 s
uv run ruff check . && uv run ruff format --check .      All checks passed! / 25 files already formatted
uv run mypy src tests                                    Success: no issues found in 18 source files
uv run lint-imports                                      Contracts: 2 kept, 0 broken.
uv run pytest -m "not eval"                              100 passed
git status --short                                       no .hypothesis/ (git check-ignore: .gitignore:83)
```

**Decisions / deviations worth knowing:**
* The three fixture-using properties pass their generated argument **by keyword**
  (`@given(raw=_ANY_TEXT)`). Positional `@given` arguments bind to the *last* positional parameters,
  so `@given(_ANY_TEXT)` next to `tmp_path_factory` was bound to the fixture and pytest failed with
  `fixture 'raw' not found`. `tmp_path_factory` (session-scoped) is used instead of `tmp_path`
  because Hypothesis fails the `function_scoped_fixture` health check for function-scoped fixtures.
* Diff reversibility builds **one full-context hunk**: `context=len(old.splitlines()) +
  len(new.splitlines()) + 1`. The replay helper from the guide cannot rebuild lines outside a 3-line
  context window — a diff never contains them — so with the default context the assertion is false
  for any note with more than three unchanged lines between changes. With full context both sides
  reconstruct exactly, which is the invariant worth pinning. The `iff` on `splitlines()` is kept as
  written, so a trailing-newline-only change still yields `""`.
* The CRLF twin is built from the LF-normalised text (`\r\n`/`\r` → `\n`, then `\n` → `\r\n`).
  Naively replacing `\n` in raw text turns an existing `\r\n` into `\r\r\n` — an extra blank
  line — so the comparison would fail for textual reasons rather than chunker reasons.
* `test_chunk_invariants_hold` feeds `_BODY_TEXT` (`"intro\n" + text`), not raw text. A text opening
  with `---` is frontmatter, and the hand-rolled `tags:` reader deliberately keeps `tags: a b` as one
  tag containing a space; "no tag contains whitespace" is a guarantee of the `#tag` scanner, not of
  user-written frontmatter. Line 0 is therefore never `---`, and the property still fuzzes the whole
  body.
* `_notes()` generates 1–4 unique H2 sections with word bodies (no `#`, no blank line, so a body can
  never open a heading or empty its section) and targets the **middle** heading, so 3–4 section notes
  exercise a section with a sibling on both sides.
