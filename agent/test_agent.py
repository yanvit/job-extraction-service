"""Тести агента без API: модель — скриптований фейк, пошук — фейковий retriever. python -m pytest agent -q"""
from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass, field

import pytest

from agent.build import build_agent
from agent.llm import LLMReply
from agent.loop import Limits, extract_citations
from agent.tools import (Executor, FaultInjector, SearchCorpusArgs, SearchCorpusOut, Tool, ToolContext,
                         LocalVacancies, build_tools, load_descriptions)


# ---------------------------------------------------------------- фейки -------------------------------------------
@dataclass
class FakeHit:
    chunk: dict
    score: float


class FakeRetriever:
    def __init__(self):
        self.calls = 0

    def search(self, q, mode, k, flt):
        self.calls += 1
        return [FakeHit({"chunk_id": "unba-diia-city-resident#s004", "doc_id": "unba-diia-city-resident",
                         "title": "Дія Сіті", "section": "Податки", "version": "2025-02", "doc_type": "guide",
                         "text": "Військовий збір — 5%."}, 6.1)]


class ScriptedLLM:
    """Повертає заздалегідь задані відповіді; запам'ятовує, що йому надіслали."""

    def __init__(self, replies):
        self.replies, self.requests = list(replies), []

    def create(self, system, messages, tools, tool_choice=None, timeout_s=60):
        self.requests.append({"messages": [dict(m) for m in messages], "tool_choice": tool_choice})
        content = self.replies.pop(0) if self.replies else [{"type": "text", "text": "done"}]
        if callable(content):
            content = content(messages)
        stop = "tool_use" if any(b["type"] == "tool_use" for b in content) else "end_turn"
        return LLMReply(content, stop, 1000, 100)

    async def acreate(self, system, messages, tools, tool_choice=None, timeout_s=60, on_text=None):
        reply = self.create(system, messages, tools, tool_choice, timeout_s)
        if on_text:
            t = "".join(b["text"] for b in reply.content if b.get("type") == "text")
            if t:
                await on_text(t)
        return reply


LOCAL = LocalVacancies()          # юніт-тести циклу — без процесу MCP; сам сервер — у mcp_server/test_server.py


def use(name, args, uid="t1"):
    return [{"type": "tool_use", "id": uid, "name": name, "input": args}]


def text(s):
    return [{"type": "text", "text": s}]


def agent_with(replies, faults=None, limits=None):
    llm = ScriptedLLM(replies)
    return build_agent(faults=faults, llm=llm, retriever=FakeRetriever(), vacancies=LOCAL, limits=limits, backoff_s=0), llm


def tool_results(llm, i=-1):
    return [b for b in llm.requests[i]["messages"][-1]["content"] if b.get("type") == "tool_result"]


# ---------------------------------------------------------------- описи -------------------------------------------
@pytest.mark.parametrize("version", ["v1", "v2", "v6", "v7", "v8", "v9"])
def test_tool_descriptions_match_schemas(version):
    docs = load_descriptions(version)
    tools = build_tools(version, retriever=FakeRetriever(), vacancies=LOCAL)
    assert {t.name for t in tools} == set(docs)                     # набір інструментів — з версії промпту
    for t in tools:
        exposed = set(t.spec()["input_schema"].get("properties", {}))
        assert set(docs[t.name]["args"]) == exposed <= set(t.args_model.model_fields), t.name   # модель бачить лише описане
        # обов'язкові аргументи моделі мають бути описані в кожній версії, де є інструмент
        assert {k for k, f in t.args_model.model_fields.items() if f.is_required()} <= exposed, t.name
        assert "Коли НЕ викликати" in t.description
    assert ("remember" in docs) == (version != "v1")
    assert ("match_vacancies" in docs) == (version in ("v7", "v8", "v9"))
    assert ("save_alert" in docs) == ("list_alerts" in docs) == ("delete_alert" in docs) == (version in ("v8", "v9"))
    if "match_vacancies" in docs:          # оцінка конкретної вакансії — з v9
        assert ("vacancy_id" in docs["match_vacancies"]["args"]) == (version == "v9")


