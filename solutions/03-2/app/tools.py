import json

from app.store import APPLICATIONS, RESUME, VACANCIES, short_salary

# Описания инструментов для модели. Модель не видит наш Python-код —
# ей в запрос уходит только этот список: как называется, что делает, какие параметры.
TOOLS = [
    {
        # имя, по которому модель попросит вызвать инструмент
        "name": "filter_vacancies",
        # когда его вызывать — модель выбирает инструмент именно по этому тексту
        "description": "Отфильтровать вакансии из базы по точным условиям: минимальная зарплата, валюта, формат работы, слово в тексте.",
        # какие параметры можно передать и каких они типов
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
        "name": "get_resume",
        "description": "Вернуть резюме пользователя. Вызывай, когда нужно сравнить вакансию с опытом пользователя или написать сопроводительное письмо.",
        # параметров нет — пустой properties
        "input_schema": {"type": "object", "properties": {}},
    },
    {
        "name": "get_vacancy",
        "description": "Вернуть полный текст вакансии по id.",
        "input_schema": {
            "type": "object",
            "properties": {"vacancy_id": {"type": "integer"}},
            # без id вызывать нельзя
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
        "name": "delete_application",
        "description": "Удалить отклик из трекера. Удаление не отменить. Вызывай, ТОЛЬКО если пользователь явно попросил удалить конкретный отклик. Если непонятно, какой именно, — сначала уточни, не угадывай.",
        "input_schema": {
            "type": "object",
            "properties": {"application_id": {"type": "integer", "description": "id отклика из трекера"}},
            "required": ["application_id"],
        },
    },
]


def get_resume():
    return RESUME


def filter_vacancies(min_salary=None, currency=None, format=None, keyword=None):
    result = []
    for v in VACANCIES:
        # зарплата: если даже верхняя граница вакансии ниже нужной — не подходит
        if min_salary is not None and v["salary_to"] < min_salary:
            continue
        # валюта: просили рубли, а вакансия в долларах — пропускаем
        if currency and v["currency"] != currency:
            continue
        # формат работы должен совпасть: удалённо, гибрид или офис
        if format and v["format"] != format:
            continue
        # слово ищем в названии и тексте вакансии, без учёта регистра
        if keyword and keyword.lower() not in (v["title"] + v["text"]).lower():
            continue
        # прошла все проверки — кладём короткую карточку
        result.append({"id": v["id"], "title": v["title"], "company": v["company"],
                       "format": v["format"], "salary": short_salary(v)})
    return result


def get_vacancy(vacancy_id):
    for v in VACANCIES:
        if v["id"] == vacancy_id:
            return v["text"]
    # не нашли — не падаем, а говорим модели об этом словами
    return "Вакансия не найдена"


def add_application(company, position, vacancy_id=None, note=""):
    # такой отклик уже есть — не дублируем, а честно говорим об этом модели
    for a in APPLICATIONS:
        if a["company"] == company and a["vacancy_id"] == vacancy_id:
            return {"already_exists": a}
    # новый отклик: id — на единицу больше самого большого, статус — «отправлен».
    # Не len(APPLICATIONS) + 1: после удаления длина списка уменьшится и id повторится
    new_id = max((a["id"] for a in APPLICATIONS), default=0) + 1
    app = {"id": new_id, "company": company, "position": position,
           "vacancy_id": vacancy_id, "status": "sent", "note": note}
    APPLICATIONS.append(app)
    return {"added": app}


def list_applications():
    return APPLICATIONS


def delete_application(application_id):
    for a in APPLICATIONS:
        if a["id"] == application_id:
            APPLICATIONS.remove(a)
            return {"deleted": a}
    # уже удалён или такого не было — повторный вызов ничего не ломает
    return "Отклик не найден"


# Название инструмента → функция, которая его выполняет.
FUNCTIONS = {
    "get_resume": get_resume,
    "filter_vacancies": filter_vacancies,
    "get_vacancy": get_vacancy,
    "add_application": add_application,
    "list_applications": list_applications,
    "delete_application": delete_application,
}


def run_tool(name: str, args: dict) -> str:
    """Выполнить инструмент, который выбрала модель, и вернуть результат текстом."""
    # name = "filter_vacancies", args = {"min_salary": 300000, "currency": "RUB"}
    # → вызываем filter_vacancies(min_salary=300000, currency="RUB")
    result = FUNCTIONS[name](**args)
    # модели результат отдаётся строкой: список превращаем в JSON-текст
    return result if isinstance(result, str) else json.dumps(result, ensure_ascii=False)
