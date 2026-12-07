.PHONY: install run dev

# Установка зависимостей из pyproject.toml
install:
	cd src && uv sync

# Запуск скрипта app/main.py
run:
	cd src && uv run python -m app.main

# Запуск FastAPI-сервера с автоперезагрузкой (пригодится на следующих уроках)
dev:
	cd src && uv run uvicorn app.main:app --reload --port 8000
