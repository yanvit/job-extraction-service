"""Оновлення вакансій за розкладом (agent/vacancy_refresh.py) і живий режим бази — без мережі й без LLM.

    python -m pytest agent/test_vacancy_refresh.py -q
"""
from __future__ import annotations

import json

import pytest

from agent import ats, vacancy_db
from agent.vacancy_refresh import load_state, refresh, run, save_state

BODY = "We build zqxfixture agents for customers. " * 30          # > ats.MIN_TEXT


def gh(*jobs) -> dict:
    return {"jobs": [{"id": jid, "title": title, "location": {"name": "London"}, "first_published": "2026-11-20T00:00:00Z",
                      "absolute_url": f"https://job-boards.greenhouse.io/acme/jobs/{jid}", "content": body or BODY}
                     for jid, title, body in jobs]}


BOARDS = {"gh": ["acme"]}


class FakeExtract:
    def __init__(self, fail: set[str] = frozenset()):
        self.calls, self.fail = [], fail

    def __call__(self, vid, text):
        self.calls.append(vid)
        if vid in self.fail:
            return None, 0.001
        return {"seniority": "senior", "work_format": "hybrid", "english": "C1", "salary_min": None,
                "salary_max": None, "experience_years": 3, "cities": "London", "company_type": "product",
                "domain": None, "skills": [{"name": "Python", "required": True}]}, 0.0012


def fetch_from(boards: dict):
    def fetch(src, co):
        v = boards[f"{src}:{co}"]
        if isinstance(v, Exception):
            raise v
        return v
    return fetch


def vid(jid: str) -> str:
    return ats.vacancy_id("acme", jid)


def test_new_vacancies_are_extracted_and_unchanged_ones_are_not():
    state, ex = {}, FakeExtract()
    feed = gh(("1", "AI Engineer", None), ("2", "Forward Deployed Engineer", None), ("3", "Product Manager, AI", None))
    rep = refresh(state, fetch=fetch_from({"gh:acme": feed}), extract=ex, today="2026-12-08", boards=BOARDS)
    assert rep.new == 2 and set(state) == {vid("1"), vid("2")}     # PM — не інженерна роль, не береться
    assert state[vid("2")]["keyword"] == "Forward Deployed Engineer" and state[vid("1")]["first_seen"] == "2026-12-08"
    rep = refresh(state, fetch=fetch_from({"gh:acme": feed}), extract=ex, today="2026-12-09", boards=BOARDS)
    assert rep.new == rep.updated == 0 and len(ex.calls) == 2      # без змін — без виклику LLM
    assert state[vid("1")]["last_seen"] == "2026-12-09" and state[vid("1")]["first_seen"] == "2026-12-08"


def test_changed_text_is_re_extracted_and_keeps_first_seen():
    state, ex = {}, FakeExtract()
    refresh(state, fetch=fetch_from({"gh:acme": gh(("1", "AI Engineer", None))}), extract=ex, today="2026-12-08", boards=BOARDS)
    rep = refresh(state, fetch=fetch_from({"gh:acme": gh(("1", "AI Engineer", BODY + " Now remote."))}), extract=ex,
                  today="2026-12-09", boards=BOARDS)
    assert rep.updated == 1 and len(ex.calls) == 2 and state[vid("1")]["first_seen"] == "2026-12-08"


def test_vacancy_gone_from_board_is_closed_and_can_reopen():
    state, ex = {}, FakeExtract()
    both = gh(("1", "AI Engineer", None), ("2", "ML Engineer", None))
    refresh(state, fetch=fetch_from({"gh:acme": both}), extract=ex, today="2026-12-08", boards=BOARDS)
    rep = refresh(state, fetch=fetch_from({"gh:acme": gh(("1", "AI Engineer", None))}), extract=ex, today="2026-12-09",
                  boards=BOARDS)
    assert rep.closed == 1 and state[vid("2")]["closed_at"] == "2026-12-09" and rep.open_total == 1
    rep = refresh(state, fetch=fetch_from({"gh:acme": both}), extract=ex, today="2026-12-10", boards=BOARDS)
    assert rep.reopened == 1 and state[vid("2")]["closed_at"] is None and len(ex.calls) == 2


@pytest.mark.parametrize("broken", [OSError("timeout"), {"jobs": []}, ["not", "a", "board"]])
def test_failed_or_empty_board_never_closes_its_vacancies(broken):
    state = {}
    refresh(state, fetch=fetch_from({"gh:acme": gh(("1", "AI Engineer", None))}), extract=FakeExtract(),
            today="2026-12-08", boards=BOARDS)
    rep = refresh(state, fetch=fetch_from({"gh:acme": broken}), extract=FakeExtract(), today="2026-12-09", boards=BOARDS)
    assert "gh:acme" in rep.boards_failed and rep.closed == 0 and state[vid("1")]["closed_at"] is None
    assert state[vid("1")]["last_seen"] == "2026-12-08"              # «востаннє бачили» не підробляємо


