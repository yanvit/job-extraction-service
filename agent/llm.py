"""Асинхронний виклик Claude з tool use + дисковий кеш (як у ДЗ2: той самий запит → та сама відповідь без API).

Кеш тут важливіший, ніж у RAG: агент робить кілька викликів на задачу, і evals у CI інакше платили б щоразу.
Ключ — sha256 від усього запиту (модель, system, tools, messages, tool_choice, max_tokens).
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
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


class LLMError(Exception):
    def __init__(self, msg: str, status: int | str | None = None, retried: list | None = None):
        super().__init__(msg)
        self.status = status
        self.retried = retried or []      # усі невдалі спроби, для метрик помилок провайдера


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
            self._per_loop = {loop_id: make_async_sdk()}       # старі loop уже закриті — їхні клієнти не потрібні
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
                             cache_read=d.get("cache_read", 0), cache_write=d.get("cache_write", 0))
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
                         cache_write=msg.usage.cache_creation_input_tokens or 0, retried=retried)
        if path and reply.stop_reason != "max_tokens":
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps({"model": self.model, "content": reply.content, "stop_reason": reply.stop_reason,
                                        "input_tokens": reply.input_tokens, "output_tokens": reply.output_tokens,
                                        "cache_read": reply.cache_read, "cache_write": reply.cache_write},
                                       ensure_ascii=False, indent=1), encoding="utf-8")
        return reply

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
                               retried=retried) from err
            await asyncio.sleep(delay)
            delay *= 2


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
