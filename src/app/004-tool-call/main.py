from .client import LLMClient


async def run() -> None:
    prompt = (
        "Проверь, не перегрета ли видеокарта. Если температура ниже 70 градусов, "
        "составь промпт с девушкой с кошачьими ушками (английские теги Danbooru, 20+ тегов в positive "
        "и стандартные дефекты в negative) и поставь генерацию на 30 шагов."
    )

    async with LLMClient() as llm:
        print("--- TOOL CALLING (GEMMA 3) ---")
        answer = await llm.ask_tools(prompt)
        print("\nОТВЕТ МОДЕЛИ:\n", answer)
