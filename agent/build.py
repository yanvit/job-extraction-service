"""Збірка агента з agent/config.yaml: модель, промпт, інструменти, ліміти, збої."""
from __future__ import annotations

from pathlib import Path

from .llm import AnthropicChat
from .loop import CFG, ROOT, Agent, Limits
from .tools import Executor, FaultInjector, build_tools


def build_executor(faults: str | None = None, retriever=None, vacancies=None, backoff_s: float | None = None) -> Executor:
    t = CFG["tools"]
    return Executor(build_tools(CFG["prompt"], retriever=retriever, vacancies=vacancies), FaultInjector(faults),
                    timeout_s=t["timeout_s"], max_retries=t["max_retries"],
                    backoff_s=t["backoff_s"] if backoff_s is None else backoff_s, max_result_chars=t["max_result_chars"])


def build_agent(faults: str | None = None, cache: bool = True, offline: bool = False, llm=None, retriever=None,
                vacancies=None, limits: Limits | None = None, backoff_s: float | None = None) -> Agent:
    llm = llm or AnthropicChat(CFG["model"], CFG["max_tokens"],
                               cache_dir=(ROOT / CFG["cache_dir"]) if cache else None, read_only=offline)
    return Agent(llm, build_executor(faults, retriever, vacancies, backoff_s), limits=limits, model_id=CFG["model"])
