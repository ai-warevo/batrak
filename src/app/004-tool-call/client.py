import functools
import os
import time
from collections.abc import Awaitable, Callable
from typing import ParamSpec, TypeVar

import httpx
from pydantic import BaseModel

T = TypeVar("T", bound=BaseModel)
P = ParamSpec("P")
R = TypeVar("R")


def benchmark(func: Callable[P, Awaitable[R]]) -> Callable[P, Awaitable[R]]:
    @functools.wraps(func)
    async def wrapper(*args: P.args, **kwargs: P.kwargs) -> R:
        start = time.perf_counter()
        try:
            return await func(*args, **kwargs)
        finally:
            elapsed = time.perf_counter() - start
            print(f"[time] {func.__name__}: {elapsed:.2f} сек")

    return wrapper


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
        self.model = model or os.getenv("MODEL", "gemma-3-12b-it")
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

    async def __aexit__(self, *args: object) -> None:
        await self._client.aclose()

    async def _send(self, payload: dict) -> str:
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
    async def ask_schema(self, prompt: str, schema_model: type[T], max_tokens: int = 2048) -> T:
        payload = {
            "model": self.model,
            "max_tokens": max_tokens,
            "temperature": 0.4,
            "frequency_penalty": 0.0,
            "presence_penalty": 0.0,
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
                    "content": (
                        "Ты профессиональный промпт-инженер для Stable Diffusion и ComfyUI. "
                        "Переводи идеи пользователя в богатые, детализированные наборы английских тегов через запятую. "
                        "Заполняй все поля JSON-схемы максимально подробно."
                    ),
                },
                {"role": "user", "content": prompt},
            ],
        }
        raw = await self._send(payload)
        return schema_model.model_validate_json(raw)
