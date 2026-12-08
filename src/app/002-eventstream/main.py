import json
import os
from contextlib import asynccontextmanager

import httpx
from dotenv import load_dotenv
from fastapi import FastAPI
from fastapi.responses import StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

load_dotenv()

BASE_URL = os.getenv("LLM_BASE_URL", "http://localhost:8081/v1")
API_KEY = os.getenv("LLM_API_KEY", "sk-no-key-required")
MODEL = os.getenv("MODEL", "qwen4-35b-a3b")

SYSTEM = """Ты — строгий тимлид, который делает код-ревью.
Тебе присылают код или описание решения. Ищи ошибки, плохие имена,
лишнюю сложность, отсутствие обработки ошибок и тестов.
Не хвали просто так и не переписывай всё за автора: называй проблему,
объясняй, чем она опасна, и говори, что исправить.
В конце ставь вердикт одной строкой: «Approve» или «Request changes».
Пиши по-русски, коротко и по делу."""

# Переиспользуем один клиент на всё приложение
http_client: httpx.AsyncClient | None = None


@asynccontextmanager
async def lifespan(app: FastAPI):
    global http_client
    http_client = httpx.AsyncClient(timeout=120.0)
    yield
    await http_client.aclose()


app = FastAPI(lifespan=lifespan)


class ChatRequest(BaseModel):
    messages: list[dict]


def event(data: dict) -> str:
    """Одно событие в формате Server-Sent Events."""
    return f"data: {json.dumps(data, ensure_ascii=False)}\n\n"


@app.post("/api/chat")
async def chat(req: ChatRequest):
    # В OpenAI-формате system передаётся первым элементом списка messages
    messages = [{"role": "system", "content": SYSTEM}, *req.messages]

    payload = {
        "model": MODEL,
        "max_tokens": 2048,  # с запасом на thinking-токены Qwen4
        "stream": True,
        "messages": messages,
    }

    headers = {
        "Authorization": f"Bearer {API_KEY}",
        "Content-Type": "application/json",
    }

    async def events():
        try:
            async with http_client.stream(
                "POST",
                f"{BASE_URL}/chat/completions",
                headers=headers,
                json=payload,
            ) as response:
                if response.status_code >= 400:
                    err_text = await response.aread()
                    yield event({
                        "type": "error",
                        "message": f"Ошибка сервера ({response.status_code}): {err_text.decode()}",
                    })
                    yield event({"type": "done"})
                    return

                # Читаем построчно SSE-поток от llama-server
                async for line in response.aiter_lines():
                    if not line.startswith("data: "):
                        continue

                    raw_data = line.removeprefix("data: ").strip()
                    if raw_data == "[DONE]":
                        break

                    chunk = json.loads(raw_data)
                    delta = chunk["choices"][0].get("delta", {})

                    # Берём только итоговый текст (content), игнорируя reasoning_content
                    text = delta.get("content")
                    if text:
                        yield event({"type": "text", "text": text})

        except httpx.RequestError as e:
            yield event({"type": "error", "message": f"Ошибка соединения: {e}"})
        except Exception as e:
            yield event({"type": "error", "message": f"Ошибка модели: {e}"})

        yield event({"type": "done"})

    return StreamingResponse(events(), media_type="text/event-stream")


# на все адреса отдаём файлы из папки web. Эта строчка всегда последняя в файле
app.mount("/", StaticFiles(directory="web", html=True), name="web")
