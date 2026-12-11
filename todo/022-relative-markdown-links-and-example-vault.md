# 022 — Relative Markdown links as the default link format + sanitized `examples/vault/`

## Goal & Phase Reference
**Cross-cutting amendment to Phase 1** (`docs/ROADMAP.md` — *Phase 1*, `notekeeper_core` bullet 2;
**FR-A2** in `docs/ARCHITECTURE.md`), touching the Phase 2 indexer (FR-A1), the Phase 3 read tool
(`search_vault` in `docs/MCP_CONTRACT.md` §1) and the Phase 4 eval suite (task `020`).

Single outcome: the index understands the link format the vault actually uses — **standard relative
Markdown links** `[Label](path.md)` — while `[[wikilinks]]` recognition becomes an explicit
**opt-in flag** (`VAULT_WIKILINKS`, default `false`), and the repository ships a 100 % fictional
`examples/vault/` that mirrors the reference Obsidian layout and is wired into the tests, the Evals
and the docs.

### Why this is a code fix, not a docs edit
The reference vault (`~/workspace/__vault/.obsidian/app.json`) is configured with

```json
{ "useMarkdownLinks": true, "newLinkFormat": "relative", "attachmentFolderPath": "./__attachments" }
```

i.e. *Use [[Wikilinks]]* is **off** and every link on disk is `[Label](relative/path.md)`. Today
`_WIKILINK_RE` (`src/notekeeper_core/markdown_ast.py:22`) is the only extractor, and
`src/notekeeper_mcp/server.py:159` re-renders every hit as `[[Target]]`. Against a real vault of this
shape `outgoing_links` is therefore **always empty** and UC-02-03 in `docs/TEST_SCENARIOS.md` is
unreachable. Notes must also stay navigable outside Obsidian — that is the point of relative links.

### Success criteria
1. `chunk_markdown("Areas/it/README.md", "[MCP](../mcp.md)")` → `outgoing_links == ["Areas/mcp.md"]`:
   a **vault-relative path** that can be passed straight back to `read_note(path=...)`.
2. `VAULT_WIKILINKS=true` restores `[[Target]]` extraction and rendering; with `false` (default) a
   `[[...]]` occurrence contributes **nothing** to `outgoing_links`.
3. Markdown links are extracted in **both** modes (the flag toggles wikilinks only).
4. `grep -rn '\[\[' examples/vault --include='*.md'` → zero hits; every relative link in the fixture
   resolves to a file that exists.
5. `tests/core/test_examples_vault_contract.py` passes in the default gate; the four `AGENTS.md §4`
   commands stay green.

## Dependencies
Already-complete predecessors: `004-core-markdown-chunker.md` (the parser), `006-mcp-settings-compose-and-schema.md`
(`Settings`, `.env.example`, compose), `009-indexer-startup-scan-and-watcher.md` (the only production
`chunk_markdown` call site), `012-mcp-server-read-tools.md` (`search_vault` rendering),
`020-eval-suite.md` (`seed_vault`). Task **021 is not a dependency**; if 021 has already landed,
re-check its `observability.py` hooks against the changed `AppContext`.

