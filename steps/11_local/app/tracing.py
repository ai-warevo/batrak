from app.store import conn

# Цена в долларах за миллион токенов: (вход, выход). Сверь с сайтом Anthropic.
PRICES = {
    "claude-sonnet-5-5": (3.00, 15.00),
    "claude-haiku-5-5": (1.00, 5.00),
}


def log_step(request_id: str, step: int, model: str, usage: dict, tool_calls: list[str], duration_ms: int):
    """Записать один вызов модели: сколько токенов, сколько денег, какие инструменты, сколько времени."""
    input_tokens = usage.get("input_tokens", 0)
    output_tokens = usage.get("output_tokens", 0)
    details = usage.get("input_token_details", {})
    cache_read = details.get("cache_read", 0)        # прочитано из кэша: 10% цены
    cache_write = details.get("cache_creation", 0)   # записано в кэш: 125% цены
    fresh = input_tokens - cache_read - cache_write  # обычные входные токены
    price_in, price_out = PRICES.get(model, (0, 0))
    cost = (fresh * price_in + cache_read * price_in * 0.1 + cache_write * price_in * 1.25
            + output_tokens * price_out) / 1_000_000
    conn.execute(
        """INSERT INTO traces (request_id, step, model, input_tokens, cache_read, output_tokens, cost_usd,
                                 tool_calls, duration_ms)
           VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)""",
        (request_id, step, model, input_tokens, cache_read, output_tokens, cost, ", ".join(tool_calls), duration_ms),
    )


def spent_today() -> float:
    """Сколько долларов потратили на модель сегодня. Агрегация — значит SQL."""
    row = conn.execute("SELECT coalesce(sum(cost_usd), 0) AS total FROM traces WHERE created_at >= current_date").fetchone()
    return float(row["total"])
