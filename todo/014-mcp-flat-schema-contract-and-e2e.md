# 014 — `notekeeper_mcp`: flat-schema contract test + end-to-end HTTP test

## Goal & Phase Reference
**Phase 3** (`docs/ROADMAP.md` — *Phase 3*, bullet 3 *"Schema validation test asserting every tool's `inputSchema` conforms strictly to the flat primitive subset"* and the *Acceptance Criteria* line *"End-to-end test connecting an official Python `mcp` HTTP client, listing tools, calling all 6 tools, and verifying Postgres + Git state"*).
Single outcome: the two test files that prove Phase 3 is actually done — no application source changes.

## Dependencies
`013-mcp-server-mutation-tools.md`, `006-mcp-settings-compose-and-schema.md`

## Files to Create / Modify
* Create: `tests/mcp/test_014_schema_contract.py`
* Create: `tests/mcp/test_014_e2e_http.py`
* Modify (only if a violation is found): `src/notekeeper_mcp/server.py`

## Step-by-Step Implementation Guide (Junior-Friendly)

### 1. Why this test exists
`AGENTS.md §2` is a hard production rule: the C++ client (`smlq_sfw`) converts JSON Schema into a `llama.cpp` grammar, and anything other than flat primitives makes that conversion fail at runtime — far from the code that caused it. Verified behaviour of FastMCP 1.x:

| Python annotation | Generated schema | Verdict |
| :--- | :--- | :--- |
| `path: str` | `{"type": "string"}` | OK |
| `limit: int = 5` | `{"type": "integer", "default": 5}` | OK |
| `flag: bool = False` | `{"type": "boolean"}` | OK |
| `mode: Literal["a","b"]` | `{"enum": ["a","b"], "type":"string"}` | OK |
| `heading: str \| None = None` | `{"anyOf": [{"type":"string"},{"type":"null"}]}` | **BANNED** |
| `tags: list[str]` | `{"type": "array", "items": …}` | **BANNED** |
| `meta: dict[str,int]` | `{"type":"object","additionalProperties":…}` | **BANNED** |

So the test is a *recursive* walk, not a shallow check — `anyOf` can hide inside `items`.

## Unit / Integration Tests to Write

### A. `tests/mcp/test_014_schema_contract.py` (no DB, no network)
```python
import asyncio
import re

import pytest

from notekeeper_mcp.server import mcp

FLAT_TYPES = {"string", "integer", "number", "boolean"}
NAME_RE = re.compile(r"^[a-z0-9_]{1,45}$")
EXPECTED_TOOLS = {"search_vault", "read_note", "create_note", "append_to_note",
                  "update_section", "delete_note"}


@pytest.fixture(scope="module")
def tools():
    return asyncio.run(mcp.list_tools())
```
Required cases:
1. `test_all_six_tools_registered` — `{t.name for t in tools} == EXPECTED_TOOLS`.
2. `test_tool_names_match_contract_regex` — every name matches `NAME_RE` (the 45-char limit is what keeps `mcp__notekeeper__<tool>` ≤ 64 chars).
3. `test_prefixed_name_fits_64_chars` — `len(f"mcp__notekeeper__{t.name}") <= 64`.
4. `test_every_tool_has_nonempty_description` — each ≥ 20 chars (the model selects tools by description).
5. `test_schema_root_is_object` — `t.inputSchema["type"] == "object"`.
6. `test_no_composition_keywords_anywhere` — recursively walk the schema dict/list tree and assert `"anyOf"`, `"oneOf"`, `"allOf"`, `"$ref"`, `"$defs"`, `"definitions"` never appear.
7. `test_no_array_or_nested_object_properties` — for every property, `schema["type"] in FLAT_TYPES` and `"items"`/`"properties"` absent.
8. `test_no_null_type` — `"null"` never appears as a `type` value (the `X | None` trap).
9. `test_optional_parameters_have_defaults` — a property not in `required` must carry a `"default"` key (contract defaults: `tag=""`, `folder=""`, `limit=5`, `heading=""`, `tags_csv=""`).
10. `test_required_parameters_match_contract` — `search_vault: ["query"]`, `read_note: ["path"]`, `create_note: ["path","content"]`, `append_to_note: ["path","content"]`, `update_section: ["path","heading","new_content"]`, `delete_note: ["path"]`.
11. `test_parameters_are_stringly_typed_primitives` — assert `limit` is `integer` and no tool exposes a `number`/`boolean` where the contract says `str`.
12. `test_enum_only_if_present_is_flat` — if a property has `"enum"`, its values are all `str`.

