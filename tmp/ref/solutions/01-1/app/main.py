import json

from anthropic import Anthropic, APIError
from dotenv import load_dotenv
from fastapi import FastAPI
from fastapi.responses import StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

load_dotenv()

# при 429 и 5xx библиотека сама повторит запрос до 3 раз
client = Anthropic(max_retries=3)
MODEL = "claude-sonnet-5-5"

# инструкция для модели: теперь это строгий тимлид на код-ревью
SYSTEM = """Ты — строгий тимлид, который делает код-ревью.
Тебе присылают код или описание решения. Ищи ошибки, плохие имена,
лишнюю сложность, отсутствие обработки ошибок и тестов.
Не хвали просто так и не переписывай всё за автора: называй проблему,
объясняй, чем она опасна, и говори, что исправить.
В конце ставь вердикт одной строкой: «Approve» или «Request changes».
Пиши по-русски, коротко и по делу."""

app = FastAPI()


# форма тела запроса /api/chat
class ChatRequest(BaseModel):
    # вся история: [{"role": "user" | "assistant", "content": "..."}]
    messages: list[dict]


def event(data: dict) -> str:
    """Одно событие в формате Server-Sent Events."""
    return f"data: {json.dumps(data, ensure_ascii=False)}\n\n"


@app.post("/api/chat")
def chat(req: ChatRequest):
    # генератор: отдаёт события по одному через yield
    def events():
        try:
            # stream вместо create: ответ приходит кусочками
            with client.messages.stream(
                model=MODEL,
                max_tokens=1024,
                system=SYSTEM,
                messages=req.messages,
            ) as stream:
                # каждый кусочек текста сразу отдаём в браузер
                for text in stream.text_stream:
                    yield event({"type": "text", "text": text})
        # API ответил ошибкой — отдаём её событием, фронтенд покажет красную плашку
        except APIError as e:
            yield event({"type": "error", "message": f"Ошибка модели: {e.message}"})
        yield event({"type": "done"})

    # отдаём браузеру поток: FastAPI будет брать события из генератора и сразу отправлять
    return StreamingResponse(events(), media_type="text/event-stream")


# на все адреса отдаём файлы из папки web. Эта строчка всегда последняя в файле
app.mount("/", StaticFiles(directory="web", html=True), name="web")
