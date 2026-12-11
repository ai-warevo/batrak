"""Task 019: deployment contract for the Dockerfiles and `docker-compose.yml`.

No Docker daemon is needed here: these are text-level assertions over the files that
*are* the deployment contract, so a wrong DNS name, port, user or mount is caught by
the normal gate. Building and running the images is the task's manual verification.
"""

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
COMPOSE = ROOT / "docker-compose.yml"
MCP_IMAGE = ROOT / "Dockerfile.mcp"
BOT_IMAGE = ROOT / "Dockerfile.bot"
IGNORE_FILE = ROOT / ".dockerignore"
ENV_EXAMPLE = ROOT / ".env.example"
# The CI callers carry the same bot-token placeholder compose does (task 023).
WORKFLOWS = tuple(sorted((ROOT / ".github" / "workflows").glob("*.yml")))

TOKEN_SHAPE = re.compile(r"\b\d{6,}:[A-Za-z0-9_-]{30,}\b")
PLACEHOLDER_TOKEN = "1234567890:AAF_replace_with_botfather_token"


def _text(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _services() -> dict[str, str]:
    """Service name -> its block; keys are the 2-space keys under top-level `services:`."""
    lines = _text(COMPOSE).splitlines()
    start = lines.index("services:")
    end = next(i for i in range(start + 1, len(lines)) if lines[i] and not lines[i].startswith(" "))
    blocks: dict[str, list[str]] = {}
    current = ""
    for line in lines[start + 1 : end]:
        if line.startswith("  ") and not line.startswith("    "):
            current = line.strip()[:-1]
            blocks[current] = []
        elif current:
            blocks[current].append(line)
    return {name: "\n".join(body) for name, body in blocks.items()}


def test_compose_has_core_and_observability_services() -> None:
    services = _services()
    # `prometheus` and `grafana` exist only behind the profile: plain `up` still
    # starts the three core services and nothing else.
    assert {"postgres", "notekeeper-mcp", "notekeeper-bot"} <= set(services)
    assert {"prometheus", "grafana"} <= set(services)
    for name in ("prometheus", "grafana"):
        assert 'profiles: ["observability"]' in services[name]


def test_mcp_dsn_points_at_service_name() -> None:
    dsn = next(line for line in _services()["notekeeper-mcp"].splitlines() if "DB_DSN" in line)
    assert "@postgres:5432/" in dsn
    assert "localhost" not in dsn
    assert "127.0.0.1" not in dsn


def test_database_defaults_match_the_production_stack() -> None:
    """The vpsqa init scripts create `notekeeper_db` owned by `notekeeper_user`; the
    local compose defaults are the same names, so a DSN written for one fits the other."""
    services = _services()
    postgres = services["postgres"]
    assert "${DB_USER:-notekeeper_user}" in postgres
    assert "${DB_NAME:-notekeeper_db}" in postgres
    example = dict(
        line.split("=", 1)
        for line in _text(ENV_EXAMPLE).splitlines()
        if "=" in line and not line.startswith("#")
    )
    assert (example["DB_USER"], example["DB_NAME"]) == ("notekeeper_user", "notekeeper_db")
    assert (
        "notekeeper_user:notekeeper_secret_change_me@localhost:5432/notekeeper_db"
        in example["DB_DSN"]
    )


def test_build_services_carry_the_release_image_name() -> None:
    """`docker compose build` tags the local build with `image:`; the release workflow
    pushes the same name to GHCR, and the vpsqa stack pulls `:${NOTEKEEPER_VERSION}`."""
    services = _services()
    assert "image: ghcr.io/ai-warevo/notekeeper-mcp" in services["notekeeper-mcp"]
    assert "image: ghcr.io/ai-warevo/notekeeper-bot" in services["notekeeper-bot"]
    for name in ("notekeeper-mcp", "notekeeper-bot"):
        assert "build: { context: ., dockerfile: Dockerfile." in services[name]  # still buildable


def test_bot_mcp_url_points_at_service_name() -> None:
    assert "MCP_URL: http://notekeeper-mcp:4242/mcp" in _services()["notekeeper-bot"]


def test_no_secrets_committed_in_compose() -> None:
    for path in (COMPOSE, ENV_EXAMPLE, *WORKFLOWS):
        for lineno, line in enumerate(_text(path).splitlines(), 1):
            for match in TOKEN_SHAPE.finditer(line):
                assert match.group() == PLACEHOLDER_TOKEN, f"{path.name}:{lineno} holds a token"


def test_required_interpolated_vars_fail_fast() -> None:
    bot = _services()["notekeeper-bot"]
    assert "${TG_BOT_TOKEN:?" in bot
    assert "${TG_ALLOWED_USER_IDS:?" in bot


def test_mcp_depends_on_healthy_postgres() -> None:
    services = _services()
    healthy = re.compile(r"postgres:\s*\{\s*condition:\s*service_healthy\s*\}")
    assert healthy.search(services["notekeeper-mcp"])
    assert healthy.search(services["notekeeper-bot"])
    # The bridge retries its MCP session, so the bot must not hard-wait for a *healthy* MCP.
    started = re.compile(r"notekeeper-mcp:\s*\{\s*condition:\s*service_started\s*\}")
    assert started.search(services["notekeeper-bot"])


def test_vault_mounted_only_in_mcp_service() -> None:
    services = _services()
    # Compose mounts the path `.env` names in `VAULT_ROOT`, the same setting `uv run`
    # reads: one setting names the vault. `VAULT_HOST_PATH` overrides it for compose (CI).
    assert "${VAULT_HOST_PATH:-${VAULT_ROOT:-./vault}}:/vault" in services["notekeeper-mcp"]
    assert "/vault" not in services["notekeeper-bot"]


def test_healthchecks_reference_the_right_ports() -> None:
    services = _services()
    assert "127.0.0.1:4242/health" in services["notekeeper-mcp"]
    assert "8080/health" not in services["notekeeper-mcp"]
    assert "127.0.0.1:8080/health" in services["notekeeper-bot"]
    assert "4242/health" not in services["notekeeper-bot"]


def test_dockerfiles_use_frozen_sync() -> None:
    for image in (MCP_IMAGE, BOT_IMAGE):
        text = _text(image)
        assert "uv sync --frozen --no-dev --no-install-workspace" in text  # deps from the lock
        assert "\nRUN uv sync --frozen --no-dev\n" in text  # workspace members from the source


def test_dockerfiles_run_as_non_root() -> None:
    for image in (MCP_IMAGE, BOT_IMAGE):
        lines = _text(image).splitlines()
        copied = next(i for i, line in enumerate(lines) if line.startswith("COPY --from=builder"))
        assert "USER notekeeper" in lines
        assert lines.index("USER notekeeper") > copied
        assert "USER root" not in lines


def test_dockerfiles_pin_python_312() -> None:
    for image in (MCP_IMAGE, BOT_IMAGE):
        bases = [line for line in _text(image).splitlines() if line.startswith("FROM ")]
        assert len(bases) == 2
        assert "python3.12" in bases[0]
        assert "python:3.12" in bases[1]


def test_git_installed_in_mcp_image() -> None:
    assert re.search(r"apt-get install[^\n]*\bgit\b", _text(MCP_IMAGE))


def test_openssh_client_installed_in_mcp_image() -> None:
    """The vault remote is SSH: `git` only recommends an ssh client, and the image
    installs with `--no-install-recommends`, so without this package every pull/push
    fails with "ssh: command not found"."""
    assert re.search(r"apt-get install[^\n]*\bopenssh-client\b", _text(MCP_IMAGE))


def test_dockerfiles_pin_base_images_by_digest() -> None:
    """The moving tag behind an unpinned `FROM` makes a rebuild of the same commit a
    different image. Index digest only (the multi-platform `sha256:` of the tag)."""
    pinned = re.compile(r"^FROM [^\s@]+@sha256:[0-9a-f]{64}( AS \w+)?$", re.MULTILINE)
    for image in (MCP_IMAGE, BOT_IMAGE):
        for line in _text(image).splitlines():
            if line.startswith("FROM "):
                assert pinned.fullmatch(line), f"{image.name}: {line}"


def test_dockerignore_excludes_tmp_and_tests() -> None:
    ignored = set(_text(IGNORE_FILE).splitlines())
    assert {".git", ".venv", ".env", "tests", "examples", "tmp", "vault"} <= ignored
    assert "migrations" not in ignored  # server.py reads /app/migrations on startup


def test_wikilink_flag_is_mcp_only() -> None:
    # The MCP side owns link parsing; the bot forwards text and never parses it.
    services = _services()
    assert 'VAULT_WIKILINKS: "false"' in services["notekeeper-mcp"]
    assert "VAULT_WIKILINKS" not in services["notekeeper-bot"]
    assert "VAULT_WIKILINKS=false" in _text(ENV_EXAMPLE)


def test_mcp_image_copies_migrations() -> None:
    assert "COPY migrations/ migrations/" in _text(MCP_IMAGE)


def test_commands_match_entrypoints() -> None:
    assert 'CMD ["python", "-m", "notekeeper_mcp"]' in _text(MCP_IMAGE)
    assert 'CMD ["python", "-m", "notekeeper_bot"]' in _text(BOT_IMAGE)