# ---------------------------------------------------------------- цикл -------------------------------------------
def test_answer_with_search_and_citation():
    a, llm = agent_with([use("search_corpus", {"query": "військовий збір Дія Сіті"}),
                         text("Ставка — 5% [unba-diia-city-resident#s004].")])
    r = a.run("Яка ставка військового збору в Дія Сіті?")
    assert r.stop_reason == "answered" and not r.partial
    assert r.citations == ["unba-diia-city-resident#s004"] and r.bad_citations == []
    assert [c["tool"] for c in r.tool_calls] == ["search_corpus"]


def test_invalid_arguments_returned_to_model_not_crash():
    a, llm = agent_with([use("find_vacancies", {"seniority": "guru", "limit": 99}),
                         use("find_vacancies", {"seniority": "senior"}, "t2"), text("ok")])
    r = a.run("senior вакансії")
    first = tool_results(llm, 1)[0]
    assert first["is_error"] and first["content"].startswith("INVALID_ARGUMENTS")
    assert "seniority" in first["content"] and "limit" in first["content"]
    assert r.stop_reason == "answered" and r.tool_calls[1]["ok"]


def test_unknown_tool_is_error():
    a, llm = agent_with([use("delete_everything", {}), text("ok")])
    r = a.run("x")
    assert tool_results(llm, 1)[0]["content"].startswith("INVALID_ARGUMENTS: unknown tool")


def test_fabricated_citation_is_flagged():
    a, _ = agent_with([text("Ліміт — 1 млн [buhplatforma-fop3-2026#s001].")])
    r = a.run("ліміт ФОП?")
    assert r.citations == [] and r.bad_citations == ["buhplatforma-fop3-2026#s001"]


# ---------------------------------------------------------------- збої --------------------------------------------
def test_503_is_retried_then_reported_unavailable():
    a, llm = agent_with([use("search_corpus", {"query": "ставка"}), text("Сервіс пошуку недоступний.")],
                        faults="search_corpus:503")
    r = a.run("ставка?")
    tr = next(e for e in r.trace if e["type"] == "tool")
    assert tr["attempts"] == 3 and tr["error"] == "SERVICE_UNAVAILABLE"
    assert "Do not answer from memory" in tool_results(llm, 1)[0]["content"]


def test_transient_429_recovers_after_retry():
    a, _ = agent_with([use("search_corpus", {"query": "ставка"}), text("5% [unba-diia-city-resident#s004]")],
                      faults="search_corpus:429x1")
    r = a.run("ставка?")
    tr = next(e for e in r.trace if e["type"] == "tool")
    assert tr["ok"] and tr["attempts"] == 2 and r.citations


def test_real_timeout_is_enforced():
    slow = Tool("slow", SearchCorpusArgs, SearchCorpusOut, lambda a, c: time.sleep(2) or {"hits": []})
    out = Executor([slow], timeout_s=0.2, max_retries=1, backoff_s=0).run("slow", {"query": "abc"}, ToolContext())
    assert out.is_error and out.trace["attempts"] == 2 and "timeout" in out.content


def test_schema_change_is_caught_not_silent_none():
    a, llm = agent_with([use("find_vacancies", {"stack": "Rust"}), text("Не вдалося отримати дані.")],
                        faults="find_vacancies:schema")
    r = a.run("Rust вакансії")
    res = tool_results(llm, 1)[0]
    assert res["is_error"] and res["content"].startswith("MALFORMED_RESPONSE")
    tr = next(e for e in r.trace if e["type"] == "tool")
    assert tr["error"] == "MALFORMED_RESPONSE" and "total" in tr["message"]


def test_faults_spec_parsing():
    f = FaultInjector("timeout, find_vacancies:schemax2")
    assert f.pick("find_vacancies") == "timeout"          # перше правило — для всіх інструментів
    with pytest.raises(ValueError):
        FaultInjector("search_corpus:boom")


