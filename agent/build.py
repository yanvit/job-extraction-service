"""Збірка агента з agent/config.yaml: модель, промпт, інструменти, ліміти, збої."""
from __future__ import annotations

from pathlib import Path

from .llm import AnthropicChat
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
    return Agent(llm, build_executor(faults, retriever, vacancies, backoff_s, prompt), limits=limits,
                 model_id=CFG["model"], prompt_version=prompt)
