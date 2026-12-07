import json
from pathlib import Path

DATA = Path("data")

VACANCIES = json.loads((DATA / "vacancies.json").read_text(encoding="utf-8"))
RESUME = (DATA / "resume.md").read_text(encoding="utf-8")

# Отклики пока храним в памяти, как в самом начале курса по бэкенду.
# В блоке 5 переедут в Postgres.
APPLICATIONS = []


def short_salary(v: dict) -> str:
    sign = {"RUB": "₽", "USD": "$", "EUR": "€"}[v["currency"]]
    return f"{v['salary_from']:,}–{v['salary_to']:,} {sign}".replace(",", " ")
