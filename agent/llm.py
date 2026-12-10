"""Асинхронний виклик Claude з tool use + дисковий кеш (як у ДЗ2: той самий запит → та сама відповідь без API).

Кеш тут важливіший, ніж у RAG: агент робить кілька викликів на задачу, і evals у CI інакше платили б щоразу.
Ключ — sha256 від усього запиту (модель, system, tools, messages, tool_choice, max_tokens).
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Awaitable, Callable

import yaml

ROOT = Path(__file__).resolve().parent.parent


@dataclass
class LLMReply:
    content: list[dict]            # блоки відповіді як dict (text / tool_use / thinking) — йдуть назад у messages
    stop_reason: str
    input_tokens: int
    output_tokens: int
    cached: bool = False           # відповідь з дискового кешу evals (не плутати з prompt caching провайдера)
    cache_read: int = 0            # токени префікса, прочитані з prompt cache (0.1× ціни входу)
    cache_write: int = 0           # токени, записані в prompt cache (1.25× ціни входу)
    retried: list = field(default_factory=list)   # збої провайдера, після яких повтор удався: [429, 529, "timeout"]
    model: str = ""                # яка модель відповіла (основна чи резервна) — для ціни й trace
    failover: list = field(default_factory=list)  # моделі, що впали перед цією відповіддю: [{"model", "status"}]


class LLMError(Exception):
    def __init__(self, msg: str, status: int | str | None = None, retried: list | None = None,
                 streamed: bool = False, failover: list | None = None):
        super().__init__(msg)
        self.status = status
        self.retried = retried or []      # усі невдалі спроби, для метрик помилок провайдера
        self.streamed = streamed          # клієнт уже отримав частину тексту — перемикати модель не можна (дубль)
        self.failover = failover or []    # моделі, які пробували й які впали


TextCallback = Callable[[str], Awaitable[None]]


def model_price(model_id: str) -> dict:
    root = yaml.safe_load((ROOT / "config.yaml").read_text(encoding="utf-8"))
    m = next((m for m in root["models"] if m["id"] == model_id), None)
    return (m or {}).get("price_per_mtok", {"input": 0, "output": 0})


class AnthropicChat:
    """Асинхронний клієнт (AsyncAnthropic). Синхронного SDK тут немає: агентний цикл — async (ДЗ4).

    `sdk` можна передати ззовні — так API створює один AsyncAnthropic у lifespan і віддає його всім запитам.
    Без нього клієнт створюється ліниво, окремо для кожного event loop: CLI й evals викликають `Agent.run()`,
    а той — `asyncio.run()`, тобто щоразу новий loop, а httpx-клієнт до loop прив'язаний.
    """
    RETRY_CODES = (429, 500, 502, 503, 504, 529)

    def __init__(self, model: str, max_tokens: int = 4096, cache_dir: Path | None = None, read_only: bool = False,
                 max_retries: int = 3, sdk=None, prompt_cache: bool = False):
        self.model, self.max_tokens, self.max_retries = model, max_tokens, max_retries
        self.prompt_cache = prompt_cache
        self.cache_dir, self.read_only = (Path(cache_dir) if cache_dir else None), read_only
        self._fixed_sdk = sdk
        self._per_loop: dict[int, object] = {}
        self.hits = self.misses = 0

    @property
    def sdk(self):
        if self._fixed_sdk is not None:
            return self._fixed_sdk
        loop_id = id(asyncio.get_running_loop())
        if loop_id not in self._per_loop:
            self._per_loop.clear()                              # старі loop уже закриті — їхні клієнти не потрібні
            self._per_loop[loop_id] = make_async_sdk()          # dict спільний з резервною моделлю (with_model)
        return self._per_loop[loop_id]

    def key(self, req: dict) -> str:
        """Розмітка prompt caching (`cache_control`) на відповідь моделі не впливає — лише на ціну входу, тому в ключ
        не входить: system-блоки склеюються в рядок, як без кешування. Записаний раніше кеш evals лишається дійсним."""
        req = {k: v for k, v in req.items() if k != "cache_control"}
        if isinstance(req.get("system"), list):
            req["system"] = "\n\n".join(b["text"] for b in req["system"])
        return hashlib.sha256(json.dumps(req, ensure_ascii=False, sort_keys=True).encode()).hexdigest()[:32]

    def _system(self, system: str | list[str]):
        """`system` — рядок або [незмінна частина, змінні частини…] (пам'ять користувача, доповнення).
        Без prompt caching частини склеюються в той самий рядок, що й раніше (ключі дискового кешу не змінюються).
        З кешуванням — блоки, і breakpoint стоїть після незмінної частини: tools + system кешуються спільно для всіх
        запитів і користувачів, а пам'ять конкретного користувача йде після нього."""
        if isinstance(system, str):
            return system
        if not self.prompt_cache:
            return "\n\n".join(x for x in system if x)
        blocks = [{"type": "text", "text": system[0], "cache_control": {"type": "ephemeral"}}]
        return blocks + [{"type": "text", "text": x} for x in system[1:] if x]

    async def acreate(self, system: str | list[str], messages: list[dict], tools: list[dict],
                      tool_choice: dict | None = None, timeout_s: float = 60.0,
                      on_text: TextCallback | None = None) -> LLMReply:
        """Один виклик моделі. `on_text` — колбек на кожен шматок тексту (SSE): тоді запит іде стрімом."""
        req = {"model": self.model, "max_tokens": self.max_tokens, "system": self._system(system),
               "messages": messages, "tools": tools}
        if self.prompt_cache:
            # другий breakpoint — автоматичний, на останньому блоці: кожен наступний крок циклу читає з кешу
            # усю розмову до попереднього кроку (результати інструментів надсилаються лише раз за повною ціною)
            req["cache_control"] = {"type": "ephemeral"}
        if tool_choice:
            req["tool_choice"] = tool_choice
        path = self.cache_dir / f"{self.key(req)}.json" if self.cache_dir else None
        if path and path.exists():
            d = json.loads(path.read_text(encoding="utf-8"))
            self.hits += 1
            reply = LLMReply(d["content"], d["stop_reason"], d["input_tokens"], d["output_tokens"], cached=True,
                             cache_read=d.get("cache_read", 0), cache_write=d.get("cache_write", 0), model=self.model)
            if on_text:
                text = "".join(b["text"] for b in reply.content if b.get("type") == "text")
                if text:
                    await on_text(text)
            return reply
        if self.read_only:
            raise LLMError(f"cache miss in offline mode: {path.name if path else '-'}")
        msg, retried = await self._call(req, timeout_s, on_text)
        self.misses += 1
        reply = LLMReply([b.model_dump(exclude_none=True) for b in msg.content], msg.stop_reason,
                         msg.usage.input_tokens, msg.usage.output_tokens,
                         cache_read=msg.usage.cache_read_input_tokens or 0,
                         cache_write=msg.usage.cache_creation_input_tokens or 0, retried=retried, model=self.model)
        if path and reply.stop_reason != "max_tokens":
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps({"model": self.model, "content": reply.content, "stop_reason": reply.stop_reason,
                                        "input_tokens": reply.input_tokens, "output_tokens": reply.output_tokens,
                                        "cache_read": reply.cache_read, "cache_write": reply.cache_write},
                                       ensure_ascii=False, indent=1), encoding="utf-8")
        return reply

    def with_model(self, model: str, max_retries: int | None = None) -> "AnthropicChat":
        """Той самий клієнт (SDK, дисковий кеш, prompt caching) для іншої моделі — резервної."""
        c = AnthropicChat(model, self.max_tokens, cache_dir=self.cache_dir, read_only=self.read_only,
                          max_retries=self.max_retries if max_retries is None else max_retries, sdk=self._fixed_sdk,
                          prompt_cache=self.prompt_cache)
        c._per_loop = self._per_loop
        return c

    async def _call(self, req: dict, timeout_s: float, on_text: TextCallback | None):
        import anthropic
        delay = 1.0
        retried: list = []
        for attempt in range(self.max_retries + 1):
            sent_text = False
            try:
                if on_text is None:
                    return await self.sdk.messages.create(**req, timeout=timeout_s), retried
                async with self.sdk.messages.stream(**req, timeout=timeout_s) as stream:
                    async for chunk in stream.text_stream:
                        sent_text = True
                        await on_text(chunk)
                    return await stream.get_final_message(), retried
            except anthropic.APITimeoutError as e:
                err, code = e, "timeout"
            except anthropic.APIConnectionError as e:
                err, code = e, "connection"
            except anthropic.APIStatusError as e:
                if e.status_code not in self.RETRY_CODES:
                    raise LLMError(f"HTTP {e.status_code}: {str(e)[:300]}", status=e.status_code,
                                   retried=retried + [e.status_code]) from e
                err, code = e, e.status_code
            retried.append(code)
            # частину тексту клієнт уже отримав — повтор дав би дубль у стрімі, тож віддаємо помилку
            if attempt == self.max_retries or sent_text:
                raise LLMError(f"model unavailable after {attempt + 1} attempts: {err}", status=code,
                               retried=retried, streamed=sent_text) from err
            await asyncio.sleep(delay)
            delay *= 2


