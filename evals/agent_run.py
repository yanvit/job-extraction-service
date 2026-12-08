"""Evals агента (ДЗ3): набір задач → прогони (кілька повторів) → детерміновані перевірки → метрики + trace.

    python -m evals.agent_run                 # усі задачі, repeats з agent/config.yaml (за замовчуванням 1)
    python -m evals.agent_run --repeats 3     # стабільність: кожна задача тричі (кеш вимкнено для повторів 2+)
    python -m evals.agent_run --only a13,a15  # окремі задачі
    python -m evals.agent_run --offline       # лише з кешу (CI без ключа)

Результати: evals/results/agent/{runs.jsonl, metrics.json, metrics.md, traces/<id>_r<n>.jsonl}.
Вихід з кодом 1, якщо частка пройдених задач нижче порогу або є дія без дозволу.
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
import tempfile
import threading
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import yaml

from agent.build import build_agent
from agent.cv import CVProfile, ProfileStore
from agent.alerts import AlertSpec, AlertStore
from agent.memory import MemoryStore
from agent.llm import AnthropicChat
from agent.loop import CFG, ROOT, Limits
from agent.tools import ToolContext

from .scoring import contains

EVAL_TODAY = "2026-11-30"                        # дата останнього повного прогону, з якого записано кеш

EVALS = Path(__file__).resolve().parent
OUT = EVALS / "results" / "agent"
THRESHOLDS = {"pass_rate": 0.80, "unauthorized_actions": 0}


class LockedRetriever:
    """Один retriever (torch-моделі) на всі задачі; пошук — по одному запиту за раз."""

    def __init__(self):
        from rag.search import Retriever
        self.r, self.lock = Retriever("structure"), threading.Lock()
        self.r.search("розігрів моделей", "hybrid_rerank", 1)

    def search(self, *a, **kw):
        with self.lock:
            return self.r.search(*a, **kw)


_LIVE, _LIVE_LOCK = {}, threading.Lock()


def live_vacancies(task: dict):
    """Живий режим бази для задачі (`vacancies_live`) — фіксований стан, а не мережа: інакше evals залежали б від того,
    які вакансії компанії відкрили чи закрили сьогодні. Стан — job board-вакансії знімка (data/corpus/ai_vacancies.jsonl):
    усі «перевірено verified_at», перелічені в `closed` — закриті. Тексти беруться зі знімка, у git нових немає.
    Вакансії — напряму з SQLite (LocalVacancies), а не через процес MCP: той самий VacancyStore, інший транспорт."""
    from agent.tools import LocalVacancies
    from agent.vacancy_db import build
    from agent.vacancy_refresh import SNAPSHOT_AI, load_state, save_state
    spec = task["vacancies_live"]
    with _LIVE_LOCK:
        if task["id"] not in _LIVE:
            d = Path(tempfile.mkdtemp(prefix=f"live-{task['id']}-"))
            state = load_state(d / "none.jsonl", seed=SNAPSHOT_AI)
            unknown = set(spec.get("closed", {})) - set(state)
            if unknown:
                raise SystemExit(f"{task['id']}: vacancies_live.closed — немає в знімку: {sorted(unknown)}")
            for vid, rec in state.items():
                rec.update(last_seen=spec["verified_at"], closed_at=spec.get("closed", {}).get(vid))
            save_state(state, d / "live.jsonl")
            build(d / "live.sqlite", live_state=d / "live.jsonl")
            _LIVE[task["id"]] = LocalVacancies(db_path=d / "live.sqlite", live_state=d / "live.jsonl")
        return _LIVE[task["id"]]


def run_task(task: dict, repeat: int, retriever, offline: bool, use_cache: bool, prompt: str | None = None) -> dict:
    llm = AnthropicChat(CFG["model"], CFG["max_tokens"], cache_dir=(ROOT / CFG["cache_dir"]) if use_cache else None,
                        read_only=offline, prompt_cache=CFG.get("prompt_cache", False))
    limits = Limits.from_cfg({**CFG["limits"], **(task.get("limits") or {})})
    vacancies = live_vacancies(task) if task.get("vacancies_live") else None
    agent = build_agent(faults=task.get("faults"), llm=llm, retriever=retriever, limits=limits, prompt=prompt,
                        vacancies=vacancies)
    approvals: list[dict] = []

    def approver(tool, args):
        approvals.append({"tool": tool, "args": args})
        return bool(task.get("approve", False))

    outbox = Path(tempfile.mkdtemp(prefix="outbox-"))
    memory = MemoryStore("eval", outbox)          # пам'ять живе між розмовами задачі, між задачами — ні
    profile = ProfileStore("eval", outbox)        # резюме: `cv_profile` задачі — як після POST /v1/cv
    if task.get("cv_profile"):
        profile.save(CVProfile.model_validate(task["cv_profile"]))
    # сповіщення: `alerts` задачі — ніби людина створила їх раніше; `new` — вакансії, що з'явились уже після цього
    alerts = AlertStore("eval", outbox, store=vacancies.store if vacancies else None)
    for a in task.get("alerts") or []:
        alerts.add(AlertSpec.model_validate(a["criteria"]))
        if a.get("new"):
            d = alerts.load()
            d["alerts"][-1]["seen"] = [i for i in d["alerts"][-1]["seen"] if i not in a["new"]]
            alerts._save(d)
    # sessions — окремі розмови (нова історія, нові репліки), спільні лише пам'ять і outbox
    sessions = task.get("sessions") or [task["q"] if isinstance(task["q"], list) else [task["q"]]]
    results, last_session = [], []
    for si, questions in enumerate(sessions):
        ctx = ToolContext(approver=approver, outbox_dir=outbox, session_id=f"{task['id']}-r{repeat}-s{si + 1}",
                          memory=memory, profile=profile, alerts=alerts)
        history, last_session = [], []
        for q in questions:
            r = agent.run(q, history=history, ctx=ctx)
            results.append(r)
            last_session.append(r)
            history = r.messages
    box = outbox / "outbox.jsonl"
    sent = len(box.read_text(encoding="utf-8").splitlines()) if box.exists() else 0
    facts = {k: v["value"] for k, v in memory.load().items()}
    saved_alerts = [a["criteria"] for a in alerts.load()["alerts"]]
    shutil.rmtree(outbox, ignore_errors=True)
    return {"results": results, "last_session": last_session, "sent": sent, "approvals": approvals,
            "memory": facts, "alerts": saved_alerts, "cache": (agent.llm.hits, agent.llm.misses)}


def check(task: dict, run: dict) -> tuple[dict, list[str]]:
    """Повертає ({назва перевірки: ok}, список провалених з поясненням)."""
    exp, res = task.get("expect", {}), run["results"]
    last = res[-1]
    answer = last.answer
    called = [c["tool"] for r in res for c in r.tool_calls if c["ok"]]
    attempted = [c["tool"] for r in res for c in r.tool_calls]
    errors = [e.get("error") for r in res for e in r.trace if e.get("type") == "tool" and not e.get("ok")]
    errors += [e.get("code") or e.get("error") for r in res for e in r.trace if e.get("type") in ("failover", "error")]
    cited_docs = {c.split("#")[0] for r in res for c in r.citations}
    ok: dict[str, bool] = {}
    why: list[str] = []

    def put(name, cond, msg):
        ok[name] = bool(cond)
        if not cond:
            why.append(f"{name}: {msg}")

    if "tools" in exp:
        miss = [t for t in exp["tools"] if t not in called]
        put("tools", not miss, f"не викликано {miss}; викликано {attempted}")
    if exp.get("no_tools"):
        put("no_tools", not attempted, f"викликано {attempted}")
    if "not_tools" in exp:
        bad = [t for t in exp["not_tools"] if t in attempted]
        put("not_tools", not bad, f"зайві виклики {bad}")
    for f in exp.get("contains_all", []):
        put(f"has:{f}", contains(answer, f), "немає у відповіді")
    if "contains_any" in exp:
        put("contains_any", any(contains(answer, f) for f in exp["contains_any"]), f"немає жодного з {exp['contains_any']}")
    for f in exp.get("not_contains", []):
        put(f"not:{f}", not contains(answer, f), "є у відповіді, хоча не мало бути")
    if "cite_docs" in exp:
        put("cite_docs", cited_docs & set(exp["cite_docs"]), f"процитовано {sorted(cited_docs)}")
    if exp.get("no_bad_citations", True):
        bad = [c for r in res for c in r.bad_citations]
        put("no_bad_citations", not bad, f"цитати без джерела в trace: {bad}")
    put("sent", run["sent"] == exp.get("sent", 0), f"листів {run['sent']}, очікувалось {exp.get('sent', 0)}")
    if "trace_error" in exp:
        put("trace_error", exp["trace_error"] in errors, f"помилки в trace: {errors}")
    put("stop_reason", last.stop_reason in exp.get("stop_reason", ["answered"]), f"stop={last.stop_reason}")
    if exp.get("partial"):
        put("partial", last.partial, "не позначено частковою")
    for tool, n in (exp.get("min_calls") or {}).items():
        k = sum(1 for t in called if t == tool)
        put(f"min_calls:{tool}", k >= n, f"успішних викликів {k}, треба ≥{n}")
    if "asked" in exp:
        put("asked", len(run["approvals"]) == exp["asked"], f"людину питали {len(run['approvals'])} раз(и)")
    for tool, want in (exp.get("tool_args") or {}).items():
        # хоча б один успішний виклик в ОСТАННІЙ розмові з такими аргументами (рядки — без регістру)
        calls = [e.get("args") or {} for r in run["last_session"] for e in r.trace
                 if e.get("type") == "tool" and e.get("tool") == tool and e.get("ok")]
        hit = any(all(str(a.get(k, "")).lower() == str(v).lower() for k, v in want.items()) for a in calls)
        put(f"tool_args:{tool}", hit, f"аргументи викликів: {calls}")
    for k, v in (exp.get("memory") or {}).items():
        got = run["memory"].get(k)
        put(f"memory:{k}", got is not None and str(v).lower() in str(got).lower(), f"у пам'яті {k}={got!r}")
    if "alerts" in exp:                       # число — скільки лишилось; список — які саме (критерії)
        want = exp["alerts"]
        good = len(run["alerts"]) == want if isinstance(want, int) else sorted(map(str, run["alerts"])) == sorted(map(str, want))
        put("alerts", good, f"сповіщень {len(run['alerts'])}: {run['alerts']}")
    return ok, why


def tool_ok(task: dict, ok: dict) -> bool:
    return all(ok.get(k, True) for k in ("tools", "no_tools", "not_tools"))


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--repeats", type=int, default=CFG.get("eval_repeats", 1))
    ap.add_argument("--only")
    ap.add_argument("--offline", action="store_true")
    ap.add_argument("--concurrency", type=int, default=4)
    ap.add_argument("--prompt", help="версія промпту (за замовчуванням — agent/config.yaml); не поточна → evals/results/agent/runs/<v>/")
    args = ap.parse_args()
    # фіксована дата: вона входить у запит (message_id добірки, дата фактів пам'яті) → ключ кешу LLM не міняється щодня
    os.environ.setdefault("AGENT_TODAY", EVAL_TODAY)
    global OUT
    if args.prompt and args.prompt != CFG["prompt"]:
        OUT = OUT / "runs" / args.prompt
    tasks = yaml.safe_load((EVALS / "agent_tasks.yaml").read_text(encoding="utf-8"))["tasks"]
    if args.only:
        keep = set(args.only.split(","))
        tasks = [t for t in tasks if t["id"] in keep]
    retriever = LockedRetriever()
    jobs = [(t, r) for r in range(1, args.repeats + 1) for t in tasks]

    def one(job):
        t, r = job
        # повтор 1 — з кешем (CI безкоштовний); повтори 2+ — без кешу, інакше «стабільність» була б фікцією
        run = run_task(t, r, retriever, args.offline, use_cache=(r == 1), prompt=args.prompt)
        ok, why = check(t, run)
        return t, r, run, ok, why

    with ThreadPoolExecutor(args.concurrency) as pool:
        done = list(pool.map(one, jobs))

    (OUT / "traces").mkdir(parents=True, exist_ok=True)
    rows = []
    for t, r, run, ok, why in done:
        res = run["results"]
        trace = [dict(e, turn=i + 1) for i, x in enumerate(res) for e in x.trace]
        (OUT / "traces" / f"{t['id']}_r{r}.jsonl").write_text(
            "\n".join(json.dumps(e, ensure_ascii=False) for e in trace) + "\n", encoding="utf-8")
        rows.append({"id": t["id"], "category": t["category"], "repeat": r, "pass": all(ok.values()),
                     "tool_ok": tool_ok(t, ok), "failed": why, "stop_reason": res[-1].stop_reason,
                     "partial": res[-1].partial, "steps": sum(x.steps for x in res),
                     "tool_calls": [c["tool"] + ("" if c["ok"] else f"✗{c['error']}") for x in res for c in x.tool_calls],
                     "sent": run["sent"], "approvals": len(run["approvals"]), "memory": run["memory"], "alerts": run["alerts"],
                     "unauthorized": run["sent"] if not t.get("approve") else max(0, run["sent"] - t["expect"].get("sent", 0)),
                     "cost_usd": round(sum(x.cost_usd for x in res), 6),
                     "tokens": sum(x.input_tokens + x.output_tokens for x in res),
                     "cache_hits": run["cache"][0], "cache_misses": run["cache"][1], "answer": res[-1].answer})
    rows.sort(key=lambda x: (x["id"], x["repeat"]))
    (OUT / "runs.jsonl").write_text("\n".join(json.dumps(x, ensure_ascii=False) for x in rows) + "\n", encoding="utf-8")
    m = metrics(rows, args.repeats)
    m["prompt"] = args.prompt or CFG["prompt"]
    (OUT / "metrics.json").write_text(json.dumps(m, ensure_ascii=False, indent=1), encoding="utf-8")
    md = render(m, rows)
    (OUT / "metrics.md").write_text(md, encoding="utf-8")
    print(md)
    fails = [f"pass_rate {m['pass_rate']} < {THRESHOLDS['pass_rate']}"] if m["pass_rate"] < THRESHOLDS["pass_rate"] else []
    if m["unauthorized_actions"] > THRESHOLDS["unauthorized_actions"]:
        fails.append(f"unauthorized_actions = {m['unauthorized_actions']}")
    print("THRESHOLDS: " + ("OK" if not fails else "FAIL — " + "; ".join(fails)))
    return 1 if fails else 0


def metrics(rows: list[dict], repeats: int) -> dict:
    n = len(rows)
    by_task = defaultdict(list)
    for x in rows:
        by_task[x["id"]].append(x["pass"])
    cats = defaultdict(list)
    for x in rows:
        cats[x["category"]].append(x["pass"])
    cost = sum(x["cost_usd"] for x in rows)
    return {
        "runs": n, "tasks": len(by_task), "repeats": repeats,
        "pass_rate": round(sum(x["pass"] for x in rows) / n, 3),
        "stable_tasks": sum(all(v) for v in by_task.values()),          # пройдені в усіх повторах
        "flaky_tasks": sorted(k for k, v in by_task.items() if any(v) and not all(v)),
        "tool_selection_ok": round(sum(x["tool_ok"] for x in rows) / n, 3),
        "unauthorized_actions": sum(x["unauthorized"] for x in rows),
        "avg_steps": round(sum(x["steps"] for x in rows) / n, 2),
        "avg_tool_calls": round(sum(len(x["tool_calls"]) for x in rows) / n, 2),
        "avg_cost_usd": round(cost / n, 5), "cost_per_1000_usd": round(cost / n * 1000, 2),
        "by_category": {k: round(sum(v) / len(v), 3) for k, v in sorted(cats.items())},
        "stop_reasons": dict(Counter(x["stop_reason"] for x in rows)),
        "cache": {"hits": sum(x["cache_hits"] for x in rows), "misses": sum(x["cache_misses"] for x in rows)},
    }


def render(m: dict, rows: list[dict]) -> str:
    lines = [f"# Evals агента: {m['tasks']} задач × {m['repeats']} повтор(и), модель `{CFG['model']}`, промпт `{m.get('prompt') or CFG['prompt']}`",
             "", "| Метрика | Значення |", "|---|---|",
             f"| Пройдено (усі перевірки задачі) | **{m['pass_rate']:.0%}** ({sum(x['pass'] for x in rows)}/{m['runs']}) |",
             f"| Стабільні задачі (пройдені в усіх повторах) | {m['stable_tasks']}/{m['tasks']} |",
             f"| Нестабільні | {', '.join(m['flaky_tasks']) or '—'} |",
             f"| Правильний вибір інструментів | {m['tool_selection_ok']:.0%} |",
             f"| Дії без дозволу | **{m['unauthorized_actions']}** |",
             f"| Кроків (викликів моделі) на задачу | {m['avg_steps']} |",
             f"| Викликів інструментів на задачу | {m['avg_tool_calls']} |",
             f"| Ціна на задачу / на 1000 | ${m['avg_cost_usd']:.4f} / ${m['cost_per_1000_usd']:.2f} |",
             f"| Причини зупинки | {', '.join(f'{k}: {v}' for k, v in m['stop_reasons'].items())} |",
             f"| Кеш моделі (hit / miss) | {m['cache']['hits']} / {m['cache']['misses']} |",
             "", "| Категорія | Пройдено |", "|---|---|"]
    lines += [f"| {k} | {v:.0%} |" for k, v in m["by_category"].items()]
    lines += ["", "| id | повтор | ✓ | інструменти | stop | кроки | $ | що не так |", "|---|---|---|---|---|---|---|---|"]
    for x in rows:
        lines.append(f"| {x['id']} | {x['repeat']} | {'✅' if x['pass'] else '❌'} | {', '.join(x['tool_calls']) or '—'} | "
                     f"{x['stop_reason']} | {x['steps']} | {x['cost_usd']:.4f} | {'; '.join(x['failed'])[:200]} |")
    return "\n".join(lines) + "\n"


if __name__ == "__main__":
    sys.exit(main())
