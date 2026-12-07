Основа: steps/09_evals. Скопируй эти файлы поверх своего проекта.

Что меняем:
- `app/agent.py` — `langfuse_handler = CallbackHandler()` под MAX_STEPS. В `agent.stream` добавлены два ключа: `callbacks` (Langfuse получает каждый шаг графа) и `metadata` с request_id, чтобы трейс в Langfuse сопоставить со строчками в traces. request_id вынесен в переменную, чтобы один и тот же id ушёл и туда, и туда.
- `pyproject.toml` — зависимость langfuse (её допишет `uv add langfuse`, файл тут для сверки).
- `.env.example` — три переменные Langfuse.

Шаги:
1. Зарегистрируйся на https://cloud.langfuse.com (бесплатный тариф Hobby), создай организацию и проект.
2. В проекте: Settings → API Keys → Create new API keys. Скопируй Public Key, Secret Key и Host.
3. В `.env` впиши `LANGFUSE_PUBLIC_KEY`, `LANGFUSE_SECRET_KEY` и `LANGFUSE_BASE_URL` (Host из шага 2). В старых туториалах адрес называется `LANGFUSE_HOST` — это он же.
4. `uv add langfuse`, скопируй `app/agent.py`, перезапусти сервер.
5. Задай в чате «Сравни вакансию #1 с моим резюме».

Что увидишь: в Langfuse → Tracing появится трейс LangGraph. Внутри дерево: узлы model, tools, model; у вызова ChatAnthropic — полный промпт (system, инструменты, история), ответ, токены и время. В Metadata — request_id. Найди эти же шаги у себя:
```bash
docker exec -it course-db psql -U postgres -c "SELECT step, input_tokens, output_tokens, cost_usd, tool_calls, duration_ms FROM traces WHERE request_id = 'id_из_langfuse'"
```
Сравни: токены совпадут, время близко. Но в Langfuse есть то, чего нет в traces: сами тексты промптов и ответов, результаты инструментов, дерево шагов. А стоимость Langfuse считает по своему прайсу — если модель для него новая, цена будет 0, пока не добавишь её в Settings → Models.

Если ключей нет, приложение всё равно работает: Langfuse просто ничего не отправляет. Если Langfuse недоступен, в логе будут ошибки отправки, но чат не сломается. evals через Langfuse не идут: в `run_case` свой `agent.invoke` без callbacks. Хочешь видеть и их — добавь `"callbacks": [langfuse_handler]` туда же.
