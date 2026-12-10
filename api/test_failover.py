"""Failover і чесна деградація (ДЗ4, крок 5) — без мережі. python -m pytest api -q

Основна модель лежить → відповідає резервна; лежать усі → HTTP 200 з «спробуйте пізніше» і Retry-After, а не 500;
circuit breaker не дає витрачати час на модель, що щойно впала; FAULTS="llm:529" / "provider:503" — те саме в демо.
"""
from __future__ import annotations

import asyncio
import json

import pytest

from agent.build import build_agent
from agent.llm import FailoverChat, LLMError, LLMReply
from agent.test_agent import LOCAL, FakeRetriever, text, use
from agent.tools import FaultInjector
from api import obs, store
from api.test_api import KEY, SEARCH, Env

PRIMARY, BACKUP = "claude-haiku-5-5", "claude-haiku-4-5"


class Chat:
    """Фейкова модель: `script` — відповіді (content) або винятки, по черзі; далі — «done»."""

    def __init__(self, model, script=()):
        self.model, self.script, self.requests = model, list(script), []

    async def acreate(self, system, messages, tools, tool_choice=None, timeout_s=60, on_text=None):
        self.requests.append([dict(m) for m in messages])
        item = self.script.pop(0) if self.script else text("done")
        if isinstance(item, Exception):
            raise item
        stop = "tool_use" if any(b["type"] == "tool_use" for b in item) else "end_turn"
        if on_text:
            t = "".join(b["text"] for b in item if b.get("type") == "text")
            if t:
                await on_text(t)
        return LLMReply(item, stop, 1000, 100, model=self.model)


def down(code=529):
    return LLMError(f"model unavailable: {code}", status=code, retried=[code, code])


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


def run(coro):
    return asyncio.run(coro)


# ------------------------------------------------------------------ FailoverChat -----------------------------------
def test_backup_answers_when_primary_is_down():
    p, b = Chat(PRIMARY, [down()]), Chat(BACKUP, [text("ok")])
    reply = run(FailoverChat([p, b]).acreate("sys", [{"role": "user", "content": "q"}], []))
    assert reply.model == BACKUP and reply.failover == [{"model": PRIMARY, "status": 529}]
    assert reply.retried == [529, 529]                       # спроби основної — у метриках помилок провайдера


@pytest.mark.parametrize("err", [LLMError("HTTP 400: bad request", status=400),
                                 LLMError("overloaded mid-stream", status=529, streamed=True)])
def test_no_failover_on_client_errors_or_after_text_was_streamed(err):
    p, b = Chat(PRIMARY, [err]), Chat(BACKUP)
    with pytest.raises(LLMError):
        run(FailoverChat([p, b]).acreate("sys", [{"role": "user", "content": "q"}], []))
    assert b.requests == []                                  # 400 інша модель не виправить; після стріму — дубль


def test_circuit_breaker_skips_failed_model_then_probes_after_cooldown():
    clock = Clock()
    p, b = Chat(PRIMARY, [down()]), Chat(BACKUP)
    fc = FailoverChat([p, b], cooldown_s=60, clock=clock)
    msgs = [{"role": "user", "content": "q"}]
    run(fc.acreate("sys", msgs, []))
    r2 = run(fc.acreate("sys", msgs, []))
    assert len(p.requests) == 1 and r2.failover == [{"model": PRIMARY, "status": "circuit_open"}]   # не чекаємо
    clock.t += 61
    r3 = run(fc.acreate("sys", msgs, []))
    assert len(p.requests) == 2 and r3.model == PRIMARY and fc.state[PRIMARY]["fails"] == 0         # одужала


def test_all_models_down_raises_and_open_circuits_fail_fast():
    clock = Clock()
    p, b = Chat(PRIMARY, [down()]), Chat(BACKUP, [down(503)])
    fc = FailoverChat([p, b], clock=clock)
    with pytest.raises(LLMError) as e:
        run(fc.acreate("sys", [{"role": "user", "content": "q"}], []))
    assert [f["model"] for f in e.value.failover] == [PRIMARY, BACKUP]
    with pytest.raises(LLMError) as e2:                      # обидві «відкриті» — без мережі й таймаутів
        run(fc.acreate("sys", [{"role": "user", "content": "q"}], []))
    assert e2.value.status == "circuit_open" and len(p.requests) == len(b.requests) == 1


