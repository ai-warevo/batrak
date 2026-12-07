import json

import numpy as np

from app.embeddings import embed
from app.store import RESUME, card, conn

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
                "format": {"type": "string", "enum": ["удалённо", "гибрид", "офис"],
                           "description": "Искать только среди вакансий с таким форматом работы. Не передавай, если формат не важен"},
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
]


def get_resume():
    return RESUME


def search_vacancies(query, limit=5, format=None):
    query_vector = np.array(embed([query])[0])
    sql = """SELECT id, title, company, format, salary_from, salary_to, currency,
                    1 - (embedding <=> %s) AS similarity
             FROM vacancies"""
    params = [query_vector]
    # формат передали — сначала отсекаем остальные вакансии, потом сортируем по смыслу.
    # WHERE обязательно до ORDER BY, а значение — параметром, не f-строкой
    if format:
        sql += " WHERE format = %s"
        params.append(format)
    sql += " ORDER BY embedding <=> %s LIMIT %s"
    params += [query_vector, limit]
    rows = conn.execute(sql, params).fetchall()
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


# Название инструмента → функция, которая его выполняет.
FUNCTIONS = {
    "get_resume": get_resume,
    "search_vacancies": search_vacancies,
    "filter_vacancies": filter_vacancies,
    "get_vacancy": get_vacancy,
    "add_application": add_application,
    "list_applications": list_applications,
}


def run_tool(name: str, args: dict) -> str:
    """Выполнить инструмент, который выбрала модель, и вернуть результат текстом."""
    result = FUNCTIONS[name](**args)
    return result if isinstance(result, str) else json.dumps(result, ensure_ascii=False)