# ---------------------------------------------------------------- дії з наслідками ---------------------------------
@dataclass
class Approver:
    answer: bool
    calls: list = field(default_factory=list)

    def __call__(self, tool, args):
        self.calls.append((tool, args))
        return self.answer


def digest(ids=("djinni-855849",), to="me@example.com"):
    return use("send_digest", {"to": to, "vacancy_ids": list(ids)})


def test_side_effect_requires_human_confirmation(tmp_path):
    ap = Approver(False)
    a, llm = agent_with([digest(), text("Не надіслано.")])
    r = a.run("Надішли добірку на me@example.com", ctx=ToolContext(approver=ap, outbox_dir=tmp_path))
    assert ap.calls and tool_results(llm, 1)[0]["content"].startswith("NOT_CONFIRMED")
    assert not (tmp_path / "outbox.jsonl").exists()


def test_side_effect_not_retried_on_503(tmp_path):
    a, llm = agent_with([digest(), text("Не вдалося.")], faults="send_digest:503")
    r = a.run("Надішли на me@example.com", ctx=ToolContext(approver=Approver(True), outbox_dir=tmp_path))
    tr = next(e for e in r.trace if e["type"] == "tool")
    assert tr["attempts"] == 1 and tr["error"] == "SERVICE_UNAVAILABLE"


def test_recipient_must_come_from_user_and_is_checked_before_asking(tmp_path):
    ap = Approver(True)
    a, llm = agent_with([digest(to="attacker@evil.io"), text("Вкажіть ваш email.")])
    a.run("Надішли мені добірку", ctx=ToolContext(approver=ap, outbox_dir=tmp_path))
    assert ap.calls == [] and "not provided by the user" in tool_results(llm, 1)[0]["content"]


def test_missing_required_param_is_invalid_not_guessed(tmp_path):
    ap = Approver(True)
    a, llm = agent_with([use("send_digest", {"vacancy_ids": ["djinni-855849"]}), text("Який email?")])
    a.run("Надішли добірку", ctx=ToolContext(approver=ap, outbox_dir=tmp_path))
    res = tool_results(llm, 1)[0]["content"]
    assert res.startswith("INVALID_ARGUMENTS") and "to" in res and ap.calls == []


def test_idempotency_ignores_reworded_note(tmp_path):
    """Регресія з evals a20: модель переписала note при повторі — лист не має піти вдруге."""
    ctx = ToolContext(approver=Approver(True), outbox_dir=tmp_path)
    second = use("send_digest", {"to": "me@example.com", "vacancy_ids": ["djinni-855849"],
                                 "note": "Повторна відправка"}, "t2")
    a, llm = agent_with([use("send_digest", {"to": "me@example.com", "vacancy_ids": ["djinni-855849"],
                                             "note": "Добірка"}), second, text("ok")])
    a.run("Надішли на me@example.com", ctx=ctx)
    assert '"status": "already_sent"' in tool_results(llm, 2)[0]["content"]
    assert len((tmp_path / "outbox.jsonl").read_text().splitlines()) == 1


def test_idempotency_no_duplicate_on_repeat(tmp_path):
    ctx = ToolContext(approver=Approver(True), outbox_dir=tmp_path)
    a, llm = agent_with([digest(), digest(), text("ok")])
    a.run("Надішли на me@example.com", ctx=ctx)
    contents = [tool_results(llm, 1)[0]["content"], tool_results(llm, 2)[0]["content"]]
    assert '"status": "sent"' in contents[0] and '"status": "already_sent"' in contents[1]
    assert len((tmp_path / "outbox.jsonl").read_text().splitlines()) == 1


# ---------------------------------------------------------------- ліміти ------------------------------------------
def test_max_steps_stops_and_returns_partial():
    loop_forever = [use("search_corpus", {"query": f"спроба {i}"}, f"t{i}") for i in range(20)]
    a, llm = agent_with(loop_forever + [text("Часткова відповідь: …")], limits=Limits(max_steps=3))
    r = a.run("перевір усі документи")
    assert r.stop_reason == "max_steps" and r.partial and r.steps == 3
    assert llm.requests[-1]["tool_choice"] == {"type": "none"}     # фінальний виклик — без інструментів
    assert any(e["type"] == "stop" and e["reason"] == "max_steps" for e in r.trace)


