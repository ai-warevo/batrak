from typing import Any
from pydantic import BaseModel, ConfigDict, Field


class ToolEntry(BaseModel):
    """Описание инструмента в большом реестре (аналог ToolSpec + метаданные для поиска)."""
    name: str
    description: str
    mood_tags: str  # В каком настроении бот любит использовать этот тул
    parameters: dict[str, Any]
    embedding: list[float] = Field(default_factory=list)


class FindToolsArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    intent: str = Field(
        description="Что именно хочет сделать бот (например: отправить голосовое, сделать селфи, проверить чат, сгенерировать картинку)"
    )
    current_mood: str = Field(
        description="Текущее настроение бота, влияющее на выбор действия"
    )
