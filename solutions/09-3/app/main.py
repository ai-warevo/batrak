import json
import time
import uuid
from collections import defaultdict, deque

from anthropic import APIError
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from app.agent import client, run_agent
from app.tracing import log_step, spent_today
from app.store import RESUME, card, conn

app = FastAPI()

FAST_MODEL = "claude-haiku-5-5"  # для простых задач — модель дешевле
RATE_LIMIT = 3                   # запросов в минуту с одного адреса (для проверки; было 10)
DAILY_BUDGET_USD = 0.01          # дневной бюджет на модель (для проверки; было 5.0)
recent = defaultdict(deque)      # адрес → время последних запросов


def check_limits(ip: str):
    now = time.time()
    calls = recent[ip]
    while calls and now - calls[0] > 60:
        calls.popleft()
    if len(calls) >= RATE_LIMIT:
        raise HTTPException(429, "Слишком много запросов. Подожди минуту.")
    if spent_today() >= DAILY_BUDGET_USD:
        raise HTTPException(429, "Дневной бюджет на модель закончился.")
    calls.append(now)


# ---------- Вакансии, отклики, резюме ----------

@app.get("/api/vacancies")
def list_vacancies():
    rows = conn.execute(
        "SELECT id, title, company, city, format, salary_from, salary_to, currency FROM vacancies ORDER BY id"
    ).fetchall()
    return [{**card(r), "city": r["city"]} for r in rows]


@app.get("/api/vacancies/{vacancy_id}")
def get_vacancy(vacancy_id: int):
    row = conn.execute(
        "SELECT id, title, company, city, format, salary_from, salary_to, currency, experience, text "
        "FROM vacancies WHERE id = %s",
        (vacancy_id,),
    ).fetchone()
    if row is None:
        raise HTTPException(404, "вакансия не найдена")
    return row


@app.get("/api/applications")
def list_applications():
    return conn.execute(
        "SELECT id, company, position, vacancy_id, status, note FROM applications ORDER BY id DESC"
    ).fetchall()


@app.get("/api/resume")
def get_resume():
    return {"text": RESUME}


# ---------- Разбор вакансии: structured output ----------

class Match(BaseModel):
    score: int
    strengths: list[str]
    gaps: list[str]


class VacancyAnalysis(BaseModel):
    title: str
    company: str
    salary_from: int | None
    salary_to: int | None
    currency: str | None
    format: str | None
    skills: list[str]
    match: Match


class AnalyzeRequest(BaseModel):
    text: str


@app.post("/api/vacancies/analyze")
def analyze_vacancy(req: AnalyzeRequest, request: Request) -> VacancyAnalysis:
    check_limits(request.client.host)
    # засекаем время, как в call_model
    start = time.time()
    response = client.messages.parse(
        model=FAST_MODEL,
        max_tokens=1500,
        messages=[{
            "role": "user",
            "content": "Разбери вакансию и сравни её с резюме. Оценку score ставь честно.\n\n"
                       f"<vacancy>\n{req.text}\n</vacancy>\n\n<resume>\n{RESUME}\n</resume>",
        }],
        output_format=VacancyAnalysis,
    )
    # пишем вызов в traces — теперь его стоимость попадёт и в журнал, и в spent_today
    log_step(
        # приставка analyze — чтобы в журнале отличать разбор вакансии от чата
        request_id=f"analyze-{uuid.uuid4().hex[:8]}",
        # у разбора всегда один вызов модели
        step=1,
        model=FAST_MODEL,
        # тут не LangChain, а SDK anthropic: токены лежат в response.usage полями, а не словарём.
        # Собираем словарь с теми же ключами, которые ждёт log_step. Кэша у разбора нет,
        # поэтому input_tokens — это все входные токены
        usage={"input_tokens": response.usage.input_tokens, "output_tokens": response.usage.output_tokens},
        # инструментов у разбора нет
        tool_calls=[],
        duration_ms=int((time.time() - start) * 1000),
    )
    return response.parsed_output


# ---------- Чат с агентом ----------

class ChatRequest(BaseModel):
    messages: list[dict]


def event(data: dict) -> str:
    return f"data: {json.dumps(data, ensure_ascii=False, default=str)}\n\n"


@app.post("/api/chat")
def chat(req: ChatRequest, request: Request):
    check_limits(request.client.host)

    def events():
        try:
            for e in run_agent(req.messages):
                yield event(e)
        except APIError as e:
            yield event({"type": "error", "message": f"Ошибка модели: {e.message}"})
        yield event({"type": "done"})

    return StreamingResponse(events(), media_type="text/event-stream")


app.mount("/", StaticFiles(directory="web", html=True), name="web")
