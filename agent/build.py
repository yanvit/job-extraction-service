"""Збірка агента з agent/config.yaml: модель, промпт, інструменти, ліміти, збої."""
from __future__ import annotations

from pathlib import Path

from .llm import AnthropicChat, FailoverChat
from .loop import CFG, ROOT, Agent, Limits
from .tools import Executor, FaultInjector, build_tools


def default_vacancies():
    """Вакансії — через власний MCP-сервер (agent/config.yaml → vacancies). backend: local — напряму з SQLite."""
    v = CFG.get("vacancies", {})
    if v.get("backend", "mcp") == "local":
        from .tools import LocalVacancies
        return LocalVacancies()
    from .mcp_client import shared
    return shared(v.get("role", "public"))


def build_executor(faults: str | None = None, retriever=None, vacancies=None, backoff_s: float | None = None,
                   prompt: str | None = None) -> Executor:
    t = CFG["tools"]
    vacancies = vacancies or default_vacancies()
    return Executor(build_tools(prompt or CFG["prompt"], retriever=retriever, vacancies=vacancies), FaultInjector(faults),
                    timeout_s=t["timeout_s"], max_retries=t["max_retries"],
                    backoff_s=t["backoff_s"] if backoff_s is None else backoff_s, max_result_chars=t["max_result_chars"])


def build_agent(faults: str | None = None, cache: bool = True, offline: bool = False, llm=None, retriever=None,
                vacancies=None, limits: Limits | None = None, backoff_s: float | None = None,
                prompt: str | None = None) -> Agent:
    llm = llm or AnthropicChat(CFG["model"], CFG["max_tokens"], prompt_cache=CFG.get("prompt_cache", False),
                               cache_dir=(ROOT / CFG["cache_dir"]) if cache else None, read_only=offline)
    executor = build_executor(faults, retriever, vacancies, backoff_s, prompt)
    return Agent(with_failover(llm, executor.faults), executor, limits=limits, model_id=CFG["model"],
                 prompt_version=prompt)


def with_failover(llm, faults: FaultInjector | None = None):
    """Основна модель + резервні з agent/config.yaml → fallback. Тестові фейкові моделі (без `with_model`) — як є."""
    fb = CFG.get("fallback") or {}
    if not fb.get("models") or not hasattr(llm, "with_model"):
        return llm
    primary = llm.with_model(llm.model, max_retries=fb.get("primary_retries", 1))
    backups = [llm.with_model(m) for m in fb["models"]]
    return FailoverChat([primary, *backups], faults=faults, fail_threshold=fb.get("fail_threshold", 1),
                        cooldown_s=fb.get("cooldown_s", 60))
