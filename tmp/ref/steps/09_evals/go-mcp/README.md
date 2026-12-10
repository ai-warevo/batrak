# Go MCP-сервер: статистика откликов

```bash
cd go-mcp
go mod init applications-mcp
go get github.com/modelcontextprotocol/go-sdk@latest github.com/jackc/pgx/v5@latest
go build -o applications-mcp .
```

Подключить к Claude Code:

```bash
claude mcp add applications-stats -- /полный/путь/к/go-mcp/applications-mcp
```
