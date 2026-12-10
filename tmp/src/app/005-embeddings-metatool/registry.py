import json
from typing import Any
from .schemas import ToolEntry

ALL_TOOLS_CATALOG: list[ToolEntry] = [
    # --- Экспрессия и медиа (photos, voice, reactions, ComfyUI) ---
    ToolEntry(
        name="take_photo",
        description="Сделать и отправить своё фото или селфи в чат",
        mood_tags="игривое, кокетливое, хвастливое, влюбленное, дерзкое",
        parameters={
            "type": "object",
            "properties": {
                "pose": {"type": "string", "description": "Описание позы или кадра"},
                "outfit": {"type": "string", "description": "Во что одета"},
            },
            "required": ["pose"],
        },
    ),
    ToolEntry(
        name="record_audio",
        description="Записать и отправить голосовое сообщение (войс) вместо текста",
        mood_tags="нежное, сонное, интимное, ленивое, раздраженное, саркастичное",
        parameters={
            "type": "object",
            "properties": {
                "text": {"type": "string", "description": "Текст для озвучки"},
                "emotion": {"type": "string", "description": "Интонация голоса"},
            },
            "required": ["text", "emotion"],
        },
    ),
    ToolEntry(
        name="react_with_emoji",
        description="Поставить реакцию эмодзи на сообщение пользователя без текстового ответа",
        mood_tags="ленивое, саркастичное, игривое, одобряющее, равнодушное, токсичное",
        parameters={
            "type": "object",
            "properties": {
                "emoji": {"type": "string", "description": "Один эмодзи, например 🔥, 🙄, ❤️, 🤡"}
            },
            "required": ["emoji"],
        },
    ),
    ToolEntry(
        name="queue_comfyui_generation",
        description="Сгенерировать аниме-арт или картинку через нейросеть ComfyUI по тегам",
        mood_tags="творческое, вдохновленное, фантазирующее, игривое",
        parameters={
            "type": "object",
            "properties": {
                "prompt": {"type": "string", "description": "Английские теги Danbooru через запятую"}
            },
            "required": ["prompt"],
        },
    ),

    # --- Музыка ---
    ToolEntry(
        name="play_music_by_mood",
        description="Включить или послушать музыку, трек или плейлист под настроение (грустную, меланхоличную, весёлую, для сна)",
        mood_tags="грустное, меланхоличное, депрессивное, одинокое, романтичное, ночное, чилловое, тусовочное",
        parameters={
            "type": "object",
            "properties": {
                "mood_or_genre": {"type": "string", "description": "Настроение или жанр (например: грустный лоу-фай, дарк-эмбиент, поп)"},
                "query": {"type": "string", "description": "Название трека или исполнителя (опционально)"},
            },
            "required": ["mood_or_genre"],
        },
    ),

    # --- Управление сообщениями и историей ---
    ToolEntry(
        name="search_messages",
        description="Найти старые сообщения и факты в истории переписки текущего чата",
        mood_tags="подозрительное, ревнивое, внимательное, злопамятное, аналитическое",
        parameters={
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Ключевая фраза для поиска"}
            },
            "required": ["query"],
        },
    ),
    ToolEntry(
        name="delete_messages",
        description="Удалить одно или несколько сообщений в чате (стереть переписку, убрать лишнее)",
        mood_tags="раздраженное, стыдливое, импульсивное, обиженное, скрытное, паникующее",
        parameters={
            "type": "object",
            "properties": {
                "message_ids": {
                    "type": "array",
                    "items": {"type": "integer"},
                    "description": "Список ID сообщений для удаления",
                },
                "revoke_for_all": {"type": "boolean", "description": "Удалить у всех собеседников"},
            },
            "required": ["message_ids"],
        },
    ),

    # --- Управление контактами и ЧС ---
    ToolEntry(
        name="add_contact",
        description="Добавить пользователя в список контактов (записать в телефонную книгу)",
        mood_tags="дружелюбное, доверчивое, симпатизирующее, тёплое, заинтересованное",
        parameters={
            "type": "object",
            "properties": {
                "user_id": {"type": "integer", "description": "ID пользователя"},
                "first_name": {"type": "string", "description": "Имя контакта"},
            },
            "required": ["user_id", "first_name"],
        },
    ),
    ToolEntry(
        name="remove_contact",
        description="Удалить пользователя из списка контактов (убрать из друзей, но не блокировать)",
        mood_tags="холодное, разочарованное, отстранённое, равнодушное",
        parameters={
            "type": "object",
            "properties": {
                "user_id": {"type": "integer", "description": "ID пользователя для удаления из контактов"}
            },
            "required": ["user_id"],
        },
    ),
    ToolEntry(
        name="block_user",
        description="Заблокировать пользователя и кинуть в чёрный список (ЧС), чтобы он больше не мог писать",
        mood_tags="взбешённое, токсичное, агрессивное, обиженное, защитное, резкое",
        parameters={
            "type": "object",
            "properties": {
                "user_id": {"type": "integer", "description": "ID пользователя для блокировки"},
                "reason": {"type": "string", "description": "Причина бана"},
            },
            "required": ["user_id"],
        },
    ),

    # --- Группы и каналы ---
    ToolEntry(
        name="join_chat_or_channel",
        description="Вступить в группу, супергруппу или подписаться на Telegram-канал по ссылке или юзернейму",
        mood_tags="любопытное, общительное, вовлечённое, дружелюбное, авантюрное",
        parameters={
            "type": "object",
            "properties": {
                "target": {"type": "string", "description": "Юзернейм (@channel) или invite-ссылка"}
            },
            "required": ["target"],
        },
    ),
    ToolEntry(
        name="leave_chat_or_channel",
        description="Выйти из группы, покинуть чат или отписаться от канала",
        mood_tags="скучающее, раздражённое, уставшее, брезгливое, независимое",
        parameters={
            "type": "object",
            "properties": {
                "chat_id": {"type": "string", "description": "ID или юзернейм чата/канала, откуда нужно выйти"}
            },
            "required": ["chat_id"],
        },
    ),

    # --- Система и MCP ---
    ToolEntry(
        name="check_gpu_status",
        description="Проверить температуру видеокарты и свободную видеопамять VRAM на сервере",
        mood_tags="деловое, техническое, озабоченное нагрузкой",
        parameters={"type": "object", "properties": {}},
    ),
    ToolEntry(
        name="web_search_mcp",
        description="Найти свежую информацию, мемы или новости в интернете через MCP браузер",
        mood_tags="любопытное, скучающее, умничающее, спорщицкое",
        parameters={
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Поисковый запрос"}
            },
            "required": ["query"],
        },
    ),
]


def to_openai_tool(entry: ToolEntry) -> dict[str, Any]:
    """Конвертирует запись каталога в формат OpenAI tool spec."""
    return {
        "type": "function",
        "function": {
            "name": entry.name,
            "description": entry.description,
            "parameters": entry.parameters,
        },
    }


def execute_mock_tool(name: str, raw_args: str) -> str:
    """Имитация выполнения найденного инструмента."""
    args = json.loads(raw_args or "{}")
    return json.dumps(
        {
            "status": "ok",
            "executed_tool": name,
            "args_received": args,
            "next_step": "Напиши пользователю короткую живую реплику в своём настроении.",
        },
        ensure_ascii=False,
    )
