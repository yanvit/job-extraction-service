"""Налаштування API: api/config.yaml + оточення (.env). Секрети — лише з оточення."""
from __future__ import annotations

import hashlib
import hmac
import os
from dataclasses import dataclass, field
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
CFG_PATH = Path(__file__).parent / "config.yaml"


def _load_env() -> None:
    try:
        from dotenv import load_dotenv
        load_dotenv(ROOT / ".env")
    except ImportError:
        pass


def _digest(key: str) -> str:
    return hashlib.sha256(key.encode()).hexdigest()


@dataclass
class Settings:
    redis_url: str = "redis://localhost:6379/0"
    rpm: int = 30
    daily_budget_usd: float = 1.0
    cache_ttl_s: int = 86400
    session_ttl_s: int = 3600
    max_history: int = 20
    job_ttl_s: int = 86400
    max_job_questions: int = 20
    pending_ttl_s: int = 900
    llm_disk_cache: bool = False
    warmup: bool = False
    faults: str | None = None
    admins: set[str] = field(default_factory=set)   # імена клієнтів з API_ADMINS: бачать /metrics
    # sha256(ключ) → ім'я клієнта; самі ключі в пам'яті не тримаємо
    keys: dict[str, str] = field(default_factory=dict)

    @classmethod
    def load(cls, path: Path = CFG_PATH, env: dict | None = None) -> "Settings":
        if env is None:
            _load_env()
            env = dict(os.environ)
        c = yaml.safe_load(path.read_text(encoding="utf-8"))
        keys = {}
        for item in filter(None, (x.strip() for x in env.get("API_KEYS", "").split(","))):
            key, _, name = item.partition(":")
            keys[_digest(key)] = name or f"client{len(keys) + 1}"
        return cls(redis_url=env.get("REDIS_URL", cls.redis_url),
                   rpm=c["rate_limit"]["requests_per_minute"], daily_budget_usd=c["rate_limit"]["daily_budget_usd"],
                   cache_ttl_s=c["cache"]["ttl_s"], session_ttl_s=c["session"]["ttl_s"],
                   max_history=c["session"]["max_messages"], job_ttl_s=c["jobs"]["ttl_s"],
                   max_job_questions=c["jobs"]["max_questions"], pending_ttl_s=c["pending_actions"]["ttl_s"],
                   llm_disk_cache=c["agent"]["llm_disk_cache"],
                   warmup=env.get("API_WARMUP", str(c["agent"]["warmup"])).lower() in ("1", "true", "yes"),
                   faults=env.get("FAULTS") or None, keys=keys,
                   admins={x.strip() for x in env.get("API_ADMINS", "").split(",") if x.strip()})

    def client_for(self, api_key: str | None) -> str | None:
        """Ім'я клієнта за ключем або None. Порівняння дайджестів — за сталий час."""
        if not api_key:
            return None
        d = _digest(api_key)
        for known, name in self.keys.items():
            if hmac.compare_digest(known, d):
                return name
        return None