def test_one_broken_board_does_not_stop_the_others():
    boards = {"gh": ["acme", "other"]}
    rep = refresh({}, fetch=fetch_from({"gh:acme": OSError("down"), "gh:other": gh(("9", "AI Engineer", None))}),
                  extract=FakeExtract(), today="2026-12-08", boards=boards)
    assert rep.boards_ok == ["gh:other"] and rep.new == 1


def test_per_run_limits_defer_the_rest_to_next_run():
    feed = gh(*[(str(i), "AI Engineer", BODY + str(i)) for i in range(5)])
    state, ex = {}, FakeExtract()
    rep = refresh(state, fetch=fetch_from({"gh:acme": feed}), extract=ex, today="2026-12-08", max_new=2, boards=BOARDS)
    assert (rep.new, rep.deferred, len(state)) == (2, 3, 2)
    rep = refresh(state, fetch=fetch_from({"gh:acme": feed}), extract=ex, today="2026-12-09", max_new=10,
                  max_cost_usd=0.0025, boards=BOARDS)                 # стеля витрат: 0.0012 × 3 > 0.0025
    assert rep.new == 2 and rep.deferred == 1 and rep.closed == 0


def test_failed_extraction_is_skipped_not_stored():
    rep = refresh(state := {}, fetch=fetch_from({"gh:acme": gh(("1", "AI Engineer", None))}),
                  extract=FakeExtract(fail={vid("1")}), today="2026-12-08", boards=BOARDS)
    assert rep.extract_failed == 1 and state == {}


def test_texts_are_cleaned_of_emails():
    feed = gh(("1", "AI Engineer", BODY + " Contact jobs@acme.com"))
    refresh(state := {}, fetch=fetch_from({"gh:acme": feed}), extract=FakeExtract(), today="2026-12-08", boards=BOARDS)
    assert "@acme.com" not in state[vid("1")]["text"] and "[REMOVED]" in state[vid("1")]["text"]


def test_first_run_seeds_from_snapshot_so_vanished_snapshot_vacancies_close(tmp_path):
    seed = tmp_path / "ai.jsonl"
    seed.write_text(json.dumps({"id": "ats-acme-0badc0de", "source": "greenhouse", "title": "AI Engineer",
                                "text": "old", "keyword": "AI Engineer", "published": "2026-10-01"}) + "\n"
                    + json.dumps({"id": "djinni-1", "source": "djinni", "title": "x", "text": "y"}) + "\n")
    state = load_state(tmp_path / "none.jsonl", seed=seed)
    assert list(state) == ["ats-acme-0badc0de"]                     # Djinni за розкладом не опитуємо — не seed'имо
    rep = refresh(state, fetch=fetch_from({"gh:acme": gh(("1", "AI Engineer", None))}), extract=FakeExtract(),
                  today="2026-12-08", boards=BOARDS)
    assert rep.closed == 1 and state["ats-acme-0badc0de"]["closed_at"] == "2026-12-08"
    save_state(state, tmp_path / "s.jsonl")
    assert load_state(tmp_path / "s.jsonl") == state


# ------------------------------------------------------------------ живий режим бази -----------------------------
def live_db(tmp_path, closed: bool):
    state = {}
    refresh(state, fetch=fetch_from({"gh:acme": gh(("1", "AI Engineer", None), ("2", "ML Engineer", None))}),
            extract=FakeExtract(), today="2026-12-08", boards=BOARDS)
    if closed:
        state[vid("2")]["closed_at"] = "2026-12-09"
    save_state(state, tmp_path / "live.jsonl")
    db = tmp_path / "live.sqlite"
    vacancy_db.build(db, live_state=tmp_path / "live.jsonl")
    return vacancy_db.VacancyStore(db, live_state=tmp_path / "live.jsonl")


def test_live_db_hides_closed_from_search_but_get_shows_closed_at(tmp_path):
    store = live_db(tmp_path, closed=True)
    ids = {v["id"] for v in store.find(keyword="zqxfixture", limit=20)["vacancies"]}
    assert ids == {vid("1")}
    assert store.get(vid("2"))["closed_at"] == "2026-12-09"
    assert "closed_at" not in store.get(vid("1"))                  # відкрита — без ключа, як у знімку
    assert store.get(vid("1"))["snapshot_at"] == "2026-12-08"       # = коли востаннє бачили відкритою
    assert store.get(vid("1"))["verified_open_at"] == "2026-12-08" and "verified_open_at" not in store.get(vid("2"))
    assert store.find(keyword="zqxfixture")["vacancies"][0]["verified_open_at"] == "2026-12-08"
    snap = store.find(stack="Python", limit=1)["vacancies"][0]      # вакансія знімка — без живих полів
    assert "verified_open_at" not in snap and "closed_at" not in snap


