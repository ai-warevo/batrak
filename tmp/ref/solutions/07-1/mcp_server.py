from typing import Literal

from mcp.server.mcpserver import MCPServer

from app import tools

mcp = MCPServer("career-assistant")


@mcp.tool()
def search_vacancies(query: str, limit: int = 5) -> list[dict]:
    """Найти вакансии по смыслу запроса, например «бэкенд с нейросетями» или «Go в финтехе»."""
    return tools.search_vacancies(query, limit)


@mcp.tool()
def filter_vacancies(
    min_salary: int | None = None,
    currency: Literal["RUB", "USD", "EUR"] | None = None,
    format: Literal["удалённо", "гибрид", "офис"] | None = None,
    keyword: str | None = None,
) -> list[dict]:
    """Отфильтровать вакансии по точным условиям: минимальная зарплата, валюта, формат работы, слово в тексте.
    Возвращает ВСЕ подходящие — используй, когда нужно посчитать вакансии или нужны точные условия."""
    return tools.filter_vacancies(min_salary, currency, format, keyword)


@mcp.tool()
def get_vacancy(vacancy_id: int) -> str:
    """Вернуть полный текст вакансии по id."""
    return tools.get_vacancy(vacancy_id)


@mcp.tool()
def search_notes(query: str) -> list[dict]:
    """Найти в заметках с прошлых собеседований, что спрашивали в компаниях."""
    return tools.search_notes(query)


@mcp.tool()
def list_applications() -> list[dict]:
    """Показать все отклики из трекера."""
    return tools.list_applications()


if __name__ == "__main__":
    mcp.run()
