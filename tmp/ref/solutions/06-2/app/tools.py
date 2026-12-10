import json

import numpy as np

from app.embeddings import embed
from app.rag import search_notes
from app.store import RESUME, card, conn

# Статусы отклика — те же, что в задании №3.
STATUSES = ("sent", "interview", "offer", "rejected")

# Список инструментов для модели: название, описание и какие параметры принимает.
TOOLS = [
    {
        "name": "get_resume",
        "description": "Вернуть резюме пользователя. Вызывай, когда нужно сравнить вакансию с опытом пользователя или написать сопроводительное письмо.",
        "input_schema": {"type": "object", "properties": {}},
    },
    {
        "name": "search_vacancies",
        "description": "Найти вакансии по смыслу запроса, например «бэкенд с нейросетями» или «Go в финтехе». Вызывай, когда пользователь описывает вакансию словами. Возвращает самые похожие, а не все подходящие.",
        "input_schema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Что ищем, своими словами"},
                "limit": {"type": "integer", "description": "Сколько вакансий вернуть, по умолчанию 5"},
            },
            "required": ["query"],
        },
    },
    {
        "name": "filter_vacancies",
        "description": "Отфильтровать вакансии из базы по точным условиям: минимальная зарплата, валюта, формат работы, слово в тексте. Возвращает ВСЕ подходящие — используй, когда нужно посчитать вакансии или нужны точные условия.",
        "input_schema": {
            "type": "object",
            "properties": {
                "min_salary": {"type": "integer", "description": "Нижняя граница зарплаты в валюте currency"},
                "currency": {"type": "string", "enum": ["RUB", "USD", "EUR"]},
                "format": {"type": "string", "enum": ["удалённо", "гибрид", "офис"]},
                "keyword": {"type": "string", "description": "Слово, которое должно быть в названии или тексте, например Go или RAG"},
            },
        },
    },
    {
        "name": "search_notes",
        "description": "Найти в заметках пользователя с прошлых собеседований, что спрашивали в компаниях: вопросы, задачи, этапы. Вызывай на вопросы про подготовку к собесу и про конкретные компании.",
        "input_schema": {
            "type": "object",
            "properties": {"query": {"type": "string", "description": "Что ищем, например «вопросы по RAG» или «Гейтвей Лабс лайвкодинг»"}},
            "required": ["query"],
        },
    },
    {
        "name": "get_vacancy",
        "description": "Вернуть полный текст вакансии по id.",
        "input_schema": {
            "type": "object",
            "properties": {"vacancy_id": {"type": "integer"}},
            "required": ["vacancy_id"],
        },
    },
    {
        "name": "add_application",
        "description": "Добавить отклик в трекер откликов. Вызывай, только когда пользователь попросил откликнуться или добавить вакансию в трекер.",
        "input_schema": {
            "type": "object",
            "properties": {
                "company": {"type": "string"},
                "position": {"type": "string"},
                "vacancy_id": {"type": "integer", "description": "id вакансии из базы, если она там есть"},
                "note": {"type": "string", "description": "Короткая заметка: почему подходит, на что обратить внимание"},
            },
            "required": ["company", "position"],
        },
    },
    {
        "name": "list_applications",
        "description": "Показать все отклики пользователя из трекера.",
        "input_schema": {"type": "object", "properties": {}},
    },
    {
        "name": "update_application_status",
        "description": "Изменить статус отклика в трекере: sent, interview, offer или rejected. "
                       "Вызывай, только когда пользователь попросил обновить статус. "
                       "id отклика бери из list_applications, не угадывай.",
        "input_schema": {
            "type": "object",
            "properties": {
                "application_id": {"type": "integer", "description": "id отклика из трекера"},
                "status": {"type": "string", "enum": list(STATUSES)},
            },
            "required": ["application_id", "status"],
        },
    },
]


def get_resume():
    return RESUME


def search_vacancies(query, limit=5):
    query_vector = np.array(embed([query])[0])
    rows = conn.execute(
        """SELECT id, title, company, format, salary_from, salary_to, currency,
                  1 - (embedding <=> %s) AS similarity
           FROM vacancies
           ORDER BY embedding <=> %s
           LIMIT %s""",
        (query_vector, query_vector, limit),
    ).fetchall()
    return [{**card(r), "similarity": round(r["similarity"], 2)} for r in rows]


def filter_vacancies(min_salary=None, currency=None, format=None, keyword=None):
    sql = "SELECT id, title, company, format, salary_from, salary_to, currency FROM vacancies WHERE true"
    params = []
    if min_salary is not None:
        sql += " AND salary_to >= %s"
        params.append(min_salary)
    if currency:
        sql += " AND currency = %s"
        params.append(currency)
    if format:
        sql += " AND format = %s"
        params.append(format)
    if keyword:
        sql += " AND (title ILIKE %s OR text ILIKE %s)"
        params += [f"%{keyword}%", f"%{keyword}%"]
    rows = conn.execute(sql + " ORDER BY id", params).fetchall()
    return [card(r) for r in rows]


def get_vacancy(vacancy_id):
    row = conn.execute("SELECT text FROM vacancies WHERE id = %s", (vacancy_id,)).fetchone()
    return row["text"] if row else "Вакансия не найдена"


def add_application(company, position, vacancy_id=None, note=""):
    row = conn.execute(
        """INSERT INTO applications (company, position, vacancy_id, note)
           VALUES (%s, %s, %s, %s)
           RETURNING id, company, position, vacancy_id, status, note""",
        (company, position, vacancy_id, note),
    ).fetchone()
    return {"added": row}


def list_applications():
    return conn.execute(
        "SELECT id, company, position, vacancy_id, status, note FROM applications ORDER BY id DESC"
    ).fetchall()


def update_application_status(application_id, status):
    if status not in STATUSES:
        return f"Неизвестный статус: {status}. Допустимые: {', '.join(STATUSES)}"
    row = conn.execute(
        """UPDATE applications SET status = %s WHERE id = %s
           RETURNING id, company, position, vacancy_id, status, note""",
        (status, application_id),
    ).fetchone()
    return {"updated": row} if row else "Отклик не найден"


# Название инструмента → функция, которая его выполняет.
FUNCTIONS = {
    "get_resume": get_resume,
    "search_vacancies": search_vacancies,
    "filter_vacancies": filter_vacancies,
    "search_notes": search_notes,
    "get_vacancy": get_vacancy,
    "add_application": add_application,
    "list_applications": list_applications,
    "update_application_status": update_application_status,
}


def run_tool(name: str, args: dict) -> str:
    """Выполнить инструмент, который выбрала модель, и вернуть результат текстом."""
    result = FUNCTIONS[name](**args)
    return result if isinstance(result, str) else json.dumps(result, ensure_ascii=False)
