import asyncio
import importlib
from dotenv import load_dotenv

load_dotenv()

# Динамический импорт из-за цифр и дефисов в имени папки
lesson = importlib.import_module("app.005-embeddings-metatool")


async def main() -> None:
    await lesson.run()


if __name__ == "__main__":
    asyncio.run(main())
