from .client import LLMClient
from .schemas import ComfyPrompt


async def run() -> None:
    prompt = (
        "Задача: составить промпт для генерации изображения в ComfyUI (стиль Danbooru / SDXL теги).\n"
        "Сюжет: девушка с кошачьими ушками и хвостом (cat girl / kemonomimi, НЕ животное!) "
        "позирует для домашнего фото своему мужу.\n\n"
        "Правила формата:\n"
        "1. Только короткие английские теги через запятую без артиклей (a, an, the) и без длинных предложений.\n"
        "2. В positive_prompt: 25-35 тегов (качество, 1girl, cat ears, cat tail, внешность, уютная домашняя одежда, поза, свет, фон).\n"
        "3. В negative_prompt: 15-20 стандартных тегов дефектов генерации (плохая анатомия, лишние пальцы, мыло, водяные знаки — НЕ описывай там другого персонажа!).\n\n"
        "Пример формата:\n"
        "positive_prompt: masterpiece, best quality, 1girl, solo, cat ears, cat tail, cute face, soft smile, looking at viewer, oversized sweater, cozy bedroom, warm sunlight, depth of field, photorealistic, 8k\n"
        "negative_prompt: lowres, bad anatomy, bad hands, missing fingers, extra fingers, worst quality, low quality, jpeg artifacts, watermark, blurry, deformed, animal, feral"
    )

    async with LLMClient() as llm:
        print("--- ASK SCHEMA (GEMMA 3) ---")
        result = await llm.ask_schema(prompt, ComfyPrompt)
        print("POSITIVE:", result.positive_prompt)
        print("NEGATIVE:", result.negative_prompt)
