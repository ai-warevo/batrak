import asyncio
import functools
import json
import os
import time
from typing import Callable, TypeVar

import httpx
from dotenv import load_dotenv
from pydantic import BaseModel, Field

load_dotenv()

T = TypeVar("T", bound=BaseModel)


def benchmark(func: Callable) -> Callable:
    """Асинхронный декоратор для замера времени выполнения запроса."""
    @functools.wraps(func)
    async def wrapper(*args, **kwargs):
        start = time.perf_counter()
        try:
            return await func(*args, **kwargs)
        finally:
            elapsed = time.perf_counter() - start
            print(f"[time] {func.__name__}: {elapsed:.2f} сек")
    return wrapper


class ComfyPrompt(BaseModel):
    positive_prompt: str = Field(
        max_length=500,
        description="Короткий позитивный промпт на английском через запятую (20-35 тегов)",
    )
    negative_prompt: str = Field(
        max_length=350,
        description="Краткий негативный промпт на английском через запятую (15-25 базовых тегов без повторов)",
    )


class LLMClient:
    def __init__(
        self,
        base_url: str | None = None,
        api_key: str | None = None,
        model: str | None = None,
        timeout: float = 120.0,
    ) -> None:
        self.base_url = base_url or os.getenv("LLM_BASE_URL", "http://localhost:8081/v1")
        self.api_key = api_key or os.getenv("LLM_API_KEY", "sk-no-key-required")
        self.model = model or os.getenv("MODEL", "qwen4-35b-a3b")
        self._client = httpx.AsyncClient(
            base_url=self.base_url,
            timeout=timeout,
            headers={
                "Authorization": f"Bearer {self.api_key}",
                "Content-Type": "application/json",
            },
        )

    async def __aenter__(self) -> "LLMClient":
        return self

    async def __aexit__(self, *args) -> None:
        await self._client.aclose()

    async def _send(self, payload: dict) -> str:
        """Общий метод отправки запроса и извлечения текста ответа."""
        response = await self._client.post("/chat/completions", json=payload)
        response.raise_for_status()
        data = response.json()

        usage = data.get("usage", {})
        print(f"[tokens] in: {usage.get('prompt_tokens')}, out: {usage.get('completion_tokens')}")

        choice = data["choices"][0]
        if choice.get("finish_reason") == "length":
            raise RuntimeError("Ответ модели оборвался по лимиту max_tokens — увеличь max_tokens.")

        return choice["message"]["content"]

    @benchmark
    async def ask_raw(self, prompt: str, max_tokens: int = 2048) -> str:
        """Вариант 1: обычный текстовый ответ."""
        payload = {
            "model": self.model,
            "max_tokens": max_tokens,
            "temperature": 0.7,
            "frequency_penalty": 0.5,
            "messages": [{"role": "user", "content": prompt}],
        }
        return await self._send(payload)

    @benchmark
    async def ask_json(self, prompt: str, max_tokens: int = 2048) -> dict:
        """Вариант 2: свободный JSON (возвращает сразу распарсенный dict)."""
        payload = {
            "model": self.model,
            "max_tokens": max_tokens,
            "temperature": 0.7,
            "frequency_penalty": 0.5,
            "response_format": {"type": "json_object"},
            "messages": [
                {
                    "role": "system",
                    "content": "Отвечай строго валидным JSON без лишнего текста и markdown-разметки.",
                },
                {"role": "user", "content": prompt},
            ],
        }
        raw = await self._send(payload)
        return json.loads(raw)

    @benchmark
    async def ask_schema(self, prompt: str, schema_model: type[T], max_tokens: int = 2048) -> T:
        """Вариант 3: строгая JSON Schema (возвращает готовый объект Pydantic)."""
        payload = {
            "model": self.model,
            "max_tokens": max_tokens,
            "temperature": 0.7,
            "frequency_penalty": 0.5,
            "presence_penalty": 0.3,
            "response_format": {
                "type": "json_schema",
                "json_schema": {
                    "name": schema_model.__name__,
                    "strict": True,
                    "schema": schema_model.model_json_schema(),
                },
            },
            "messages": [
                {
                    "role": "system",
                    "content": "Ты генератор структурированных данных. Заполни поля кратко, без повторов и строго по схеме.",
                },
                {"role": "user", "content": prompt},
            ],
        }
        raw = await self._send(payload)
        return schema_model.model_validate_json(raw)


async def main() -> None:
    prompt = "ты кошка-жена, тебя муж просит сделать фотки, составь запрос для ComfyUI"

    async with LLMClient() as llm:
        print("--- 1. RAW ---")
        result = await llm.ask_raw(prompt)
        print(result)

        print("\n--- 2. JSON ---")
        result =  await llm.ask_json(prompt + ' в формате {"positive_prompt": "...", "negative_prompt": "..."}')
        print(result)

        print("\n--- 3. SCHEMA ---")
        result = await llm.ask_schema(prompt, ComfyPrompt)
        print("POSITIVE:", result.positive_prompt)
        print("NEGATIVE:", result.negative_prompt)


if __name__ == "__main__":
    asyncio.run(main())
