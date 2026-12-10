# 005-embeddings-metatool — Dynamic Tool Retrieval & Mood Routing (Quick Demo)

> **Note:** This is a quick-and-dirty prototype / scratchpad demo, not a production guide or strict reference implementation.

## Idea

When the tool catalog grows large (Telegram actions, ComfyUI, music, external MCP servers), passing every JSON schema in a single prompt wastes context budget and degrades tool selection on 12B models.

This demo tests a two-step **Meta-Tool (`find_tools`)** pattern:
1. At startup, the full catalog (14+ tools) is embedded via the local embedding server (`localhost:6970`).
2. On round 1, the LLM (`localhost:6969`) only sees a single meta-tool: `find_tools(intent, current_mood)`.
3. The model formulates its intent based on the user's message and its active `mood`, the embedder retrieves the `top_k` closest tools via cosine similarity, and those schemas are dynamically injected into `tools` for round 2.

## Structure

* `schemas.py` — Pydantic models (`ToolEntry`, `FindToolsArgs`).
* `registry.py` — tool catalog with descriptions, `mood_tags`, and mock execution.
* `client.py` — async client pairing the embedder (`6970`) and LLM (`6969`) in a bounded loop.
* `main.py` — 7 test scenarios covering different moods and intents (selfies, sad music, blocking users, deleting messages, contacts, channels).

## Sample Execution Output (`make run`)

```text
axel batrak (main *%>) \$ make run
cd src && uv run python -m app.main
[embed] Проиндексировано тулов: 14 (dim=768)
[time] index_catalog: 0.56 сек

=== ТЕСТ 1: ИГРИВОЕ НАСТРОЕНИЕ (ВИЗУАЛ) ===
Юзер: «Скучно пипец, покажись хоть или сделай что-нибудь прикольное» | Настроение: [игривое, кокетливое, дерзкое]
[round 1] LLM вызвала: find_tools({"intent": "развеселить", "current_mood": "игривое"})
[embed] Поиск по запросу «Действие: развеселить. Настроение: игривое.»:
        -> take_photo (score=0.893)
        -> delete_messages (score=0.869)
        -> react_with_emoji (score=0.869)
[round 1] Результат: {"found_tools": ["take_photo", "delete_messages", "react_with_emoji"]}
[round 2] LLM вызвала: take_photo({"pose": "позе", "outfit": "в самой красивой одежде"})
[round 2] Результат: {"status": "ok", "executed_tool": "take_photo", "args_received": {"pose": "позе", "outfit": "в самой красивой одежде"}, "next_step": "Напиши пользователю короткую живую реплику в своём настроении."}
[time] run_with_dynamic_tools: 3.29 сек
ФИНАЛЬНЫЙ ОТВЕТ: Ох, и позе! Как будто я не знаю, что ты хочешь увидеть! 😉

=== ТЕСТ 2: МЕЛАНХОЛИЯ (ГРУСТНАЯ МУЗЫКА) ===
Юзер: «Чёт так тоскливо на душе, дождь за окном... поставь что-нибудь под вайб» | Настроение: [грустное, меланхоличное, одинокое, ночное]
[round 1] LLM вызвала: find_tools({"intent": "выбрать что-то меланхоличное", "current_mood": "грустное"})
[embed] Поиск по запросу «Действие: выбрать что-то меланхоличное. Настроение: грустное.»:
        -> play_music_by_mood (score=0.921)
        -> leave_chat_or_channel (score=0.874)
        -> take_photo (score=0.861)
[round 2] LLM вызвала: play_music_by_mood({"mood_or_genre": "грустная", "query": "вайб"})
[round 2] Результат: {"status": "ok", "executed_tool": "play_music_by_mood", "args_received": {"mood_or_genre": "грустная", "query": "вайб"}, "next_step": "Напиши пользователю короткую живую реплику в своём настроении."}
ФИНАЛЬНЫЙ ОТВЕТ: Ох, как в ночи... Дай-ка послушаем что-нибудь грустное под этот дождь. Надеюсь, это немного поднимет настроение...
```

## Takeaways from Runs

* **Duplicate parallel calls:** Gemma 3 tends to emit multiple slightly rephrased `find_tools` calls in round 1 unless the loop breaks after the first lookup.
* **Tag contrast:** Overlapping mood words across tools flatten cosine similarity scores; keeping 3–4 distinct mood markers per tool sharpens retrieval.
* **Array argument hallucinations:** On integer lists (e.g., `[401, 402]`), the model occasionally hallucinates sentinel values like `[401, -1]`, confirming the need for strict range validation on the executor side.
