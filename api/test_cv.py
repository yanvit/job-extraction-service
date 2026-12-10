"""Резюме через API (POST/GET/DELETE /v1/cv) і підбір під нього в /v1/ask — без мережі й LLM.

    python -m pytest api/test_cv.py -q
"""
from __future__ import annotations

import base64
import json

from agent.test_agent import text, tool_results, use
from api import store
from api.test_api import KEY, OTHER, Env, _clean  # noqa: F401 — той самий стенд і очищення overrides
from api.test_guest import login

CV = ("Олена Коваль, olena.koval@example.com, +380 67 123 45 67\n"
      + "Senior Python Developer, 6 years. Django, FastAPI, PostgreSQL, Docker, AWS. English B2. " * 4)
PROFILE = {"skills": ["Python", "Django", "FastAPI", "PostgreSQL", "Docker", "AWS"], "experience_years": 6,
           "seniority": "senior", "english": "B2", "roles": ["Python"], "work_format": ["remote"]}


def cv_env(tmp_path, replies=(), **kw):
    e = Env(tmp_path, replies or [text("ok")] * 5, **kw)
    e.sent = []

    def fake(t):
        e.sent.append(t)
        return dict(PROFILE), 0.0011
    e.svc.cv_extract = fake
    return e


def test_upload_stores_profile_only_and_counts_cost(tmp_path):
    e = cv_env(tmp_path)
    r = e.post("/v1/cv", {"text": CV})
    assert r.status_code == 200 and r.json()["profile"]["seniority"] == "senior" and r.json()["cost_usd"] == 0.0011
    assert "example.com" not in e.sent[0] and "123 45 67" not in e.sent[0]        # контакти не йдуть у модель
    saved = (tmp_path / "memory" / "alice.cv.json").read_text(encoding="utf-8")
    assert "Олена" not in saved and "Senior Python Developer, 6 years" not in saved   # лише профіль, без тексту
    assert e.run(store.budget_spent(e.redis, "alice"))[0] == 0.0011
    assert e.get("/v1/cv").json()["profile"]["skills"][0] == "Python"


def test_cv_is_per_client_and_can_be_deleted(tmp_path):
    e = cv_env(tmp_path)
    e.post("/v1/cv", {"text": CV})
    assert e.get("/v1/cv", key=OTHER).status_code == 404                        # bob не бачить резюме alice
    assert e.client.delete("/v1/cv", headers={"X-API-Key": KEY}).json() == {"deleted": True}
    assert e.get("/v1/cv").status_code == 404


def test_bad_uploads_are_422_and_cost_nothing(tmp_path):
    e = cv_env(tmp_path)
    assert e.post("/v1/cv", {"text": "short"}).status_code == 422
    assert e.post("/v1/cv", {}).status_code == 422
    assert e.post("/v1/cv", {"text": CV, "pdf_base64": "AA=="}).status_code == 422
    assert e.post("/v1/cv", {"pdf_base64": "@@not base64@@"}).status_code == 422
    assert e.post("/v1/cv", {"pdf_base64": base64.b64encode(b"%PDF-1.4 junk").decode()}).status_code == 422
    assert e.post("/v1/cv", {"text": CV, "name": "x"}).status_code == 422       # зайві поля — відмова
    assert e.sent == [] and e.run(store.budget_spent(e.redis, "alice"))[0] == 0


def test_upload_needs_a_key_and_respects_budget(tmp_path):
    e = cv_env(tmp_path, daily_budget_usd=0.001)
    assert e.post("/v1/cv", {"text": CV}, key=None).status_code == 401
    assert e.post("/v1/cv", {"text": CV}).status_code == 200
    assert e.post("/v1/cv", {"text": CV}).status_code == 429                    # бюджет вичерпано першим завантаженням


def test_guest_upload_counts_into_guest_pool(tmp_path):
    e = cv_env(tmp_path, guest=True)
    c = login(e)
    assert c.post("/v1/cv", json={"text": CV}).status_code == 200
    from api.settings import GUEST_POOL
    assert e.run(store.budget_spent(e.redis, GUEST_POOL))[0] == 0.0011


