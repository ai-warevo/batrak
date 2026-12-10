# 001 — `uv` workspace scaffold, tooling config, import-linter contracts

## Goal & Phase Reference
**Phase 1** (`docs/ROADMAP.md` — *Phase 1: Workspace Scaffold & `notekeeper_core`*, first bullet).
Single outcome: a `uv` workspace with three strictly isolated importable packages under `src/`, wired to `ruff`, `mypy --strict`, `pytest`, and `import-linter`, so that `AGENTS.md §4 Verification Gate` commands already exist and run.

## Dependencies
None. This is the first task.

## Verified Dependency Baseline (PyPI JSON, 2026-12-11)
Every version below was read from `https://pypi.org/pypi/<package>/json`. Pin the audited major/minor; do not float to the next major without re-checking the import snippets in tasks 012–021.

| Package | Audited latest | Pin |
| :--- | :--- | :--- |
| `pydantic` | 2.14.4 | `>=2.14,<3` |
| `pydantic-settings` | 2.16.4 | `>=2.16,<3` |
| `mcp` | 2.3.0 | `>=2.3,<3` |
| `asyncpg` | 0.32.0 | `>=0.32,<1` |
| `pgvector` | 0.5.1 | `>=0.5,<1` |
| `psycopg[binary,pool]` | 3.3.10 (`psycopg-pool` 3.3.4) | `>=3.3,<4` |
| `httpx` | 0.29.0 | `>=0.29,<1` |
| `httpx2` (transitive via `mcp`/`openai`, used by the bot bridge) | 2.18.1 | `>=2.18,<3` |
| `watchdog` | 7.1.1 | `>=7.1,<8` |
| `uvicorn` | 0.56.0 | `>=0.56,<1` |
| `aiogram` | 3.34.0 | `>=3.34,<4` |
| `langgraph` | 1.3.2 | `>=1.3,<2` |
| `langgraph-checkpoint-postgres` | 3.3.0 | `>=3.3,<4` |
| `openai` | 3.66.0 | `>=3.66,<4` |
| `prometheus-client` | 0.26.0 | `>=0.21,<1` |
| `ruff` | 0.17.7 | `>=0.17,<1` |
| `mypy` | 2.4.1 | `>=2.4,<3` |
| `pytest` | 9.2.0 | `>=9.2,<10` |
| `pytest-asyncio` | 1.5.0 | `>=1.5,<2` |
| `import-linter` | 2.17 | `>=2.17,<3` |
| `pytest-mock` | 3.17.0 | `>=3.17,<4` |

Python stays `>=3.12`; `aiogram` 3.34 requires `<3.16` and every other package supports 3.12.

## Files to Create / Modify
All new files (no existing code exists yet):

| Path | Purpose |
| :--- | :--- |
| `pyproject.toml` | Root `uv` workspace + all tooling config |
| `.python-version` | Pins Python 3.12 |
| `src/notekeeper_core/pyproject.toml` | Layer-0 package |
| `src/notekeeper_core/__init__.py` | Package marker |
| `src/notekeeper_mcp/pyproject.toml` | Layer-1 server package |
| `src/notekeeper_mcp/__init__.py` | Package marker |
| `src/notekeeper_bot/pyproject.toml` | Layer-1 client package |
| `src/notekeeper_bot/__init__.py` | Package marker |
| `tests/__init__.py`, `tests/core/__init__.py`, `tests/mcp/__init__.py`, `tests/bot/__init__.py`, `tests/evals/__init__.py` | Test-tree markers (prevents pytest basename collisions) |
| `.gitignore` (append) | Caches + `.env` |

## Step-by-Step Implementation Guide (Junior-Friendly)

### 1. Workspace layout — why it is shaped this way
`AGENTS.md §1` requires three packages whose files live **directly** at `src/<pkg>/<module>.py`. A standard uv workspace member directory is also a buildable project directory, so each package directory gets its own `pyproject.toml` **and** also *is* the Python package. The trick that makes this work is a `package-dir` mapping:

