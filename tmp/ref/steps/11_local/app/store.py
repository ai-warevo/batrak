from pathlib import Path

from app.db import connect

DATA = Path("data")
RESUME = (DATA / "resume.md").read_text(encoding="utf-8")

# Одно подключение к Postgres на всё приложение.
conn = connect()


def short_salary(v: dict) -> str:
    sign = {"RUB": "₽", "USD": "$", "EUR": "€"}[v["currency"]]
    return f"{v['salary_from']:,}–{v['salary_to']:,} {sign}".replace(",", " ")


def card(v: dict) -> dict:
    """Короткая карточка вакансии — для списков и для модели."""
    return {"id": v["id"], "title": v["title"], "company": v["company"],
            "format": v["format"], "salary": short_salary(v)}
