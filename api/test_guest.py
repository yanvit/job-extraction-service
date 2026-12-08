"""Гостьовий режим демо (API_GUEST=1): вхід без ключа, але з тими самими захистами, що й для ключа.

    python -m pytest api/test_guest.py -q
"""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from agent.test_agent import text
from api import store
from api.main import app
from api.settings import GUEST_COOKIE, GUEST_POOL, Settings
from api.test_api import Env, _clean  # noqa: F401 — той самий стенд і очищення overrides


def guest_env(tmp_path, replies=(), **kw):
    e = Env(tmp_path, replies or [text("ok")] * 10, guest=True, **kw)
    return e


def login(e) -> TestClient:
    """Окремий «браузер» зі своєю cookie."""
    c = TestClient(app, raise_server_exceptions=False)
    r = c.post("/v1/guest")
    assert r.status_code == 200, r.text
    return c


def test_guest_mode_is_off_by_default(tmp_path):
    e = Env(tmp_path, [text("ok")])
    assert e.client.post("/v1/guest").status_code == 404
    assert e.client.post("/v1/ask", json={"question": "привіт"}).status_code == 401
    assert e.client.get("/health").json()["guest_mode"] is False


def test_guest_can_ask_without_key_with_httponly_strict_cookie(tmp_path):
    e = guest_env(tmp_path)
    r = e.client.post("/v1/guest")
    cookie = r.headers["set-cookie"].lower()
    assert r.status_code == 200 and "httponly" in cookie and "samesite=strict" in cookie
    assert r.json()["guest"] is True and r.json()["client"].startswith("guest-")
    assert e.client.post("/v1/ask", json={"question": "привіт"}).status_code == 200
    me = e.client.get("/v1/me").json()
    assert me["guest"] and not me["admin"] and me["requests_per_minute"] == 10 and me["daily_budget_usd"] == 0.20


def test_forged_or_disabled_cookie_is_rejected(tmp_path):
    e = guest_env(tmp_path)
    e.client.cookies.set(GUEST_COOKIE, "0123456789abcdef.deadbeef")
    assert e.client.post("/v1/ask", json={"question": "a"}).status_code == 401
    e.client.cookies.clear()
    e.client.post("/v1/guest")
    e.settings.guest = False                                   # оператор вимкнув режим — стара cookie більше не діє
    assert e.client.post("/v1/ask", json={"question": "a"}).status_code == 401


def test_wrong_key_does_not_fall_back_to_guest_cookie(tmp_path):
    e = guest_env(tmp_path)
    e.client.post("/v1/guest")
    r = e.client.post("/v1/ask", json={"question": "a"}, headers={"X-API-Key": "wrong"})
    assert r.status_code == 401                                # невідомий ключ — 401, а не тихий вхід гостем


def test_guest_has_its_own_smaller_rate_limit(tmp_path):
    e = guest_env(tmp_path, guest_rpm=1)
    e.client.post("/v1/guest")
    assert e.client.post("/v1/ask", json={"question": "a"}).status_code == 200
    r = e.client.post("/v1/ask", json={"question": "b"})
    assert r.status_code == 429 and "Retry-After" in r.headers
    assert e.post("/v1/ask", {"question": "c"}).status_code == 200      # клієнт з ключем — свій ліміт


def test_guest_budget_counts_into_shared_pool_and_pool_caps_all_guests(tmp_path):
    e = guest_env(tmp_path)
    e.client.post("/v1/guest")
    assert e.client.post("/v1/ask", json={"question": "a"}).status_code == 200
    assert e.run(store.budget_spent(e.redis, GUEST_POOL))[0] > 0
    e.run(store.budget_add(e.redis, GUEST_POOL, e.settings.guest_pool_daily_usd))
    fresh = login(e)                                           # нова cookie не дає нового бюджету понад стелю
    r = fresh.post("/v1/ask", json={"question": "b"})
    assert r.status_code == 429 and "guest" in r.json()["detail"]
    assert e.post("/v1/ask", {"question": "c"}).status_code == 200      # ключі стеля гостей не зачіпає


def test_guests_are_isolated_from_each_other(tmp_path):
    e = guest_env(tmp_path)
    a, b = login(e), login(e)
    tid = a.post("/v1/ask", json={"question": "a"}).json()["trace_id"]
    assert a.get(f"/v1/traces/{tid}").status_code == 200
    assert b.get(f"/v1/traces/{tid}").status_code == 404      # чужий trace — як неіснуючий
    assert a.get("/v1/me").json()["client"] != b.get("/v1/me").json()["client"]


def test_guest_never_sees_metrics(tmp_path):
    e = guest_env(tmp_path)
    c = login(e)
    e.settings.admins = {c.get("/v1/me").json()["client"]}    # навіть якщо оператор помилково вписав гостя
    assert c.get("/metrics").status_code == 403


def test_guest_cookie_from_another_site_is_refused(tmp_path):
    e = guest_env(tmp_path)
    e.client.post("/v1/guest")
    r = e.client.post("/v1/ask", json={"question": "a"}, headers={"Origin": "https://evil.example"})
    assert r.status_code == 403
    assert e.client.post("/v1/guest", headers={"Origin": "https://evil.example"}).status_code == 403


def test_new_guest_sessions_are_rate_limited_per_ip(tmp_path):
    e = guest_env(tmp_path, guest_new_per_minute=2)
    codes = [e.client.post("/v1/guest").status_code for _ in range(3)]
    assert codes == [200, 200, 429]


def test_key_names_cannot_impersonate_guests():
    with pytest.raises(ValueError):
        Settings.load(env={"API_KEYS": "k:guest-0123456789abcdef"})
