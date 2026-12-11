# 023 — GitHub Actions CI: lint gate, DB-backed test suite, compose smoke

## Goal & Phase Reference
Not a `docs/ROADMAP.md` phase — a cross-cutting **delivery-readiness** addendum (same class as 022).
It turns the `AGENTS.md §4` verification gate from prose into an enforced CI gate, and adds the missing
half of it: the 66 tests that silently skip without a database.

Single outcome: every PR and every push to `main` of `ai-warevo/batrak` runs two green checks —

1. **`check-python`** — ruff (lint + format), `mypy --strict`, `lint-imports`, the 300-line cap,
   and `pytest -m "not eval"` against a **live PostgreSQL 17 + pgvector** (zero skips from a missing DB).
2. **`smoke-compose`** — both Docker images build, `docker compose up` starts the real stack,
   MCP `/health` answers 200 (which proves migrations applied and the DB answers),
   and all six MCP tools are registered.

A green push to `main` is the project's "ready to deploy on production" signal.

The check logic lives in the shared org catalog **`ai-warevo/.github`** as new Python reusable workflows;
`batrak` ships only thin caller files plus a root `Makefile` that becomes the single source of truth for
the gate commands. The catalog currently has reusables **only for C++23** (`reusable__common__build_cpp23.yml`,
`reusable__common__coverage_cpp23.yml`, `reusable__release__*.yml`) — the Python pair fills that gap for
every Python repo in the org, not just this one.

## Verified baseline (2026-12-11, run locally on `main` @ `c18112e`)
* Gate is green: `ruff check .` + `ruff format --check .` (67 files), `mypy src tests` (60 files),
  `lint-imports` (2 contracts kept), `pytest -m "not eval"` → **309 passed, 66 skipped, 20 deselected** in 18 s.
* All 66 skips are gated on `NK_TEST_DB_DSN` (mcp: `test_006_schema`, `test_007_sync`, `test_008_hybrid_search`,
  `test_009_indexer`, `test_014_e2e_http`; bot: `test_015_bridge_tracing`, `test_016_graph`).
  The tests apply `apply_migrations()` themselves and `TRUNCATE` their tables → one shared empty DB is enough.
* The 20 deselected are `@pytest.mark.eval` (need live llama.cpp on `:6969`/`:6970`) — stay out of CI.
* Repo state: **no** `.github/`, **no** `Makefile`; `.python-version` = `3.12`; `uv.lock` present.
* 300-line cap holds today (max file = 293 lines, `src/notekeeper_bot/graph/workflow.py`) → a CI guard passes.
* MCP `/health` returns 200 only while the DB answers (`server.py` `health()`), so it is a *real* smoke probe,
  not a static page. The in-process tool list needs no network: `asyncio.run(mcp.list_tools())`
  (same call `tests/mcp/test_014_schema_contract.py` makes).
* `docker-compose.yml` interpolates `${TG_BOT_TOKEN:?}` / `${TG_ALLOWED_USER_IDS:?}` at parse time →
  any compose invocation in CI must have both set, even when starting only `postgres notekeeper-mcp`.
  The `.env.example` placeholder passes the shape check in `tests/mcp/test_019_compose_contract.py`.
* The vault bind mount must exist and be writable by uid 10001 (`mkdir -p && chown 10001` — noted in compose).
* `AI_EMBED_URL` points at `host.docker.internal:6970`; CI has no llama.cpp ⇒ the smoke vault must stay **empty**
  (an empty vault triggers zero embedding calls during the startup scan).
* Bot startup: pool → `saver.setup()` → `tracer.open()` → `bridge.connect()` → health server →
  `bot.delete_webhook()` — a real call to `api.telegram.org`. With a fake token the container exits, so a bot
  *runtime* smoke is only possible with a mocked Telegram API (deliberately out of scope, see below).
* Catalog conventions (from `ai-warevo/.github` local checkout): consumers call reusables **directly**
  (`uses: ai-warevo/.github/.github/workflows/<name>.yml@main`) from `on_pr__main.yml` / `on_push__main.yml` /
  `on_wfd__release.yml`; registration happens in `.github/OVERVIEW.md` tables; `@main` refs (SHA pinning is
  allowed for consumers, not required); `actions/checkout@v4` and `actions/cache@v4` are already trusted there;
  `CHANGELOG.md`/`VERSION` are release-workflow territory and are not edited in normal PRs;
  never commit to `main`, push to the `dshagent` fork (`ai-vibeqodez/.github`) and open a PR.
