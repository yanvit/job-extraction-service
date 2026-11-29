"""Виклик Claude з tool use + дисковий кеш (як у ДЗ2: той самий запит → та сама відповідь без API).

Кеш тут важливіший, ніж у RAG: агент робить кілька викликів на задачу, і evals у CI інакше платили б щоразу.
Ключ — sha256 від усього запиту (модель, system, tools, messages, tool_choice, max_tokens).
"""
from __future__ import annotations

import hashlib
import json
import os
import time
from dataclasses import dataclass
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent


@dataclass
class LLMReply:
    content: list[dict]            # блоки відповіді як dict (text / tool_use / thinking) — йдуть назад у messages
    stop_reason: str
    input_tokens: int
    output_tokens: int
    cached: bool = False


class LLMError(Exception):
    pass


def model_price(model_id: str) -> dict:
    root = yaml.safe_load((ROOT / "config.yaml").read_text(encoding="utf-8"))
    m = next((m for m in root["models"] if m["id"] == model_id), None)
    return (m or {}).get("price_per_mtok", {"input": 0, "output": 0})


class AnthropicChat:
    RETRY_CODES = (429, 500, 502, 503, 504, 529)

    def __init__(self, model: str, max_tokens: int = 4096, cache_dir: Path | None = None, read_only: bool = False,
                 max_retries: int = 3, sdk=None):
        self.model, self.max_tokens, self.max_retries = model, max_tokens, max_retries
        self.cache_dir, self.read_only = (Path(cache_dir) if cache_dir else None), read_only
        self._sdk = sdk
        self.hits = self.misses = 0

    @property
    def sdk(self):
        if self._sdk is None:
            try:
                from dotenv import load_dotenv
                load_dotenv(ROOT / ".env")
            except ImportError:
                pass
            if not os.getenv("ANTHROPIC_API_KEY"):
                raise LLMError("ANTHROPIC_API_KEY is not set (copy .env.example to .env)")
            import anthropic
            self._sdk = anthropic.Anthropic(max_retries=0)
        return self._sdk

    def key(self, req: dict) -> str:
        return hashlib.sha256(json.dumps(req, ensure_ascii=False, sort_keys=True).encode()).hexdigest()[:32]

    def create(self, system: str, messages: list[dict], tools: list[dict], tool_choice: dict | None = None,
               timeout_s: float = 60.0) -> LLMReply:
        req = {"model": self.model, "max_tokens": self.max_tokens, "system": system, "messages": messages,
               "tools": tools}
        if tool_choice:
            req["tool_choice"] = tool_choice
        path = self.cache_dir / f"{self.key(req)}.json" if self.cache_dir else None
        if path and path.exists():
            d = json.loads(path.read_text(encoding="utf-8"))
            self.hits += 1
            return LLMReply(d["content"], d["stop_reason"], d["input_tokens"], d["output_tokens"], cached=True)
        if self.read_only:
            raise LLMError(f"cache miss in offline mode: {path.name if path else '-'}")
        msg = self._call(req, timeout_s)
        self.misses += 1
        reply = LLMReply([b.model_dump(exclude_none=True) for b in msg.content], msg.stop_reason,
                         msg.usage.input_tokens, msg.usage.output_tokens)
        if path and reply.stop_reason != "max_tokens":
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps({"model": self.model, "content": reply.content, "stop_reason": reply.stop_reason,
                                        "input_tokens": reply.input_tokens, "output_tokens": reply.output_tokens},
                                       ensure_ascii=False, indent=1), encoding="utf-8")
        return reply

    def _call(self, req: dict, timeout_s: float):
        import anthropic
        delay = 1.0
        for attempt in range(self.max_retries + 1):
            try:
                return self.sdk.messages.create(**req, timeout=timeout_s)
            except (anthropic.APITimeoutError, anthropic.APIConnectionError) as e:
                err = e
            except anthropic.APIStatusError as e:
                if e.status_code not in self.RETRY_CODES:
                    raise LLMError(f"HTTP {e.status_code}: {str(e)[:300]}") from e
                err = e
            if attempt == self.max_retries:
                raise LLMError(f"model unavailable after {attempt + 1} attempts: {err}") from err
            time.sleep(delay)
            delay *= 2
