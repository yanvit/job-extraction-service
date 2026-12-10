"""Видалення даних клієнта і очищення покинутих файлів гостей — без мережі й LLM.

    python -m pytest api/test_privacy.py -q
"""
from __future__ import annotations

import os
import time

from api import privacy, store
from api.test_api import KEY, OTHER, _clean  # noqa: F401 — той самий стенд і очищення overrides
from api.test_cv import CV, cv_env


def test_erase_removes_only_this_clients_files(tmp_path):
    for name in ("alice.json", "alice.cv.json", "alice.alerts.json", "bob.cv.json"):
        (tmp_path / name).write_text("{}")
    out = privacy.erase_client("alice", tmp_path)
    assert out == {"memory": True, "cv": True, "alerts": True}
    assert sorted(p.name for p in tmp_path.iterdir()) == ["bob.cv.json"]
    assert privacy.erase_client("alice", tmp_path) == {"memory": False, "cv": False, "alerts": False}   # повторно — нічого


def test_erase_rejects_path_tricks(tmp_path):
    for bad in ("../x", "a/b", "", "x" * 65):
        try:
            privacy.erase_client(bad, tmp_path)
        except ValueError:
            continue
        raise AssertionError(f"{bad!r} accepted")


def test_purge_guests_deletes_only_old_guest_files(tmp_path):
    old, now = time.time() - 3 * 86400, time.time()
    names = {"guest-0123456789abcdef.cv.json": old, "guest-0123456789abcdef.json": old, "guest-fedcba9876543210.alerts.json": old,
             "guest-aaaaaaaaaaaaaaaa.cv.json": now,              # свіжий — гість ще може повернутись
             "alice.cv.json": old, "guest-notes.txt": old, "guest-xyz.cv.json": old}   # не гості за іменем — не чіпаємо
    for n, t in names.items():
        p = tmp_path / n
        p.write_text("{}")
        os.utime(p, (t, t))
    assert privacy.purge_guests(tmp_path, 86400 + 3600) == 3
    assert sorted(p.name for p in tmp_path.iterdir()) == sorted(
        ["guest-aaaaaaaaaaaaaaaa.cv.json", "alice.cv.json", "guest-notes.txt", "guest-xyz.cv.json"])
    assert privacy.purge_guests(tmp_path / "missing", 10) == 0


def test_delete_my_data_endpoint_clears_profile_and_sessions_for_that_client_only(tmp_path):
    e = cv_env(tmp_path)
    e.post("/v1/cv", {"text": CV})
    e.run(store.session_save(e.redis, "alice", "s1", [{"role": "user", "content": "hi"}], 20, 3600))
    e.run(store.session_save(e.redis, "bob", "s1", [{"role": "user", "content": "hi"}], 20, 3600))
    assert e.get("/v1/cv").status_code == 200
    r = e.client.delete("/v1/me/data", headers={"X-API-Key": KEY})
    assert r.status_code == 200 and r.json()["deleted"] == {"memory": False, "cv": True, "alerts": False, "sessions": 1}
    assert e.get("/v1/cv").status_code == 404
    assert e.run(store.session_load(e.redis, "alice", "s1")) == [] and e.run(store.session_load(e.redis, "bob", "s1")) != []
    assert e.client.delete("/v1/me/data").status_code == 401           # без ключа — відмова
    assert e.client.delete("/v1/me/data", headers={"X-API-Key": OTHER}).json()["deleted"]["cv"] is False