def test_store_picks_up_rebuilt_db_without_restart(tmp_path):
    store = live_db(tmp_path, closed=False)
    assert store.find(keyword="zqxfixture")["total"] == 2
    state = load_state(tmp_path / "live.jsonl")
    state[vid("2")]["closed_at"] = "2026-12-09"
    save_state(state, tmp_path / "live.jsonl")
    import os
    vacancy_db.build(tmp_path / "live.sqlite", live_state=tmp_path / "live.jsonl")
    st = (tmp_path / "live.sqlite").stat()
    os.utime(tmp_path / "live.sqlite", (st.st_atime, st.st_mtime + 5))   # гарантовано інший mtime на швидкій ФС
    assert store.find(keyword="zqxfixture")["total"] == 1


def test_snapshot_mode_ignores_live_file(tmp_path, monkeypatch):
    monkeypatch.delenv("VACANCY_LIVE", raising=False)
    assert vacancy_db.default_paths() == (vacancy_db.DB_PATH, None)
    monkeypatch.setenv("VACANCY_LIVE", "1")
    assert vacancy_db.default_paths() == (vacancy_db.LIVE_DB_PATH, vacancy_db.LIVE_STATE)


def test_run_saves_state_and_rebuilds(tmp_path, monkeypatch):
    built = []
    monkeypatch.setattr(vacancy_db, "build", lambda db, live_state=None: built.append(live_state) or 0)
    rep = run(state_path=tmp_path / "s.jsonl", fetch=fetch_from({f"{s}:{c}": gh(("1", "AI Engineer", None))
                                                                for s, cs in ats.BOARDS.items() for c in cs}),
              extract=FakeExtract())
    assert (tmp_path / "s.jsonl").exists() and built == [tmp_path / "s.jsonl"] and rep.new >= 1


# ------------------------------------------------------------------ завантаження board'а ---------------------------
class _Resp:
    def __init__(self, body: bytes):
        self.body = body

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def read(self):
        return self.body


def test_fetch_board_retries_transient_errors_but_not_4xx():
    import http.client
    import urllib.error
    calls = []

    def flaky(req, timeout):
        calls.append(1)
        if len(calls) < 3:
            raise http.client.IncompleteRead(b"partial", 100)
        return _Resp(b'{"jobs": []}')
    assert ats.fetch_board("gh", "acme", opener=flaky, sleep=lambda s: None) == {"jobs": []} and len(calls) == 3

    def gone(req, timeout):
        calls.append(1)
        raise urllib.error.HTTPError(req.full_url, 404, "not found", {}, None)
    calls.clear()
    with pytest.raises(urllib.error.HTTPError):
        ats.fetch_board("gh", "acme", opener=gone, sleep=lambda s: None)
    assert len(calls) == 1


def test_live_fields_survive_the_tool_output_schema(tmp_path):
    """Executor пропускає результат через Pydantic-схему (agent/tools.py): поля живого режиму мають дійти до моделі,
    а у знімку — не з'являтись (інакше змінився б вихід інструмента для всіх задач evals)."""
    from agent.tools import FindVacanciesOut, VacancyFull
    store = live_db(tmp_path, closed=True)
    found = FindVacanciesOut.model_validate(store.find(keyword="zqxfixture")).model_dump()
    assert found["vacancies"][0]["verified_open_at"] == "2026-12-08"
    assert VacancyFull.model_validate(store.get(vid("2"))).model_dump()["closed_at"] == "2026-12-09"
    snap = store.get("djinni-827023")
    assert list(VacancyFull.model_validate(snap).model_dump()) == [k for k in VacancyFull.model_fields
                                                                    if k not in ("verified_open_at", "closed_at")]


def test_vacancy_without_skills_is_re_extracted_once():
    """Записи, витягнуті до появи навичок (і без них у знімку), добираються повторним витягуванням — один раз."""
    state, ex = {}, FakeExtract()
    feed = fetch_from({"gh:acme": gh(("1", "AI Engineer", None))})
    refresh(state, fetch=feed, extract=ex, today="2026-12-08", boards=BOARDS, known_skills=set())
    del state[vid("1")]["fields"]["skills"]
    rep = refresh(state, fetch=feed, extract=ex, today="2026-12-09", boards=BOARDS, known_skills=set())
    assert rep.updated == 1 and state[vid("1")]["fields"]["skills"] == [{"name": "Python", "required": True}]
    refresh(state, fetch=feed, extract=ex, today="2026-12-10", boards=BOARDS, known_skills=set())
    del state[vid("1")]["fields"]["skills"]
    rep = refresh(state, fetch=feed, extract=ex, today="2026-12-11", boards=BOARDS, known_skills={vid("1")})
    assert rep.updated == 0 and len(ex.calls) == 2           # навички є у знімку — повторно не витягуємо
