"""MCP-сервер «vacancies»: база вакансій Djinni лише на читання (ДЗ3, крок 2).

    python -m mcp_server.vacancies                     # stdio; так його запускає агент (agent/mcp_client.py)
    VACANCY_MCP_ROLE=hr python -m mcp_server.vacancies # роль задає той, хто запускає сервер, не модель

Обмеження — у коді сервера, а не в промпті агента:
- лише чотири інструменти, усі read-only (`read_only_hint`); немає довільного SQL, shell чи читання файлів;
  `match_vacancies` отримує профіль резюме аргументом (без персональних даних, agent/cv.py) і лише рахує оцінки;
- кожен аргумент валідується тут (тип, enum, діапазон, regex для id) — навіть якщо клієнт свою перевірку пропустив;
- база відкривається `mode=ro`, запити параметризовані, поля — з білого списку (agent/vacancy_db.py);
- група доступу береться з оточення процесу (`VACANCY_MCP_ROLE`), її не можна передати аргументом інструмента.
  Запис чужої групи → помилка `ACCESS_DENIED (403)`; `find_vacancies` такі записи просто не бачить.
Помилки повертаються як `is_error` з кодом на початку тексту: `NOT_FOUND (404)`, `ACCESS_DENIED (403)`.
"""
from __future__ import annotations

import os
from typing import Annotated, Literal

from pydantic import Field

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations

from agent.cv import CVProfile
from agent.match import match
from agent.vacancy_db import VACANCY_ID_RE, AccessDenied, VacancyStore, live_enabled

ROLES = {"public": ("public",), "hr": ("public", "hr")}
ROLE = os.getenv("VACANCY_MCP_ROLE", "public")
if ROLE not in ROLES:
    raise SystemExit(f"unknown VACANCY_MCP_ROLE={ROLE!r}; allowed: {sorted(ROLES)}")

store = VacancyStore(groups=ROLES[ROLE])
RO = ToolAnnotations(read_only_hint=True, destructive_hint=False, idempotent_hint=True, open_world_hint=False)

server = MCPServer(
    "vacancies", version="1.0", log_level="WARNING",
    instructions="Read-only access to a database of software-engineering vacancies: 150 from Djinni (Ukraine, 2026) "
                 "plus 44 AI roles (AI Engineer, Forward Deployed Engineer, ML Engineer) from Djinni and public company job boards. "
                 "No write operations exist. Records of other access groups return ACCESS_DENIED (403). "
                 + ("Job-board vacancies are refreshed on a schedule: verified_open_at is when a vacancy was last seen "
                    "open; closed ones are hidden from find_vacancies, and get_vacancy shows closed_at for them."
                    if live_enabled() else
                    "The data is a snapshot (see snapshot_at): a vacancy may have closed since; there is no closed status."))

Short = Annotated[str, Field(min_length=1, max_length=40)]


@server.tool(annotations=RO)
def find_vacancies(
    stack: Short | None = None,
    seniority: Literal["trainee", "junior", "middle", "senior", "lead"] | None = None,
    work_format: Literal["remote", "office", "hybrid"] | None = None,
    english_max: Literal["A1", "A2", "B1", "B2", "C1", "C2"] | None = None,
    max_experience_years: Annotated[float, Field(ge=0, le=20)] | None = None,
    city: Short | None = None,
    min_salary: Annotated[int, Field(ge=0, le=50000)] | None = None,
    keyword: Short | None = None,
    limit: Annotated[int, Field(ge=1, le=20)] = 10,
) -> dict:
    """Filter vacancies by structured fields, newest first. Returns {total, returned, vacancies:[summary with
    published and snapshot_at dates]}. Read-only."""
    return store.find(stack=stack, seniority=seniority, work_format=work_format, english_max=english_max,
                      max_experience_years=max_experience_years, city=city, min_salary=min_salary,
                      keyword=keyword, limit=limit)


@server.tool(annotations=RO)
def get_vacancy(vacancy_id: Annotated[str, Field(pattern=VACANCY_ID_RE)]) -> dict:
    """Full card of one vacancy by id (fields + text up to 2500 chars). Read-only."""
    try:
        row = store.get(vacancy_id)
    except AccessDenied as e:
        raise ToolError(f"ACCESS_DENIED (403): {e}; role '{ROLE}' may not read it")
    if row is None:
        raise ToolError(f"NOT_FOUND (404): vacancy {vacancy_id} does not exist")
    return row


@server.tool(annotations=RO)
def match_vacancies(
    profile: dict,
    stack: Short | None = None,
    work_format: Literal["remote", "office", "hybrid"] | None = None,
    limit: Annotated[int, Field(ge=1, le=10)] = 5,
    vacancy_id: Annotated[str, Field(pattern=VACANCY_ID_RE)] | None = None,
) -> dict:
    """Score all open vacancies against a CV profile (skills, experience_years, seniority, english, roles,
    work_format) and return the best `limit` with the score breakdown, matched and missing skills. With
    `vacancy_id` — that one vacancy and its `rank` among all open ones. Read-only."""
    try:
        p = CVProfile.model_validate(profile)
    except ValueError as e:
        raise ToolError(f"INVALID_ARGUMENTS: profile — {str(e)[:300]}")
    try:
        return match(store, p, stack=stack, work_format=work_format, limit=limit, vacancy_id=vacancy_id)
    except AccessDenied as e:
        raise ToolError(f"ACCESS_DENIED (403): {e}; role '{ROLE}' may not read it")
    except LookupError as e:
        raise ToolError(f"NOT_FOUND (404): {e}")


@server.tool(annotations=RO)
def vacancy_exists(vacancy_id: Annotated[str, Field(pattern=VACANCY_ID_RE)]) -> dict:
    """True if the vacancy exists AND is visible to this role (used before sending a digest). Read-only."""
    try:
        return {"exists": store.get(vacancy_id, max_chars=0) is not None}
    except AccessDenied:
        return {"exists": False}


if __name__ == "__main__":
    server.run("stdio")