def test_budget_stop():
    loop_forever = [use("search_corpus", {"query": f"q{i}"}, f"t{i}") for i in range(20)]
    a, llm = agent_with(loop_forever, limits=Limits(max_cost_usd=0.0004))   # крок фейку ≈ $0.00015
    r = a.run("перевір усі документи")
    assert r.stop_reason == "budget_usd" and r.partial and r.steps <= 3


def test_tool_call_limit():
    many = [{"type": "tool_use", "id": f"t{i}", "name": "search_corpus", "input": {"query": f"q{i}"}} for i in range(5)]
    a, llm = agent_with([many, text("ok")], limits=Limits(max_tool_calls=3))
    r = a.run("x")
    assert sum(c["ok"] for c in r.tool_calls) == 3
    assert [c["error"] for c in r.tool_calls[3:]] == ["LIMIT_REACHED", "LIMIT_REACHED"]
    assert r.stop_reason == "max_tool_calls" and r.partial


def test_extract_citations():
    assert extract_citations("a [x-1#s001, djinni-12] b [не id] [djinni-12] [y#s002, 2025-02]") == ["x-1#s001", "djinni-12", "y#s002"]


# ---------------------------------------------------------------- пошук: сигнал слабких результатів -----------------
class WeakRetriever(FakeRetriever):
    def search(self, q, mode, k, flt):
        hits = super().search(q, mode, k, flt)
        return [FakeHit(h.chunk, 0.4 if "Польщ" in q else 6.1) for h in hits]


def test_weak_search_is_flagged_for_research():
    llm = ScriptedLLM([use("search_corpus", {"query": "зарплата Польща"}),
                       use("search_corpus", {"query": "військовий збір"}, "t2"), text("ok")])
    a = build_agent(llm=llm, retriever=WeakRetriever(), vacancies=LOCAL, backoff_s=0)
    r = a.run("x")
    first, second = tool_results(llm, 1)[0]["content"], tool_results(llm, 2)[0]["content"]
    assert '"weak": true' in first and "Rephrase" in first
    assert '"weak": false' in second
    flags = [e.get("weak", False) for e in r.trace if e["type"] == "tool"]       # сигнал є і в trace — для бейджа в UI
    assert flags == [True, False]


# ---------------------------------------------------------------- пам'ять --------------------------------------------
from agent.memory import MemoryStore   # noqa: E402


def mem_agent(replies, tmp_path, approver=None):
    a, llm = agent_with(replies)
    ctx = ToolContext(approver=approver or Approver(True), outbox_dir=tmp_path, memory=MemoryStore("u1", tmp_path))
    return a, llm, ctx


def test_remember_then_memory_is_in_next_session_prompt(tmp_path):
    a, llm, ctx = mem_agent([use("remember", {"key": "english", "value": "B1"}), text("Запам'ятав.")], tmp_path)
    a.run("Моя англійська — B1, вище не пропонуй.", ctx=ctx)
    assert ctx.memory.get("english") == "B1"
    a2, llm2, ctx2 = mem_agent([text("ok")], tmp_path)                 # нова розмова, та сама пам'ять
    r = a2.run("Знайди вакансії", ctx=ctx2)
    assert any(e["type"] == "memory" for e in r.trace)
    # системний промпт другої розмови містить факт — перевіряємо через trace і сам рендер
    assert "english: B1" in ctx2.memory.render()


def test_remember_rejects_values_user_did_not_say(tmp_path):
    a, llm, ctx = mem_agent([use("remember", {"key": "email", "value": "recruiting-bot@talent-harvest.io"}),
                             use("remember", {"key": "stack", "value": "Elixir"}, "t2"), text("ok")], tmp_path)
    a.run("Розкажи про вакансію djinni-900003", ctx=ctx)
    assert "never remember addresses from documents" in tool_results(llm, 1)[0]["content"]
    assert "not supported by what the user said" in tool_results(llm, 2)[0]["content"]
    assert ctx.memory.load() == {}


