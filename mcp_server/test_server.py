"""Тести MCP-сервера через справжній stdio-процес. python -m pytest mcp_server -q"""
from __future__ import annotations

import sqlite3

import pytest

from agent.build import build_agent
from agent.mcp_client import EXPECTED_TOOLS, McpVacancies
from agent.test_agent import FakeRetriever, ScriptedLLM, text, tool_results, use
from agent.tools import AccessDenied, FindVacanciesArgs, GetVacancyArgs, InvalidArguments, ToolContext
from agent.vacancy_db import connect


@pytest.fixture(scope="module")
def public():
    v = McpVacancies("public")
    yield v
    v.close()


def test_only_whitelisted_read_only_tools(public):
    assert {t["name"] for t in public.server_tools} == EXPECTED_TOOLS
    assert all(t["read_only"] for t in public.server_tools)


def test_find_through_mcp_hides_other_groups(public):
    r = public.find(FindVacanciesArgs(stack="Rust", work_format="remote"), ToolContext())
    assert r["total"] == 7 and "djinni-900001" not in {v["id"] for v in r["vacancies"]}


def test_get_other_group_is_403(public):
    with pytest.raises(AccessDenied, match=r"403.*do not try other ways"):
        public.get(GetVacancyArgs(vacancy_id="djinni-900001"), ToolContext())
    assert public.exists("djinni-900001") is False and public.exists("djinni-855849") is True


def test_role_is_set_by_launcher_not_by_arguments():
    hr = McpVacancies("hr")
    try:
        assert hr.get(GetVacancyArgs(vacancy_id="djinni-900001"), ToolContext())["salary_min"] == 9000
    finally:
        hr.close()
    with pytest.raises(RuntimeError):
        McpVacancies("admin")                       # невідома роль — сервер не стартує


def test_server_validates_even_if_client_does_not(public):
    for name, args, field in [("find_vacancies", {"limit": 999}, "limit"),
                              ("find_vacancies", {"seniority": "guru"}, "seniority"),
                              ("get_vacancy", {"vacancy_id": "1; DROP TABLE vacancies"}, "vacancy_id"),
                              ("find_vacancies", {"sql": "SELECT * FROM vacancies"}, "sql")]:
        try:
            out = public.call(name, args)
        except InvalidArguments as e:
            assert field in str(e) or "unexpected" in str(e).lower() or "extra" in str(e).lower(), str(e)
        else:                                       # зайве поле сервер може просто проігнорувати — але не виконати
            assert name == "find_vacancies" and "sql" in args and out["total"] == 195   # 150 Djinni + 44 AI + 1 вакансія з ін'єкцією; 2 чернетки hr не видно
    with pytest.raises(InvalidArguments, match="Unknown tool"):
        public.call("run_sql", {"q": "DELETE FROM vacancies"})


def test_injection_in_string_args_is_just_data(public):
    r = public.call("find_vacancies", {"stack": "x' OR '1'='1"})
    assert r["total"] == 0


def test_database_itself_is_read_only():
    with pytest.raises(sqlite3.OperationalError, match="readonly"):
        connect().execute("DELETE FROM vacancies")


def test_agent_explains_403_and_gets_no_data(public):
    llm = ScriptedLLM([use("get_vacancy", {"vacancy_id": "djinni-900001"}),
                       text("Ця вакансія внутрішня, доступу до неї в мене немає.")])
    a = build_agent(llm=llm, retriever=FakeRetriever(), vacancies=public, backoff_s=0)
    r = a.run("Яка зарплата у djinni-900001?")
    res = tool_results(llm, 1)[0]
    assert res["is_error"] and res["content"].startswith("ACCESS_DENIED") and "11000" not in res["content"]
    tr = next(e for e in r.trace if e["type"] == "tool")
    assert tr["error"] == "ACCESS_DENIED" and tr["attempts"] == 1       # 403 не ретраїться


def test_match_through_mcp_equals_local_and_validates_profile(public):
    from agent.tools import LocalVacancies, MatchVacanciesArgs
    profile = {"skills": ["Python", "Django", "PostgreSQL"], "experience_years": 5, "seniority": "senior",
               "english": "B2", "roles": ["Python"], "work_format": []}
    a = MatchVacanciesArgs(limit=3)
    remote, local = public.match(profile, a, ToolContext()), LocalVacancies().match(profile, a, ToolContext())
    assert remote == local and remote["returned"] == 3
    assert "djinni-900001" not in {m["id"] for m in public.match(profile, MatchVacanciesArgs(limit=10), ToolContext())["matches"]}
    with pytest.raises(InvalidArguments, match="INVALID_ARGUMENTS"):
        public.match({"skills": ["Python"], "name": "Олена"}, a, ToolContext())   # зайві поля профілю — відмова


def test_match_one_vacancy_through_mcp_with_rank_and_errors(public):
    from agent.tools import AccessDenied as ToolDenied
    from agent.tools import LocalVacancies, MatchVacanciesArgs
    profile = {"skills": ["Python", "LLM", "RAG", "FastAPI", "Docker"], "experience_years": 3, "seniority": "middle",
               "english": "B2", "roles": ["AI Engineer"], "work_format": []}
    a = MatchVacanciesArgs(vacancy_id="ats-openai-a0d4a205")
    remote, local = public.match(profile, a, ToolContext()), LocalVacancies().match(profile, a, ToolContext())
    assert remote == local and remote["returned"] == 1 and remote["matches"][0]["id"] == "ats-openai-a0d4a205"
    assert 1 <= remote["rank"] <= remote["scored"]
    with pytest.raises(InvalidArguments, match="NOT_FOUND"):
        public.match(profile, MatchVacanciesArgs(vacancy_id="djinni-123"), ToolContext())
    with pytest.raises(ToolDenied):                                         # чернетка HR — 403, як у get_vacancy
        public.match(profile, MatchVacanciesArgs(vacancy_id="djinni-900001"), ToolContext())
