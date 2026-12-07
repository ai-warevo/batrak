Основа: steps/08_mcp. Скопируй эти файлы поверх своего проекта.

Что меняем: в `mcp_server.py` новый инструмент `filter_vacancies`. Внутри, как и у остальных, просто вызов готовой `tools.filter_vacancies`.

Почему так: схему параметров MCPServer собирает из подсказок типов. Все четыре параметра необязательные, поэтому у каждого тип `... | None = None`. Для валюты и формата взят `Literal[...]` — в схеме он превращается в enum, ровно как в TOOLS. Описание — то же, что в TOOLS: фраза «Возвращает ВСЕ подходящие» подсказывает модели клиента, что для подсчёта нужен этот инструмент, а не search_vacancies.

Как проверить:
1. Если сервер уже подключён к Claude Code — перезапусти Claude Code. В `/mcp` у career-assistant теперь пять инструментов.
2. Спроси: «Сколько вакансий на удалёнке от 300 000 ₽?». Claude Code вызовет filter_vacancies из career-assistant с `min_salary=300000, currency=RUB, format=удалённо` и найдёт три: #8, #18, #24.

Без клиента можно посмотреть через MCP Inspector: `npx @modelcontextprotocol/inspector uv run python mcp_server.py` → Tools → filter_vacancies.
