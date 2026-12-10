"""Налаштування API: api/config.yaml + оточення (.env). Секрети — лише з оточення.

Хто клієнт: API-ключ (`X-API-Key`, імена в API_KEYS) або — лише якщо оператор увімкнув `API_GUEST=1` — гість демо:
анонімний id у підписаній httpOnly-cookie. Гість має власні менші ліміти, окремий бюджет і спільну добову стелю
на всіх гостей; /metrics йому недоступні. Ім'я гостя завжди `guest-<16 hex>`, тож воно не збігається з іменем ключа."""
from __future__ import annotations

import hashlib
import hmac
import os
import re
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


GUEST_PREFIX = "guest-"
GUEST_COOKIE = "demo_guest"
GUEST_POOL = "guests"                  # лічильник бюджету всіх гостей разом (у Redis поруч з бюджетами клієнтів)
_GUEST_ID = re.compile(r"^[0-9a-f]{16}$")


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
    demo_faults: bool = False                       # API_DEMO_FAULTS=1: адмін може «покласти» модель кнопкою в демо
    admins: set[str] = field(default_factory=set)   # імена клієнтів з API_ADMINS: бачать /metrics
    # sha256(ключ) → ім'я клієнта; самі ключі в пам'яті не тримаємо
    keys: dict[str, str] = field(default_factory=dict)
    # гостьовий режим демо: вимкнений, доки оператор не задасть API_GUEST=1
    guest: bool = False
    guest_rpm: int = 10
    guest_daily_budget_usd: float = 0.20
    guest_pool_daily_usd: float = 2.00
    guest_ttl_s: int = 86400
    guest_new_per_minute: int = 5
    guest_secret: bytes = field(default_factory=lambda: os.urandom(32), repr=False)
    # живі вакансії: worker оновлює job board-вакансії за розкладом (VACANCY_LIVE=1, agent/vacancy_refresh.py)
    vacancy_live: bool = False
    refresh_interval_h: float = 12
    refresh_retry_min: float = 30
    refresh_max_new: int = 40
    refresh_max_cost_usd: float = 0.10

    @classmethod
    def load(cls, path: Path = CFG_PATH, env: dict | None = None) -> "Settings":
        if env is None:
            _load_env()
            env = dict(os.environ)
        c = yaml.safe_load(path.read_text(encoding="utf-8"))
        keys = {}
        for item in filter(None, (x.strip() for x in env.get("API_KEYS", "").split(","))):
            key, _, name = item.partition(":")
            name = name or f"client{len(keys) + 1}"
            if name.startswith(GUEST_PREFIX):
                raise ValueError(f"API_KEYS: client names must not start with {GUEST_PREFIX!r} (reserved for guests)")
            keys[_digest(key)] = name
        g, vr = c.get("guest", {}), c.get("vacancy_refresh", {})
        return cls(redis_url=env.get("REDIS_URL", cls.redis_url),
                   rpm=c["rate_limit"]["requests_per_minute"], daily_budget_usd=c["rate_limit"]["daily_budget_usd"],
                   cache_ttl_s=c["cache"]["ttl_s"], session_ttl_s=c["session"]["ttl_s"],
                   max_history=c["session"]["max_messages"], job_ttl_s=c["jobs"]["ttl_s"],
                   max_job_questions=c["jobs"]["max_questions"], pending_ttl_s=c["pending_actions"]["ttl_s"],
                   llm_disk_cache=c["agent"]["llm_disk_cache"],
                   warmup=env.get("API_WARMUP", str(c["agent"]["warmup"])).lower() in ("1", "true", "yes"),
                   faults=env.get("FAULTS") or None, demo_faults=env.get("API_DEMO_FAULTS") == "1", keys=keys,
                   admins={x.strip() for x in env.get("API_ADMINS", "").split(",") if x.strip()},
                   guest=env.get("API_GUEST", "").lower() in ("1", "true", "yes"),
                   guest_rpm=g.get("requests_per_minute", cls.guest_rpm),
                   guest_daily_budget_usd=g.get("daily_budget_usd", cls.guest_daily_budget_usd),
                   guest_pool_daily_usd=g.get("pool_daily_budget_usd", cls.guest_pool_daily_usd),
                   guest_ttl_s=g.get("ttl_s", cls.guest_ttl_s),
                   guest_new_per_minute=g.get("new_per_minute_per_ip", cls.guest_new_per_minute),
                   # без API_GUEST_SECRET — випадковий на процес: після перезапуску гості отримують нову cookie
                   guest_secret=(env.get("API_GUEST_SECRET") or "").encode() or os.urandom(32),
                   vacancy_live=env.get("VACANCY_LIVE", "").lower() in ("1", "true", "yes"),
                   refresh_interval_h=vr.get("interval_h", cls.refresh_interval_h),
                   refresh_retry_min=vr.get("retry_min", cls.refresh_retry_min),
                   refresh_max_new=vr.get("max_new_per_run", cls.refresh_max_new),
                   refresh_max_cost_usd=vr.get("max_cost_usd_per_run", cls.refresh_max_cost_usd))

    # --------------------------------------------------------------- гості
    @staticmethod
    def is_guest(client: str) -> bool:
        return client.startswith(GUEST_PREFIX)

    def _sign(self, gid: str) -> str:
        return hmac.new(self.guest_secret, gid.encode(), hashlib.sha256).hexdigest()[:32]

    def guest_cookie(self, gid: str) -> str:
        return f"{gid}.{self._sign(gid)}"

    def guest_for(self, cookie: str | None) -> str | None:
        """Ім'я гостя за підписаною cookie або None (режим вимкнено, cookie немає, підпис не той)."""
        if not self.guest or not cookie:
            return None
        gid, _, sig = cookie.partition(".")
        if not _GUEST_ID.match(gid) or not hmac.compare_digest(sig, self._sign(gid)):
            return None
        return GUEST_PREFIX + gid

    def rpm_for(self, client: str) -> int:
        return self.guest_rpm if self.is_guest(client) else self.rpm

    def budget_for(self, client: str) -> float:
        return self.guest_daily_budget_usd if self.is_guest(client) else self.daily_budget_usd

    def client_for(self, api_key: str | None) -> str | None:
        """Ім'я клієнта за ключем або None. Порівняння дайджестів — за сталий час."""
        if not api_key:
            return None
        d = _digest(api_key)
        for known, name in self.keys.items():
            if hmac.compare_digest(known, d):
                return name
        return None
