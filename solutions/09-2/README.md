Основа: steps/10_safety. Скопируй эти файлы поверх своего проекта.

Что меняем в `app/main.py`:
- импорт `uuid` и `log_step` из app.tracing;
- в `analyze_vacancy` засекаем время перед вызовом модели, а после — `log_step(...)`, как в call_model.

Почему так:
- `request_id` с приставкой `analyze-`, чтобы в traces отличать разбор вакансии от чата. step всегда 1, tool_calls пустой.
- Ручка вызывает модель не через LangChain, а через SDK anthropic. Там токены лежат в `response.usage` полями (`response.usage.input_tokens`), а log_step ждёт словарь. Поэтому собираем словарь с теми же ключами. Кэша у разбора нет, так что разбивка по кэшу не нужна.
- `spent_today` считает сумму по всей таблице traces, поэтому как только разбор пишется в traces, он автоматически входит в дневной бюджет. Больше ничего менять не нужно.

Как проверить:
1. Нажми «Разобрать» у вакансии #1.
2. `docker exec -it course-db psql -U postgres -c "SELECT request_id, model, input_tokens, output_tokens, cost_usd FROM traces WHERE request_id LIKE 'analyze-%'"`
3. Увидишь строчку `analyze-xxxxxxxx | claude-haiku-5-5 | ~2000 | ~400 | 0.004…` — по цене Haiku: 2000 × 1 + 400 × 5, делить на миллион.

На Ollama разбор, скорее всего, упадёт ещё до записи: structured output там не поддерживается (это сказано в блоке 11).
