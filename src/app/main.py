import asyncio
import os
import httpx
from dotenv import load_dotenv

# читает файл .env и кладёт настройки в переменные окружения
load_dotenv()

BASE_URL = os.getenv("LLM_BASE_URL", "http://localhost:8081/v1")
API_KEY = os.environ["LLM_API_KEY"]
MODEL = os.getenv("MODEL", "qwen4-35b-a3b")


async def ask_llm(prompt: str) -> dict:
    # формируем тело запроса в формате OpenAI Chat Completions (его понимает llama.cpp)
    payload = {
        "model": MODEL,
        "max_tokens": 1024,  # с запасом, т.к. Qwen4 сначала генерирует thinking-токены
        "messages": [
            {"role": "user", "content": prompt},
        ],
    }

    headers = {
        "Authorization": f"Bearer {API_KEY}",
        "Content-Type": "application/json",
    }

    # асинхронный HTTP-клиент — не блокирует event loop (готово для FastAPI)
    async with httpx.AsyncClient(timeout=120.0) as client:
        response = await client.post(
            f"{BASE_URL}/chat/completions",
            headers=headers,
            json=payload,
        )
        response.raise_for_status()
        return response.json()


async def main() -> None:
    data = await ask_llm("Объясни в двух предложениях, что такое API.")

    # llama-server сам отделяет размышления (reasoning_content) от чистого ответа (content)
    print(data["choices"][0]["message"]["content"])
    print("Токенов на входе:", data["usage"]["prompt_tokens"])
    print("Токенов на выходе:", data["usage"]["completion_tokens"])


if __name__ == "__main__":
    asyncio.run(main())
