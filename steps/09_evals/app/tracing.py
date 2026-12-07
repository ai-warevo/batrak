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
    price_in, price_out = PRICES.get(model, (0, 0))
    cost = (input_tokens * price_in + output_tokens * price_out) / 1_000_000
    conn.execute(
        """INSERT INTO traces (request_id, step, model, input_tokens, output_tokens, cost_usd, tool_calls, duration_ms)
           VALUES (%s, %s, %s, %s, %s, %s, %s, %s)""",
        (request_id, step, model, input_tokens, output_tokens, cost, ", ".join(tool_calls), duration_ms),
    )