Write the recursive walk as a small helper `_walk(node)` yielding every dict — that is the whole point of the test, so make it thorough.

### B. `tests/mcp/test_014_e2e_http.py` — the acceptance criterion
Gate it exactly like task 006:
```python
DSN = os.getenv("NK_TEST_PG_DSN", "")
pytestmark = [pytest.mark.skipif(not DSN, reason="NK_TEST_PG_DSN is not set"),
              pytest.mark.timeout(120)]
```
Server fixture recipe (a real subprocess, because Streamable HTTP needs genuine SSE streaming — `httpx.ASGITransport` is not a substitute):
```python
def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture()
def server(tmp_path):
    vault = tmp_path / "vault"
    vault.mkdir()
    (vault / "Projects").mkdir()
    (vault / "Projects" / "Demo.md").write_text("# Demo\n\n## Status\n\nIn progress.\n", encoding="utf-8")
    port = _free_port()
    env = {**os.environ, "VAULT_ROOT": str(vault), "PG_DSN": DSN,
           "MCP_HOST": "127.0.0.1", "MCP_PORT": str(port),
           "EMBED_BASE_URL": "http://127.0.0.1:1", "GIT_SYNC_INTERVAL_SEC": "3600"}
    proc = subprocess.Popen([sys.executable, "-m", "notekeeper_mcp"], env=env,
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    _wait_for_port("127.0.0.1", port, timeout=60)      # connect() loop
    yield port, vault
    proc.terminate()
    try:
        proc.wait(timeout=15)
    except subprocess.TimeoutExpired:
        proc.kill()
```
Client call pattern (verified import path for `mcp` 1.x):
```python
from mcp import ClientSession
from mcp.client.streamable_http import streamablehttp_client

async with streamablehttp_client(f"http://127.0.0.1:{port}/mcp",
                                headers={"X-Client": "notekeeper"}) as (read, write, _):
    async with ClientSession(read, write) as session:
        await session.initialize()
        tools = await session.list_tools()
        result = await session.call_tool("search_vault", {"query": "status"})
```
Cases:
13. `test_initialize_and_list_six_tools` — the handshake works and all six names appear.
14. `test_read_note_over_http_returns_vault_note_frame` — content of `Projects/Demo.md` comes back wrapped in `<vault_note path="Projects/Demo.md">`.
15. `test_create_note_over_http_writes_file_and_commits` — file exists on disk, `git -C <vault> log -1 --format=%s` starts with `mcp(notekeeper): create`.
16. `test_append_then_update_then_delete_round_trip` — call `append_to_note`, `update_section`, `delete_note` in order; assert the note ends up under `.trash/` and absent from `note_chunks`.
17. `test_postgres_state_after_mutation` — query `indexed_files`/`note_chunks` directly with `asyncpg`: the created note appears (after the watcher debounce, so `await asyncio.sleep(1.5)`) and the deleted note disappears.
18. `test_git_commit_history_matches_caller_identity` — two calls with `X-Client: smlq_sfw` and `X-Client: notekeeper` produce commits attributable to each.
19. `test_unknown_client_defaults_to_unknown` — no header ⇒ commit subject contains `mcp(unknown):`.
20. `test_error_result_is_flagged` — `read_note` on a missing path returns `result.isError is True` with `[note_not_found]` in the text (not a transport failure).
21. `test_path_escape_rejected_over_http` — `read_note(path="../../etc/passwd.md")` → `isError`, `[path_escape]`.
22. `test_tool_output_under_16kb` — every result's text length ≤ 16000 (`NFR-01`).

**Embedding dependency:** the fixture points `EMBED_BASE_URL` at a dead port, so tests 13–22 must not depend on live embeddings. `search_vault` tests either skip when the embed server is unreachable or run against a tiny stub server (`http.server` in a thread returning a fixed 768-d vector) — pick the stub, keep it in the test file, and comment why.

### C. If a test fails
Fix `server.py` (usually a `list[str]`/`X | None` parameter that must become a `str` sentinel, or a tool name that is too long). Do **not** relax the assertions — the contract is the product.

## Definition of Done (Verification Commands)
```bash
docker compose up -d postgres
uv run ruff check . && uv run ruff format --check .
uv run mypy src tests
uv run lint-imports
uv run pytest tests/mcp/test_014_schema_contract.py -v
export NK_TEST_PG_DSN=postgresql://notekeeper:notekeeper@127.0.0.1:5432/notekeeper
uv run pytest tests/mcp/test_014_e2e_http.py -v
uv run pytest -m "not eval"
```
When all of the above pass, **Phase 3 is complete** per `docs/ROADMAP.md`. Do not start Phase 4 until they do.
