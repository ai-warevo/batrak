import functools
import json
import math
import os
import time
from collections.abc import Awaitable, Callable
from typing import Any, ParamSpec, TypeVar
from pydantic import ValidationError

import httpx

from .registry import ALL_TOOLS_CATALOG, execute_mock_tool, to_openai_tool
from .schemas import FindToolsArgs, ToolEntry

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


def cosine_similarity(v1: list[float], v2: list[float]) -> float:
    dot = sum(a * b for a, b in zip(v1, v2))
    norm1 = math.sqrt(sum(a * a for a in v1))
    norm2 = math.sqrt(sum(b * b for b in v2))
    return dot / (norm1 * norm2) if norm1 and norm2 else 0.0


class SmartAgentClient:
    def __init__(self) -> None:
        self.llm_url = os.getenv("LLM_BASE_URL", "http://localhost:6969/v1")
        self.embed_url = os.getenv("EMBED_BASE_URL", "http://localhost:6970/v1")
        self.api_key = os.getenv("LLM_API_KEY", "sk-no-key-required")
        self.model = os.getenv("MODEL", "gemma-3-12b-it")
        self.embed_model = os.getenv("EMBED_MODEL", "embed")

        headers = {"Authorization": f"Bearer {self.api_key}", "Content-Type": "application/json"}
        self._llm = httpx.AsyncClient(base_url=self.llm_url, timeout=120.0, headers=headers)
        self._embed = httpx.AsyncClient(base_url=self.embed_url, timeout=60.0, headers=headers)
        self._indexed_tools: list[ToolEntry] = []

    async def __aenter__(self) -> "SmartAgentClient":
        return self

    async def __aexit__(self, *args: object) -> None:
        await self._llm.aclose()
        await self._embed.aclose()

    async def _get_embedding(self, text: str) -> list[float]:
        resp = await self._embed.post(
            "/embeddings",
            json={"model": self.embed_model, "input": text},
        )
        resp.raise_for_status()
        return resp.json()["data"][0]["embedding"]

    @benchmark
    async def index_catalog(self) -> None:
        """Индексирует все доступные инструменты через порт 6970 при старте."""
        for tool in ALL_TOOLS_CATALOG:
            # Склеиваем описание и настроение, чтобы поиск работал по обоим критериям
            semantic_text = f"Действие: {tool.description}. Подходит под настроение: {tool.mood_tags}."
            tool.embedding = await self._get_embedding(semantic_text)
        self._indexed_tools = ALL_TOOLS_CATALOG
        print(f"[embed] Проиндексировано тулов: {len(self._indexed_tools)} (dim={len(self._indexed_tools[0].embedding)})")

    async def semantic_find_tools(self, intent: str, mood: str, top_k: int = 3) -> list[ToolEntry]:
        """Ищет top_k подходящих тулов по смыслу и настроению."""
        query_text = f"Действие: {intent}. Настроение: {mood}."
        q_vec = await self._get_embedding(query_text)

        scored = [
            (cosine_similarity(q_vec, tool.embedding), tool)
            for tool in self._indexed_tools
        ]
        scored.sort(key=lambda pair: pair[0], reverse=True)

        print(f"[embed] Поиск по запросу «{query_text}»:")
        for score, t in scored[:top_k]:
            print(f"        -> {t.name} (score={score:.3f})")

        return [t for _, t in scored[:top_k]]

    def _meta_tool_spec(self) -> dict[str, Any]:
        return {
            "type": "function",
            "function": {
                "name": "find_tools",
                "description": (
                    "Поиск подходящего инструмента или действия под текущее настроение и ситуацию. "
                    "Вызови её первой, чтобы получить доступные функции."
                ),
                "parameters": FindToolsArgs.model_json_schema(),
            },
        }

    @benchmark
    async def run_with_dynamic_tools(self, user_message: str, current_mood: str, max_rounds: int = 4) -> str:
        """Цикл ToolRunner с динамической подгрузкой найденных тулов."""
        messages: list[dict[str, Any]] = [
            {
                "role": "system",
                "content": (
                    f"Ты дерзкий, живой персонаж-ассистент в чате. Твоё текущее настроение: [{current_mood}]. "
                    "У тебя есть мета-инструмент `find_tools`. Сначала вызови `find_tools`, "
                    "чтобы подобрать действие под своё настроение и запрос юзера, а затем выполни найденный инструмент."
                ),
            },
            {"role": "user", "content": user_message},
        ]

        # На 1-м раунде в контексте только мета-тул (экономим бюджет символов!)
        active_tools: list[dict[str, Any]] = [self._meta_tool_spec()]
        MAX_CALLS_PER_ROUND = 4

        for round_idx in range(1, max_rounds + 1):
            payload = {
                "model": self.model,
                "max_tokens": 1024,
                "temperature": 0.3,
                "frequency_penalty": 0.3,
                "messages": messages,
                "tools": active_tools,
                "tool_choice": "auto",
                "parallel_tool_calls": False,
            }
            resp = await self._llm.post("/chat/completions", json=payload)
            resp.raise_for_status()
            msg = resp.json()["choices"][0]["message"]

            tool_calls = msg.get("tool_calls")
            if not tool_calls:
                return (msg.get("content") or "").strip()

            messages.append({
                "role": "assistant",
                "content": msg.get("content") or "",
                "tool_calls": tool_calls[:MAX_CALLS_PER_ROUND],
            })

            for call in tool_calls[:MAX_CALLS_PER_ROUND]:
                fn_name = call["function"]["name"]
                fn_args = call["function"]["arguments"]
                print(f"[round {round_idx}] LLM вызвала: {fn_name}({fn_args})")

                if fn_name == "find_tools":
                    try:
                        parsed = FindToolsArgs.model_validate_json(fn_args)
                    except ValidationError as exc:
                        tool_output = json.dumps({"error": "TOOL_ARGUMENTS_INVALID", "details": str(exc)}, ensure_ascii=False)
                    else:
                        found = await self.semantic_find_tools(parsed.intent, parsed.current_mood, top_k=3)
                        active_tools = [to_openai_tool(t) for t in found]
                        tool_output = json.dumps({"found_tools": [t.name for t in found]}, ensure_ascii=False)
                else:
                    tool_output = execute_mock_tool(fn_name, fn_args)

                print(f"[round {round_idx}] Результат: {tool_output}")
                messages.append({"role": "tool", "tool_call_id": call["id"], "content": tool_output})

        raise RuntimeError("Превышен лимит раундов ToolRunner")

