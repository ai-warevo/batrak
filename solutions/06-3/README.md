Основа: steps/07_langgraph. Скопируй эти файлы поверх своего проекта.

Здесь кода нет, только шаги. Файл `show_graph.py` уже есть в шаге 07.

1. Запусти Postgres (`docker compose up -d`): `app.agent` импортирует tools, а он сразу подключается к базе.
2. `uv run python show_graph.py` — в терминал выведется текст в формате Mermaid.
3. Открой https://mermaid.live, сотри пример слева и вставь вывод. Справа появится схема.

Что должно получиться (вывод для шага 07, с решениями 06-1 и 06-2 он такой же — узлы и стрелки не менялись):

```
graph TD;
	__start__([<p>__start__</p>]):::first
	model(model)
	tools(tools)
	ask_confirm(ask_confirm)
	__end__([<p>__end__</p>]):::last
	__start__ --> model;
	ask_confirm --> model;
	model -.-> __end__;
	model -.-> ask_confirm;
	model -.-> tools;
	tools --> model;
```

Сравни с доской 24:
- `__start__` и `__end__` — это START и END.
- Сплошные стрелки — `add_edge`: из START в model, из tools и ask_confirm обратно в model.
- Пунктирные стрелки — `add_conditional_edges`: после model граф идёт туда, что вернула `route`. Варианты взяты из списка `["tools", "ask_confirm", END]`.
- Если `update_application_status` из 06-1 ты добавил, на схеме ничего не поменяется: он идёт по той же ветке ask_confirm. Граф описывает шаги, а не инструменты.
