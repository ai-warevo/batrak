# 019 — Production Dockerfiles and full `docker-compose.yml`

## Goal & Phase Reference
**Phase 4** (`docs/ROADMAP.md` — *Phase 4*, bullet 6: *"Production `Dockerfile`s and full `docker-compose.yml` wiring"*).
Single outcome: `docker compose up -d` starts Postgres, `notekeeper-mcp`, and `notekeeper-bot` with correct dependencies, health checks, and a mounted vault.

## Dependencies
`006-mcp-settings-compose-and-schema.md`, `010-git-autocommit-and-background-sync.md`, `018-entrypoints-and-health-endpoints.md`

## Files to Create / Modify
* Create: `Dockerfile.mcp`
* Create: `Dockerfile.bot`
* Modify: `docker-compose.yml` — add `notekeeper-mcp` and `notekeeper-bot` next to the existing `postgres` service
* Create: `.dockerignore`
* Create: `tests/mcp/test_019_compose_contract.py`

## Step-by-Step Implementation Guide (Junior-Friendly)

### 1. Shared image recipe — `uv`-based, no pip, no venv activation
```dockerfile
# Dockerfile.mcp
FROM ghcr.io/astral-sh/uv:python3.12-bookworm-slim AS builder
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy
WORKDIR /app

COPY pyproject.toml uv.lock ./
COPY src/notekeeper_core/pyproject.toml src/notekeeper_core/pyproject.toml
COPY src/notekeeper_mcp/pyproject.toml src/notekeeper_mcp/pyproject.toml
COPY src/notekeeper_bot/pyproject.toml  src/notekeeper_bot/pyproject.toml
RUN uv sync --frozen --no-dev --no-install-workspace

COPY src/ src/
RUN uv sync --frozen --no-dev --no-install-workspace

FROM python:3.12-slim-bookworm
RUN useradd --create-home --uid 10001 notekeeper
WORKDIR /app
COPY --from=builder --chown=notekeeper:notekeeper /app /app
USER notekeeper
ENV PATH="/app/.venv/bin:$PATH" VAULT_ROOT=/vault
EXPOSE 4242
HEALTHCHECK --interval=30s --timeout=5s --retries=3 CMD python -c "import urllib.request as u;u.urlopen('http://127.0.0.1:4242/health',timeout=3)"
CMD ["python", "-m", "notekeeper_mcp"]
```
`Dockerfile.bot` is identical except: drop the `VAULT_ROOT=/vault` ENV (the bot never touches the vault), change the healthcheck URL to `http://127.0.0.1:8080/health`, expose `8080`, and use `CMD ["python", "-m", "notekeeper_bot"]`.
Why this shape:
* The two-stage build keeps `.venv` out of the image's editable-install problem: the second `uv sync` re-installs the workspace packages as *regular* (non-editable) installs, so the container runs the copied source, not a bind-mount-dependent path.
* **`uv.lock` must be committed** (`uv lock` once and commit it); `--frozen` is what makes builds reproducible and stops CI from silently upgrading `mcp` past `<3` or `langgraph` past `<2`.
* Run as a non-root user. Git commits made by root inside a mounted volume create root-owned files that break Syncthing on the host — this is a real failure mode for this project, not pedantry.
* Git must exist in the runtime image for `git_sync.py`: add `apt-get update && apt-get install -y --no-install-recommends git ca-certificates && rm -rf /var/lib/apt/lists/*` **before** `USER notekeeper`.
* Do **not** put `--no-cache` build args or multi-arch cleverness in; keep both files ~30 lines.

### 2. `.dockerignore`
```
.git
.venv
**/__pycache__
tests
docs
tmp
.env
.mypy_cache
.ruff_cache
.pytest_cache
data
todo
```
`tmp/` especially — it holds unrelated course material and would bloat the context. `tests` excluded keeps secrets/fixtures out of images.

