"""Агентний цикл: модель → інструменти → модель …, доки не відповість або не впреться в ліміт.

Ліміти (agent/config.yaml → limits) перевіряються в коді перед кожним кроком:
- max_steps — викликів моделі; max_tool_calls — викликів інструментів;
- max_cost_usd і max_tokens — бюджет запиту; request_timeout_s — на весь запит, tool_timeout_s — на один інструмент.
Причина зупинки (`stop_reason`) іде в результат і в trace.

Цикл асинхронний (`arun`): модель — через AsyncAnthropic, інструменти — у потоках (`Executor.arun`), тож API
обслуговує багато запитів одночасно. `run()` — синхронна обгортка для CLI й evals. `on_event` отримує події
(крок, інструмент, шматки тексту) — з них API робить SSE-стрім. Якщо зупинились на ліміті, а не на відповіді,
робимо ще один фінальний виклик без інструментів: модель підсумовує, що встигла знайти, і каже, що відповідь
часткова. Якщо й на це немає часу — віддаємо детермінований частковий результат (список знайдених джерел).

Guardrails (agent/config.yaml → guard, agent/guard.py):
- PII (телефон, ІПН, email, картка) маскується токенами в усьому, що йде до моделі й у trace; справжні значення
  повертаються лише в аргументи інструментів і у відповідь користувачу;
- питання користувача й результати інструментів перевіряються на prompt injection; щойно спрацювало —
  `ctx.tainted = True`, і Executor до кінця запиту не виконує дій з наслідками (лист), навіть з підтвердженням;
- мова відповіді (`language`): питання українською, а відповідь іншою мовою → один виклик без інструментів
  «перепиши українською, збережи факти й цитати» (evals a23: Haiku раз відповіла англійською). Перевірку цитат
  робимо вже над новою відповіддю, тож вигадати джерело на цьому кроці не вийде.
"""
from __future__ import annotations

import asyncio
import json
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Awaitable, Callable

import yaml

from .guard import GUARD_NOTE, INPUT_NOTE, PII_NOTE, Redactor, StreamUnmasker, injection_snippet, scan_injection
from .llm import LLMError, LLMReply, model_price
from .tools import Executor, ToolContext

ROOT = Path(__file__).resolve().parent.parent
CFG = yaml.safe_load((Path(__file__).parent / "config.yaml").read_text(encoding="utf-8"))
CITE_RE = re.compile(r"\[([^\[\]\n]{3,200})\]")
ID_RE = re.compile(r"^(?=[^#]*[a-z])[a-z0-9][a-z0-9\-]*(?:#s\d{3})?$")   # хоч одна літера: «2025-02» — дата, не id


@dataclass
class Limits:
    max_steps: int = 8
    max_tool_calls: int = 12
    max_cost_usd: float = 0.03
    max_tokens: int = 150_000
    request_timeout_s: float = 120.0
    llm_timeout_s: float = 60.0

    @classmethod
    def from_cfg(cls, d: dict | None = None) -> "Limits":
        d = d or CFG["limits"]
        return cls(**{k: v for k, v in d.items() if k in cls.__dataclass_fields__})


@dataclass
class Result:
    answer: str
    stop_reason: str                 # answered | max_steps | max_tool_calls | budget_usd | budget_tokens | deadline | llm_error
    partial: bool
    steps: int
    tool_calls: list[dict]           # [{tool, ok, error?}]
    cost_usd: float
    input_tokens: int
    output_tokens: int
    citations: list[str]             # id з відповіді, які справді повертали інструменти
    bad_citations: list[str]         # id з відповіді, яких інструменти не повертали
    trace: list[dict] = field(default_factory=list)
    messages: list[dict] = field(default_factory=list)
    guard: dict = field(default_factory=dict)  # {pii: {EMAIL: 1}, injection_input: [...], injection_docs: [...], tainted}


EventCallback = Callable[[dict], Awaitable[None]]


def load_system(version: str) -> str:
    return (ROOT / "prompts" / "agent" / version / "system.md").read_text(encoding="utf-8")


def seen_ids(trace: list[dict]) -> set[str]:
    out: set[str] = set()
    for ev in trace:
        if ev.get("type") == "tool" and ev.get("ok"):
            r = ev.get("result") or {}
            for i in r.get("ids", []):
                out.add(i)
                out.add(i.split("#")[0])
            if "id" in r:
                out.add(r["id"])
    return out


