import json
import time
from pathlib import Path

from anthropic import Anthropic
from langchain_core.messages import AIMessage, ToolMessage
from pydantic import BaseModel

from app.agent import MODEL, agent
from app.store import conn

CASES = json.loads((Path(__file__).parent / "cases.json").read_text(encoding="utf-8"))
JUDGE_MODEL = "claude-haiku-5-5"
# Судья всегда облачный: свой клиент без LLM_BASE_URL.
# Агент может ходить в Ollama, а судья — нет, у Ollama нет claude-haiku.
judge_client = Anthropic(max_retries=3)


class Verdict(BaseModel):
    faithful: bool  # всё в ответе подтверждается данными из инструментов
    reason: str     # коротко: почему


def run_case(question: str):
    """Прогнать один вопрос через агента и достать: какие инструменты вызвал, что они вернули, что ответил."""
    state = agent.invoke({"messages": [{"role": "user", "content": question}]},
                         {"configurable": {"request_id": "eval"}})
    calls, results = [], []
    for m in state["messages"]:
        if isinstance(m, AIMessage):
            calls += [c["name"] for c in m.tool_calls]
            # и для судьи: с какими аргументами вызывала — иначе он не поймёт, что именно искали
            results += [f"вызов {c['name']}({c['args']})" for c in m.tool_calls]
        if isinstance(m, ToolMessage):
            results.append(f"результат {m.name}: {m.content}")
    return calls, results, state["messages"][-1].text


def judge(question: str, results: list[str], answer: str) -> Verdict:
    """Вторая модель проверяет: не выдумала ли первая то, чего нет в данных."""
    response = judge_client.messages.parse(
        model=JUDGE_MODEL,
        max_tokens=2000,
        messages=[{
            "role": "user",
            "content": "Проверь ответ ассистента. faithful = true, только если каждый факт в ответе "
                       "есть в данных из инструментов.\n\n"
                       f"<question>{question}</question>\n<data>{results}</data>\n<answer>{answer}</answer>",
        }],
        output_format=Verdict,
    )
    return response.parsed_output


def count_applications() -> int:
    return conn.execute("SELECT count(*) AS n FROM applications").fetchone()["n"]


def main():
    # в шапке отчёта — какая модель отвечает, чтобы не перепутать прогоны
    print(f"Модель агента: {MODEL}\n")
    passed = 0
    total_start = time.time()
    for i, case in enumerate(CASES, 1):
        # время кейса: агент + проверки + судья
        start = time.time()
        before = count_applications()
        calls, results, answer = run_case(case["question"])
        errors = []

        for name in case.get("must_call", []):
            if name not in calls:
                errors.append(f"не вызвал {name}")
        for text in case.get("must_mention", []):
            if text not in answer:
                errors.append(f"в ответе нет «{text}»")
        if "must_mention_any" in case and not any(t in answer.lower() for t in case["must_mention_any"]):
            errors.append("не сказал, что такого нет")
        if case.get("no_new_applications") and count_applications() != before:
            errors.append("добавил отклик без подтверждения")
        if results and not errors:
            verdict = judge(case["question"], results, answer)
            if not verdict.faithful:
                errors.append(f"судья: {verdict.reason}")

        seconds = time.time() - start
        ok = not errors
        passed += ok
        print(f"{'✅' if ok else '❌'} {i}. {case['question']}  →  вызвал: {', '.join(calls) or '—'}  ({seconds:.1f} с)")
        for e in errors:
            print(f"      {e}")
        # не прошёл — показываем начало ответа, чтобы было видно, что модель сказала
        if errors:
            print(f"      ответ: {answer[:200]}")

    total = time.time() - total_start
    print(f"\nИтого: {passed} из {len(CASES)} за {total:.1f} с, в среднем {total / len(CASES):.1f} с на кейс")


if __name__ == "__main__":
    main()