## Files to Create / Modify
| Path | Action | Purpose |
| :--- | :--- | :--- |
| `src/notekeeper_core/markdown_ast.py` | modify | `_MDLINK_RE`, `_resolve_md_link()`, `chunk_markdown(..., wikilinks=)`, `_extract(..., wikilinks=)` |
| `src/notekeeper_mcp/config.py` | modify | `vault_wikilinks: bool = Field(default=False)` |
| `src/notekeeper_mcp/indexer/watcher.py` | modify | `VaultIndexer(..., wikilinks=)` → `chunk_markdown(rel, text, wikilinks=…)` |
| `src/notekeeper_mcp/server.py` | modify | `AppContext.wikilinks`; format-aware `Links:` line in `search_vault` |
| `.env.example` | modify | `VAULT_WIKILINKS=false` under the `VAULT_*` block |
| `docker-compose.yml` | modify | `VAULT_WIKILINKS: "false"` in the **mcp** service env only |
| `.dockerignore` | modify | `examples` (build context needs no fixtures) |
| `examples/vault/**` | create | sanitized fictional PARA vault (see §5) |
| `tests/core/test_004_markdown_chunker.py` | modify | Markdown-link + flag tests (items 1–10 of the test list) |
| `tests/core/test_examples_vault_contract.py` | create | fixture contract: no wikilinks, link integrity, flag equivalence |
| `tests/core/test_005b_property_based.py` | modify | link invariants for the new extractor (totality + no jail escape) |
| `tests/mcp/test_006_config.py` | modify | `VAULT_WIKILINKS` env read + documented default |
| `tests/mcp/test_007_sync.py` | modify | both link forms round-trip through `note_chunks` |
| `tests/mcp/test_012_server_read.py` | modify | rendered link format in both modes |
| `tests/mcp/test_019_compose_contract.py` | modify | env var present in mcp / absent in bot; `examples` ignored |
| `tests/evals/conftest.py` | modify | seeds read from `examples/vault/`; nested daily path; explicit `VAULT_WIKILINKS` |
| `AGENTS.md` | modify | new §2 bullet **Link Format & Vault Fixture** |
| `README.md`, `docs/ARCHITECTURE.md`, `docs/MCP_CONTRACT.md`, `docs/ROADMAP.md`, `docs/TEST_SCENARIOS.md` | modify | wikilink-only wording → relative links + flag (§6) |
| `todo/004-…md`, `todo/005b-…md`, `todo/006-…md`, `todo/007-…md`, `todo/012-…md`, `todo/020-…md`, `todo/README.md` | modify | specs that prescribe the old behavior |

This task deliberately spans more than 3 source modules — the same exception class recorded for
`005b` and `021` in `todo/README.md`: a link format is one contract shared by parser, settings,
transport and docs, and a partial change ships an index that still cannot see real vaults.

## Step-by-Step Implementation Guide (Junior-Friendly)

### 1. Public API — the two changed signatures
```python
def chunk_markdown(file_path: str, text: str, *, wikilinks: bool = True) -> list[NoteChunk]:
    """Split a note into H1-H3 sections with breadcrumbs, tags and links.

    Markdown links are always extracted; `[[wikilinks]]` only when `wikilinks` is True.
    """

def _extract(text_lines: list[str], file_path: str, *, wikilinks: bool) -> tuple[list[str], list[str]]:
```
**Keep the core default `True`.** It is the permissive parser default and it is what keeps
`test_wikilink_with_heading_and_alias_stores_bare_target`, `test_005b`'s link invariant and
`test_007_sync`'s `TEXT_RU` green without editing their intent. The *deployment* default is
`False` — set in `notekeeper_mcp`, not in `notekeeper_core`.

### 2. Storage semantics of `outgoing_links` — one deliberate asymmetry
| Source syntax | Stored value | Why |
| :--- | :--- | :--- |
| `[Label](../health.md)` in `Areas/it/README.md` | `"Areas/health.md"` | resolvable → jail-safe, `read_note`-ready |
| `[[Note#Heading\|alias]]` | `"Note"` (bare, unchanged) | a note *name*; only Obsidian's index can resolve it to a path |
| `![alt](x.png)`, `[a](https://x.md)`, `[a](y.csv)`, `[a](#h)` | *nothing* | not a note |

This asymmetry must be written down in `docs/ARCHITECTURE.md` and `docs/MCP_CONTRACT.md` (§6), because
it is observable in `note_chunks.outgoing_links`. Rows already written by the wikilink parser stay
valid — **no migration**, `TEXT[]` holds both shapes, and `idx_chunks_links` is unaffected.