def test_request_stays_on_backup_and_backup_never_sees_primary_thinking():
    clock = Clock()
    thinking = {"type": "thinking", "thinking": "hmm", "signature": "sig-of-primary"}
    p = Chat(PRIMARY, [[thinking, *use("search_corpus", {"query": "x"})], down()])
    b = Chat(BACKUP, [use("search_corpus", {"query": "y"}, uid="t2"), text("готово")])
    fc = FailoverChat([p, b], cooldown_s=1, clock=clock)
    s = fc.session()
    msgs = [{"role": "user", "content": "q"}]
    r1 = run(s.acreate("sys", msgs, []))
    msgs += [{"role": "assistant", "content": r1.content}, {"role": "user", "content": "result"}]
    r2 = run(s.acreate("sys", msgs, []))
    assert r2.model == BACKUP
    assert "thinking" not in str(b.requests[0])              # підпис thinking належить іншій моделі
    clock.t += 10                                            # основна вже могла б «одужати»…
    msgs += [{"role": "assistant", "content": r2.content}, {"role": "user", "content": "result"}]
    assert run(s.acreate("sys", msgs, [])).model == BACKUP   # …але в межах запиту назад не перемикаємось
    assert len(p.requests) == 2


def test_fault_flags_for_demo_and_evals():
    f = FaultInjector("llm:529,search_corpus:503")
    assert f.llm_fault(primary=True) == "529" and f.llm_fault(primary=False) is None
    assert f.pick("search_corpus") == "503" and f.pick("llm") is None
    assert FaultInjector("provider:timeoutx1").llm_fault(primary=False) == "timeout"
    with pytest.raises(ValueError):
        FaultInjector("llm:schema")

    p, b = Chat(PRIMARY, [text("primary")]), Chat(BACKUP, [text("backup")])
    reply = run(FailoverChat([p, b], faults=FaultInjector("llm:529")).acreate("s", [{"role": "user", "content": "q"}], []))
    assert reply.model == BACKUP and p.requests == []        # збій — до мережі й до дискового кешу


# ------------------------------------------------------------------ агент і API ------------------------------------
def env_with(tmp_path, primary, backup, faults=None, **kw):
    e = Env(tmp_path, **kw)
    fc = FailoverChat([primary, backup], faults=FaultInjector(faults) if faults else None)
    agent = build_agent(llm=fc, retriever=FakeRetriever(), vacancies=LOCAL, backoff_s=0, faults=faults)
    e.svc.agent = agent
    return e


def test_api_answers_from_backup_priced_as_backup_and_not_cached(tmp_path):
    e = env_with(tmp_path, Chat(PRIMARY, [down()]), Chat(BACKUP, list(SEARCH)))
    r = e.post("/v1/ask", {"question": "Яка ставка військового збору?"})
    assert r.status_code == 200
    body = r.json()
    assert body["degraded"] == "backup_model" and body["stop_reason"] == "answered" and "5%" in body["answer"]
    assert body["cost_usd"] == pytest.approx(2 * (1000 * 1.0 + 100 * 5.0) / 1e6)   # ціна Haiku 4.5, не 5.5
    key = store.cache_key("Яка ставка військового збору?", model=e.svc.model, prompt=e.svc.agent.prompt_version,
                          index=e.svc.index, tools=list(e.svc.agent.executor.tools))
    assert e.run(store.cache_get(e.redis, key)) is None
    trace = e.get(f"/v1/traces/{body['trace_id']}").json()
    assert any(ev["type"] == "failover" and ev["to"] == BACKUP for ev in trace["events"])


def test_api_all_models_down_is_honest_200_with_retry_after_not_500(tmp_path):
    e = env_with(tmp_path, Chat(PRIMARY, [down()]), Chat(BACKUP, [down(503)]))
    r = e.post("/v1/ask", {"question": "Яка ставка військового збору?"})
    assert r.status_code == 200 and r.headers["Retry-After"] == "60"
    body = r.json()
    assert body["degraded"] == "provider_unavailable" and body["stop_reason"] == "llm_error" and body["partial"]
    assert "недоступна" in body["answer"] and "Спробуйте" in body["answer"] and body["citations"] == []