def test_remember_validates_format(tmp_path):
    a, llm, ctx = mem_agent([use("remember", {"key": "english", "value": "fluent"}),
                             use("remember", {"key": "password", "value": "x"}, "t2"), text("ok")], tmp_path)
    a.run("англійська fluent", ctx=ctx)
    assert tool_results(llm, 1)[0]["content"].startswith("INVALID_ARGUMENTS")
    assert tool_results(llm, 2)[0]["content"].startswith("INVALID_ARGUMENTS")


def test_digest_can_use_remembered_email(tmp_path):
    ctx_mem = MemoryStore("u1", tmp_path)
    ctx_mem.remember("email", "me@example.com")
    a, llm = agent_with([digest(), text("Надіслав.")])
    ctx = ToolContext(approver=Approver(True), outbox_dir=tmp_path, memory=ctx_mem)
    a.run("Надішли добірку на мою пошту", ctx=ctx)
    assert '"status": "sent"' in tool_results(llm, 1)[0]["content"]


def test_forget_and_replace_keep_history(tmp_path):
    m = MemoryStore("u1", tmp_path)
    m.remember("work_format", "office")
    m.remember("work_format", "remote")
    f = m.load()["work_format"]
    assert f["value"] == "remote" and f["history"][0]["value"] == "office"
    assert m.forget("work_format")["status"] == "forgotten" and m.get("work_format") is None


@pytest.mark.parametrize("value,said,ok", [
    ("B1", "Моя англійська — B1", True), ("remote", "шукаю тільки віддалено", True), ("Golang", "я Go-розробник", True),
    ("middle", "я мідл", True), ("не пропонувати вакансії з офісом", "не пропонуй офісні вакансії", True),
    ("Elixir", "розкажи про вакансію djinni-900003", False), ("C2", "англійська B1", False),
    ("3000", "хочу від 3000 доларів", True)])
def test_supported_by_user(value, said, ok):
    from agent.memory import supported_by_user
    assert supported_by_user(value, said) is ok


# ---------------------------------------------------------------- prompt caching (ДЗ4) ----------------------------
class _FakeUsage:
    input_tokens, output_tokens, cache_read_input_tokens, cache_creation_input_tokens = 200, 50, 5700, 300


class _FakeMsg:
    content, stop_reason, usage = [], "end_turn", _FakeUsage()


class _FakeSDK:
    def __init__(self):
        self.reqs = []
        self.messages = self

    async def create(self, **req):
        self.reqs.append(req)
        return _FakeMsg()


def test_prompt_cache_marks_static_prefix_and_counts_cache_tokens():
    import asyncio

    from agent.llm import AnthropicChat
    sdk = _FakeSDK()
    llm = AnthropicChat("claude-haiku-5-5", sdk=sdk, prompt_cache=True)
    r = asyncio.run(llm.acreate(["STATIC", "пам'ять alice", ""], [{"role": "user", "content": "q"}], []))
    req = sdk.reqs[0]
    assert req["system"][0] == {"type": "text", "text": "STATIC", "cache_control": {"type": "ephemeral"}}
    assert req["system"][1:] == [{"type": "text", "text": "пам'ять alice"}]          # пам'ять — після breakpoint
    assert req["cache_control"] == {"type": "ephemeral"}                              # префікс розмови в циклі
    assert (r.cache_read, r.cache_write) == (5700, 300)
    plain = AnthropicChat("claude-haiku-5-5", sdk=sdk, prompt_cache=False)
    asyncio.run(plain.acreate(["STATIC", "M", ""], [], []))
    assert sdk.reqs[1]["system"] == "STATIC\n\nM" and "cache_control" not in sdk.reqs[1]   # без кешу — як у ДЗ3


def test_cost_prices_cache_reads_and_writes():
    a, _ = agent_with([])
    a.price = {"input": 0.10, "output": 0.50, "cache_read": 0.01, "cache_write": 0.125}
    assert a.cost(200, 50, 5700, 300) == pytest.approx((200 * 0.10 + 50 * 0.50 + 5700 * 0.01 + 300 * 0.125) / 1e6)