```toml
# src/notekeeper_core/pyproject.toml
[build-system]
requires = ["setuptools>=69"]
build-backend = "setuptools.build_meta"

[project]
name = "notekeeper-core"
version = "0.1.0"
requires-python = ">=3.12"
dependencies = ["pydantic>=2.14,<3"]

[tool.setuptools]
packages = ["notekeeper_core"]

[tool.setuptools.package-dir]
notekeeper_core = "."
```

> **Warning — do not nest**: never create `src/notekeeper_core/notekeeper_core/`. The `package-dir` mapping above is what resolves `import notekeeper_core` to `src/notekeeper_core/`. This layout was verified to work: after `uv sync`, `notekeeper_core.__file__` points at `src/notekeeper_core/__init__.py`.

Write `notekeeper-mcp` and `notekeeper-bot` `pyproject.toml` files the same way, with:
* `notekeeper-mcp` dependencies: `notekeeper-core`, `mcp>=2.3,<3`, `asyncpg>=0.32,<1`, `pgvector>=0.5,<1`, `httpx>=0.29,<1`, `watchdog>=7.1,<8`, `pydantic-settings>=2.16,<3`, `uvicorn>=0.56,<1`, `prometheus-client>=0.21,<1`
* `notekeeper-bot` dependencies: `notekeeper-core`, `aiogram>=3.34,<4`, `langgraph>=1.3,<2`, `langgraph-checkpoint-postgres>=3.3,<4`, `psycopg[binary,pool]>=3.3,<4`, `openai>=3.66,<4`, `mcp>=2.3,<3`, `httpx2>=2.18,<3`, `pydantic-settings>=2.16,<3`, `prometheus-client>=0.21,<1`

> **Critical: pin `mcp>=2.3,<3`.** The audited PyPI release is `mcp 2.3.0`. In 2.x `FastMCP` is renamed `MCPServer` (`from mcp.server.mcpserver import MCPServer, Context`), `streamablehttp_client` is renamed `streamable_http_client` and yields **two** streams, and `create_connected_server_and_client_session` is gone — tests use `Client(mcp)` (in-process) or `ClientSession` + `streamable_http_client` (HTTP). Model fields are snake_case: `Tool.input_schema`, `CallToolResult.is_error`. mcp 2.x and openai 3.x also depend on `httpx2`, which is why the bot pins it explicitly for the `X-Client` header.

### 2. Root `pyproject.toml`
```toml
[project]
name = "obsi-note-o-keeper"
version = "0.1.0"
requires-python = ">=3.12"
dependencies = [
    "notekeeper-core",
    "notekeeper-mcp",
    "notekeeper-bot",
]

[tool.uv.workspace]
members = ["src/notekeeper_core", "src/notekeeper_mcp", "src/notekeeper_bot"]

[tool.uv.sources]
notekeeper-core = { workspace = true }
notekeeper-mcp = { workspace = true }
notekeeper-bot = { workspace = true }

[dependency-groups]
dev = [
    "ruff>=0.17,<1",
    "mypy>=2.4,<3",
    "pytest>=9.2,<10",
    "pytest-asyncio>=1.5,<2",
    "import-linter>=2.17,<3",
    "pytest-mock>=3.17,<4",
]
```
Note `[tool.uv.sources]` — this is what makes the three members resolvable by name from each other and from the root.

### 3. Tooling config — append to the root `pyproject.toml`
```toml
[tool.ruff]
line-length = 100
target-version = "py312"
src = ["src", "tests"]

[tool.ruff.lint]
select = ["E", "F", "W", "I", "UP", "B", "A", "C4", "SIM", "RUF", "ANN", "ASYNC", "PT", "TRY", "PERF"]
ignore = ["E501", "ANN401", "PLR2004", "TRY003", "TRY301", "SIM105"]

[tool.ruff.lint.per-file-ignores]
"tests/*" = ["ANN", "PT001", "PLR2004"]

[tool.mypy]
python_version = "3.12"
strict = true
mypy_path = "src"
packages = ["notekeeper_core", "notekeeper_mcp", "notekeeper_bot"]
warn_unused_ignores = true

[[tool.mypy.overrides]]
module = ["watchdog.*", "pgvector.*", "aiogram.*", "langgraph.*", "langgraph.checkpoint.*", "psycopg_pool.*"]
ignore_missing_imports = true

[tool.pytest.ini_options]
testpaths = ["tests"]
asyncio_mode = "auto"
asyncio_default_fixture_loop_scope = "function"
markers = ["eval: live model regression tests against :6969"]

[tool.importlinter]
root_packages = ["notekeeper_core", "notekeeper_mcp", "notekeeper_bot"]
include_external_packages = true

[[tool.importlinter.contracts]]
name = "core has no I/O dependencies"
type = "forbidden"
source_modules = ["notekeeper_core"]
forbidden_modules = ["asyncpg", "psycopg", "psycopg_pool", "mcp", "aiogram", "langgraph", "watchdog", "httpx", "httpx2", "openai", "uvicorn", "notekeeper_mcp", "notekeeper_bot"]

[[tool.importlinter.contracts]]
name = "bot and mcp are isolated"
type = "independence"
modules = ["notekeeper_mcp", "notekeeper_bot"]
```
> `include_external_packages = true` is required, otherwise the first contract never inspects `import httpx` and silently passes.

