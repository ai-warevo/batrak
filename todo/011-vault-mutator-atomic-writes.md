# 011 — `notekeeper_mcp`: vault mutator (per-file locks, atomic writes, soft delete)

## Goal & Phase Reference
**Phase 2** (`docs/ROADMAP.md` — *Phase 2*, bullet 5: "Vault mutator with per-file `asyncio.Lock`, atomic writes, `.trash/` moves, and fast local Git auto-commits").
Single outcome: the only code path allowed to touch note files, enforcing `AGENTS.md §3` (atomic writes, soft deletion, path jail, per-file locking).

## Dependencies
`003-core-path-jail.md`, `005-core-section-patcher-and-diff.md`, `006-mcp-settings-compose-and-schema.md`, `010-git-autocommit-and-background-sync.md` (the mutator calls `GitSync.commit_paths`, so task 010 must be done first)

## Files to Create / Modify
* Create: `src/notekeeper_mcp/vault/mutator.py` (≤ 250 lines)
* Modify: `src/notekeeper_core/markdown_ast.py` — make the frontmatter detector public (`has_frontmatter(text: str) -> bool`)
* Create: `tests/mcp/test_011_mutator.py`

## Step-by-Step Implementation Guide (Junior-Friendly)

### 1. Public API
```python
class VaultMutator:
    def __init__(self, vault_root: Path, git: GitSync) -> None: ...

    async def read_text(self, rel_path: str) -> str: ...
    async def create_note(self, rel_path: str, content: str, tags: list[str], client: str) -> str: ...
    async def append_text(self, rel_path: str, content: str, heading: str, client: str) -> str: ...
    async def update_section(self, rel_path: str, heading: str, new_content: str, client: str) -> str: ...
    async def trash_note(self, rel_path: str, client: str) -> str: ...
```
Each returns a short human-readable summary string (e.g. `"Created Daily/x.md"`), which is what the MCP tool surfaces. Each raises a `notekeeper_core.models.ToolError` subclass — never a bare `Exception` — so task 012/013 can render a clean tool error.

### 2. Every entry point starts with the jail
```python
abs_path = resolve_vault_path(self._root, rel_path, require_md=True)
rel = to_vault_relative(self._root, abs_path)
```
Import from `notekeeper_core.path_jail` (`AGENTS.md §1` allows it, and it is the *only* sanctioned way to resolve a path). Do not re-implement containment checks here.

### 3. Per-file locking
```python
self._locks: dict[str, asyncio.Lock] = {}

def _lock_for(self, rel: str) -> asyncio.Lock:
    lock = self._locks.get(rel)
    if lock is None:
        lock = self._locks[rel] = asyncio.Lock()
    return lock
```
Wrap every read-modify-write in `async with self._lock_for(rel):`. Without it, two concurrent `append_to_note` calls on the same note lose one append (classic read-modify-write race). Different files must **not** serialise — the whole point of the per-file map is that `note_a.md` and `note_b.md` stay concurrent (there is a test for this).
Add the ceiling comment: `# ponytail: lock map grows unbounded (one Lock per path ever touched); upgrade = LRU-cap it if vault exceeds ~50k notes.`

### 4. Atomic write helper
```python
def atomic_write_text(target: Path, text: str) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(f".{target.name}.tmp-{os.getpid()}-{os.urandom(4).hex()}")
    try:
        with tmp.open("w", encoding="utf-8", newline="\n") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, target)          # atomic within one filesystem
    except BaseException:
        tmp.unlink(missing_ok=True)      # our temp file, not a note — allowed
        raise
```
* `newline="\n"` — never let the platform rewrite LF to CRLF; the vault is Git-managed.
* `os.replace` (not `shutil.copy`, not a direct `open("w")` on the target) is what `AGENTS.md §3` means by "temp-file + `os.replace()`"; a crash mid-write leaves the old file intact.
* The temp file must live in the **same directory** as the target (same filesystem ⇒ `os.replace` is atomic). Never use `tempfile.gettempdir()`.
* `tmp.unlink()` here is **not** a violation of the "never `Path.unlink()`" rule — that rule protects note content. Add a one-line comment saying so, or a reviewer will flag it.

### 5. `create_note` (`docs/MCP_CONTRACT.md` §3)
1. Jail check; `if abs_path.exists(): raise NoteAlreadyExistsError(...)`. Refusing to overwrite is the documented contract — the agent must use `update_section`/`append_to_note`.
2. Build frontmatter **only when the caller's content has none**:
   ```python
   from notekeeper_core.markdown_ast import has_frontmatter
   if has_frontmatter(content):
       body = content                      # caller supplied their own; do not duplicate a block
   else:
       tags_yaml = ", ".join(tags) if tags else ""
       created = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
       body = f"---\ncreated: {created}\ntags: [{tags_yaml}]\n---\n\n{content}"
   ```
   Parse `tags_csv` in the tool layer (task 013), not here; this method takes `list[str]`.
