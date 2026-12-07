package main

import (
	"context"
	"log"
	"os"

	"github.com/jackc/pgx/v5/pgxpool"
	"github.com/modelcontextprotocol/go-sdk/mcp"
)

// Вход инструмента: параметров нет.
type StatsInput struct{}

type StatusCount struct {
	Status string `json:"status" jsonschema:"статус отклика: sent, interview, offer или rejected"`
	Count  int    `json:"count"`
}

// Выход инструмента: SDK сам сделает из этой структуры JSON-схему.
type StatsOutput struct {
	Total    int           `json:"total"`
	ByStatus []StatusCount `json:"by_status"`
}

// Вход top_companies: сколько компаний вернуть. omitempty — параметр необязательный.
type TopInput struct {
	Limit int `json:"limit,omitempty" jsonschema:"сколько компаний вернуть, по умолчанию 5"`
}

// Одна строчка топа: компания и сколько в неё откликов.
type CompanyCount struct {
	Company string `json:"company"`
	Count   int    `json:"count"`
}

// Выход top_companies: список компаний, от самой популярной.
type TopOutput struct {
	Companies []CompanyCount `json:"companies"`
}

func main() {
	ctx := context.Background()

	dsn := os.Getenv("DATABASE_URL")
	if dsn == "" {
		dsn = "postgres://postgres:secret@localhost:5434/postgres"
	}
	pool, err := pgxpool.New(ctx, dsn)
	if err != nil {
		log.Fatal(err)
	}
	defer pool.Close()

	server := mcp.NewServer(&mcp.Implementation{Name: "applications-stats", Version: "1.0.0"}, nil)

	mcp.AddTool(server, &mcp.Tool{
		Name:        "applications_stats",
		Description: "Статистика по откликам пользователя: сколько всего и сколько в каждом статусе.",
	}, func(ctx context.Context, req *mcp.CallToolRequest, in StatsInput) (*mcp.CallToolResult, StatsOutput, error) {
		rows, err := pool.Query(ctx, "SELECT status, count(*) FROM applications GROUP BY status ORDER BY status")
		if err != nil {
			return nil, StatsOutput{}, err
		}
		defer rows.Close()

		out := StatsOutput{ByStatus: []StatusCount{}}
		for rows.Next() {
			var s StatusCount
			if err := rows.Scan(&s.Status, &s.Count); err != nil {
				return nil, StatsOutput{}, err
			}
			out.Total += s.Count
			out.ByStatus = append(out.ByStatus, s)
		}
		return nil, out, rows.Err()
	})

	// Второй инструмент: в какие компании больше всего откликов.
	mcp.AddTool(server, &mcp.Tool{
		Name:        "top_companies",
		Description: "Компании, в которые у пользователя больше всего откликов: название и число откликов, от большего к меньшему.",
	}, func(ctx context.Context, req *mcp.CallToolRequest, in TopInput) (*mcp.CallToolResult, TopOutput, error) {
		// модель не передала limit — берём 5
		limit := in.Limit
		if limit <= 0 {
			limit = 5
		}
		// та же агрегация, только группируем по компании и сортируем по числу откликов.
		// $1 — параметр запроса, как %s в psycopg: значение подставит драйвер
		rows, err := pool.Query(ctx,
			"SELECT company, count(*) FROM applications GROUP BY company ORDER BY count(*) DESC, company LIMIT $1",
			limit)
		if err != nil {
			return nil, TopOutput{}, err
		}
		defer rows.Close()

		// пустой слайс, а не nil — чтобы без откликов в JSON ушёл [], а не null
		out := TopOutput{Companies: []CompanyCount{}}
		for rows.Next() {
			var c CompanyCount
			if err := rows.Scan(&c.Company, &c.Count); err != nil {
				return nil, TopOutput{}, err
			}
			out.Companies = append(out.Companies, c)
		}
		return nil, out, rows.Err()
	})

	// Общаемся с клиентом через stdin/stdout, пока он не отключится.
	if err := server.Run(ctx, &mcp.StdioTransport{}); err != nil {
		log.Fatal(err)
	}
}