# ------------------------------------------------------------------------------------------- failover ------------
FAILOVER_STATUSES = (*AnthropicChat.RETRY_CODES, "timeout", "connection")


class FailoverChat:
    """Основна модель → резервна(і) → чесна відмова (ДЗ4, крок 5; README «Архітектура»).

    - Перемикаємось лише на збої провайдера (429/5xx/529, таймаут, мережа) після власних повторів моделі.
      400/401/403 — помилка запиту чи ключа: інша модель її не виправить, тому одразу помилка.
    - Не перемикаємось, якщо клієнт уже отримав частину тексту стрімом (інакше — дубль відповіді).
    - Circuit breaker на модель: після `fail_threshold` збоїв поспіль модель «відкрита» `cooldown_s` секунд —
      запити йдуть одразу на резервну, без втрати часу на повтори. Після паузи — одна пробна спроба.
    - У межах одного запиту агента модель не повертається назад (`session()`): thinking-блоки однієї моделі
      іншій не надсилаємо — при переході на іншу модель їх прибираємо з історії.
    - Збої для тестів і демо: FAULTS="llm:529" (основна модель), "provider:503" (усі моделі) — `FaultInjector`.
    Усі моделі впали → LLMError, агент зупиняється з `llm_error` і чесно відповідає «спробуйте пізніше».
    """

    def __init__(self, chats: list, faults=None, fail_threshold: int = 1, cooldown_s: float = 60.0,
                 clock=time.monotonic):
        self.chats, self.faults = chats, faults
        self.model = chats[0].model
        self.fail_threshold, self.cooldown_s, self.clock = fail_threshold, cooldown_s, clock
        self.state = {c.model: {"fails": 0, "open_until": 0.0} for c in chats}

    def session(self) -> "_FailoverSession":
        return _FailoverSession(self)

    async def acreate(self, *args, **kw) -> LLMReply:
        return await self.session().acreate(*args, **kw)

    def reset(self) -> None:
        """Закрити circuit breaker усіх моделей: після кнопки «повернути основну» не чекати cooldown."""
        for st in self.state.values():
            st.update(fails=0, open_until=0.0)

    def available(self, model: str) -> bool:
        return self.state[model]["open_until"] <= self.clock()

    def mark(self, model: str, ok: bool) -> None:
        st = self.state[model]
        if ok:
            st.update(fails=0, open_until=0.0)
            return
        st["fails"] += 1
        if st["fails"] >= self.fail_threshold:
            st["open_until"] = self.clock() + self.cooldown_s

    @property
    def hits(self) -> int:
        return sum(getattr(c, "hits", 0) for c in self.chats)

    @property
    def misses(self) -> int:
        return sum(getattr(c, "misses", 0) for c in self.chats)


