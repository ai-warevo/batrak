import json
from pathlib import Path

from anthropic import Anthropic, APIError
from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException
from fastapi.responses import StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

load_dotenv()

# при 429 и 5xx библиотека сама повторит запрос до 3 раз
client = Anthropic(max_retries=3)
MODEL = "claude-sonnet-5-5"

# инструкция для модели. Тройные кавычки — строка на несколько строк
SYSTEM = """Ты — карьерный ассистент разработчика. Помогаешь искать работу в IT:
разбирать вакансии, готовиться к собеседованиям, писать сопроводительные письма.
Пиши по-русски, коротко и по делу."""

# папка с данными
DATA = Path("data")
# список вакансий из JSON-файла
VACANCIES = json.loads((DATA / "vacancies.json").read_text(encoding="utf-8"))
# резюме — просто текст
RESUME = (DATA / "resume.md").read_text(encoding="utf-8")

app = FastAPI()


# ---------- Вакансии и резюме: обычный бэкенд ----------

def short_salary(v: dict) -> str:
    # значок валюты по её коду
    sign = {"RUB": "₽", "USD": "$", "EUR": "€"}[v["currency"]]
    # 280000 → "280,000" → "280 000"
    return f"{v['salary_from']:,}–{v['salary_to']:,} {sign}".replace(",", " ")


@app.get("/api/vacancies")
def list_vacancies():
    # для каждой вакансии — короткая карточка без полного текста
    return [
        {"id": v["id"], "title": v["title"], "company": v["company"], "city": v["city"],
         "format": v["format"], "salary": short_salary(v)}
        for v in VACANCIES
    ]


@app.get("/api/vacancies/{vacancy_id}")
def get_vacancy(vacancy_id: int):
    # ищем вакансию с нужным id
    for v in VACANCIES:
        if v["id"] == vacancy_id:
            return v
    # цикл прошёл до конца и ничего не нашёл
    raise HTTPException(404, "вакансия не найдена")


@app.get("/api/resume")
def get_resume():
    return {"text": RESUME}


# ---------- Разбор вакансии: structured output ----------

class Match(BaseModel):
    # 0–100: насколько резюме подходит под вакансию
    score: int
    # что в резюме совпадает с требованиями
    strengths: list[str]
    # чего не хватает
    gaps: list[str]
    # три вопроса, которые стоит задать работодателю на собесе
    questions: list[str]


class VacancyAnalysis(BaseModel):
    title: str
    company: str
    # зарплаты и формата в тексте может не быть — тогда None
    salary_from: int | None
    salary_to: int | None
    currency: str | None
    format: str | None
    skills: list[str]
    # вложенный объект: внутри score, strengths и gaps
    match: Match


# фронтенд пришлёт текст вакансии в поле text
class AnalyzeRequest(BaseModel):
    text: str


@app.post("/api/vacancies/analyze")
def analyze_vacancy(req: AnalyzeRequest) -> VacancyAnalysis:
    # parse вместо create: ответ придёт строго по схеме VacancyAnalysis
    response = client.messages.parse(
        model=MODEL,
        max_tokens=1500,
        messages=[{
            "role": "user",
            "content": "Разбери вакансию и сравни её с резюме. Оценку score ставь честно.\n"
                       "В questions напиши ровно три вопроса, которые кандидату стоит задать работодателю "
                       "на собеседовании: про то, чего не видно из текста вакансии.\n\n"
                       f"<vacancy>\n{req.text}\n</vacancy>\n\n<resume>\n{RESUME}\n</resume>",
        }],
        output_format=VacancyAnalysis,
    )
    # готовый объект VacancyAnalysis — FastAPI превратит его в JSON
    return response.parsed_output


# ---------- Чат ----------

# форма тела запроса /api/chat
class ChatRequest(BaseModel):
    # вся история: [{"role": "user" | "assistant", "content": "..."}]
    messages: list[dict]


def event(data: dict) -> str:
    """Одно событие в формате Server-Sent Events."""
    return f"data: {json.dumps(data, ensure_ascii=False)}\n\n"


@app.post("/api/chat")
def chat(req: ChatRequest):
    # генератор: отдаёт события по одному через yield
    def events():
        try:
            # stream вместо create: ответ приходит кусочками
            with client.messages.stream(
                model=MODEL,
                max_tokens=1024,
                system=SYSTEM,
                messages=req.messages,
            ) as stream:
                # каждый кусочек текста сразу отдаём в браузер
                for text in stream.text_stream:
                    yield event({"type": "text", "text": text})
        # API ответил ошибкой — отдаём её событием, фронтенд покажет красную плашку
        except APIError as e:
            yield event({"type": "error", "message": f"Ошибка модели: {e.message}"})
        yield event({"type": "done"})

    # отдаём браузеру поток: FastAPI будет брать события из генератора и сразу отправлять
    return StreamingResponse(events(), media_type="text/event-stream")


# на все адреса отдаём файлы из папки web. Эта строчка всегда последняя в файле
app.mount("/", StaticFiles(directory="web", html=True), name="web")