def test_ask_matches_against_the_uploaded_cv_and_is_not_cached(tmp_path):
    e = cv_env(tmp_path, [use("match_vacancies", {"limit": 3}), text("Найкраще — djinni-855855 (95/100)."),
                          use("match_vacancies", {"limit": 3}), text("Знову те саме.")])
    e.post("/v1/cv", {"text": CV})
    r = e.post("/v1/ask", {"question": "Що мені підходить під моє резюме?"})
    assert r.status_code == 200 and r.json()["cached"] is False
    out = json.loads(tool_results(e.llm, 1)[0]["content"])
    assert out["profile"]["seniority"] == "senior" and out["returned"] == 3 and out["matches"][0]["score"] > 50
    r2 = e.post("/v1/ask", {"question": "Що мені підходить під моє резюме?"})
    assert r2.json()["cached"] is False                                          # відповідь залежить від резюме


def test_ask_without_cv_gets_hint(tmp_path):
    e = cv_env(tmp_path, [use("match_vacancies", {}), text("Завантажте резюме в панелі «Моє CV».")])
    e.post("/v1/ask", {"question": "Що мені підходить?"})
    content = tool_results(e.llm, 1)[0]["content"]
    assert "[guard]" not in content                     # наша підказка — не ін'єкція: дії не вимикаються
    out = json.loads(content)
    assert out["profile"] is None and "CV" in out["hint"]


def test_patch_edits_profile_by_hand_for_free(tmp_path):
    e = cv_env(tmp_path)
    assert e.client.patch("/v1/cv", json={"skills": ["Go"]}, headers={"X-API-Key": KEY}).status_code == 404   # ще немає CV
    e.post("/v1/cv", {"text": CV})
    r = e.client.patch("/v1/cv", json={"skills": ["Python", "python", "Go"], "english": "C1"}, headers={"X-API-Key": KEY})
    p = r.json()["profile"]
    assert r.status_code == 200 and p["skills"] == ["Python", "Go"] and p["english"] == "C1" and p["seniority"] == "senior"
    assert r.json()["cost_usd"] == 0.0 and e.get("/v1/cv").json()["profile"]["skills"] == ["Python", "Go"]
    assert len(e.sent) == 1 and e.run(store.budget_spent(e.redis, "alice"))[0] == 0.0011   # правка нічого не коштує
    assert e.client.patch("/v1/cv", json={"roles": ["x"]}, headers={"X-API-Key": KEY}).status_code == 422   # зайві поля — відмова
    assert e.client.patch("/v1/cv", json={"skills": ["Go"]}).status_code == 401
    assert e.client.patch("/v1/cv", json={"skills": ["Go"]}, headers={"X-API-Key": OTHER}).status_code == 404   # чуже CV недоступне


def test_matches_endpoint_is_free_deterministic_and_follows_profile_edits(tmp_path):
    e = cv_env(tmp_path)
    assert e.get("/v1/matches").status_code == 404                             # без резюме — 404, не порожній список
    e.post("/v1/cv", {"text": CV})
    spent = e.run(store.budget_spent(e.redis, "alice"))[0]
    r = e.get("/v1/matches?limit=3")
    assert r.status_code == 200
    d = r.json()
    assert d["weights"] == {"skills": 50, "role": 15, "seniority": 15, "experience": 10, "english": 10}
    assert 0 < len(d["matches"]) <= 3 and d["scored"] >= len(d["matches"])
    top = d["matches"][0]
    assert set(top["parts"]) == set(d["weights"]) and top["score"] >= d["matches"][-1]["score"]
    assert all(k in top for k in ("id", "title", "matched_required", "missing_required", "blockers", "notes"))
    assert e.get("/v1/matches?limit=3").json()["matches"] == d["matches"]       # детерміновано
    e.client.patch("/v1/cv", json={"skills": ["COBOL"], "seniority": "trainee"}, headers={"X-API-Key": KEY})
    d2 = e.get("/v1/matches?limit=3").json()
    assert d2["matches"][0]["score"] < top["score"]                              # правка профілю міняє бал
    assert e.run(store.budget_spent(e.redis, "alice"))[0] == spent               # і нічого не коштує
    assert e.get("/v1/matches", key=OTHER).status_code == 404                    # чуже резюме недоступне
    assert e.client.get("/v1/matches").status_code == 401
