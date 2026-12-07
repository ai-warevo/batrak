import json
import os
import time
from collections import defaultdict, deque

from anthropic import APIError
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from app.agent import client, run_agent
from app.tracing import spent_today
from app.store import RESUME, card, conn

app = FastAPI()

FAST_MODEL = os.getenv("FAST_MODEL", "claude-haiku-5-5")  # для простых задач — модель дешевле
RATE_LIMIT = 10                  # запросов в минуту с одного адреса
DAILY_BUDGET_USD = 5.0           # дневной бюджет на модель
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