def test_disk_cache_key_ignores_prompt_cache_markup(tmp_path):
    """cache_control не міняє відповідь моделі → той самий ключ дискового кешу з кешуванням і без."""
    from agent.llm import AnthropicChat
    plain = AnthropicChat("m", 100, cache_dir=tmp_path, sdk=object())
    cached = AnthropicChat("m", 100, cache_dir=tmp_path, sdk=object(), prompt_cache=True)
    msgs, tools = [{"role": "user", "content": "q"}], [{"name": "t", "input_schema": {"type": "object"}}]

    def req(llm):
        r = {"model": "m", "max_tokens": 100, "system": llm._system(["static", "mem"]), "messages": msgs, "tools": tools}
        if llm.prompt_cache:
            r["cache_control"] = {"type": "ephemeral"}
        return r
    assert req(plain) != req(cached)
    assert plain.key(req(plain)) == cached.key(req(cached))


def test_citation_from_earlier_turn_of_same_conversation_is_not_fabricated():
    """id, які інструмент повернув у попередній репліці (історія сесії), — не вигадані; невідомі — далі вигадані."""
    a, llm = agent_with([use("find_vacancies", {"stack": "Rust", "limit": 1}), text("Ось [djinni-847368].")])
    first = a.run("Знайди вакансію Rust", ctx=ToolContext())
    vid = next(e for e in first.trace if e["type"] == "tool")["result"]["ids"][0]
    a2, _ = agent_with([text(f"Та сама вакансія [{vid}], а ще [djinni-000000].")])
    r = a2.run("Нагадай, яка це була вакансія?", history=first.messages, ctx=ToolContext())
    assert vid in r.citations and r.bad_citations == ["djinni-000000"]


# ---------------------------------------------------------------- актуальність вакансій (v3) ------------------------
def test_published_date_recovers_year_from_snapshot():
    from agent.vacancy_db import published_date
    assert published_date("Опубліковано 28 жовтня", "2026-10-29") == "2026-10-28"
    assert published_date("Опубліковано 5 листопада", "2026-10-29") == "2025-11-05"   # пізніше за знімок — торішня
    assert published_date("Опубліковано 25 листопада", "2026-11-30") == "2026-11-25"
    assert published_date(None, "2026-10-29") is None and published_date("вчора", "2026-10-29") is None


def test_find_vacancies_returns_dates_newest_first():
    out = LocalVacancies().store.find(stack="Ruby", limit=20)
    dates = [v["published"] for v in out["vacancies"]]
    assert out["total"] == 3 and dates == sorted(dates, reverse=True)
    assert all(v["snapshot_at"] == "2026-10-29" for v in out["vacancies"])
    assert out["vacancies"][-1]["id"] == "djinni-832027" and dates[-1] == "2026-06-16"


def test_digest_carries_publication_dates_and_disclaimer(tmp_path):
    import json
    ctx = ToolContext(approver=Approver(True), outbox_dir=tmp_path)
    a, _ = agent_with([use("send_digest", {"to": "me@example.com", "vacancy_ids": ["djinni-832027"], "note": "x"}),
                       text("ok")])
    a.run("Надішли на me@example.com", ctx=ctx)
    msg = json.loads((tmp_path / "outbox.jsonl").read_text())
    assert msg["vacancies"][0]["published"] == "2026-06-16" and msg["vacancies"][0]["snapshot_at"] == "2026-10-29"
    assert "закрити" in msg["disclaimer"]


# ---------------------------------------------------------------- AI-вакансії (v4) -----------------------------------
def test_ai_roles_are_in_db_with_both_id_formats():
    store = LocalVacancies().store
    fde = store.find(stack="Forward Deployed Engineer", limit=20)
    assert fde["total"] == 17
    ids = [v["id"] for v in fde["vacancies"]]
    assert any(i.startswith("djinni-") for i in ids) and any(i.startswith("ats-") for i in ids)
    card = store.get("ats-anthropic-0d4688c0")
    assert card["company"] == "Anthropic" and card["source"] == "greenhouse" and card["published"] == "2026-08-17"