* GitHub Actions constraint that shapes the design: `jobs.<id>.services` containers do **not** support `if`,
  so a conditional DB service would force two duplicate job variants — a guarded `docker run` step avoids that.
  Dynamic env *keys* (`env: { "${{ inputs.x }}": ... }`) are not reliably interpolated either —
  dynamic names go through a `$GITHUB_ENV` step.

## Locked design decisions
1. **Reusables in the catalog, thin callers in `batrak`.** Mirror the C++23 pattern: command strings come in
   as inputs (`setup_cmd`, `lint_cmd`, `test_cmd`), defaults assume a `Makefile` contract.
2. **One job for lint+tests** (shared uv cache, fast feedback) — the C++23 reusable splits lint/build into
   separate jobs only because builds are per-preset; Python has nothing to matrix here.
3. **Postgres as a `docker run` step** guarded by `if: inputs.with_postgres`, not `services:` (no `if` there).
   The DSN is exported under the caller-chosen name via `$GITHUB_ENV` (dynamic env keys don't interpolate).
4. **No silent skips in CI.** The caller passes `test_cmd: make test-live`; the target hard-fails without
   `NK_TEST_DB_DSN` instead of letting 66 tests skip. If CI is green, the DB suite actually ran.
5. **No new third-party setup actions.** `uv` comes from the runner image (or `pip install uv` fallback);
   caching reuses `actions/cache@v4` on `~/.cache/uv` keyed by `hashFiles('uv.lock')`; Python 3.12 is pinned by
   `.python-version`, everything else by `uv.lock` (`uv sync --frozen` → CI = local exactly).
6. **Secrets pass explicitly, not by inheritance.** The smoke reusable takes a `compose_env` input
   (multiline `KEY=VALUE`, applied via `$GITHUB_ENV`) instead of relying on caller-job `env:` reaching into
   reusable jobs — that inheritance is undocumented; the reusable must stay self-contained.
7. **`make` targets are the single gate definition** (`AGENTS.md §4` stops being four loose commands).
   `ci-fast` = lint + offline tests; `ci-deep` = lint + DB-backed tests; `smoke` = what the CI smoke job runs.
8. **Bot image is built, never run** in CI (fake token would die in `delete_webhook`). Bot behavior is covered
   by `tests/bot/test_018_health.py` (in-process `/health`) and the rest of the bot suite.

## Dependencies
* `001-uv-workspace-scaffold.md` (ruff/mypy/import-linter/pytest config exists),
* `018-entrypoints-and-health-endpoints.md` (`/health` probes exist),
* `019-dockerfiles-and-compose-wiring.md` (Dockerfiles + compose to smoke-test),
* **External:** the two reusable workflows must exist in `ai-warevo/.github` before `batrak` callers resolve.
  PR 1 (catalog) lands first; until it merges, PR 2 temporarily points `uses:` at the fork
  (`ai-vibeqodez/.github/...@<branch>`), then switches back to `ai-warevo/.github@main`.

Independent of 021 and 022 (works against whatever tests exist at merge time).

## Files to Create / Modify

**Repo `ai-warevo/.github` (branch e.g. `python-ci`, PR via fork):**
| Path | Action | Purpose |
| :--- | :--- | :--- |
| `.github/workflows/reusable__common__check_python.yml` | create | Lint + typed checks + tests, optional pgvector service |
| `.github/workflows/reusable__common__smoke_compose.yml` | create | Build images, compose up, poll health URLs, verify, down |
| `.github/OVERVIEW.md` | modify | Register both in "Active workflows" and "Reusable workflow contracts"; drop the "C++23 only" wording on `reusable__*.yml` |

**Repo `ai-warevo/batrak` (branch e.g. `ci`):**
| Path | Action | Purpose |
| :--- | :--- | :--- |
| `Makefile` | create | The `AGENTS.md §4` gate as targets: `lint`, `loc`, `test`, `test-live`, `smoke`, `ci-fast`, `ci-deep` |
| `.github/workflows/on_pr__main.yml` | create | PR gate: `check-python` + `smoke-compose` in parallel |
| `.github/workflows/on_push__main.yml` | create | Same on push to `main` (deploy-readiness signal) |
| `README.md` | modify | Short "CI / verification" section |
| `AGENTS.md` | modify | §4 gains one line: the gate runs in CI; `make test-live` fails without `NK_TEST_DB_DSN` |
| `.gitignore` | modify | Add `tmp/` (CI vault mount `./tmp/ci-vault` and future smoke data) |

## Step-by-Step Implementation Guide

### 1. Catalog: `.github/workflows/reusable__common__check_python.yml` (new)
```yaml
name: reusable__common__check_python

on:
  workflow_call:
    inputs:
      setup_cmd:
        type: string
        required: false
        default: 'uv sync --frozen'
        description: 'Install the project (uv workspace: syncs all members + dev group)'
      lint_cmd:
        type: string
        required: false
        default: 'make lint'
        description: 'Lint/format/type/import checks'
      test_cmd:
        type: string
        required: false
        default: 'make test'
        description: 'Test suite command'
      with_postgres:
        type: boolean
        required: false
        default: false
        description: 'Start a throwaway Postgres and export its DSN before tests'
      postgres_image:
        type: string
        required: false
        default: 'pgvector/pgvector:pg17'
      postgres_user:
        type: string
        required: false
        default: 'nk'
      postgres_password:
        type: string
        required: false
        default: 'pw'
      postgres_db:
        type: string
        required: false
        default: 'nk'
      dsn_env:
        type: string
        required: false
        default: 'NK_TEST_DB_DSN'
        description: 'Name of the env var that receives the DSN (exported via $GITHUB_ENV)'

jobs:
  check:
    name: Lint & Test
    runs-on: ubuntu-26.04
    timeout-minutes: 30
    permissions:
      contents: read
    steps:
      - uses: actions/checkout@v4

      - name: Cache uv
        uses: actions/cache@v4
        with:
          path: ~/.cache/uv
          key: uv-${{ runner.os }}-${{ hashFiles('uv.lock') }}

      # No third-party setup action: the runner image ships uv; pip is the fallback.
      - name: Ensure uv
        run: command -v uv || python3 -m pip install uv

      - name: Install
        run: ${{ inputs.setup_cmd }}

      - name: Lint
        run: ${{ inputs.lint_cmd }}

      # `services:` cannot be conditional (`if` is unsupported there); a guarded step
      # keeps one job for both modes.
      - name: Start Postgres
        if: inputs.with_postgres
        run: |
          docker run -d --name ci-pg -p 5432:5432 \
            -e POSTGRES_USER=${{ inputs.postgres_user }} \
            -e POSTGRES_PASSWORD=${{ inputs.postgres_password }} \
            -e POSTGRES_DB=${{ inputs.postgres_db }} \
            "${{ inputs.postgres_image }}"
          for i in $(seq 1 60); do
            docker exec ci-pg pg_isready \
              -U ${{ inputs.postgres_user }} -d ${{ inputs.postgres_db }} && break
            sleep 1
          done

      # Dynamic env *keys* do not interpolate, so the caller-chosen variable name
      # is exported through $GITHUB_ENV instead of an `env:` block.
      - name: Export DSN
        if: inputs.with_postgres
        run: echo "${{ inputs.dsn_env }}=postgresql://${{ inputs.postgres_user }}:${{ inputs.postgres_password }}@127.0.0.1:5432/${{ inputs.postgres_db }}" >> "$GITHUB_ENV"

      - name: Test
        run: ${{ inputs.test_cmd }}
```

### 2. Catalog: `.github/workflows/reusable__common__smoke_compose.yml` (new)
```yaml
name: reusable__common__smoke_compose

on:
  workflow_call:
    inputs:
      compose_file:
        type: string
        required: false
        default: 'docker-compose.yml'
      pre_cmd:
        type: string
        required: false
        default: ''
        description: 'Host prep before compose runs (mkdir/chown bind mounts, secrets)'
      compose_env:
        type: string
        required: false
        default: ''
        description: 'Multiline KEY=VALUE exported before compose calls (placeholders, ports)'
      up_services:
        type: string
        required: false
        default: ''
        description: 'Space-separated services to start; empty = the whole file'
      ready_urls:
        type: string
        required: false
        default: ''
        description: 'Multiline URLs polled with curl until 200'
      verify_cmd:
        type: string
        required: false
        default: ''
        description: 'Multiline one-shot assertion run after all URLs are green'
      ready_timeout_sec:
        type: number
        required: false
        default: 180

jobs:
  smoke:
    name: Compose smoke
    runs-on: ubuntu-26.04
    timeout-minutes: 25
    permissions:
      contents: read
    steps:
      - uses: actions/checkout@v4

      - name: Export compose env
        if: inputs.compose_env != ''
        run: printf '%s\n' "${{ inputs.compose_env }}" >> "$GITHUB_ENV"

      - name: Host prep
        if: inputs.pre_cmd != ''
        run: ${{ inputs.pre_cmd }}

      - name: Build images
        run: docker compose -f "${{ inputs.compose_file }}" build

      - name: Up
        run: docker compose -f "${{ inputs.compose_file }}" up -d ${{ inputs.up_services }}

      - name: Wait for endpoints
        run: |
          deadline=$(( $(date +%s) + ${{ inputs.ready_timeout_sec }} ))
          while read -r url; do
            [ -n "$url" ] || continue
            while ! curl -fsS "$url" > /dev/null; do
              [ "$(date +%s)" -lt "$deadline" ] || { echo "timeout waiting for $url" >&2; exit 1; }
              sleep 3
            done
            echo "ok: $url"
          done <<< "${{ inputs.ready_urls }}"

      - name: Verify
        if: inputs.verify_cmd != ''
        run: ${{ inputs.verify_cmd }}

      - name: Diagnostics on failure
        if: failure()
        run: |
          docker compose -f "${{ inputs.compose_file }}" ps
          docker compose -f "${{ inputs.compose_file }}" logs --no-color | tail -n 200

      - name: Down
        if: always()
        run: docker compose -f "${{ inputs.compose_file }}" down -v
```

### 3. Catalog: register in `.github/OVERVIEW.md`
* "Active workflows": reword the `reusable__*.yml` row from *"Reusable C++23 build, coverage, sanitizer, and
  release workflows"* to *"Reusable C++23 and Python build/test/coverage/release workflows"*.
* "Reusable workflow contracts": add two rows —
  `reusable__common__check_python.yml` (*uv install, lint/type/import checks, tests; optional throwaway
  Postgres exported under a caller-chosen DSN variable*) and
  `reusable__common__smoke_compose.yml` (*compose build/up, health-URL polling, one-shot verify, teardown*).

### 4. `batrak`: `Makefile` (new)
```make
UV := uv run

lint: lint-py type imports loc
lint-py:
	$(UV) ruff check . && $(UV) ruff format --check .
type:
	$(UV) mypy src tests
imports:
	$(UV) lint-imports
loc:  # AGENTS §2: source files stay below 300 lines
	@git ls-files src | grep '\.py$$' | xargs wc -l \
	  | awk '$$1 > 300 && $$2 != "total" { print "over 300 lines: " $$0; bad = 1 } END { exit bad }'
test:
	$(UV) pytest -m "not eval" -q
test-live:  # same suite, but the DB-backed part must run: no silent skips in CI
	@test -n "$$NK_TEST_DB_DSN" || { echo "NK_TEST_DB_DSN is required (docker compose up -d postgres)" >&2; exit 2; }
	$(UV) pytest -m "not eval" -q
smoke:  # what the CI smoke job runs
	docker compose build
	docker compose up -d postgres notekeeper-mcp
smoke-down:
	docker compose down -v
ci-fast: lint test
ci-deep: lint test-live

.PHONY: lint lint-py type imports loc test test-live smoke smoke-down ci-fast ci-deep
```
No `ci-coverage` / `build-release`: `pytest-cov` is not a dev dependency and the project ships no binary
artifacts. Add both only when a coverage badge or GHCR push is actually wanted.

### 5. `batrak`: `.github/workflows/on_pr__main.yml` (new)
```yaml
name: on_pr__main

on:
  pull_request:
    branches: [main]

permissions:
  contents: read

concurrency:
  group: on_pr__main-${{ github.ref }}
  cancel-in-progress: true

jobs:
  check-python:
    uses: ai-warevo/.github/.github/workflows/reusable__common__check_python.yml@main
    with:
      lint_cmd: make lint
      test_cmd: make test-live
      with_postgres: true

  smoke-compose:
    uses: ai-warevo/.github/.github/workflows/reusable__common__smoke_compose.yml@main
    with:
      up_services: postgres notekeeper-mcp
      # compose interpolates `${TG_BOT_TOKEN:?}` for the whole file even when the bot
      # service is not started; use the .env.example placeholders (test_019 checks the shape).
      compose_env: |
        TG_BOT_TOKEN=1234567890:AAF_replace_with_botfather_token
        TG_ALLOWED_USER_IDS=123456789
        VAULT_HOST_PATH=./tmp/ci-vault
      pre_cmd: mkdir -p tmp/ci-vault && chown 10001 tmp/ci-vault
      ready_urls: http://127.0.0.1:4242/health
      verify_cmd: |
        docker compose exec -T notekeeper-mcp python -c "import asyncio, notekeeper_mcp.server as s; print(sorted(t.name for t in asyncio.run(s.mcp.list_tools())))"
```
Notes:
* No `paths:` filter — in a Python repo every diff (docs, migrations, workflows) must pass the gate.
* The vault mount stays **empty** (no llama.cpp in CI ⇒ any indexed note would fail embedding).
* The verify step needs no DB and no network: `mcp.list_tools()` is the in-process registry the
  flat-schema test uses. Its output (six tool names) is read in the job log.
* The two jobs run in parallel: the smoke builds images and checks a different slice than the test job.
* Until the catalog PR merges, point both `uses:` at the fork
  (`ai-vibeqodez/.github/.github/workflows/...@python-ci`) to iterate, then restore `@main`.

### 6. `batrak`: `.github/workflows/on_push__main.yml` (new)
Identical to the PR file except: `on: { push: { branches: [main] } }` and
`cancel-in-progress: false` (`main` runs are the deploy history — never cancel them).

### 7. `batrak`: docs and ignore file
* `README.md`: add a short `## CI / Verification` section — `make ci-fast` (offline), `make ci-deep`
  (needs `docker compose up -d postgres` + `NK_TEST_DB_DSN`), `make smoke && make smoke-down`;
  PR/push checks are enforced by GitHub Actions; evals (`-m eval`) still run only locally against llama.cpp.
* `AGENTS.md` §4: append one line — the gate is executed in CI on every PR/push; `make test-live`
  (used by CI) exits non-zero when `NK_TEST_DB_DSN` is unset, so nobody "fixes" a red CI by re-enabling skips.
* `.gitignore`: add `tmp/` next to the existing `/vault/` entry.

## Verification (this task ships no application code; no new unit tests)
1. `make lint` — ruff, mypy, import-linter, `loc` (the awk one-liner must pass on today's max of 293 lines).
2. `make test` — 309 passed / 66 skipped / 20 deselected, exactly as before (CI-enabling must not change
   local offline behavior).
3. `docker compose up -d postgres && export NK_TEST_DB_DSN=… && make test-live` — the 66 DB-gated tests run;
   fix any that turn red *in the same PR* (they have never run in CI). Never weaken markers or asserts.
4. `make smoke && make smoke-down` locally — the exact commands the runner executes; assert `/health` returns
   `{"status": "ok", "service": "notekeeper_mcp"}` and the verify step prints the six tool names.
5. YAML sanity in both repos:
   `uv run --with pyyaml python -c "import glob, yaml; [yaml.safe_load(open(f)) for f in glob.glob('.github/workflows/*.yml')]"`.
6. On GitHub: both checks green on the PR; after merge, set `check-python` and `smoke-compose` as
   **required status checks** for `main` (Settings → Branch protection, or
   `gh api repos/ai-warevo/batrak/branches/main/protection …`). Without this, green CI blocks nothing.

## Definition of Done
* [ ] Catalog PR merged: two reusable workflows registered in `.github/OVERVIEW.md`, catalog CI green.
* [ ] `batrak` PR merged: `Makefile`, two caller workflows, README/AGENTS/.gitignore updated.
* [ ] PR checks green and the pytest log inside `check-python` shows **0 skips caused by a missing DB**
      (≈375 passed / 20 deselected; exact number = whatever the suite holds by then).
* [ ] `smoke-compose` log shows both images built, `ok: http://127.0.0.1:4242/health`, and the six tool names.
* [ ] `make ci-fast` and (with compose up) `make ci-deep` pass locally on `main`.
* [ ] `main` branch protection requires both checks.

## Explicitly Out of Scope (with the upgrade path)
* **Bot runtime smoke** — `delete_webhook()` hits the real Telegram API, so a fake token kills the container.
  When wanted: `docker-compose.ci.yml` override with `extra_hosts: ["api.telegram.org:host-gateway"]`, a ~10-line
  stub server answering `{"ok": true, "result": []}` to every bot method, a `ready_urls` entry for
  `http://127.0.0.1:8080/health`, and a `up_services` list that includes `notekeeper-bot`.
* **Release/deploy workflow** (`on_wfd__release.yml`) — no tags, `VERSION`, or registry secrets yet; arrives with
  the need to push images to GHCR (the catalog's `release__*` reusables are the starting point).
* **`/metrics` smoke** — task 021 is unimplemented; the endpoints do not exist.
* **Coverage badge / `ci-coverage`** — needs `pytest-cov` (absent) and a badge branch; add on demand.
* **Evals in CI** — need GPU llama.cpp on `:6969`/`:6970`; stay local per task 020.

## Risks & Mitigations
* **66 never-run tests may be red on a live DB.** Do not "fix" CI by dropping `with_postgres` — that restores
  a blind gate. Step 3 of Verification surfaces failures locally first; fix them in this PR.
* **Runner label `ubuntu-26.04`** is taken from current catalog practice (and implies docker + uv availability);
  if a runner in the pool lacks it, change the label in the two `batrak` callers only.
* **`chown 10001` needs root** — fine on GitHub-hosted runners; a rootless self-hosted runner fails loudly in
  the `Host prep` step instead of timing out on `/health`.
* **`uv sync --frozen` vs a stale `uv.lock`** — an honest, actionable error; resolve with `uv lock` in the PR.
* **`@main` refs to the catalog** are the org convention (OVERVIEW "Permissions and supply chain"); `batrak`
  may pin reviewed SHAs later — one line per `uses:`.

## Result

Implemented 2026-12-11 on top of `ba55c28` (022). Everything in "Files to Create / Modify" exists; the GitHub-side
half of the Definition of Done is **not** done (see "Open" below) because this session had no working `git` over SSH.

* **Catalog `ai-warevo/.github`** — local branch `feat/python-ci` (never `main`, per its `AGENTS.md`):
  `reusable__common__check_python.yml`, `reusable__common__smoke_compose.yml`, both registered in `.github/OVERVIEW.md`.
* **`batrak`** — `Makefile`, `.github/workflows/on_pr__main.yml`, `.github/workflows/on_push__main.yml`, README
  `## CI / Verification`, one line under `AGENTS.md §4`, `tmp/` in `.gitignore`.
  `tests/mcp/test_019_compose_contract.py::test_no_secrets_committed_in_compose` now scans the two workflow files too:
  they carry the same bot-token placeholder as compose, and a pasted real token must fail the gate.

### Where the implementation differs from the plan (each backed by a measurement)

| Plan | Shipped | Evidence |
| :--- | :--- | :--- |
| "the runner image ships uv", fallback `pip install uv` | Same fallback, hardened: `pip install --user --break-system-packages uv` + `~/.local/bin` through `$GITHUB_PATH` | `actions/runner-images` `Ubuntu2604-Readme.md` (image 20261129.15.1) lists Docker Compose 5.1.3, make, curl and **no `uv`**, so the fallback is the common path. `--break-system-packages` is accepted by any pip ≥ 23 and is what a PEP 668-managed interpreter demands; `$GITHUB_PATH` does not assume `~/.local/bin` is already on `PATH` |
| `pg_isready -U … -d …`, loop only | `pg_isready -h 127.0.0.1 …`, plus one re-check after the loop, plus a `Stop Postgres` step | Measured on `pgvector/pgvector:pg17`: the unix-socket probe says "ready" at +614 ms (the init's temporary server) and is *not* ready again at +754 ms; TCP answers only at +863 ms. The plan's loop could exit in the false-ready window and the suite would start during the restart |
| `pre_cmd: … && chown 10001 tmp/ci-vault` | `… && chmod 0777 tmp/ci-vault` | Hosted runners run as the non-root `runner` user; `chown` to another uid needs root (reproduced here: `Operation not permitted`, `chmod` exits 0). Same effect on a native filesystem, no `sudo` dependency |
| `verify_cmd` prints the six tool names | Prints **and asserts** them | A mismatch exits 1 (checked against a deliberately wrong list); a print-only step has no failure mode |
| `${{ inputs.compose_env }}` / `${{ inputs.ready_urls }}` inlined into `run:` | Passed through `env:`; blank lines dropped before `$GITHUB_ENV` | Values are data: inlined, bash expands `$`/quotes in them and a stray empty line is an invalid `$GITHUB_ENV` record |
| uv cache keyed by `hashFiles('uv.lock')` | + `restore-keys: uv-<os>-` | uv's cache is content-addressed, so a lock bump reuses everything that did not change |
| — | — | As planned: no `ci-coverage`/`build-release` (no `pytest-cov`, no artifacts), callers use `@main` (the end state; point them at `ai-vibeqodez/.github@feat/python-ci` only to iterate before the catalog PR merges). Catalog `CHANGELOG.md` untouched: its `AGENTS.md` says the release workflow generates it from commit subjects, and the last CI commits (`431aafc`, `1a5c5d3`) did not touch it |

### Verified in this session

| Check | Result |
| :--- | :--- |
| `actionlint` 1.7.12, both `batrak` callers | clean |
| `actionlint`, the two reusables | only `label "ubuntu-26.04" is unknown` — the linter's built-in label list predates the image; the label is valid (`runner-images` README) and every existing catalog reusable gets the same finding |
| Caller inputs vs. the reusables' `workflow_call` contracts; `yaml.safe_load` (4 files); `bash -n` on every `run:` | all valid |
| `make ci-fast` | exit 0 — ruff "All checks passed!", ruff format 93 files, mypy 66 files, lint-imports 2 kept, `loc` (max 293 lines); **371 passed, 66 skipped, 20 deselected** |
| `make ci-deep` (throwaway `pgvector/pgvector:pg17` started exactly as the reusable does) | exit 0 — **437 passed, 20 deselected**, 0 skipped |
| `make test-live` without `NK_TEST_DB_DSN` | exit 2, `NK_TEST_DB_DSN is required …` |
| `make loc` guard | a 301-line file → `over 300 lines: …`, exit 1; 300 lines → exit 0 |
| `docker compose config` (CI env, no `.env`) | exit 0; without the two bot placeholders it fails on `${TG_BOT_TOKEN:?}` / `${TG_ALLOWED_USER_IDS:?}` |
| `make smoke` (Compose v5.8.1) | both images built; postgres `Started → Healthy`, mcp `Started` |
| "Wait for endpoints" loop, verbatim | `ok: http://…:4242/health` after 3 s; body `{"status":"ok","service":"notekeeper_mcp"}`, HTTP 200; compose postgres holds `indexed_files,note_chunks`, so the 200 is a real DB probe; 0 embedding calls in the log |
| "Verify", verbatim | `['append_to_note', 'create_note', 'delete_note', 'read_note', 'search_vault', 'update_section']`, exit 0 |
| `make smoke-down` | exit 0; 0 containers / volumes / networks left |

Sandbox substitution, stated plainly: this Docker Desktop squashes every bind mount to `root:root 0755` inside
containers, so uid 10001 could not write to *any* host directory and the first `make smoke` crash-looped on
`git init failed: /vault/.git: Permission denied`. The passing run mounted a tmpfs volume owned by `10001` in place of
the bind mount (an override file kept in `/tmp`, nothing in the repo). `pre_cmd` itself ran verbatim (exit 0). The one
thing not exercised on native Linux is therefore "a `0777` host directory is writable by uid 10001 through a bind
mount" — plain POSIX DAC, and the same contract `docker-compose.yml` already documents for the production vault.

### Open (needs push/PR access and the maintainer's merge)

1. Push `ai-warevo/.github` `feat/python-ci` to the `dshagent` fork and open the catalog PR — **first**: `batrak`'s
   callers reference `ai-warevo/.github@main`, which does not hold the two reusables until that PR merges.
2. Push `batrak` `main` (16 commits as of this result, unpushed) and confirm both checks are green: the
   `check-python` pytest line must read `437 passed, 20 deselected` (no `skipped`), and `smoke-compose` must log both
   images built, `ok: …/health` and the six names.
3. Branch protection on `main`: the required checks are named **`check-python / Lint & Test`** and
   **`smoke-compose / Compose smoke`** (GitHub prefixes the reusable job's `name` with the caller's job id).
