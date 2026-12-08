"""Сповіщення через API (GET/POST/DELETE /v1/alerts) і save_alert у /v1/ask — без мережі й LLM.

    python -m pytest api/test_alerts.py -q
"""
from __future__ import annotations

from agent.test_agent import text, tool_results, use
from api.test_api import KEY, OTHER, Env, _clean  # noqa: F401 — той самий стенд і очищення overrides


def test_alert_crud_is_per_client(tmp_path):
    e = Env(tmp_path)
    r = e.post("/v1/alerts", {"stack": "Python", "work_format": "remote"})
    assert r.status_code == 200 and r.json()["status"] == "saved" and r.json()["matching_now"] > 0
    got = e.get("/v1/alerts").json()
    assert got["alerts"][0]["criteria"] == {"stack": "Python", "work_format": "remote"} and got["new"] == []
    assert e.get("/v1/alerts", key=OTHER).json()["alerts"] == []               # bob не бачить сповіщень alice
    aid = got["alerts"][0]["alert_id"]
    assert e.client.delete(f"/v1/alerts/{aid}", headers={"X-API-Key": OTHER}).json()["status"] == "absent"
    assert e.client.delete(f"/v1/alerts/{aid}", headers={"X-API-Key": KEY}).json()["status"] == "deleted"
    assert e.get("/v1/alerts").json()["alerts"] == []


def test_bad_alerts_are_422(tmp_path):
    e = Env(tmp_path)
    assert e.post("/v1/alerts", {}).status_code == 422                          # без критеріїв
    assert e.post("/v1/alerts", {"stack": "Python", "email": "x@y.z"}).status_code == 422   # зайве поле
    assert e.post("/v1/alerts", {"min_score": 70}).status_code == 422          # поріг балу без резюме
    assert e.post("/v1/alerts", {"seniority": "guru"}).status_code == 422
    assert e.client.get("/v1/alerts").status_code == 401


def test_agent_saves_alert_through_ask(tmp_path):
    e = Env(tmp_path, [use("save_alert", {"stack": "Python", "seniority": "senior"}), text("Стежу за новими.")])
    r = e.post("/v1/ask", {"question": "Повідомляй про нові вакансії senior Python"})
    assert r.status_code == 200 and r.json()["tools"][0]["tool"] == "save_alert" and r.json()["tools"][0]["ok"]
    assert '"status": "saved"' in tool_results(e.llm, 1)[0]["content"]
    assert e.get("/v1/alerts").json()["alerts"][0]["criteria"] == {"stack": "Python", "seniority": "senior"}
    assert (tmp_path / "memory" / "alice.alerts.json").exists()