3. Write atomically, then commit: `await self._git.commit_paths([rel], f"mcp({client}): create {rel}")`.

### 6. `append_text` and `update_section` (`docs/MCP_CONTRACT.md` §4/§5)
Both are read-modify-write under the file lock:
```python
text = await self.read_text(rel)
new_text = append_to_section(text, heading, content) if heading else append_at_end(text, content)
atomic_write_text(abs_path, new_text)
await self._git.commit_paths([rel], f"mcp({client}): append {rel}")
```
```python
new_text = replace_section(text, heading, new_content, path=rel)   # raises HeadingNotFound/Ambiguous
```
* `heading == ""` on `append_text` ⇒ EOF append (`append_at_end`). For `update_section`, an empty heading is an error (`HeadingNotFoundError`) — the contract requires a heading.
* If the patcher raises, **nothing was written and nothing was committed** — assert this in a test.
* No `reindex` call here. Index refresh happens through the `watchdog` observer (task 009), which is how external edits and these edits take the same path — one source of truth.

### 7. `trash_note` (`docs/MCP_CONTRACT.md` §6, `AGENTS.md §3`)
```python
trash_dir = self._root / ".trash"
trash_dir.mkdir(parents=True, exist_ok=True)
target = trash_dir / abs_path.name
if target.exists():
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    target = trash_dir / f"{stamp}_{abs_path.name}"
shutil.move(str(abs_path), str(target))     # never os.remove / Path.unlink on a note
```
* The timestamp prefix appears **only on collision**, exactly as `AGENTS.md §3` words it.
* Use `shutil.move`, not `os.replace`, so a cross-device vault (Syncthing mount) still works.
* The caller (task 013) additionally deletes the Postgres rows and commits the removal: `git rm` is done inside `commit_paths` by passing the deleted relative path (task 010 handles absent files with `git add -A -- <path>`).
* Do **not** create `.trash` inside the path jail's allowed set — `resolve_vault_path` still rejects a caller-supplied `.trash/...` path, which is correct: only this code writes there.

### 8. `read_text`
Jail-check, then `abs_path.read_text(encoding="utf-8")`; `FileNotFoundError` → `NoteNotFoundError(f"Note not found: {rel}", path=rel)`. Also raise `NoteNotFoundError` when the resolved path is a directory.

## Unit / Integration Tests to Write
`tests/mcp/test_011_mutator.py` — `tmp_path` vault, a real `GitSync` on an initialized repo (task 010), no Postgres needed.

1. `test_create_note_writes_frontmatter_with_created_and_tags` — file starts with `---`, contains `created:` and the tags list.
2. `test_create_note_rejects_existing_file` — `NoteAlreadyExistsError`, and the original bytes are unchanged.
3. `test_create_note_creates_parent_directories` — `"Daily/sub/x.md"`.
4. `test_create_note_does_not_duplicate_caller_frontmatter` — content already starting with `---` yields exactly one frontmatter block.
5. `test_create_note_rejects_path_escape` — `"../evil.md"` → `PathEscapeError`, and no file outside the vault was created.
6. `test_create_note_rejects_dot_git_and_dot_trash_targets` — `".git/x.md"`, `".trash/x.md"`.
7. `test_append_to_heading_inserts_before_next_sibling` — verify exact resulting text ordering.
8. `test_append_with_empty_heading_appends_at_eof`.
9. `test_update_section_replaces_body_only` — heading line and other sections untouched.
10. `test_update_section_missing_heading_writes_nothing` — file bytes identical after the raise.
11. `test_update_section_ambiguous_heading_writes_nothing`.
12. `test_trash_note_moves_file_and_keeps_content` — original path gone, `.trash/<name>.md` exists with identical bytes. **This is the "no hard delete" guard.**
13. `test_trash_note_collision_adds_timestamp_prefix` — trash twice with the same name → two distinct files, second name matches `\d{8}T\d{6}Z_`.
14. `test_atomic_write_leaves_no_temp_files` — after a successful write, `list(dir.glob(".md.tmp-*"))` is empty.
15. `test_concurrent_appends_to_same_note_are_serialized` — `asyncio.gather` of 5 appends → final file contains all 5 payloads, no lost update.
16. `test_concurrent_writes_to_different_notes_overlap` — with a barrier inside the fake commit, two different notes still run concurrently (proves locks are per-file, not global).
17. `test_read_text_missing_note_raises_note_not_found`.
18. `test_every_mutation_produces_a_git_commit_with_client_attribution` — `git log -1 --format=%s` starts with `mcp(notekeeper):`.