def test_stream_tells_user_when_all_models_are_down(tmp_path):
    e = env_with(tmp_path, Chat(PRIMARY, [down()]), Chat(BACKUP, [down()]))
    with e.client.stream("POST", "/v1/ask/stream", json={"question": "Що таке Дія Сіті?"},
                         headers={"X-API-Key": KEY}) as r:
        events = [(blk.split("\n")[0][7:], json.loads(blk.split("\n")[1][6:]))
                  for blk in "".join(r.iter_text()).strip().split("\n\n")]
    said = "".join(d["delta"] for kind, d in events if kind == "text")
    assert "недоступна" in said and "Спробуйте" in said
    assert events[-1][0] == "done" and events[-1][1]["result"]["degraded"] == "provider_unavailable"


def test_cached_answers_survive_provider_outage(tmp_path):
    e = env_with(tmp_path, Chat(PRIMARY, list(SEARCH) + [down()]), Chat(BACKUP, [down()]))
    q = {"question": "Яка ставка військового збору?"}
    assert e.post("/v1/ask", q).json()["degraded"] is None
    again = e.post("/v1/ask", q).json()                      # провайдер уже лежить, але відповідь є в кеші
    assert again["cached"] and "5%" in again["answer"]


def test_fault_flag_through_api_and_failover_metrics_and_alert(tmp_path):
    e = env_with(tmp_path, Chat(PRIMARY), Chat(BACKUP, [*SEARCH] * 5), faults="llm:529")
    e.settings.admins = {"alice"}
    for i in range(5):
        assert e.post("/v1/ask", {"question": f"Ставка військового збору, варіант {i}?"}).json()["degraded"] \
            == "backup_model"
    m = e.get("/metrics").json()
    assert m["errors"]["failover_rate"] == 1.0 and m["errors"]["llm_error_rate"] == 0.0
    async def send(msg):
        pass
    fired = e.run(obs.check_alerts(e.redis, e.settings, send=send))
    assert [a["alert"] for a in fired] == ["primary_model_failover"]     # тикет, а не пейдж: користувачі з відповіддю


# ------------------------------------------------------------------ кнопка failover у демо ---------------------------
def switch_env(tmp_path, primary, backup, **kw):
    """Як у проді: FailoverChat і Executor ділять один FaultInjector (agent/build.py → with_failover)."""
    e = Env(tmp_path, **kw)
    agent = build_agent(llm=FailoverChat([primary, backup]), retriever=FakeRetriever(), vacancies=LOCAL, backoff_s=0)
    agent.llm.faults = agent.executor.faults
    e.svc.agent = agent
    e.settings.admins = {"alice"}
    return e


def test_admin_switch_takes_primary_down_and_back_without_cooldown(tmp_path):
    e = switch_env(tmp_path, Chat(PRIMARY, [*SEARCH] * 3), Chat(BACKUP, [*SEARCH] * 3), demo_faults=True)
    me = e.get("/v1/me").json()
    assert me["failover_controls"] and me["failover_mode"] == "off"
    assert e.post("/v1/ask", {"question": "Ставка збору, варіант 0?"}).json()["degraded"] is None
    assert e.post("/v1/admin/failover", {"mode": "primary"}).json() == {"mode": "primary"}
    assert e.get("/v1/me").json()["failover_mode"] == "primary"
    d = e.post("/v1/ask", {"question": "Ставка збору, варіант 1?"}).json()
    assert d["degraded"] == "backup_model" and d["stop_reason"] == "answered"
    e.post("/v1/admin/failover", {"mode": "all"})
    d = e.post("/v1/ask", {"question": "Ставка збору, варіант 2?"}).json()
    assert d["degraded"] == "provider_unavailable" and d["retry_after_s"] == 60
    e.post("/v1/admin/failover", {"mode": "off"})                 # одразу, без очікування cooldown breaker'а
    assert e.post("/v1/ask", {"question": "Ставка збору, варіант 3?"}).json()["degraded"] is None


def test_switch_is_off_by_default_and_admin_only(tmp_path):
    e = switch_env(tmp_path, Chat(PRIMARY), Chat(BACKUP))                     # API_DEMO_FAULTS не задано
    assert e.post("/v1/admin/failover", {"mode": "all"}).status_code == 404
    assert e.get("/v1/me").json()["failover_controls"] is False
    e.settings.demo_faults = True
    assert e.post("/v1/admin/failover", {"mode": "bogus"}).status_code == 422
    assert e.post("/v1/admin/failover", {"mode": "all"}, key="bob-key-not-set").status_code == 401
    e.settings.admins = set()
    assert e.post("/v1/admin/failover", {"mode": "all"}).status_code == 403   # ключ є, але не адмін
    assert e.svc.agent.executor.faults.llm_mode() == "off"
