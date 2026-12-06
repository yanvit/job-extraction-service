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
"""
from __future__ import annotations

import asyncio
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Awaitable, Callable

import yaml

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
                 model_id: str | None = None, prompt_version: str | None = None):
        self.llm, self.executor = llm, executor
        self.prompt_version = prompt_version or CFG["prompt"]
        self.system = system or load_system(self.prompt_version)
        self.limits = limits or Limits.from_cfg()
        self.price = model_price(model_id or CFG["model"])

    def cost(self, tin: int, tout: int, cache_read: int = 0, cache_write: int = 0) -> float:
        p = self.price
        return (tin * p.get("input", 0) + tout * p.get("output", 0) + cache_read * p.get("cache_read", p.get("input", 0))
                + cache_write * p.get("cache_write", p.get("input", 0))) / 1e6

    def run(self, question: str, history: list[dict] | None = None, ctx: ToolContext | None = None,
            system_extra: str = "") -> Result:
        """Синхронна обгортка (CLI, evals, тести). В async-коді — лише `await arun(...)`."""
        return asyncio.run(self.arun(question, history, ctx, system_extra))

    async def arun(self, question: str, history: list[dict] | None = None, ctx: ToolContext | None = None,
                   system_extra: str = "", on_event: EventCallback | None = None,
                   trace_id: str | None = None) -> Result:
        L = self.limits

        async def emit(ev: dict) -> None:
            if on_event is not None:
                await on_event(ev)

        async def on_text(chunk: str) -> None:
            await emit({"type": "text", "step": step, "delta": chunk})

        ctx = ctx or ToolContext()
        ctx.user_texts.append(question)
        mem = ctx.memory.render() if ctx.memory is not None and "remember" in self.executor.tools else ""
        system = [self.system, mem, system_extra]      # незмінна частина першою — її кешує провайдер (llm._system)
        messages = list(history or []) + [{"role": "user", "content": question}]
        start, deadline = time.monotonic(), time.monotonic() + L.request_timeout_s
        trace: list[dict] = [{"type": "start", "trace_id": trace_id, "question": question, "prompt": self.prompt_version,
                              "limits": L.__dict__, "faults": [r["kind"] if not r["tool"] else f"{r['tool']}:{r['kind']}"
                                                               for r in self.executor.faults.rules]}]
        if mem:
            trace.append({"type": "memory", "facts": ctx.memory.load()})
        tin = tout = 0                                   # усі вхідні токени (з кешем і без) і вихідні
        spent_usd = 0.0
        calls: list[dict] = []
        answer, stop, last_cost = "", None, 0.0
        tools = self.executor.specs()
        step = 0

        def account(reply: LLMReply, step_no: int, t0: float, kind: str = "llm") -> None:
            nonlocal tin, tout, last_cost, spent_usd
            tin += reply.input_tokens + reply.cache_read + reply.cache_write
            tout += reply.output_tokens
            last_cost = self.cost(reply.input_tokens, reply.output_tokens, reply.cache_read, reply.cache_write)
            spent_usd += last_cost
            trace.append({"type": kind, "step": step_no, "stop_reason": reply.stop_reason, "in": reply.input_tokens,
                          "out": reply.output_tokens, "cache_read": reply.cache_read, "cache_write": reply.cache_write,
                          "cost_usd": round(last_cost, 6), "cached": reply.cached,
                          "ms": round((time.monotonic() - t0) * 1000),
                          "tool_uses": [b["name"] for b in reply.content if b.get("type") == "tool_use"],
                          "text": _text(reply.content)[:400]})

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
                reply = await self.llm.acreate(system, messages, tools,
                                               timeout_s=min(L.llm_timeout_s, deadline - time.monotonic()),
                                               on_text=on_text if on_event else None)
            except LLMError as e:
                stop = "llm_error"
                trace.append({"type": "error", "step": step, "error": str(e)[:500]})
                break
            account(reply, step, t0)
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
                    out = await self.executor.arun(b["name"], b.get("input"), ctx, deadline=deadline)
                    content, is_err = out.content, out.is_error
                    trace.append({"type": "tool", "step": step, **out.trace})
                await emit({"type": "tool", "step": step, "tool": b["name"], "ok": not is_err,
                            "error": trace[-1].get("error")})
                calls.append({"tool": b["name"], "ok": not is_err, "error": trace[-1].get("error")})
                results.append({"type": "tool_result", "tool_use_id": b["id"], "content": content, "is_error": is_err})
            messages.append({"role": "user", "content": results})   # на LIMIT_REACHED модель має відповісти

        if stop == "answered" and any(c["error"] == "LIMIT_REACHED" for c in calls):
            stop = "max_tool_calls"                      # відповіла, але не всі потрібні виклики встигла
        partial = stop not in ("answered",)
        if stop in ("max_steps", "budget_usd", "budget_tokens", "deadline"):
            answer = await self._finalize(system, messages, stop, deadline, trace, account, step, on_text if on_event else None)
        elif stop == "llm_error":
            answer = self._fallback(stop, trace)
        trace.append({"type": "stop", "reason": stop, "steps": step, "tool_calls": len(calls),
                      "cost_usd": round(spent_usd, 6), "ms": round((time.monotonic() - start) * 1000)})
        known = seen_ids(trace)
        cites = extract_citations(answer)
        return Result(answer=answer, stop_reason=stop, partial=partial, steps=step, tool_calls=calls,
                      cost_usd=round(spent_usd, 6), input_tokens=tin, output_tokens=tout,
                      citations=[c for c in cites if c in known], bad_citations=[c for c in cites if c not in known],
                      trace=trace, messages=messages)

    async def _finalize(self, system, messages, stop, deadline, trace, account, step, on_text=None) -> str:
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
            reply = await self.llm.acreate(system, msgs, self.executor.specs(), tool_choice={"type": "none"},
                                           timeout_s=min(self.limits.llm_timeout_s, deadline - time.monotonic()),
                                           on_text=on_text)
        except LLMError as e:
            trace.append({"type": "error", "step": step + 1, "error": str(e)[:500]})
            return self._fallback(stop, trace)
        account(reply, step + 1, t0, kind="llm_finalize")
        return _text(reply.content) or self._fallback(stop, trace)

    @staticmethod
    def _fallback(stop: str, trace: list[dict]) -> str:
        ids = sorted(seen_ids(trace))
        found = ", ".join(ids[:10]) if ids else "нічого"
        return (f"Не вдалося завершити відповідь: зупинка за лімітом ({stop}). Частковий результат — "
                f"знайдені джерела: {found}.")


def _text(content: list[dict]) -> str:
    return "\n".join(b["text"] for b in content if b.get("type") == "text").strip()
