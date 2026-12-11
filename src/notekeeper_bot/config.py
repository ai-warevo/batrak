"""Typed settings for `notekeeper_bot`, loaded from the environment and `.env`.

Field names are lower-case so `pydantic-settings` maps the documented env vars
case-insensitively. `tg_bot_token` and `tg_allowed_user_ids` have **no defaults**:
a bot without them must fail at startup, not silently answer nobody. Never log
this object or `tg_bot_token` (`AGENTS.md` §3).
"""

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class BotSettings(BaseSettings):
    """Configuration for the Telegram bot; see `.env.example` for the full list."""

    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    tg_bot_token: str
    # A JSON array in `.env` (`[123456789,987654321]`); pydantic-settings parses it.
    tg_allowed_user_ids: list[int]

    ai_llm_url: str = Field(default="http://localhost:6969/v1")
    ai_llm_model: str = Field(default="gemma-3-12b-it")
    # Bearer token for an OpenAI-compatible API that needs one. Empty keeps the
    # `Bearer local` placeholder, which a local llama.cpp ignores. Never log it.
    ai_api_key: str = Field(default="")
    mcp_url: str = Field(default="http://localhost:4242/mcp")
    db_dsn: str = Field(
        default="postgresql://notekeeper_user:notekeeper_secret_change_me@127.0.0.1:5432/notekeeper_db"
    )

    # `AGENTS.md` §2 pins the agent loop to these two numbers; they are settings only
    # so tests and the operator can tighten them, never loosen the shipped defaults.
    recursion_limit: int = Field(default=10)
    max_tokens: int = Field(default=1024)
    # NFR-01 tool output cap, and the Telegram hard limit for one message.
    max_tool_output_chars: int = Field(default=16000)
    max_message_chars: int = Field(default=4096)


def load_bot_settings() -> BotSettings:
    """Read settings from the process environment (and `.env` when present)."""
    # The two required fields have no default on purpose, and mypy's `call-arg` cannot
    # know that `pydantic-settings` fills them from the environment.
    return BotSettings()  # type: ignore[call-arg]