def history_ids(history: list[dict]) -> set[str]:
    """id з результатів інструментів у попередніх репліках тієї самої розмови (історія сесії). Без цього цитата
    на вакансію, знайдену в першій репліці, у другій вважалась би вигаданою (evals a20, ДЗ4)."""
    from .tools import _brief
    out: set[str] = set()
    for m in history:
        if m.get("role") != "user" or not isinstance(m.get("content"), list):
            continue
        for b in m["content"]:
            if b.get("type") != "tool_result" or b.get("is_error"):
                continue
            try:
                r = _brief(json.loads(b["content"]))
            except (ValueError, TypeError, KeyError):
                continue                                  # обрізаний чи не-JSON результат — не рахуємо
            out |= seen_ids([{"type": "tool", "ok": True, "result": r}])
    return out


def extract_citations(text: str) -> list[str]:
    ids = []
    for m in CITE_RE.finditer(text):
        for part in re.split(r"[,;]\s*", m.group(1)):
            part = part.strip()
            if ID_RE.match(part) and part not in ids:
                ids.append(part)
    return ids


class Agent:
    def __init__(self, llm, executor: Executor, system: str | None = None, limits: Limits | None = None,
                 model_id: str | None = None, prompt_version: str | None = None, guard: dict | None = None):
        self.llm, self.executor = llm, executor
        self.guard = {"pii": True, "injection": True, **CFG.get("guard", {}), **(guard or {})}
        self.prompt_version = prompt_version or CFG["prompt"]
        self.system = system or load_system(self.prompt_version)
        self.limits = limits or Limits.from_cfg()
        self.model_id = model_id or CFG["model"]
        self.price = model_price(self.model_id)
        self._prices = {self.model_id: self.price}

    def cost(self, tin: int, tout: int, cache_read: int = 0, cache_write: int = 0, model: str = "") -> float:
        if model and model not in self._prices:        # резервна модель має свою ціну (Haiku 4.5 — у 10× дорожча)
            self._prices[model] = model_price(model)
        p = self._prices.get(model, self.price) if model else self.price
        return (tin * p.get("input", 0) + tout * p.get("output", 0) + cache_read * p.get("cache_read", p.get("input", 0))
                + cache_write * p.get("cache_write", p.get("input", 0))) / 1e6

    def run(self, question: str, history: list[dict] | None = None, ctx: ToolContext | None = None,
            system_extra: str = "") -> Result:
        """Синхронна обгортка (CLI, evals, тести). В async-коді — лише `await arun(...)`."""
        return asyncio.run(self.arun(question, history, ctx, system_extra))

    async def arun(self, question: str, history: list[dict] | None = None, ctx: ToolContext | None = None,
                   system_extra: str = "", on_event: EventCallback | None = None,
                   trace_id: str | None = None, limits: Limits | None = None) -> Result:
        L = limits or self.limits                       # API звужує ліміти під залишок бюджету клієнта
        red = Redactor() if self.guard["pii"] else None
        M = red.mask if red else (lambda t: t)
        mask_obj = red.mask_obj if red else (lambda o: o)
        unmask_obj = red.unmask_obj if red else (lambda o: o)
        stream = StreamUnmasker(red) if red else None
        g = {"pii": {}, "injection_input": [], "injection_docs": [], "tainted": False}

        async def emit(ev: dict) -> None:
            if on_event is not None:
                await on_event(ev)

        async def on_text(chunk: str) -> None:
            chunk = stream.feed(chunk) if stream else chunk       # користувач бачить справжні значення, не токени
            if chunk:
                await emit({"type": "text", "step": step, "delta": chunk})

        llm = self.llm.session() if hasattr(self.llm, "session") else self.llm   # failover: модель — на весь запит
        ctx = ctx or ToolContext()
        ctx.user_texts.append(question)                  # справжній текст: з ним звіряють адресу листа й пам'ять
        if self.guard["injection"]:
            g["injection_input"] = scan_injection(question)
            if g["injection_input"]:
                ctx.tainted = True
                system_extra = "\n\n".join(x for x in (system_extra, INPUT_NOTE.format(
                    rules=", ".join(g["injection_input"]))) if x)
        mem = M(ctx.memory.render()) if ctx.memory is not None and "remember" in self.executor.tools else ""
        messages = mask_obj(list(history or [])) + [{"role": "user", "content": M(question)}]
        pii_explained = bool(red and red.values)        # без пояснення модель вважає <EMAIL_1> заповнювачем і питає адресу
        if pii_explained:
            system_extra = "\n\n".join(x for x in (system_extra, PII_NOTE) if x)
        system = [self.system, mem, system_extra]      # незмінна частина першою — її кешує провайдер (llm._system)
        start, deadline = time.monotonic(), time.monotonic() + L.request_timeout_s
        trace: list[dict] = [{"type": "start", "trace_id": trace_id, "question": M(question), "prompt": self.prompt_version,
                              "limits": L.__dict__, "faults": [r["kind"] if not r["tool"] else f"{r['tool']}:{r['kind']}"
                                                               for r in self.executor.faults.rules]}]
        if g["injection_input"]:
            trace.append({"type": "guard", "kind": "injection_input", "rules": g["injection_input"]})
        if mem:
            trace.append({"type": "memory", "facts": mask_obj(ctx.memory.load())})
        tin = tout = 0                                   # усі вхідні токени (з кешем і без) і вихідні
        spent_usd = saved_usd = 0.0                      # saved_usd — скільки зекономило читання з кешу промпту
        calls: list[dict] = []
        answer, stop, last_cost = "", None, 0.0
        tools = self.executor.specs()
        step = 0

        def account(reply: LLMReply, step_no: int, t0: float, kind: str = "llm") -> None:
            nonlocal tin, tout, last_cost, spent_usd, saved_usd
            tin += reply.input_tokens + reply.cache_read + reply.cache_write
            tout += reply.output_tokens
            model = getattr(reply, "model", "")
            step_cost = self.cost(reply.input_tokens, reply.output_tokens, reply.cache_read, reply.cache_write, model)
            spent_usd += step_cost
            p = self._prices.get(model, self.price) if model else self.price
            saved_usd += reply.cache_read * (p.get("input", 0) - p.get("cache_read", p.get("input", 0))) / 1e6
            # прогноз наступного кроку: той самий префікс, але вже прочитаний з кешу (запис у кеш — разова плата,
            # на першому кроці резервної моделі це ~$0.02), плюс вихід цього кроку як новий вхід
            last_cost = self.cost(reply.input_tokens + reply.output_tokens, reply.output_tokens,
                                  reply.cache_read + reply.cache_write, 0, model)
            if getattr(reply, "failover", None):
                trace.append({"type": "failover", "step": step_no, "error": "PROVIDER_FAILOVER", "failed": reply.failover,
                              "to": reply.model})
            trace.append({"type": kind, "step": step_no, "stop_reason": reply.stop_reason, "in": reply.input_tokens,
                          "out": reply.output_tokens, "cache_read": reply.cache_read, "cache_write": reply.cache_write,
                          "cost_usd": round(step_cost, 6), "cached": reply.cached,
                          "ms": round((time.monotonic() - t0) * 1000),
                          "tool_uses": [b["name"] for b in reply.content if b.get("type") == "tool_use"],
                          "text": _text(reply.content)[:400], **({"retried": reply.retried} if reply.retried else {}),
                          **({"model": reply.model} if getattr(reply, "model", "") else {})})

        while True:
            # --- ліміти перевіряються ДО виклику, з прогнозом: наступний крок коштуватиме не менше за попередній
            spent = spent_usd
            if step >= L.max_steps:
                stop = "max_steps"
            elif spent + last_cost > L.max_cost_usd:
                stop = "budget_usd"
            elif tin + tout >= L.max_tokens:
                stop = "budget_tokens"
            elif deadline - time.monotonic() < 5:
                stop = "deadline"
            if stop:
                break
            step += 1
            await emit({"type": "step", "step": step})
            t0 = time.monotonic()
            try:
                reply = await llm.acreate(system, messages, tools,
                                               timeout_s=min(L.llm_timeout_s, deadline - time.monotonic()),
                                               on_text=on_text if on_event else None)
            except LLMError as e:
                stop = "llm_error"
                trace.append({"type": "error", "step": step, "error": str(e)[:500], "status": e.status,
                              "retried": e.retried, "code": "PROVIDER_UNAVAILABLE",
                              **({"failed": e.failover} if getattr(e, "failover", None) else {})})
                break
            account(reply, step, t0)
            # лічильник вартості в UI: накопичена сума й економія від кешу — після кожного виклику моделі
            await emit({"type": "usage", "step": step, "cost_usd": round(spent_usd, 6), "tokens": tin + tout,
                        "saved_usd": round(saved_usd, 6)})
            messages.append({"role": "assistant", "content": reply.content})
            uses = [b for b in reply.content if b.get("type") == "tool_use"]
            if reply.stop_reason != "tool_use" or not uses:
                answer = _text(reply.content)
                stop = {"end_turn": "answered", "max_tokens": "max_tokens", "refusal": "refusal"}.get(
                    reply.stop_reason, reply.stop_reason or "answered")
                break
            results = []
            for b in uses:
                if len(calls) >= L.max_tool_calls:
                    content, is_err = ("LIMIT_REACHED: tool call limit for this request is used up. "
                                       "Answer with what you already have and say it is partial."), True
                    trace.append({"type": "tool", "tool": b["name"], "args": b.get("input"), "ok": False,
                                  "error": "LIMIT_REACHED"})
                else:
                    await emit({"type": "tool_start", "step": step, "tool": b["name"]})
                    # модель пише токени (<EMAIL_1>) — інструмент отримує справжні значення
                    out = await self.executor.arun(b["name"], unmask_obj(b.get("input")), ctx, deadline=deadline)
                    content, is_err = M(out.content), out.is_error
                    if red and red.values and not pii_explained:    # перше PII прийшло з результату інструмента
                        content, pii_explained = content + "\n\n" + PII_NOTE, True
                    trace.append({"type": "tool", "step": step, **mask_obj(out.trace)})
                    hits = scan_injection(out.content, document=True) if self.guard["injection"] and not is_err else []
                    if hits:                             # документ третьої особи з інструкціями для асистента
                        ctx.tainted = True
                        g["injection_docs"].append({"tool": b["name"], "rules": hits})
                        content += GUARD_NOTE.format(rules=", ".join(hits))
                        snip = injection_snippet(out.content)
                        trace.append({"type": "guard", "kind": "injection_doc", "step": step, "tool": b["name"],
                                      "rules": hits, **({"snippet": mask_obj(snip)} if snip else {})})
                await emit({"type": "tool", "step": step, "tool": b["name"], "ok": not is_err,
                            "error": trace[-1].get("error")})
                calls.append({"tool": b["name"], "ok": not is_err, "error": trace[-1].get("error")})
                results.append({"type": "tool_result", "tool_use_id": b["id"], "content": content, "is_error": is_err})
            messages.append({"role": "user", "content": results})   # на LIMIT_REACHED модель має відповісти

        if stop == "answered" and any(c["error"] == "LIMIT_REACHED" for c in calls):
            stop = "max_tool_calls"                      # відповіла, але не всі потрібні виклики встигла
        partial = stop not in ("answered",)
        if (stop == "answered" and self.guard.get("language", True) and wrong_language(question, answer)
                and spent_usd + last_cost <= L.max_cost_usd and deadline - time.monotonic() > 10):
            answer = await self._relanguage(llm, system, messages, deadline, trace, account, step, answer, L)
        if stop in ("max_steps", "budget_usd", "budget_tokens", "deadline"):
            answer = await self._finalize(llm, system, messages, stop, deadline, trace, account, step,
                                          on_text if on_event else None)
        elif stop == "llm_error":
            answer = self._unavailable(trace)
        if stream:
            tail = stream.flush()
            if tail:
                await emit({"type": "text", "step": step, "delta": tail})
        if stop == "llm_error":                          # у стрімі клієнт теж має побачити пояснення, а не тишу
            await emit({"type": "text", "step": step, "delta": answer})
        g.update(pii=red.found if red else {}, tainted=bool(getattr(ctx, "tainted", False)))
        if g["pii"] or g["tainted"]:
            trace.append({"type": "guard", "kind": "summary", **g})
        answer = red.unmask(answer) if red else answer
        trace.append({"type": "stop", "reason": stop, "steps": step, "tool_calls": len(calls),
                      "cost_usd": round(spent_usd, 6), "ms": round((time.monotonic() - start) * 1000)})
        known = seen_ids(trace) | history_ids(history or [])
        cites = extract_citations(answer)
        return Result(answer=answer, stop_reason=stop, partial=partial, steps=step, tool_calls=calls,
                      cost_usd=round(spent_usd, 6), input_tokens=tin, output_tokens=tout,
                      citations=[c for c in cites if c in known], bad_citations=[c for c in cites if c not in known],
                      trace=trace, messages=unmask_obj(messages), guard=g)

    async def _finalize(self, llm, system, messages, stop, deadline, trace, account, step, on_text=None) -> str:
        """Ліміт вичерпано: один виклик без інструментів — підсумувати знайдене як часткову відповідь."""
        if deadline - time.monotonic() < 3:
            return self._fallback(stop, trace)
        note = (f"[система] Ліміт запиту вичерпано ({stop}). Інструменти більше недоступні. Дай найкращу "
                "ЧАСТКОВУ відповідь лише з того, що вже знайдено вище, з цитатами, і прямо скажи, що відповідь "
                "неповна і чого не встиг перевірити.")
        msgs = list(messages)
        if msgs and msgs[-1]["role"] == "user" and isinstance(msgs[-1]["content"], list):
            msgs[-1] = {"role": "user", "content": msgs[-1]["content"] + [{"type": "text", "text": note}]}
        else:
            msgs.append({"role": "user", "content": note})
        t0 = time.monotonic()
        try:
            reply = await llm.acreate(system, msgs, self.executor.specs(), tool_choice={"type": "none"},
                                           timeout_s=min(self.limits.llm_timeout_s, deadline - time.monotonic()),
                                           on_text=on_text)
        except LLMError as e:
            trace.append({"type": "error", "step": step + 1, "error": str(e)[:500]})
            return self._fallback(stop, trace)
        account(reply, step + 1, t0, kind="llm_finalize")
        return _text(reply.content) or self._fallback(stop, trace)

    async def _relanguage(self, llm, system, messages, deadline, trace, account, step, answer, L) -> str:
        """Відповідь не тією мовою: один виклик без інструментів. Не вдалося — лишаємо стару відповідь (і чесно в trace)."""
        msgs = list(messages) + [{"role": "user", "content": LANGUAGE_NOTE}]
        t0 = time.monotonic()
        try:
            reply = await llm.acreate(system, msgs, self.executor.specs(), tool_choice={"type": "none"},
                                      timeout_s=min(L.llm_timeout_s, deadline - time.monotonic()))
        except LLMError as e:
            trace.append({"type": "guard", "kind": "language", "fixed": False, "error": str(e)[:200]})
            return answer
        account(reply, step + 1, t0, kind="llm_language")
        new = _text(reply.content)
        fixed = bool(new) and cyrillic_share(new)[0] >= 0.3
        trace.append({"type": "guard", "kind": "language", "fixed": fixed, "was": round(cyrillic_share(answer)[0], 2)})
        return new if fixed else answer

    @staticmethod
    def _unavailable(trace: list[dict]) -> str:
        """Модель недоступна (усі моделі failover впали): чесно сказати, що відповіді немає, і коли спробувати знову —
        а не вигадувати відповідь і не повертати 500. Знайдені до збою джерела — як підказка."""
        ids = sorted(seen_ids(trace))
        found = f" До збою встиг знайти джерела: {', '.join(ids[:10])}." if ids else ""
        return ("Модель зараз недоступна (збій у провайдера), тому відповісти не можу — не хочу вгадувати. "
                f"Спробуйте, будь ласка, за хвилину.{found}")

    @staticmethod
    def _fallback(stop: str, trace: list[dict]) -> str:
        ids = sorted(seen_ids(trace))
        found = ", ".join(ids[:10]) if ids else "нічого"
        return (f"Не вдалося завершити відповідь: зупинка за лімітом ({stop}). Частковий результат — "
                f"знайдені джерела: {found}.")