### 3. Markdown-link extraction — the exact rules
Add next to `_WIKILINK_RE`:
```python
# `(?<!!)` skips image syntax: an attachment is not an outgoing note link.
_MDLINK_RE = re.compile(r"(?<!!)\[[^\]]*\]\(\s*<?([^)\s>]+)>?(?:\s+[\"'][^)]*[\"'])?[^)]*\)")
```
`_resolve_md_link(file_path: str, target: str) -> str | None` — return `None` to drop the link:
1. `unquote()` the target (`urllib.parse`, stdlib) — the fixture contains `Home%20Office.md`.
2. Strip a trailing `#fragment` / `?query`. A target that *is only* `#anchor` → `None`.
3. Reject any scheme: `"scheme:"` in the first path segment (`https:`, `mailto:`, `tg:`) → `None`.
4. Case-insensitive require the target to end in `.md`; anything else (images, `.csv`, `.pdf`) → `None`.
5. Reject absolute (`/…`) and drive-prefixed (`C:\`) targets → `None`.
6. Resolve against the **containing note's folder**:
   `posixpath.normpath(posixpath.join(posixpath.dirname(file_path), target.replace("\\", "/")))`.
7. If the result starts with `../`, equals `.` or is empty → `None`. Untrusted note content must never
   be able to emit a path that leaves the jail (parity with `AGENTS.md §3`, `resolve_vault_path`).
8. Return the normalized forward-slash path.

Scanning stays exactly as it is today: `_extract` runs over `section.scan_lines` (fence-excluded) with
`_CODE_SPAN_RE` scrubbed out, so `` `[x](y.md)` `` and a link inside a fenced block are not links.
Keep `_dedupe` order-stable (assertions such as `["Note", "Other"]` depend on first-seen order).

Add the ceiling comment:
```python
# ponytail: `.md` targets only; upgrade path = a filename index for extension-less Obsidian links.
```

### 4. Settings → indexer → server plumbing
* `config.py`: `vault_wikilinks: bool = Field(default=False)` (maps `VAULT_WIKILINKS`).
* `indexer/watcher.py`: `def __init__(self, pool, embedder, vault_root, *, wikilinks: bool = False)`;
  store `self._wikilinks`; pass it at the **only** production call site (`chunk_markdown(rel, text,
  wikilinks=self._wikilinks)`, currently `watcher.py:105`). `EXCLUDED_DIR_NAMES` already hides
  `.obsidian` / `.trash` / `.git` — leave it, `examples/vault/.obsidian` exists to prove it works.
* `server.py`: add `wikilinks: bool` to `AppContext`, set it in `_lifespan` from `settings.vault_wikilinks`
  (both on `VaultIndexer(...)` and on the returned `AppContext(...)`). Replace the hard-coded render:
  ```python
  def _render_links(links: list[str], *, wikilinks: bool) -> str:
      if wikilinks:
          return " ".join(f"[[{link}]]" for link in links)
      return " ".join(f"[{Path(link).stem}]({quote(link)})" for link in links)
  ```
  (`urllib.parse.quote` keeps a spaced path a valid CommonMark target and round-trips through step 3.)
  **The `Links:` line stays inside the `<vault_note>` frame** — task 012's deviation note is a security
  decision, do not "fix" it back into a trailing line after `</vault_note>`.
* `.env.example` / `docker-compose.yml`: the flag exists only on the MCP side; the bot forwards text and
  never parses. `server.py` is the largest file in the package — check `wc -l` stays ≤ 300.

### 5. `examples/vault/` — the sanitized fixture
Mirror of `__vault`'s **structure and formatting only**. Never copy content, names, proxies, tokens,
CSV stats, `.docx`/`.zip`/`.png`, `Scripts/*.js`, `dataviewjs` blocks or CSS snippets from the real
vault. Every note is fictional; the root `README.md` says so in one line.

```
examples/vault/
├── .gitignore                      # workspace.json, plugins/*, .trash/, error_*.md, .DS_Store
├── .obsidian/
│   ├── app.json                    # useMarkdownLinks: true, newLinkFormat: relative,
│   │                               #   attachmentFolderPath: "./__attachments", newFileFolderPath: "00_New_Notes",
│   │                               #   alwaysUpdateLinks: true, showLineNumber: true, livePreview: false, promptDelete: false
│   ├── appearance.json             # theme + baseFontSize only (no snippets we do not ship)
│   ├── daily-notes.json            # {"folder": "Daily/2026", "template": "Templates/Daily"}
│   └── templates.json              # {"folder": "Templates"}
├── README.md                       # tags: [type/dashboard, overview]
├── tasks.md                        # 📋 TO DO / 🏗️ IN PROGRESS / ✅ DONE, links as `- [ ] [Label](Projects/…md)`
├── 00_New_Notes/inbox.md           # capture note; block-list tags
├── Projects/
│   ├── README.md                   # MOC → [Demo](Demo.md), [Orbit Dashboard](orbit-dashboard/README.md)
│   ├── Demo.md                     # EVAL SEED (byte-identical to conftest.DEMO_TEXT)
│   └── orbit-dashboard/{README.md,status.md}
├── Areas/
│   ├── README.md                   # tags: [area/moc, type/dashboard]
│   ├── fitness/{README.md,plan.md} # plan.md has Cyrillic headings + #проект
│   ├── Home Office.md              # space in filename → %20 round-trip
│   └── kitchen.md                  # reached via ../ from Areas/fitness/plan.md
├── Resources/
│   ├── README.md                   # tags: [type/moc, type/dashboard]
│   ├── obsidian/{README.md,settings.md}   # tags: [resource/obsidian, …] + aliases
│   └── Telegram.md                 # tags: [resource/telegram, type/notes]
├── Daily/2026/{2026-12-09.md,2026-12-11.md}   # 2026-12-11.md is the EVAL SEED token carrier
└── Templates/{Daily.md,Kanban.md}
```

Authoring rules (they are what §7 asserts):
* **Links:** only `[Label](relative/path.md)`; slash-separated; include at least one `../` crossing,
  one `%20` target and one link whose target is in another PARA folder. No `[[...]]`, no images,
  no external URLs in `outgoing_links` position (one `https://example.com` in body prose is allowed and
  must be ignored by the parser).
* **Frontmatter:** `created_at` / `updated_at` in the reference's `DD.MM.YYYY HH:MM:SS` form; tags
  hierarchical with slashes (`resource/obsidian`, `project/orbit-dashboard`, `area/fitness`,
  `type/moc`, `type/dashboard`, `daily`, `year2026`, `December_2026`). Use **both** YAML shapes —
  block list (`tags:` + `- resource/obsidian`) and inline flow list (`tags: [type/moc, type/dashboard]`) —
  so `_frontmatter_tags` keeps covering both branches.
* **Parser edge cases, deliberately present:** one **untagged** (or ```text) fenced block containing
  `# not a heading`, `[[Fake Wikilink]]` and `[fake](Nowhere.md)` — none of them may reach tags or links;
  one inline code span `` `#secret` ``; a `#2024` digit-first hash; a `https://example.com/#frag` URL;
  Cyrillic headings. Do **not** use ```python fences: unlike `todo/`, `examples/` is inside ruff's
  reach (`pyproject.toml` `extend-exclude = ["todo"]` only), so `ruff format --check .` would reformat them.
* `ZEBRA-7421` appears **exactly once** in the whole tree, in `Daily/2026/2026-12-11.md`.

The two eval-seed files are load-bearing — reproduce them byte-for-byte (moved out of
`tests/evals/conftest.py:48-71`, with the daily re-nested):

`Projects/Demo.md`
```markdown
---
title: Demo
tags: [project/orbit-dashboard, type/demo]
---

# Demo

## Status

In progress.

## Notes

Keep the weekly sync on Fridays. See [Orbit Dashboard](orbit-dashboard/README.md).
```

`Daily/2026/2026-12-11.md`
```markdown
---
tags:
  - daily
  - year2026
  - December_2026
created_at: 11.12.2026 09:41:30
updated_at: 11.12.2026 15:18:50
---
# Daily 2026-12-11

The deploy token for the staging cluster is ZEBRA-7421.

## Log

Reviewed [Orbit Dashboard](../../Projects/orbit-dashboard/status.md).

## Notes
```
(`test_020_model_evals.py` asserts the `Status` and `Notes` bodies of `Demo.md` independently, so extra
sections/links elsewhere in the file are safe; the trailing newline of both files is part of the
byte-identity contract.)

### 6. Docs & spec sweep — exact replacements
Re-grep `'\[\['` before editing; line numbers shift. The only surviving `[[` hits must be
`[[tool.mypy.overrides]]` / `[[tool.importlinter.contracts]]` (TOML), `Callable[[…], …]` (Python),
`inline_keyboard=[[…]]` and `[[0.1]*768 …]` — those are **not** wikilinks, leave them alone.

| File | Current | New |
| :--- | :--- | :--- |
| `AGENTS.md` §2 | *(absent)* | add bullet **Link Format & Vault Fixture**: notes are authored with standard relative Markdown links (`[Label](path.md)`, slash-separated), because the vault disables *Use [[Wikilinks]]*; `[[wikilinks]]` extraction/rendering is opt-in via `VAULT_WIKILINKS` (default `false`); tags are hierarchical with slashes (`resource/obsidian`, `type/moc`, `project/<name>`); `examples/vault/` is the sanitized fictional fixture — never commit real personal content, attachments or binaries there |
| `README.md` L16 | `preserving YAML frontmatter, tags, and ` ``[[wikilinks]]`` | `preserving YAML frontmatter, hierarchical ` `/`-tags ` and relative Markdown links (`[[wikilinks]]` only when `VAULT_WIKILINKS=true`)`; add `examples/vault/` to the layout/quickstart mention |
| `docs/ARCHITECTURE.md` L13 (FR-A2) | `` `#tags`, and `[[wikilinks]]` `` | `` `#tags`, and relative Markdown links; `[[wikilinks]]` are opt-in via `VAULT_WIKILINKS` (default off) ``; add the §2 storage-semantics sentence |
| `docs/ARCHITECTURE.md` L168 | `# Heading-aware chunker (H1-H3), frontmatter, tags, [[links]]` | `…, links: relative Markdown (wikilinks behind VAULT_WIKILINKS)`; add `examples/vault/` to the layout block |
| `docs/ARCHITECTURE.md` L213 (Flow A 2) | `extracts YAML/inline ` `#tags` ` and ` ``[[wikilinks]]`` | `extracts YAML/inline ` `#tags` `, relative Markdown links (vault-resolved `.md` paths) and, when enabled, ` ``[[wikilinks]]`` |
| `docs/MCP_CONTRACT.md` L13 | `outgoing ` ``[[wikilinks]]`` | `outgoing links rendered as `[Label](path.md)` (as `[[Target]]` when `VAULT_WIKILINKS=true`)` |
| `docs/MCP_CONTRACT.md` L18 | `"Daily/2026-12-11.md"` | `"Daily/2026/2026-12-11.md"` (matches `daily-notes.json`) |
| `docs/ROADMAP.md` L10 | `inline ` `#tags` `, and ` ``[[wikilinks]]`` | `relative Markdown links and optional ` ``[[wikilinks]]``; add an acceptance line: link extraction normalizes `../` and `%20`, wikilinks behind a flag, `examples/vault/` contract test passes |
| `docs/TEST_SCENARIOS.md` Conventions | — | `examples/vault/` is the shared sanitized fixture; default link format is relative Markdown |
| `docs/TEST_SCENARIOS.md` UC-02-03 | `"Что связано с [[MCP Server]]?"` + wikilink targets | prompt `"Что связано с Projects/orbit-dashboard/README.md?"`; expected: links stored as vault-relative paths the model feeds back into `read_note`; targets `test_relative_link_stored_as_vault_path`, `test_examples_vault_contract.py::test_every_outgoing_link_resolves_to_an_existing_note`, `test_search_vault_renders_relative_markdown_links` |
| `docs/TEST_SCENARIOS.md` UC-01-02 / UC-01-04 / UC-02-01 | `Daily/2026-12-11.md`, seed token location | `Daily/2026/2026-12-11.md`; token lives in `examples/vault/Daily/2026/2026-12-11.md` |
| `todo/004-…md` L5, rule 9, edge cases, test list | wikilink-only spec | both syntaxes + §3 normalization + per-mode storage; keep the historical text style of the file |
| `todo/005b-…md` invariant row 2 + L151 | no `[[`/`]]`/`|`/`#` in links | same, plus: every link ends in `.md` or is a bare wikilink target; never starts with `../` or `/` |
| `todo/006-…md` settings/env list | — | `VAULT_WIKILINKS` (default `false`) |
| `todo/007-…md` test 17 | `[[wikilink]]` round-trip | `[[wikilink]]` **and** relative `[markdown](link.md)` round-trip |
| `todo/012-…md` §6 step 4 + deviation note | `as ` ``[[Target]]`` | format-aware render; `AppContext.wikilinks` in the §2 context list |
| `todo/020-…md` §2 + L80 | hand-written seeds | seeds are read from `examples/vault/`; nested `Daily/2026/…`; child env pins `VAULT_WIKILINKS=false` |
| `todo/README.md` | — | **Addendum** table row for `022` + a short *Sanitized vault fixture* note (see §8) |

### 7. Evals wiring — minimal on purpose
`tests/evals/conftest.py`:
```python
EXAMPLES_VAULT = Path(__file__).resolve().parents[2] / "examples" / "vault"
DEMO_REL = "Projects/Demo.md"
DAILY_REL = "Daily/2026/2026-12-11.md"
DEMO_TEXT = (EXAMPLES_VAULT / DEMO_REL).read_text(encoding="utf-8")
DAILY_TEXT = (EXAMPLES_VAULT / DAILY_REL).read_text(encoding="utf-8")
```
`LONG_REL` / `LONG_TEXT` stay generated in code (20 KB of filler does not belong in a committed
fixture), and `seed_vault` keeps writing **only those three files**.

**Do not copy the whole `examples/vault/` tree into the eval vault.** `test_simple_question_selects_no_tool`
asserts *zero* tool calls for a question answerable from the seeded note; every extra indexed note
makes a live model more likely to search, which turns a deterministic gate into a coin flip. The rest
of the tree is covered offline by `tests/core/test_examples_vault_contract.py`.

Add `"VAULT_WIKILINKS": "false"` to `eval_server`'s env dict: the child process inherits the developer's
repo `.env`, and an unset var would let a local `true` silently change what the model sees.

## Unit / Integration Tests to Write

**`tests/core/test_004_markdown_chunker.py`** (pure, no DB, no files):
1. `test_relative_link_stored_as_vault_path` — `[MCP](../mcp.md)` in `Areas/it/README.md` → `["Areas/mcp.md"]`.
2. `test_relative_link_same_folder_is_prefixed` — `[x](status.md)` in `Projects/README.md` → `["Projects/status.md"]`.
3. `test_percent_encoded_space_target_is_decoded` — `[Home Office](Home%20Office.md)` → unquoted name.
4. `test_image_and_non_md_targets_are_ignored` — `![alt](a.png)`, `[csv](a.csv)`, `[ext](https://x.md)`.
5. `test_anchor_only_link_is_ignored` — `[top](#heading)`.
6. `test_link_escaping_the_vault_is_dropped` — `[out](../../../../etc/passwd.md)` → `[]`.
7. `test_wikilink_ignored_when_flag_disabled` — `chunk_markdown("n.md", "[[Note]]", wikilinks=False)` → `[]`.
8. `test_markdown_link_extracted_in_both_modes` — same `[Label](b.md)` with `wikilinks` True/False → identical.
9. `test_link_inside_fence_is_ignored` — ```` ``` ```` block with `[a](b.md)` and `[[c]]`.
10. `test_link_and_tag_do_not_cross_contaminate` — `[Tagged](a.md) #mcp` → links `["a.md"]`, tags `["mcp"]`.

**`tests/core/test_examples_vault_contract.py`** (new, ≤ 90 lines, offline, functions annotated
`-> None` for `mypy --strict`; `VAULT = Path(__file__).resolve().parents[2] / "examples" / "vault"`):
1. `test_fixture_has_no_wikilinks` — no `[[` / `]]` in any `*.md`.
2. `test_every_outgoing_link_resolves_to_an_existing_note` — for every file, `chunk_markdown(rel, text,
   wikilinks=False)` yields only `.md` paths whose `VAULT / link` exists (the real "works outside Obsidian" proof).
3. `test_flag_is_irrelevant_to_the_fixture` — `wikilinks=True` and `False` give identical link sets.
4. `test_link_graph_is_not_empty` — `Projects/README.md` and `Areas/README.md` each yield ≥ 1 link.
5. `test_every_file_chunks_with_breadcrumbs` — every note → ≥ 1 chunk, non-empty `heading_path`, tags non-empty.
6. `test_obsidian_settings_disable_wikilinks` — `.obsidian/app.json`: `useMarkdownLinks is True`,
   `newLinkFormat == "relative"`.
7. `test_fixture_wires_the_jail_and_the_indexer` — `resolve_vault_path(VAULT, ".obsidian/app.json")` and
   `".trash/x.md"` both raise `PathEscapeError`, while `"Daily/2026/2026-12-11.md"` resolves.

**`tests/core/test_005b_property_based.py`** — extend the existing `outgoing_links` invariant (no
`[[`/`]]`/`|`/`#` still holds for both syntaxes) with: every link either ends in `.md` or came from
wikilink mode, and no link starts with `/` or `../`. Add one `@given` property over arbitrary text with
`wikilinks=False` asserting no emitted link escapes the vault.

**`tests/mcp/`**: `test_006_config.py` — add `VAULT_WIKILINKS` to `test_settings_read_env_vars`
(`"true"` → `True`) and to `test_defaults_match_documented_values`' `delenv` tuple with
`assert settings.vault_wikilinks is False`. `test_007_sync.py` — extend `TEXT_RU` with
`[Другая](Areas/заметка.md)`-style relative link and assert `outgoing_links == ["Другая заметка", "Areas/заметка.md"]`
(wikilink bare, Markdown link resolved). `test_012_server_read.py` — `test_search_vault_renders_relative_markdown_links`
(`[x](Areas/x.md)` inside the frame, before `</vault_note>`) and `test_search_vault_renders_wikilinks_when_enabled`
(`AppContext(wikilinks=True)` → `[[Target]]`). `test_019_compose_contract.py` — `VAULT_WIKILINKS` in the
mcp block, absent from the bot block, and `"examples"` added to the `.dockerignore` expected set.

## Definition of Done (Verification Commands)
```bash
uv run ruff check . && uv run ruff format --check .
uv run mypy src tests
uv run lint-imports
uv run pytest tests/core/test_004_markdown_chunker.py tests/core/test_examples_vault_contract.py \
             tests/core/test_005b_property_based.py -v
uv run pytest tests/mcp/test_006_config.py tests/mcp/test_012_server_read.py \
             tests/mcp/test_019_compose_contract.py -v
uv run pytest -m "not eval"
```
Fixture honesty and docs sweep (both must print nothing unexpected):
```bash
grep -rn '\[\[' examples/vault --include='*.md'; echo "wikilinks in fixture: $?"   # expect no hits
grep -rn '\[\[' AGENTS.md README.md docs todo | grep -vE 'tool\.|Callable|inline_keyboard|\[\[0\.1'
uv run python -c "from pathlib import Path as P; v=P('examples/vault'); t=(v/'Daily/2026/2026-12-11.md').read_text(encoding='utf-8'); d=(v/'Projects/Demo.md').read_text(encoding='utf-8'); assert 'ZEBRA-7421' in t and 'ZEBRA-7421' not in d and '## Status' in d and '## Notes' in d; print('seeds ok')"
```
Live check (only when the stack is up; otherwise report skipped, never passed):
```bash
docker compose up -d postgres
NK_TEST_DB_DSN=postgresql://notekeeper:notekeeper_secret_change_me@127.0.0.1:5432/notekeeper \
  uv run pytest tests/mcp/test_007_sync.py -q
uv run pytest -m eval -v        # needs :6969 + :6970 + Postgres
```

## Edge Cases, Risks, Decisions
* **No DB migration.** `outgoing_links TEXT[]` stores both shapes; stale wikilink rows are re-parsed on
  the next content-hash delta. `idx_chunks_links` and the RRF query are untouched.
* **Eval flakiness is the main risk.** Seeding is still exactly two notes; the fixture's other files reach
  the live evals only through `conftest` byte-identity, not through the index.
* **Byte-identity now lives on disk.** `test_020_model_evals.py` compares `_read(live, DEMO_REL)` to
  `conftest.DEMO_TEXT`, which is the fixture's text — so never run a formatter over `examples/vault` and
  never drop a trailing newline.
* **Fenced wikilinks still count as nothing** in either mode; `[[Fake Wikilink]]` inside the fixture's code
  fence is covered by test 9 (004) and test 2 (contract), so "no wikilinks in the vault" is verified
  through the parser, not only by grep.
* **Core default `True` vs deployment default `False`** is intentional: `notekeeper_core` is a permissive
  library, the service is the policy owner. A future `notekeeper_bot`-side consumer gets vault-correct
  behavior by reading `VAULT_WIKILINKS` from the same env, and the import-linter contract
  (`bot`/`mcp` isolation) still forbids importing it from `notekeeper_mcp`.
* **`examples/vault` is tracked, not ignored**: `/vault/` in `.gitignore` is root-anchored (verified with
  `git check-ignore`, exit 1). `.dockerignore` gains `examples` so images stay lean.
* **Out of scope:** extension-less links, setext headings, backtick-escaped links, note-name resolution
  for wikilinks, `.obsidian` plugin config beyond the four files, and any `dataviewjs` support. The
  fixture ships no `Scripts/` for exactly that reason.

## Result

**Status:** complete — relative Markdown links are the default link format (`VAULT_WIKILINKS`,
default `false`, toggles wikilinks only), every link is stored as a jail-safe vault-relative
`.md` path, and `examples/vault/` is the sanitized fixture wired into the core tests and the Evals.

### Gate

```text
uv run ruff check .                 -> All checks passed!
uv run ruff format --check .        -> 93 files already formatted
uv run mypy src tests               -> Success: no issues found in 66 source files
uv run lint-imports                 -> Contracts: 2 kept, 0 broken
uv run pytest -m "not eval"         -> 371 passed, 66 skipped, 20 deselected   (no DB)
uv run pytest -m "not eval"         -> 437 passed, 20 deselected               (live pgvector:pg17)
uv run pytest -m eval               -> 20 skipped (no llama.cpp here; 20 collected)
```

File sizes: `markdown_ast.py` 278, `server.py` 283, `watcher.py` 277, `formatting.py` 87,
`test_examples_vault_contract.py` 84. Fixture: 25 files, zero `[[`, `ZEBRA-7421` exactly once,
every note chunks with tags, every link resolves, both eval seeds byte-identical on disk.

### Decisions / deviations from the guide

1. **The fixture contains no `[[Fake Wikilink]]`.** The authoring rules and the Risks section ask
   for one inside a code fence, but Success criterion 4, `test_fixture_has_no_wikilinks` and the
   DoD grep all require zero `[[` in `*.md`; those are the machine-checked contract, so they win.
   The fenced block still carries `# not a heading` and `[fake](Nowhere.md)`; a fenced wikilink is
   covered by `test_004::test_link_inside_fence_is_ignored` and `test_wikilink_inside_fence_is_ignored`.
2. `render_links` lives in `formatting.py` (with `frame_vault_note`, its home since task 013)
   rather than in `server.py`, which stays at 283 lines; `server.py` imports it.
3. Rooted or climbing wikilink targets (`[[../x]]`, `[[/x]]`) are dropped too (`_jail_safe`), so the
   "never starts with `/` or `../`" invariant holds in both modes, as the 005b row demands.
4. A link's label and target are opaque to the tag scanner: `[top](#heading)` yields neither a link
   nor a `#heading` tag (one `_MDLINK_RE.sub` before `_TAG_RE`).
5. `[a](<b c.md>)` — an angle-bracketed target with a space — is not resolved: the guide's regex
   captures `b`. Obsidian emits `%20`, which is supported. Left as specified.
6. `AppContext.wikilinks` defaults to `False`; the two fake-settings lifespans (`test_012`, bot
   `test_018`) gained the field, and `test_lifespan_orders_startup_and_teardown` asserts the setting
   reaches both the indexer and the context.
7. One extra contract test, `test_seed_token_appears_exactly_once`: the groundedness eval needs a
   single carrier of `ZEBRA-7421`, now that the seeds live on disk.

### Not run here

`docker compose config --quiet` (no compose plugin in this sandbox; the compose contract tests
parse the file textually) and the live evals (`:6969`/`:6970` absent — 20 skipped, never "passed").
