from anthropic import Anthropic
from dotenv import load_dotenv
from langchain_anthropic import ChatAnthropic
from langchain_core.messages import HumanMessage, SystemMessage, ToolMessage
from langgraph.errors import GraphRecursionError
from langgraph.graph import END, START, MessagesState, StateGraph

from app.tools import TOOLS, run_tool

load_dotenv()  # читает ключ из .env

client = Anthropic(max_retries=3)  # нужен ручке разбора вакансии
MODEL = "claude-sonnet-5-5"

SYSTEM = """Ты — карьерный ассистент разработчика. Помогаешь искать работу в IT.
Умеешь: сравнивать вакансию с резюме пользователя, искать вакансии в базе,
писать сопроводительные письма и добавлять отклики в трекер.

Правила:
- Про резюме и вакансии отвечай только по данным из инструментов, не выдумывай.
- Когда называешь вакансию из базы, указывай её id в формате #12.
- Про собеседования отвечай по заметкам из search_notes и в конце каждого факта указывай источник: [имя файла].
- Если в заметках нет ответа — так и скажи, не придумывай.
- Добавляй отклик в трекер, только если пользователь прямо попросил.
- Пиши по-русски, коротко и по делу."""

MAX_STEPS = 8

# Модель в обёртке LangChain. bind_tools — сразу передаём ей список инструментов.
llm = ChatAnthropic(model=MODEL, max_tokens=2048, max_retries=3).bind_tools(TOOLS)

# Инструменты, которые что-то меняют. Их выполняем только после «да» от пользователя.
NEED_CONFIRM = {"add_application", "update_application_status"}
# «давай» и «yes» тоже считаем согласием. Слова пишем в нижнем регистре:
# user_confirmed сама приводит ответ к нижнему регистру и отрезает «!» и «.» в конце.
YES = {"да", "ок", "подтверждаю", "добавляй", "давай", "yes"}


# ---------- Узлы графа: обычные функции ----------

def call_model(state: MessagesState):
    response = llm.invoke([SystemMessage(SYSTEM)] + state["messages"])
    return {"messages": [response]}


def call_tools(state: MessagesState):
    results = []
    for call in state["messages"][-1].tool_calls:
        try:
            output = run_tool(call["name"], call["args"])
        except Exception as e:
            output = f"Ошибка: {e}"
        results.append(ToolMessage(content=output, name=call["name"], tool_call_id=call["id"]))
    return {"messages": results}


def ask_confirm(state: MessagesState):
    results = []
    for call in state["messages"][-1].tool_calls:
        results.append(ToolMessage(
            # текст общий для всех опасных инструментов: и для отклика, и для смены статуса
            content="Не выполнено. Сначала спроси у пользователя подтверждение: перескажи, что именно сделаешь "
                    "(какая компания и должность или какой отклик и новый статус). "
                    "Выполни, только когда он ответит «да».",
            name=call["name"],
            tool_call_id=call["id"],
        ))
    return {"messages": results}


# ---------- Куда идти после модели ----------

def user_confirmed(state: MessagesState) -> bool:
    for message in reversed(state["messages"]):
        if isinstance(message, HumanMessage):
            return message.text.strip().lower().rstrip("!.") in YES
    return False


def route(state: MessagesState) -> str:
    calls = state["messages"][-1].tool_calls
    if not calls:
        return END
    if any(c["name"] in NEED_CONFIRM for c in calls) and not user_confirmed(state):
        return "ask_confirm"
    return "tools"


# ---------- Собираем граф ----------

graph = StateGraph(MessagesState)
graph.add_node("model", call_model)
graph.add_node("tools", call_tools)
graph.add_node("ask_confirm", ask_confirm)

graph.add_edge(START, "model")
graph.add_conditional_edges("model", route, ["tools", "ask_confirm", END])
graph.add_edge("tools", "model")
graph.add_edge("ask_confirm", "model")

agent = graph.compile()


def run_agent(messages: list[dict]):
    """Запускаем граф и переводим его шаги в события для фронтенда."""
    try:
        for mode, data in agent.stream(
            {"messages": messages},
            {"recursion_limit": MAX_STEPS * 2},
            stream_mode=["messages", "updates"],
        ):
            if mode == "messages":
                chunk, meta = data
                if meta["langgraph_node"] == "model" and chunk.text:
                    yield {"type": "text", "text": chunk.text}
            else:
                for node, update in data.items():
                    for message in update["messages"]:
                        if node == "model":
                            for call in message.tool_calls:
                                yield {"type": "tool_call", "name": call["name"], "input": call["args"]}
                        else:
                            yield {"type": "tool_result", "name": message.name, "output": message.content[:300]}
                            yield {"type": "text", "text": "\n\n"}
    except GraphRecursionError:
        yield {"type": "text", "text": "\n\nОстановился: слишком много шагов. Уточни задачу."}