### 4. `.python-version` and `.gitignore`
* `.python-version` → single line: `3.12`
* Append to `.gitignore`: `.venv/`, `__pycache__/`, `*.pyc`, `.mypy_cache/`, `.ruff_cache/`, `.pytest_cache/`, `.env`

### 5. Install and verify
```bash
uv sync
uv run python -c "import notekeeper_core, notekeeper_mcp, notekeeper_bot; print(notekeeper_core.__file__)"
```
The printed path must be `.../src/notekeeper_core/__init__.py` (an editable install into the real source tree), **not** `site-packages`.

## Unit / Integration Tests to Write
`tests/core/test_001_workspace.py` — assert the environment is wired correctly:

1. `test_packages_are_importable_from_workspace` — import all three packages, assert each `__file__` contains `/src/`.
2. `test_python_version_supports_312` — `assert sys.version_info >= (3, 12)`.
3. `test_pytest_asyncio_auto_mode` — a small `async def test_...() -> None: assert True` passes without an `@pytest.mark.asyncio` decorator (proves `asyncio_mode = "auto"`).
4. `test_eval_marker_is_registered` — `assert "eval" in config.getini("markers")` (prevents "Unknown marker" warnings).

No functional code yet — these are harness-proof tests.

## Definition of Done (Verification Commands)
Run **all four**, in order, from the repo root. Every one must pass:

```bash
uv run ruff check . && uv run ruff format --check .
uv run mypy src tests
uv run lint-imports
uv run pytest -m "not eval"
```
`uv run lint-imports` must print `Contracts: 2 kept, 0 broken.`
If `ruff format --check .` fails, run `uv run ruff format .` once, then re-check (formatting is not something to hand-fix).

## Result

Completed. The workspace syncs and all four gate commands pass on a clean checkout.

* `pyproject.toml` — workspace root (members `src/notekeeper_{core,mcp,bot}`, `tool.uv.sources`,
  dev group), ruff/mypy/pytest/import-linter config. `extend-exclude = ["todo"]` was added because
  ruff 0.17 also formats Python fences inside Markdown: without it, `ruff format --check .` rewrote
  all 18 planning documents. Planning docs are not source, so they stay out of the formatter.
* Three packages install as editable workspace members: `notekeeper_core.__file__`,
  `notekeeper_mcp.__file__` and `notekeeper_bot.__file__` all resolve under `src/`.
* `tests/core/test_001_workspace.py` — 4 harness tests. `test_pytest_asyncio_auto_mode` awaits
  `asyncio.sleep(0)` so it stays an honest async test (ruff `ASYNC100` rejects an `async def`
  with no `await`).
* import-linter contracts were probed, not just observed green: adding `import httpx` to
  `notekeeper_core` and `import notekeeper_bot` to `notekeeper_mcp` each turned the matching
  contract BROKEN; both probes were reverted.

```text
$ uv run ruff check . && uv run ruff format --check .
All checks passed!
16 files already formatted
$ uv run mypy src tests
Success: no issues found in 9 source files
$ uv run lint-imports
core has no I/O dependencies KEPT
bot and mcp are isolated KEPT
Contracts: 2 kept, 0 broken.
$ uv run pytest -m "not eval"
4 passed
```
