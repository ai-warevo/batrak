# 013 — `notekeeper_mcp`: the four mutation tools (create / append / update / delete)

## Goal & Phase Reference
**Phase 3** (`docs/ROADMAP.md` — *Phase 3*, bullet 1), completing `docs/MCP_CONTRACT.md` §3–§6 and **FR-A4/A5**.
Single outcome: all six contract tools exist on the server, each mutating through `VaultMutator` (locks + atomic write + `.trash`) and committing locally with client attribution.

## Dependencies
`011-vault-mutator-atomic-writes.md`, `012-mcp-server-read-tools.md`

## Files to Create / Modify
* Modify: `src/notekeeper_mcp/server.py` — append the four tools (final file **must stay ≤ 300 lines**)
* Create: `tests/mcp/test_013_server_mutations.py`

## Step-by-Step Implementation Guide (Junior-Friendly)

### 0. Line-budget escape hatch
`server.py` is ~180 lines after task 012; these four tools add ~110. If the finished file crosses 300 lines, move `frame_vault_note`, `client_id`, and `_call` into `src/notekeeper_mcp/formatting.py` and import them. The 300-line cap is an `AGENTS.md §2` hard rule and outranks the file list in `ARCHITECTURE.md §5` — note the split in your commit message.

### 1. Shared helpers
```python
def parse_tags_csv(raw: str) -> list[str]:
    """tags_csv is a flat string because MCP inputs must be flat primitives (AGENTS.md §2)."""
    return [t.strip().lstrip("#") for t in raw.split(",") if t.strip().lstrip("#")]
```
Dedupe case-insensitively while preserving order (same rule as the chunker in task 004), and drop anything longer than 64 chars.

### 2. `create_note` (contract §3)
```python
@mcp.tool(description="Create a new markdown note with optional YAML frontmatter tags.")
async def create_note(ctx: Context, path: str, content: str, tags_csv: str = "") -> str:
```
* `content.strip()` empty → `ToolError(..., code=ToolErrorCode.EMPTY_CONTENT)`.
* Delegates to `mutator.create_note(rel, content, parse_tags_csv(tags_csv), client_id(ctx))`.
* **Must fail on an existing file** (`NoteAlreadyExistsError`) — the contract's anti-overwrite rule. The agent has to use `update_section`/`append_to_note` instead.
* Returns the mutator's summary string (include the commit sha when non-`None`).

### 3. `append_to_note` (contract §4)
```python
async def append_to_note(ctx: Context, path: str, content: str, heading: str = "") -> str:
```
`heading == ""` ⇒ append at EOF; otherwise insert before the next sibling/parent heading. Both branches already exist in `notekeeper_core.section_patcher` (task 005) — do not re-implement insertion logic here.

### 4. `update_section` (contract §5, **destructive**)
```python
async def update_section(ctx: Context, path: str, heading: str, new_content: str) -> str:
```
* `heading` is **required** here (no default) — an empty heading raises `HeadingNotFoundError`, never "replace the whole file".
* Failure modes that must propagate as tool errors, not writes: `[heading_not_found]`, `[ambiguous_heading]`, `[path_escape]`, `[note_not_found]`.
* This tool is *also* gated in the bot (`interrupt()` in task 016) — but the server must not assume the gate exists, because `smlq_sfw` and IDE clients call it directly (BR-03).

### 5. `delete_note` (contract §6, **destructive**)
```python
async def delete_note(ctx: Context, path: str) -> str:
```
Order matters — soft-delete first, then unindex, then commit:
```python
summary = await mutator.trash_note(rel, client_id(ctx))   # shutil.move into .trash/
await delete_file(pool, rel)                              # cascades note_chunks (task 006)
return summary
```
* **Never** `os.remove`/`Path.unlink` a note (`AGENTS.md §3`) — `.trash/` only.
* Purging Postgres is required by the contract; otherwise `search_vault` keeps returning a deleted note until the next reconcile.
* Do **not** call `git push` here. `mutator.trash_note` already committed locally under `git_lock`; the background worker (task 010) publishes it. `AGENTS.md §3` explicitly forbids network git inside a handler.

