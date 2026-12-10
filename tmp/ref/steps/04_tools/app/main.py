import json

from anthropic import APIError
from fastapi import FastAPI, HTTPException
from fastapi.responses import StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from app.agent import MODEL, client, run_agent
from app.store import APPLICATIONS, RESUME, VACANCIES, short_salary

app = FastAPI()


# ---------- Вакансии, отклики, резюме ----------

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


@app.get("/api/applications")
def list_applications():
    # новые сверху
    return APPLICATIONS[::-1]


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
            "content": "Разбери вакансию и сравни её с резюме. Оценку score ставь честно.\n\n"
                       f"<vacancy>\n{req.text}\n</vacancy>\n\n<resume>\n{RESUME}\n</resume>",
        }],
        output_format=VacancyAnalysis,
    )
    # готовый объект VacancyAnalysis — FastAPI превратит его в JSON
    return response.parsed_output


# ---------- Чат с агентом ----------

# форма тела запроса /api/chat
class ChatRequest(BaseModel):
    # вся история: [{"role": "user" | "assistant", "content": "..."}]
    messages: list[dict]


def event(data: dict) -> str:
    """Одно событие в формате Server-Sent Events."""
    return f"data: {json.dumps(data, ensure_ascii=False, default=str)}\n\n"


# сюда фронтенд шлёт историю чата, как в блоке 2
@app.post("/api/chat")
def chat(req: ChatRequest):
    # генератор: отдаёт строчки SSE по одной, а StreamingResponse сразу шлёт каждую в браузер
    def events():
        try:
            # запускаем агента и берём из него события по одному, по мере того как он работает
            for e in run_agent(req.messages):
                # словарь → строчка «data: {...}» → в браузер
                yield event(e)
        # ошибка на стороне Anthropic — не обрываем ответ, а показываем красную плашку
        except APIError as e:
            yield event({"type": "error", "message": f"Ошибка модели: {e.message}"})
        # в любом случае в конце — событие «ответ закончен»
        yield event({"type": "done"})

    return StreamingResponse(events(), media_type="text/event-stream")


# на все адреса отдаём файлы из папки web. Эта строчка всегда последняя в файле
app.mount("/", StaticFiles(directory="web", html=True), name="web")
