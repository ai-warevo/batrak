# AI Engineering с нуля — материалы к курсу
https://www.youtube.com/watch?v=qxjRBj0MZaQ
https://bot-production-4cce5c0f.up.railway.app/ai?check=1

Курс: пишем с нуля AI-ассистента для поиска работы. Он разбирает вакансии, сравнивает их с резюме, ищет похожие вакансии и заметки с прошлых собесов, пишет сопроводительные письма и сам добавляет отклики в трекер.

## Что где лежит

```
start/       стартовый проект: готовый фронтенд (web), данные (data), pyproject.toml.
             Открывай его и пиши код вместе с роликом.
steps/       код на конец каждого блока. Отстал или что-то не завелось —
             сверься с нужной папкой или начни с неё.
  02_first_call   блок 2: первый вызов LLM и чат со стримингом
  03_structured   блок 3: structured output
  04_tools        блок 4: инструменты, цикл агента
  05_search       блок 5: эмбеддинги и pgvector
  06_rag          блок 6: RAG и гибридный поиск
  07_langgraph    блок 7: агент на LangGraph
  08_mcp          блок 8: MCP-серверы на Python и Go
  09_evals        блок 9: evals и трейсинг
  10_safety       блок 10: защита от prompt injection, кэш, лимиты
  11_local        блок 11: своя модель через Ollama (финальная версия)
solutions/   готовые решения заданий на отработку. Папка 03-2 — задание №3, пункт 2.
             Внутри README и только те файлы, что поменялись: копируй их поверх
             кода шага, на котором стоит задание.
boards/      доски из ролика. Открой excalidraw.com и перетащи файл в окно.
```

## Что нужно установить один раз

1. **Python 3.12+** и **uv** — менеджер пакетов: `curl -LsSf https://astral.sh/uv/install.sh | sh`
2. **Docker** (Docker Desktop или OrbStack) — для базы, нужен с блока 5.
3. **Ollama** с ollama.com — считает эмбеддинги локально и бесплатно, нужна с блока 5: `ollama pull bge-m3`
4. **Свой ключ Anthropic API** — console.anthropic.com.

## Ключ

Ключ у каждого свой. Скопируй `.env.example` в `.env` и впиши ключ туда:

```bash
cp .env.example .env
```

Файл `.env` никому не отправляй и не выкладывай на GitHub: он уже в `.gitignore`.

Модель на своём компьютере вместо облака — это блок 11 (`steps/11_local`): там адрес модели читается из настроек, и в `.env` достаточно раскомментировать:

```
LLM_BASE_URL=http://localhost:11434
MODEL=qwen3:8b
```

Перед этим `ollama pull qwen3:8b`. Это бесплатно, но локальная модель слабее: длинные цепочки инструментов делает хуже, а разбор вакансии (structured output) на ней не работает. В шагах 02–10 модель зашита в код, там нужен ключ.

## Как запустить любую папку

```bash
cd steps/11_local             # или start, или любой шаг
cp .env.example .env          # и впиши свой ключ
docker compose up -d          # с блока 5: Postgres с pgvector на порту 5434
uv sync                       # поставит зависимости
uv run python -m app.seed     # с блока 5: загрузит вакансии и заметки
uv run uvicorn app.main:app --reload
```

Открой http://localhost:8000

Если что-то не завелось, напиши мне в Telegram: https://t.me/go_president
