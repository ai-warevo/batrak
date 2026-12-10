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
EXPOSE 7700
HEALTHCHECK --interval=30s --timeout=5s --retries=3 CMD python -c "import urllib.request as u;u.urlopen('http://127.0.0.1:7700/health',timeout=3)"
CMD ["python", "-m", "notekeeper_mcp"]
```
`Dockerfile.bot` is identical except: it also copies nothing extra, exposes `7701`, and `CMD ["python", "-m", "notekeeper_bot"]`.
Why this shape:
* The two-stage build keeps `.venv` out of the image's editable-install problem: the second `uv sync` re-installs the workspace packages as *regular* (non-editable) installs, so the container runs the copied source, not a bind-mount-dependent path.
* **`uv.lock` must be committed** (`uv lock` once and commit it); `--frozen` is what makes builds reproducible and stops CI from silently upgrading `mcp` past `<2`.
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
      POSTGRES_USER: notekeeper
      POSTGRES_PASSWORD: notekeeper
      POSTGRES_DB: notekeeper
    volumes: ["nk_pg:/var/lib/postgresql/data"]
    healthcheck:
      test: ["CMD-SHELL", "pg_isready -U notekeeper -d notekeeper"]
      interval: 5s
      timeout: 5s
      retries: 10

  notekeeper-mcp:
    build: { context: ., dockerfile: Dockerfile.mcp }
    environment:
      VAULT_ROOT: /vault
      PG_DSN: postgresql://notekeeper:notekeeper@postgres:5432/notekeeper
      EMBED_BASE_URL: http://host.docker.internal:6970
      MCP_HOST: 0.0.0.0
      MCP_PORT: "7700"
      GIT_SYNC_INTERVAL_SEC: "300"
      GIT_REMOTE_NAME: origin
      LOG_LEVEL: INFO
    ports: ["7700:7700"]
    volumes: ["${VAULT_HOST_PATH:-./vault}:/vault"]
    depends_on:
      postgres: { condition: service_healthy }
    restart: unless-stopped

  notekeeper-bot:
    build: { context: ., dockerfile: Dockerfile.bot }
    environment:
      BOT_TOKEN: ${BOT_TOKEN:?set BOT_TOKEN in .env}
      ALLOWED_USER_ID: ${ALLOWED_USER_ID:?set ALLOWED_USER_ID in .env}
      LLM_BASE_URL: http://host.docker.internal:6969/v1
      MCP_URL: http://notekeeper-mcp:7700/mcp
      CHECKPOINT_DB: /data/notekeeper_bot.sqlite3
      LOG_LEVEL: INFO
    ports: ["7701:7701"]
    volumes: ["nk_bot_data:/data"]
    depends_on:
      notekeeper-mcp: { condition: service_started }
    restart: unless-stopped

volumes:
  nk_pg:
  nk_bot_data:
```
Rules encoded here:
* **Service names are the DNS names** — `PG_DSN` host is `postgres`, `MCP_URL` host is `notekeeper-mcp`. Never `localhost` between containers (the #1 compose mistake).
* `EMBED_BASE_URL`/`LLM_BASE_URL` point at the **host's** llama.cpp/embedding servers: `host.docker.internal` (add `extra_hosts: ["host.docker.internal:host-gateway"]` on Linux).
* `depends_on` with `condition: service_healthy` for Postgres. The bot waits only for *started* (not healthy) on the MCP server — `/mcp` sessions are established lazily by `bridge.connect()` with its own retry, and a hard dependency would make the bot crash-loop when the MCP server is briefly restarting.
* `${VAULT_HOST_PATH:-./vault}` and `${BOT_TOKEN:?…}` use compose interpolation, **not** hardcoded values. `${VAR:?msg}` makes `docker compose up` fail fast with a readable message instead of starting a tokenless bot. `.env` (already git-ignored) supplies these.
* `restart: unless-stopped` on both services.
* The vault bind mount is read-write for exactly one container (`notekeeper-mcp`); the bot never touches it.

### 4. Volume ownership gotcha (the one that costs hours)
The first `notekeeper-mcp` run inside a fresh bind mount creates `.trash/` and Git state as uid `10001`. If the host directory is owned by a different uid, Git operations fail with `detected dubious ownership`. Pre-create the host dir and, in `git_sync.py`'s `ensure_repository`, run `git config --global --add safe.directory /vault` **inside the container at startup** (add it to the entrypoint command in the compose service: `command: ["sh","-c","git config --global --add safe.directory /vault || true; python -m notekeeper_mcp"]`).
Also add `GIT_CONFIG_GLOBAL=/tmp/gitconfig` to the environment so the container's git config never collides with a mounted host config.

### 5. Health checks in compose
Add to both app services:
```yaml
    healthcheck:
      test: ["CMD-SHELL", "python -c \"import urllib.request as u;u.urlopen('http://127.0.0.1:7701/health',timeout=3)\""]
      interval: 30s
      timeout: 5s
      retries: 3
```
(port 7700 for the MCP service). This is what `depends_on: condition: service_healthy` consumes in later tooling.

## Unit / Integration Tests to Write
`tests/mcp/test_019_compose_contract.py` — no Docker required; parse the files as text/yaml so CI runs anywhere:
1. `test_compose_has_three_services` — `postgres`, `notekeeper-mcp`, `notekeeper-bot`.
2. `test_mcp_dsn_points_at_service_name` — the `PG_DSN` host equals `postgres`, never `localhost`.
3. `test_bot_mcp_url_points_at_service_name` — equals `http://notekeeper-mcp:7700/mcp`.
4. `test_no_secrets_committed_in_compose` — neither `docker-compose.yml` nor `.env.example` contains a real Telegram token shape (`^\d{6,}:[A-Za-z0-9_-]{30,}` regex must not match).
5. `test_required_interpolated_vars_fail_fast` — `BOT_TOKEN` and `ALLOWED_USER_ID` use the `${VAR:?…}` form.
6. `test_mcp_depends_on_healthy_postgres` — `condition: service_healthy`.
7. `test_vault_mounted_only_in_mcp_service` — `/vault` appears in `notekeeper-mcp` volumes and nowhere in `notekeeper-bot`.
8. `test_healthchecks_reference_the_right_ports` — 7700 in the MCP service, 7701 in the bot service.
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
curl -s localhost:7700/health && curl -s localhost:7701/health
docker compose logs notekeeper-mcp | tail -20
```
`curl` must print `{"status":"ok","service":"notekeeper_mcp"}` and `{"status":"ok","service":"notekeeper_bot"}`. Then stop with `docker compose down` (keep the volume; use `down -v` only when resetting Postgres data).