### 6. Commit attribution
Every mutation path ends up calling `git.commit_paths([rel], f"mcp({client}): {action} {rel}")` inside the mutator (task 011). `action` ∈ `create|append|update|delete`. This exact format is FR-A5 — a test asserts it.

### 7. Flat-schema rules (repeat, because this is where CI bites)
All parameters `str`/`int`/`bool` only. `tags_csv: str`, never `tags: list[str]`. No `X | None`. No return-type annotation other than `str` (returning a `BaseModel` makes `MCPServer` emit a `structuredOutput` schema the C++ client cannot parse). Tool names ≤ 45 chars matching `^[a-z0-9_]{1,45}$`.

## Unit / Integration Tests to Write
`tests/mcp/test_013_server_mutations.py` — in-process via `from mcp import Client; async with Client(mcp) as client: ...` (mcp 2.x), with a **real** `tmp_path` vault + real `GitSync`, and a recording fake pool for the Postgres side (full DB coverage comes in task 014). `CallToolResult` exposes `.content` and `.is_error`.

1. `test_create_note_writes_file_and_commits` — file exists; `git log -1 --format=%s` == `mcp(notekeeper): create Daily/x.md`.
2. `test_create_note_parses_tags_csv` — `"idea, python ,,mcp"` → three tags in frontmatter, no empties.
3. `test_create_note_rejects_existing_file` — error text contains `[note_exists]`; original bytes untouched.
4. `test_create_note_rejects_empty_content` — `[empty_content]`, and no file created.
5. `test_create_note_rejects_non_md_path` — `"notes.txt"` → `[path_escape]`.
6. `test_append_to_note_under_heading_keeps_next_section_intact`.
7. `test_append_to_note_empty_heading_appends_at_eof`.
8. `test_append_to_note_missing_heading_raises` — `[heading_not_found]`, file unchanged.
9. `test_update_section_replaces_only_target_body`.
10. `test_update_section_ambiguous_heading_errors_without_writing`.
11. `test_update_section_preserves_frontmatter_and_siblings`.
12. `test_delete_note_moves_to_trash_and_purges_db` — original gone, `.trash/<name>.md` present with identical bytes, fake pool recorded a `delete_file` call, commit subject is `mcp(<client>): delete …`.
13. `test_delete_note_never_hard_deletes` — assert the note's bytes still exist somewhere under the vault after deletion.
14. `test_delete_note_missing_file_raises` — `[note_not_found]`.
15. `test_client_header_parsing` — call the `client_id` helper with a fake `ctx.request_context.request` carrying `X-Client: smlq_sfw` ⇒ `"smlq_sfw"`; the real over-HTTP commit-attribution assertion is task 014 test 18 (in-process `Client` has no HTTP request).
16. `test_concurrent_update_and_append_same_note_are_serialized` — both survive, file is valid Markdown, no torn write.
17. `test_no_network_git_during_tool_call` — monkeypatch `GitSync._run` to record argv; assert no `push`/`pull` appeared during any mutation (the `AGENTS.md §3` rule).

## Definition of Done (Verification Commands)
```bash
uv run ruff check . && uv run ruff format --check .
uv run mypy src tests
uv run lint-imports
uv run pytest tests/mcp/test_013_server_mutations.py -v
uv run pytest -m "not eval"
awk 'END{print FILENAME, NR}' src/notekeeper_mcp/server.py     # must print <= 300
```
All six contract tools must now be registered; `uv run python -c "import asyncio;from notekeeper_mcp.server import mcp;print([t.name for t in asyncio.run(mcp.list_tools())])"` prints exactly the six names. In mcp 2.x each item also exposes `.input_schema` (snake_case).