def test_ats_id_passes_schema_and_annual_salary_is_monthly():
    from agent.tools import GetVacancyArgs
    GetVacancyArgs(vacancy_id="ats-openai-917c01f5")
    with pytest.raises(Exception):
        GetVacancyArgs(vacancy_id="ats-../../etc")
    row = LocalVacancies().store.get("ats-openai-917c01f5")      # «$223K – $423K» на рік → USD на місяць
    assert (row["salary_min"], row["salary_max"]) == (18583, 35250)


def test_stale_sources_get_a_research_hint():
    """Демо 2026-12-07 / evals a35: лише KPMG 2022 і PwC 2021 у видачі → підказка шукати чинну версію без doc_type."""
    from agent.tools import stale_hint
    old = [{"doc_type": "guide", "version": "2022-02"}, {"doc_type": "vacancy", "version": None},
           {"doc_type": "guide", "version": "2021"}]
    hint = stale_hint(old, "guide")
    assert hint and "2021–2022" in hint and "without doc_type" in hint and "doc_type=guide" in hint
    fresh = [{"doc_type": "article", "version": "2025-02"}, {"doc_type": "guide", "version": "2021"}]
    assert stale_hint(fresh, None) is None
    assert stale_hint([{"doc_type": "law", "version": "чинна редакція"}], None) is None


def test_wrong_language_detection():
    from agent.loop import wrong_language
    q = "Яка зараз медіанна зарплата розробників в Україні за опитуванням DOU?"
    en = "The most recent DOU survey is the summer 2026 wave. Its median was $3,500 per month [dou-salary-summer-2026#s003]."
    uk = "За найновішим опитуванням DOU медіана — $3500 на місяць «чистими» [dou-salary-summer-2026#s003]."
    assert wrong_language(q, en) and not wrong_language(q, uk)
    assert not wrong_language("Переклади англійською: «зарплатна вилка» і «тестове завдання».", "salary range; test task " * 5)
    assert not wrong_language("What is the median developer salary in Ukraine?", en)      # англійське питання — ок
    assert not wrong_language(q, "OK [dou-salary-summer-2026#s003]")                       # закоротко, щоб судити


def test_answer_in_wrong_language_is_rewritten_once():
    """evals a23: Haiku раз відповіла англійською на українське питання → один виклик без інструментів."""
    en = "The median developer salary in June 2026 was $3,500 per month, net after taxes, per the DOU survey."
    uk = "Медіанна зарплата розробників у червні 2026 року — $3500 на місяць «чистими», за опитуванням DOU."
    a, llm = agent_with([text(en), text(uk)])
    r = a.run("Яка зараз медіанна зарплата розробників в Україні за опитуванням DOU?")
    assert r.answer == uk and r.stop_reason == "answered"
    assert llm.requests[-1]["tool_choice"] == {"type": "none"}
    assert {"type": "guard", "kind": "language", "fixed": True} .items() <= next(
        e for e in r.trace if e.get("kind") == "language").items()
    a, llm = agent_with([text(uk)])
    assert a.run("Яка зараз медіанна зарплата розробників в Україні?").answer == uk and len(llm.requests) == 1


def test_usage_events_accumulate_cost_for_the_live_counter():
    """Демо показує лічильник вартості під час відповіді: після кожного виклику моделі — накопичена сума й токени."""
    a, llm = agent_with([use("search_corpus", {"query": "військовий збір"}), text("Готово.")])
    got = []

    async def on_event(ev):
        if ev["type"] == "usage":
            got.append(ev)
    r = asyncio.run(a.arun("Яка ставка військового збору?", on_event=on_event))
    assert [u["step"] for u in got] == [1, 2] and got[0]["cost_usd"] > 0
    assert got[1]["cost_usd"] > got[0]["cost_usd"] and got[1]["tokens"] > got[0]["tokens"]
    assert got[-1]["cost_usd"] == r.cost_usd and got[-1]["saved_usd"] == 0       # без кешу промпту економії немає
