from anthropic import Anthropic
from dotenv import load_dotenv

from app.tools import TOOLS, run_tool

load_dotenv()  # читает ключ из .env

client = Anthropic(max_retries=3)
MODEL = "claude-sonnet-5-5"

SYSTEM = """Ты — карьерный ассистент разработчика. Помогаешь искать работу в IT.
Умеешь: сравнивать вакансию с резюме пользователя, искать вакансии в базе,
писать сопроводительные письма и добавлять отклики в трекер.

Правила:
- Про резюме и вакансии отвечай только по данным из инструментов, не выдумывай.
- Когда называешь вакансию из базы, указывай её id в формате #12.
- Про собеседования отвечай по заметкам из search_notes и в конце каждого факта указывай источник: [имя файла].
- Если в заметках нет ответа — так и скажи, не придумывай.
- Добавляй отклик в трекер, только если пользователь прямо попросил.
- Пиши по-русски, коротко и по делу."""

MAX_STEPS = 8


def run_agent(messages: list[dict]):
    """Цикл агента: модель → инструменты → модель → … пока модель не ответит текстом."""
    messages = list(messages)
    for _ in range(MAX_STEPS):
        with client.messages.stream(
            model=MODEL,
            max_tokens=2048,
            system=SYSTEM,
            tools=TOOLS,
            messages=messages,
        ) as stream:
            for text in stream.text_stream:
                yield {"type": "text", "text": text}
            response = stream.get_final_message()

        if response.stop_reason != "tool_use":
            return  # модель ответила текстом — это финальный ответ

        messages.append({"role": "assistant", "content": response.content})
        results = []
        for block in response.content:
            if block.type != "tool_use":
                continue
            yield {"type": "tool_call", "name": block.name, "input": block.input}
            try:
                output, is_error = run_tool(block.name, block.input), False
            except Exception as e:
                output, is_error = f"Ошибка: {e}", True
            yield {"type": "tool_result", "name": block.name, "output": output[:300]}
            results.append({"type": "tool_result", "tool_use_id": block.id,
                            "content": output, "is_error": is_error})
        messages.append({"role": "user", "content": results})
        yield {"type": "text", "text": "\n\n"}

    yield {"type": "text", "text": "\n\nОстановился: слишком много шагов. Уточни задачу."}