### 3. `docker-compose.yml` — the three services
```yaml
services:
  postgres:
    image: pgvector/pgvector:pg17
    environment:
      POSTGRES_USER: ${DB_USER:-notekeeper}
      POSTGRES_PASSWORD: ${DB_PASSWORD:-notekeeper_secret_change_me}
      POSTGRES_DB: ${DB_NAME:-notekeeper}
    ports: ["${DB_PORT:-5432}:5432"]      # host access for NK_TEST_DB_DSN
    volumes: ["nk_pg:/var/lib/postgresql/data"]
    healthcheck:
      test: ["CMD-SHELL", "pg_isready -U ${DB_USER:-notekeeper} -d ${DB_NAME:-notekeeper}"]
      interval: 5s
      timeout: 5s
      retries: 10

  notekeeper-mcp:
    build: { context: ., dockerfile: Dockerfile.mcp }
    environment:
      VAULT_ROOT: /vault
      DB_DSN: postgresql://${DB_USER:-notekeeper}:${DB_PASSWORD:-notekeeper_secret_change_me}@postgres:5432/${DB_NAME:-notekeeper}
      AI_EMBED_URL: http://host.docker.internal:6970/v1/embeddings
      MCP_HOST: 0.0.0.0
      MCP_PORT: "4242"
      VAULT_GIT_SYNC_INTERVAL_SEC: "300"
    ports: ["4242:4242"]
    volumes: ["${VAULT_HOST_PATH:-./vault}:/vault"]
    depends_on:
      postgres: { condition: service_healthy }
    restart: unless-stopped

  notekeeper-bot:
    build: { context: ., dockerfile: Dockerfile.bot }
    environment:
      TG_BOT_TOKEN: ${TG_BOT_TOKEN:?set TG_BOT_TOKEN in .env}
      TG_ALLOWED_USER_IDS: ${TG_ALLOWED_USER_IDS:?set TG_ALLOWED_USER_IDS in .env}
      AI_LLM_URL: http://host.docker.internal:6969/v1
      AI_LLM_MODEL: ${AI_LLM_MODEL:-gemma-3-12b-it}
      MCP_URL: http://notekeeper-mcp:4242/mcp
      DB_DSN: postgresql://${DB_USER:-notekeeper}:${DB_PASSWORD:-notekeeper_secret_change_me}@postgres:5432/${DB_NAME:-notekeeper}
    ports: ["8080:8080"]
    depends_on:
      postgres: { condition: service_healthy }
      notekeeper-mcp: { condition: service_started }
    restart: unless-stopped

volumes:
  nk_pg:
```
Rules encoded here:
* **Service names are the DNS names** — `DB_DSN` host is `postgres`, `MCP_URL` host is `notekeeper-mcp`. Never `localhost` between containers (the #1 compose mistake).
* `AI_EMBED_URL`/`AI_LLM_URL` point at the **host's** llama.cpp/embedding servers: `host.docker.internal` (add `extra_hosts: ["host.docker.internal:host-gateway"]` on Linux).
* `depends_on` with `condition: service_healthy` for Postgres. The bot waits only for *started* (not healthy) on the MCP server — `/mcp` sessions are established lazily by `bridge.connect()` with its own retry, and a hard dependency would make the bot crash-loop when the MCP server is briefly restarting.
* `${VAULT_HOST_PATH:-./vault}` and `${TG_BOT_TOKEN:?…}`/`${TG_ALLOWED_USER_IDS:?…}` use compose interpolation, **not** hardcoded values. `${VAR:?msg}` makes `docker compose up` fail fast with a readable message instead of starting a tokenless bot. `.env` (already git-ignored) supplies these.
* `restart: unless-stopped` on both services.
* The vault bind mount is read-write for exactly one container (`notekeeper-mcp`); the bot never touches it.

### 4. Volume ownership gotcha (the one that costs hours)
The first `notekeeper-mcp` run inside a fresh bind mount creates `.trash/` and Git state as uid `10001`. If the host directory is owned by a different uid, Git operations fail with `detected dubious ownership`. Pre-create the host dir and, in `git_sync.py`'s `ensure_repository`, run `git config --global --add safe.directory /vault` **inside the container at startup** (add it to the entrypoint command in the compose service: `command: ["sh","-c","git config --global --add safe.directory /vault || true; python -m notekeeper_mcp"]`).
Also add `GIT_CONFIG_GLOBAL=/tmp/gitconfig` to the environment so the container's git config never collides with a mounted host config.

### 5. Health checks in compose
Add to both app services — `4242` for `notekeeper-mcp`, `8080` for `notekeeper-bot`:
```yaml
    healthcheck:
      # notekeeper-mcp:
      test: ["CMD-SHELL", "python -c \"import urllib.request as u;u.urlopen('http://127.0.0.1:4242/health',timeout=3)\""]
      # notekeeper-bot: same command with http://127.0.0.1:8080/health
      interval: 30s
      timeout: 5s
      retries: 3
```
This is what `depends_on: condition: service_healthy` consumes in later tooling.

## Unit / Integration Tests to Write
`tests/mcp/test_019_compose_contract.py` — no Docker required; parse the files as text/yaml so CI runs anywhere:
1. `test_compose_has_three_services` — `postgres`, `notekeeper-mcp`, `notekeeper-bot`.
2. `test_mcp_dsn_points_at_service_name` — the `DB_DSN` host equals `postgres`, never `localhost`.
3. `test_bot_mcp_url_points_at_service_name` — equals `http://notekeeper-mcp:4242/mcp`.
4. `test_no_secrets_committed_in_compose` — neither `docker-compose.yml` nor `.env.example` contains a real Telegram token shape (`^\d{6,}:[A-Za-z0-9_-]{30,}` must match no line other than the explicit `AAF_replace_with_botfather_token` placeholder).
5. `test_required_interpolated_vars_fail_fast` — `TG_BOT_TOKEN` and `TG_ALLOWED_USER_IDS` use the `${VAR:?…}` form.
6. `test_mcp_depends_on_healthy_postgres` — `condition: service_healthy`.
7. `test_vault_mounted_only_in_mcp_service` — `/vault` appears in `notekeeper-mcp` volumes and nowhere in `notekeeper-bot`.
8. `test_healthchecks_reference_the_right_ports` — 4242 in the MCP service, 8080 in the bot service.
9. `test_dockerfiles_use_frozen_sync` — both Dockerfiles contain `uv sync --frozen` (guards reproducible builds).
10. `test_dockerfiles_run_as_non_root` — `USER notekeeper` present after the copy stage.
11. `test_dockerfiles_pin_python_312` — base image tag contains `python3.12`.
12. `test_git_installed_in_mcp_image` — `apt-get install … git` appears in `Dockerfile.mcp` (vault sync is a hard requirement).
13. `test_dockerignore_excludes_tmp_and_tests`.
14. `test_commands_match_entrypoints` — `CMD` is `python -m notekeeper_mcp` / `python -m notekeeper_bot`.

## Definition of Done (Verification Commands)
```bash
uv run ruff check . && uv run ruff format --check .
uv run mypy src tests
uv run lint-imports
uv run pytest tests/mcp/test_019_compose_contract.py -v
uv run pytest -m "not eval"
docker compose config --quiet          # validates interpolation and schema
docker compose build                    # both images build
docker compose up -d && sleep 20
curl -s localhost:4242/health && curl -s localhost:8080/health
docker compose logs notekeeper-mcp | tail -20
```
`curl` must print `{"status":"ok","service":"notekeeper_mcp"}` and `{"status":"ok","service":"notekeeper_bot"}`. Then stop with `docker compose down` (keep the volume; use `down -v` only when resetting Postgres data).

## Result

**Status:** DONE — `Dockerfile.mcp` (33 lines), `Dockerfile.bot` (27), `.dockerignore` (18),
`docker-compose.yml` (23 → 77: the postgres service is unchanged, the two app services are added),
`tests/mcp/test_019_compose_contract.py` (134 lines, 15 tests: the guide's 14 plus the migrations
copy), and `/vault/` in `.gitignore`.

**Gate (all green):**
```
uv run ruff check . && uv run ruff format --check .   All checks passed! / 65 files already formatted
uv run mypy src tests                                Success: no issues found in 58 source files
uv run lint-imports                                  Contracts: 2 kept, 0 broken.
uv run pytest tests/mcp/test_019_compose_contract.py 15 passed
uv run pytest -m "not eval"                          309 passed, 66 skipped
docker compose config --quiet                        exit 0 (real compose CLI, see deviations)
docker compose build                                 batrak-notekeeper-mcp 558 MB / batrak-notekeeper-bot 438 MB
docker compose up -d --wait postgres notekeeper-mcp  notekeeper-mcp Up (healthy), postgres Up (healthy)
```

Live-run evidence, all from the compose stack (then `docker compose down -v`, volume removed):
```
docker exec notekeeper-mcp python -c urlopen(.../health)   {"status":"ok","service":"notekeeper_mcp"}
docker compose exec postgres psql -c '\dt'                indexed_files, note_chunks (both owned by notekeeper)
docker compose logs notekeeper-mcp                        startup index reconciled; session manager started;
                                                          Uvicorn running on http://0.0.0.0:4242; GET /health 200
                                                          git remote sync disabled: no 'origin' remote
```
The vault `/vault/.git` was created by uid 10001 inside the bind mount, and a source-owned repo
(uid 1000) reproduced `fatal: detected dubious ownership` for uid 10001; after the two commands the
compose service runs (`git config --global --add safe.directory /vault` with `GIT_CONFIG_GLOBAL`)
`git status` reports `## No commits yet on main`. The `GIT_CONFIG_GLOBAL` + `safe.directory` pair is
load-bearing, not decorative.

**Decisions / deviations worth knowing:**
* `uv sync --frozen` on the guide's second (source) stage would not have installed anything: the flag
  is `--no-install-workspace`, so the second sync must drop it (`uv sync --frozen --no-dev`). With the
  guide's duplicate command the images would build but `python -m notekeeper_mcp` would fail on
  `import notekeeper_core`; the fix installs all three workspace members editable, and the image check
  printed `notekeeper_mcp.__file__ = /app/src/notekeeper_mcp/__init__.py`.
* The guide never copies `migrations/`, yet `server.py` resolves the DDL as
  `Path(__file__).parents[2] / "migrations" / "001_init.sql"` — `/app/migrations/001_init.sql` in the
  image. Without `COPY migrations/ migrations/` the first `_lifespan` dies with `FileNotFoundError`;
  the copy is pinned by `test_mcp_image_copies_migrations`, and inside the image the file exists.
* Health checks live in `docker-compose.yml` only (the guide put a `HEALTHCHECK` in both Dockerfiles
  as well). `depends_on: condition: service_healthy` consumes the compose healthcheck; a second copy
  in the image is the same command to keep in sync. The check uses `python -c urllib`, not `curl`,
  which the slim image does not ship.
* The MCP `command` ends with `exec python -m notekeeper_mcp` (the guide omitted `exec`). Without it
  `docker stop` signals the `sh` wrapper instead of uvicorn, losing the graceful lifespan shutdown.
* `vault/` is now ignored in `.gitignore` and `.dockerignore` (not in the task's file list): the
  default `${VAULT_HOST_PATH:-./vault}` would otherwise drop an entire Obsidian vault into the repo,
  and the next `docker compose build` would tar it into the build context.
* `.env.example` has a pre-existing uncommitted one-line change (`AI_EMBED_MODEL`) that this task did
  not make and did not stage; the contract test only reads that file for token-shaped values.
* The bot image has no `git`/apt layer (it never touches the vault); only the MCP image installs
  `git ca-certificates` before switching to `USER notekeeper`.
* `notekeeper-mcp` uses `extra_hosts: host.docker.internal:host-gateway` like the bot, so
  `${AI_EMBED_URL}` reaches the host's llama.cpp on Linux as well as Docker Desktop.

**Mutation sweep (`tests/mcp/test_019_compose_contract.py` after each edit):**

| Mutation | Caught by |
| :--- | :--- |
| MCP `DB_DSN` host `postgres` → `localhost` | `test_mcp_dsn_points_at_service_name` |
| bot `MCP_URL` → `localhost` | `test_bot_mcp_url_points_at_service_name` |
| `TG_BOT_TOKEN` loses its `:?` fail-fast form | `test_required_interpolated_vars_fail_fast` |
| MCP healthcheck moved to port 8080 | `test_healthchecks_reference_the_right_ports` |
| MCP vault volume removed | `test_vault_mounted_only_in_mcp_service` |
| bot waits for a *healthy* MCP instead of *started* | `test_mcp_depends_on_healthy_postgres` |
| `COPY migrations/` removed from `Dockerfile.mcp` | `test_mcp_image_copies_migrations` |
| `USER root` added after `USER notekeeper` | `test_dockerfiles_run_as_non_root` |
| `git` dropped from the MCP apt install | `test_git_installed_in_mcp_image` |
| bot `CMD` switched to `notekeeper_mcp` | `test_commands_match_entrypoints` |
| builder base image switched to `python3.13` | `test_dockerfiles_pin_python_312` |
| `tmp` removed from `.dockerignore` | `test_dockerignore_excludes_tmp_and_tests` |
| token-shaped value added to `.env.example` | `test_no_secrets_committed_in_compose` |
| first `uv sync` loses `--frozen` | `test_dockerfiles_use_frozen_sync` |

14 of 14 mutations were caught.

**Environment deviation:** this sandbox has no `compose` CLI plugin (task 006 hit the same wall), and
`~/.docker` is read-only — so a compose v5.8.1 plugin was downloaded to `/tmp/nk-docker/cli-plugins`
and used via `DOCKER_CONFIG=/tmp/nk-docker`, which made `config`, `build` and `up --wait` real
instead of text-only. Docker Desktop's daemon has its own VM filesystem, so a bind-mount source path
resolves inside the VM, not in this workspace: the vault dir for the live run was created by the
daemon as root-owned, `chmod 777`-ed through a one-shot helper container, and removed the same way;
the temporary `.vault-019` path was deleted from the workspace and `docker compose down -v` left no
containers, network or volume behind. The bot service was deliberately **not** started: `.env` holds
a live Telegram token and `restart: unless-stopped` would poll Telegram from this machine. Its image
was verified instead by importing `notekeeper_bot.__main__` as uid 10001 (`/app/src/...`, no dev
deps) and by `python -m notekeeper_bot` exiting 1 with a `ValidationError` naming both required
settings — the fail-fast path from task 018, now inside the real image.
