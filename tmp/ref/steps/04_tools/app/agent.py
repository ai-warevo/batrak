from anthropic import Anthropic
from dotenv import load_dotenv

from app.tools import TOOLS, run_tool

# читает ключ из .env — обязательно до создания клиента
load_dotenv()

client = Anthropic(max_retries=3)
MODEL = "claude-sonnet-5-5"

SYSTEM = """Ты — карьерный ассистент разработчика. Помогаешь искать работу в IT.
Умеешь: сравнивать вакансию с резюме пользователя, искать вакансии в базе,
писать сопроводительные письма и добавлять отклики в трекер.

Правила:
- Про резюме и вакансии отвечай только по данным из инструментов, не выдумывай.
- Когда называешь вакансию из базы, указывай её id в формате #12.
- Добавляй отклик в трекер, только если пользователь прямо попросил.
- Пиши по-русски, коротко и по делу."""

# максимум кругов «модель → инструменты» на один вопрос
MAX_STEPS = 8


def run_agent(messages: list[dict]):
    """Цикл агента: модель → инструменты → модель → … пока модель не ответит текстом."""
    # копия истории: будем дописывать в неё вызовы инструментов и результаты
    messages = list(messages)

    # не больше MAX_STEPS кругов, чтобы агент не зациклился
    for _ in range(MAX_STEPS):
        # шаг 1 на доске: отправляем модели историю и список инструментов
        with client.messages.stream(
            model=MODEL,
            max_tokens=2048,
            system=SYSTEM,
            tools=TOOLS,
            messages=messages,
        ) as stream:
            # куски текста сразу отдаём наружу — они побегут в чат
            for text in stream.text_stream:
                yield {"type": "text", "text": text}
            # стрим закончился — берём ответ целиком: там stop_reason и блоки tool_use
            response = stream.get_final_message()

        # шаг 2: модель не просит инструменты — значит, это финальный ответ, выходим
        if response.stop_reason != "tool_use":
            return

        # модель просит инструменты. Кладём её ответ в историю целиком, вместе с tool_use —
        # на следующем круге она должна увидеть свою просьбу рядом с результатом
        messages.append({"role": "assistant", "content": response.content})

        # сюда соберём результаты всех инструментов этого круга
        results = []

        # идём по блокам ответа: text пропускаем, нам нужны только просьбы tool_use
        for block in response.content:
            if block.type != "tool_use":
                continue

            # жёлтая плашка в чате: какой инструмент и с какими аргументами
            yield {"type": "tool_call", "name": block.name, "input": block.input}

            # выполняем нашу функцию. Если упала — сервер не роняем, а отдаём модели текст ошибки
            try:
                output, is_error = run_tool(block.name, block.input), False
            except Exception as e:
                output, is_error = f"Ошибка: {e}", True

            # результат — в плашку, первые 300 символов, чтобы не завалить чат
            yield {"type": "tool_result", "name": block.name, "output": output[:300]}

            # результат для модели. tool_use_id — к какому именно вызову он относится
            results.append({"type": "tool_result", "tool_use_id": block.id,
                            "content": output, "is_error": is_error})

        # все результаты — одним сообщением от user, как на доске 17. И идём на новый круг
        messages.append({"role": "user", "content": results})

        # перенос строки, чтобы текст следующего круга не слипся с этим
        yield {"type": "text", "text": "\n\n"}

    # сюда попадаем, только если круги кончились, а модель всё ещё просит инструменты
    yield {"type": "text", "text": "\n\nОстановился: слишком много шагов. Уточни задачу."}