def _strip_thinking(messages: list[dict]) -> list[dict]:
    """Thinking-блоки підписані моделлю, що їх створила: іншій моделі їх не надсилаємо."""
    out = []
    for m in messages:
        if m.get("role") == "assistant" and isinstance(m.get("content"), list):
            m = {**m, "content": [b for b in m["content"] if b.get("type") not in ("thinking", "redacted_thinking")]}
        out.append(m)
    return out


class _FailoverSession:
    """Стан одного запиту агента: з якої моделі почали і на яку перейшли (назад не повертаємось)."""

    def __init__(self, fc: FailoverChat):
        self.fc, self.idx = fc, 0

    @property
    def model(self) -> str:
        return self.fc.chats[self.idx].model

    async def acreate(self, system, messages, tools, tool_choice=None, timeout_s: float = 60.0, on_text=None):
        fc, failed, retried = self.fc, [], []
        last: LLMError | None = None
        for i in range(self.idx, len(fc.chats)):
            chat = fc.chats[i]
            if not fc.available(chat.model) and i < len(fc.chats) - 1:
                failed.append({"model": chat.model, "status": "circuit_open"})
                continue
            if not fc.available(chat.model):          # остання модель теж «відкрита» — не чекаємо таймаутів
                failed.append({"model": chat.model, "status": "circuit_open"})
                last = LLMError(f"{chat.model}: circuit open", status="circuit_open")
                break
            fault = fc.faults.llm_fault(primary=(i == 0)) if fc.faults is not None else None
            try:
                if fault:
                    code = int(fault) if fault.isdigit() else fault
                    raise LLMError(f"injected fault: {fault}", status=code, retried=[code])
                msgs = _strip_thinking(messages) if i > 0 else messages
                reply = await chat.acreate(system, msgs, tools, tool_choice=tool_choice, timeout_s=timeout_s,
                                           on_text=on_text)
            except LLMError as e:
                if e.status not in FAILOVER_STATUSES or e.streamed:
                    e.failover = failed + e.failover
                    raise
                fc.mark(chat.model, ok=False)
                failed.append({"model": chat.model, "status": e.status})
                retried += e.retried
                last = e
                continue
            fc.mark(chat.model, ok=True)
            self.idx = i
            reply.model = reply.model or chat.model
            reply.failover, reply.retried = failed, retried + reply.retried
            return reply
        raise LLMError(f"all models unavailable: {last}", status=getattr(last, "status", None),
                       retried=retried + (last.retried if last and last.status == "circuit_open" else []),
                       failover=failed)


def make_async_sdk():
    """Один AsyncAnthropic; ключ — лише з оточення (.env)."""
    try:
        from dotenv import load_dotenv
        load_dotenv(ROOT / ".env")
    except ImportError:
        pass
    if not os.getenv("ANTHROPIC_API_KEY"):
        raise LLMError("ANTHROPIC_API_KEY is not set (copy .env.example to .env)")
    import anthropic
    return anthropic.AsyncAnthropic(max_retries=0)