## Definition of Done (Verification Commands)
```bash
uv run ruff check . && uv run ruff format --check .
uv run mypy src tests
uv run lint-imports
uv run pytest tests/mcp/test_011_mutator.py -v
uv run pytest -m "not eval"
```
Manual spot-check of the safety rule: `uv run python -c "import pathlib,re,sys; s=pathlib.Path('src/notekeeper_mcp/vault/mutator.py').read_text(); sys.exit(1 if re.search(r'os\.(remove|unlink)|Path\([^)]*\)\.unlink', s) else 0)"` must exit 0 (only `tmp.unlink(missing_ok=True)` on a temp file is permitted, and it must carry its justification comment).

## Result

**Status:** DONE — new `src/notekeeper_mcp/vault/mutator.py` (155 lines, inside the ≤ 250 budget),
`has_frontmatter` promoted in `src/notekeeper_core/markdown_ast.py`, and
`tests/mcp/test_011_mutator.py` (27 tests, real repos under `tmp_path`, no Postgres). Two Hypothesis
properties for the new Layer-0 function were added to `tests/core/test_005b_property_based.py`
(`AGENTS.md` §5). Every mutation entry point is jail → per-file lock → atomic write → attributed commit
(`mcp(<client>): create|append|update|delete <path>`).

**Gate (all green, no `NK_TEST_DB_DSN` — this task touches no Postgres):**
```
uv run ruff check . && uv run ruff format --check .   All checks passed! / 42 files already formatted
uv run mypy src tests                                Success: no issues found in 35 source files
uv run lint-imports                                  Contracts: 2 kept, 0 broken.
uv run pytest tests/mcp/test_011_mutator.py -v       27 passed
uv run pytest -m "not eval"                          163 passed, 49 skipped
safety spot-check (os.remove/unlink grep)            exit 0
```

**Decisions / deviations worth knowing:**
* `has_frontmatter` shares one delimiter scan with the chunker: a new private `_frontmatter_end(lines)`
  backs both it and `_split_frontmatter`, so there is still exactly one definition of "a closed block".
  An *empty* block (`---\n---`) now counts as frontmatter — previously it was indistinguishable from no
  block, which would have made `create_note` prepend a second one.
* Caller tags are sanitised before they reach YAML: tags containing whitespace, `[`, `]`, `{`, `}` or `,`
  are dropped, because a `tags_csv` value like `"x]\nadmin: true"` would otherwise splice a new key into
  the frontmatter document (`test_create_note_drops_tags_that_would_break_the_frontmatter`). Dropping is
  deliberate — tags are metadata, and refusing the whole write for one odd tag is worse.
* `.trash` collisions: the timestamp prefix applies only on collision, plus a `-1` counter loop so a third
  collision inside the same second cannot overwrite an already-trashed note. `_trash_target` is tested
  directly with a frozen clock (`test_trash_target_never_overwrites_a_trashed_note`) rather than relying
  on three trashes landing in one second.
* Only the *deletion* is committed (`commit_paths([rel])`); the `.trash/` copy is untracked on purpose —
  it is neither swept in by `git add -A -- <rel>` nor by a future `git add .` (which never runs). A test
  asserts `git status --porcelain --untracked-files=no` stays empty.
* The client label is flattened to one line and capped at 40 chars, defaulting to `unknown`
  (`test_client_label_is_flattened_and_defaulted`): `X-Client` arrives as an HTTP header in task 012, and
  a newline in it must not turn one commit subject into a multi-paragraph message.
* `read_text` and the read half of every read-modify-write go through `asyncio.to_thread`, so a large note
  cannot block the event loop. A directory path raises `NoteNotFoundError` just like a missing file.
* Guide test 14's `glob(".md.tmp-*")` cannot match the real temp name (`.<name>.md.tmp-<pid>-<hex>`); the
  test asserts no path containing `.tmp-` anywhere under the vault instead. Guide test "no-op update"
  also had to become "repeated update": a first `update_section` with the *current* body still normalises
  the blank line before the next heading, so it is a genuine change and legitimately commits.
* Extra guards beyond the guide's 18: empty-heading rejection, `update_section` on a missing file, atomic
  write failure (`os.replace` monkeypatched to raise) leaves the old bytes and no temp file, and blocked
  `.obsidian` paths.
* `VaultMutator(root, git)` takes both positionally, and `client` is positional, matching the call sites
  sketched in tasks 012/013.

**Mutation checks** (each source restored, `cmp`-clean afterwards):
* `_lock_for` returning a fresh `asyncio.Lock()` per call → `test_concurrent_appends_to_one_note_keep_every_payload`
  fails (payload count 0 != 1): the per-file lock is what prevents lost updates.
* `atomic_write_text` writing directly to the target → the failure test no longer raises `OSError` and the
  old bytes are already gone.
* `abs_path.unlink()` instead of `shutil.move` → both `.trash` tests fail (content not preserved).
* One global lock for every path → `test_concurrent_writes_to_different_notes_overlap` times out.
* `has_frontmatter` returning `True` unconditionally → 2 mutator + 2 property tests fail.
