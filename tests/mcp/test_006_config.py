"""Unit tests for `notekeeper_mcp.config` and the file hash helper (task 006)."""

import hashlib
from pathlib import Path

import pytest

from notekeeper_mcp.config import Settings, load_settings
from notekeeper_mcp.storage.repository import file_sha256


def test_settings_read_env_vars(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("VAULT_ROOT", "/tmp/nk-vault")
    monkeypatch.setenv("DB_DSN", "postgresql://u:p@db:5432/nk")
    monkeypatch.setenv("MCP_PORT", "9999")
    monkeypatch.setenv("VAULT_WIKILINKS", "true")
    monkeypatch.setenv("AI_EMBED_API_KEY", "sk-example-not-a-real-key")
    monkeypatch.setenv("AI_EMBED_MODEL", "text-embedding-3-small")
    settings = Settings(_env_file=None)  # type: ignore[call-arg]
    assert settings.vault_root == Path("/tmp/nk-vault")
    assert settings.db_dsn == "postgresql://u:p@db:5432/nk"
    assert settings.mcp_port == 9999
    assert settings.vault_wikilinks is True
    assert settings.ai_embed_api_key == "sk-example-not-a-real-key"
    assert settings.ai_embed_model == "text-embedding-3-small"


def test_settings_ignore_unknown_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("NK_UNRELATED_FLAG", "1")
    settings = Settings(_env_file=None)  # type: ignore[call-arg]
    assert settings.mcp_port == 4242


def test_defaults_match_documented_values(monkeypatch: pytest.MonkeyPatch) -> None:
    # `model_validate` alone still merges env/`.env`, so blank the documented vars first.
    for name in (
        "VAULT_ROOT",
        "VAULT_GIT_SYNC_INTERVAL_SEC",
        "VAULT_WIKILINKS",
        "DB_DSN",
        "AI_EMBED_URL",
        "AI_EMBED_API_KEY",
        "AI_EMBED_MODEL",
        "MCP_PORT",
    ):
        monkeypatch.delenv(name, raising=False)
    settings = Settings(_env_file=None)  # type: ignore[call-arg]
    assert settings.ai_embed_url.endswith("/v1/embeddings")
    assert settings.ai_embed_api_key == ""  # local llama.cpp: no auth header
    assert settings.ai_embed_model == "nomic-embed-text-v1.5"
    assert settings.vault_git_sync_interval_sec == 300
    assert settings.mcp_port == 4242
    assert settings.vault_root == Path("./vault")
    assert settings.vault_wikilinks is False  # the vault links with relative Markdown paths


def test_load_settings_returns_settings() -> None:
    assert isinstance(load_settings(), Settings)


def test_file_sha256_matches_hashlib() -> None:
    data = b"# Note\n\nHello, world!\n"
    digest = file_sha256(data)
    assert digest == hashlib.sha256(data).hexdigest()
    assert len(digest) == 64
    assert file_sha256(b"") == hashlib.sha256(b"").hexdigest()
