"""Typed settings for `notekeeper_mcp`, loaded from the environment and `.env`.

Field names are lower-case so that `pydantic-settings` maps the documented env
vars case-insensitively: `VAULT_ROOT` -> `vault_root`, `DB_DSN` -> `db_dsn`, and
so on. Never log the settings object or `db_dsn` (`AGENTS.md` §3).
"""

from pathlib import Path

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Configuration for the MCP server; see `.env.example` for the full list."""

    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    vault_root: Path = Field(default=Path("./vault"))
    vault_git_sync_interval_sec: int = Field(default=300)
    # The vault uses relative Markdown links; `[[wikilinks]]` parsing is opt-in (task 022).
    vault_wikilinks: bool = Field(default=False)

    db_dsn: str = Field(
        default="postgresql://notekeeper_user:notekeeper_secret_change_me@127.0.0.1:5432/notekeeper_db"
    )

    ai_embed_url: str = Field(default="http://127.0.0.1:6970/v1/embeddings")
    # Bearer token for an embeddings API that needs one. Empty = no auth header.
    ai_embed_api_key: str = Field(default="")
    # Must be an embedding model producing `EMBEDDING_DIM`-dimensional vectors.
    ai_embed_model: str = Field(default="nomic-embed-text-v1.5")
    embed_timeout_sec: float = Field(default=30.0)

    mcp_host: str = Field(default="0.0.0.0")
    mcp_port: int = Field(default=4242)


def load_settings() -> Settings:
    """Read settings from the process environment (and `.env` when present)."""
    return Settings()
