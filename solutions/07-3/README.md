Основа: steps/08_mcp. Скопируй эти файлы поверх своего проекта.

Кода здесь нет — только конфиг. Перед подключением: Postgres запущен (`docker compose up -d`), Ollama запущена (нужна для search_vacancies и search_notes), seed уже делал.

Узнай два пути:
```bash
which uv      # например /Users/you/.local/bin/uv
pwd           # в папке проекта, например /Users/you/ai-assistant
```
Claude Desktop и Cursor запускают сервер не из твоего терминала, поэтому `uv` пишем полным путём, а папку — через `--directory`, иначе сервер не найдёт папку data.

**Claude Desktop.** Settings → Developer → Edit Config. Откроется `claude_desktop_config.json` (на macOS лежит в `~/Library/Application Support/Claude/`). Впиши, подставив свои пути:
```json
{
  "mcpServers": {
    "career-assistant": {
      "command": "/Users/you/.local/bin/uv",
      "args": ["run", "--directory", "/Users/you/ai-assistant", "python", "mcp_server.py"]
    },
    "applications-stats": {
      "command": "/Users/you/ai-assistant/go-mcp/applications-mcp"
    }
  }
}
```
Второй блок — Go-сервер, по желанию. Если в файле уже есть `mcpServers`, добавь блоки внутрь него, не заводи второй. Полностью закрой Claude Desktop (Cmd+Q) и открой снова.

**Cursor.** Settings → MCP → Add new global MCP server. Откроется `~/.cursor/mcp.json` — тот же JSON, что выше. Чтобы сервер был только в одном проекте, положи файл в `.cursor/mcp.json` в корне этого проекта.

Что должно получиться:
- В Claude Desktop в меню инструментов (значок под полем ввода) — career-assistant и его инструменты. В Cursor в Settings → MCP у сервера зелёная точка и список инструментов.
- Вопрос «Найди вакансии, где нужен RAG» → клиент спросит разрешение на search_vacancies из career-assistant → ответ с #6.

Если сервер красный: смотри логи. Claude Desktop пишет их в `~/Library/Logs/Claude/mcp-server-career-assistant.log`. Частые причины: не полный путь к uv, опечатка в `--directory`, не запущен Postgres, `print` в сервере (ломает stdout).
