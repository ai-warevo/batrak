-- Самый дорогой запрос за сегодня и сколько в нём было шагов.
-- Один запрос пользователя = все строчки traces с одним request_id.
SELECT request_id,
       count(*)        AS steps,       -- сколько вызовов модели было в этом запросе
       sum(cost_usd)   AS cost,        -- сколько он стоил всего
       min(created_at) AS started_at   -- когда начался, чтобы найти его в чате
FROM traces
WHERE created_at >= current_date       -- только сегодня, с 00:00
  AND request_id <> 'eval'             -- прогоны evals пишутся с одним request_id «eval», их не считаем
GROUP BY request_id
ORDER BY cost DESC
LIMIT 1;