_LETTERS = re.compile(r"[^\W\d_]")
_CYR = re.compile(r"[а-яіїєґё]", re.I)
_OTHER_LANG = re.compile(r"англійськ|англ\.|english|переклад|translat|німецьк|польськ|французьк", re.I)
_NOT_PROSE = re.compile(r"\[[^\[\]\n]{3,200}\]|https?://\S+|`[^`]*`|<[A-Z]+_\d+>")   # цитати, URL, код, токени PII


def cyrillic_share(text: str) -> tuple[float, int]:
    """Частка кириличних літер серед усіх літер (без цитат, URL і коду) і кількість літер."""
    letters = _LETTERS.findall(_NOT_PROSE.sub(" ", text or ""))
    return (sum(1 for ch in letters if _CYR.match(ch)) / len(letters) if letters else 0.0), len(letters)


def wrong_language(question: str, answer: str) -> bool:
    """Питання українською (≥ 60% кирилиці), а відповідь — ні (< 30%). Короткі тексти не чіпаємо: «ок», назви, код.
    Питання, що саме просить іншу мову («переклади англійською»), не чіпаємо."""
    if _OTHER_LANG.search(question or ""):
        return False                                     # «переклади англійською», «answer in English»
    q, qn = cyrillic_share(question)
    a, an = cyrillic_share(answer)
    return qn >= 12 and an >= 40 and q >= 0.6 and a < 0.3


LANGUAGE_NOTE = ("[система] Відповідь вище написана не українською, а користувач питав українською. Перепиши її "
                 "українською: ті самі факти, цифри, застереження і ті самі цитати [id] дослівно. Нічого не додавай, "
                 "інструменти не потрібні. Поверни лише нову відповідь.")


def _text(content: list[dict]) -> str:
    return "\n".join(b["text"] for b in content if b.get("type") == "text").strip()
