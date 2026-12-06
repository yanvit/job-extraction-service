"""Бенчмарк затримки й вартості через справжній API (ДЗ4, крок 2).

    python -m bench.run --label baseline --prompt-cache off --runs 3
    python -m bench.run --label prompt_cache --prompt-cache on --runs 3

Що робить:
- піднімає API в цьому процесі (uvicorn на локальному порту) зі справжньою моделлю, справжніми
  інструментами (пошук, MCP) і порожнім Redis на кожен запит (fakeredis) — кеш відповідей не спрацьовує, міряємо
  саму систему;
- **холодний старт окремо**: скільки триває збірка сервісів (моделі embedding/rerank, індекс, процес MCP) і
  перший запит одразу після неї — він не входить у p50/p99;
- далі `--runs` прогонів по всіх запитах з bench/questions.yaml, послідовно (concurrency 1: затримка без черги);
- запит іде в /v1/ask/stream: TTFT — від відправки до першої події `text`, e2e — до `done`;
- етапи — з trace агента: модель (сума кроків), інструменти, а всередині search_corpus — embedding, vector,
  BM25, rerank; решта (e2e − модель − інструменти) — накладні витрати API й циклу;
- вартість — з реальних `usage` кожного кроку (вхід без кешу, читання й запис кешу, вихід) за цінами з config.yaml.

Результат: bench/results/<label>/requests.jsonl і summary.{json,md}.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import statistics
import sys
import time
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
os.environ.setdefault("TOKENIZERS_PARALLELISM", "false")


def pct(xs: list[float], p: float) -> float:
    """Перцентиль з лінійною інтерполяцією (як numpy 'linear')."""
    xs = sorted(xs)
    if not xs:
        return float("nan")
    k = (len(xs) - 1) * p / 100
    f, c = int(k), min(int(k) + 1, len(xs) - 1)
    return xs[f] + (xs[c] - xs[f]) * (k - f)


def stages(trace: list[dict]) -> dict:
    """Розклад часу запиту за trace агента."""
    out = {"llm_ms": 0.0, "tools_ms": 0.0, "search_ms": 0.0, "mcp_ms": 0.0, "embed_ms": 0.0, "vector_ms": 0.0,
           "bm25_ms": 0.0, "rerank_ms": 0.0, "in": 0, "cache_read": 0, "cache_write": 0, "out": 0}
    for ev in trace:
        if ev["type"] in ("llm", "llm_finalize"):
            out["llm_ms"] += ev["ms"]
            for k in ("in", "cache_read", "cache_write", "out"):
                out[k] += ev.get(k, 0)
        elif ev["type"] == "tool" and "ms" in ev:
            out["tools_ms"] += ev["ms"]
            if ev["tool"] == "search_corpus":
                out["search_ms"] += ev["ms"]
                for k, v in (ev.get("timings") or {}).items():
                    out[k] = out.get(k, 0.0) + v
            elif ev["tool"] in ("find_vacancies", "get_vacancy"):
                out["mcp_ms"] += ev["ms"]
    return out


async def one(client, svc, traces: dict, errors: dict, q: dict, key: str, run: int) -> dict:
    await svc.redis.flushall()                       # без кешу відповідей і без історії — міряємо систему
    t0 = time.perf_counter()
    ttft = ttft_answer = None
    result = None
    async with client.stream("POST", "/v1/ask/stream", json={"question": q["q"]},
                             headers={"X-API-Key": key}, timeout=180) as r:
        event = None
        text_steps: list[tuple[int, float]] = []
        async for line in r.aiter_lines():
            if line.startswith("event: "):
                event = line[7:]
            elif line.startswith("data: ") and event:
                data = json.loads(line[6:])
                now = (time.perf_counter() - t0) * 1000
                if event == "text":
                    ttft = ttft if ttft is not None else now
                    text_steps.append((data["step"], now))
                elif event == "done":
                    result = data["result"]
                elif event == "error":
                    result = {"error": errors.get(data.get("trace_id"), data)}
    e2e = (time.perf_counter() - t0) * 1000
    if result and "steps" in result:
        final = [t for s, t in text_steps if s == result["steps"]]
        ttft_answer = final[0] if final else ttft
    trace = traces.get((result or {}).get("trace_id"), [])
    st = stages(trace)
    return {"id": q["id"], "kind": q["kind"], "run": run, "ttft_ms": round(ttft or e2e, 1),
            "ttft_answer_ms": round(ttft_answer or e2e, 1), "e2e_ms": round(e2e, 1),
            "overhead_ms": round(e2e - st["llm_ms"] - st["tools_ms"], 1), **{k: round(v, 1) if isinstance(v, float)
                                                                            else v for k, v in st.items()},
            "steps": (result or {}).get("steps"), "stop": (result or {}).get("stop_reason"),
            "tools": [t["tool"] for t in (result or {}).get("tools", [])],
            "cost_usd": (result or {}).get("cost_usd", 0.0), "error": (result or {}).get("error")}


def summarize(rows: list[dict], cold: dict, build_ms: float, meta: dict) -> dict:
    warm = [r for r in rows if not r.get("error")]
    keys = ["ttft_ms", "ttft_answer_ms", "e2e_ms", "llm_ms", "tools_ms", "search_ms", "embed_ms", "vector_ms",
            "bm25_ms", "rerank_ms", "mcp_ms", "overhead_ms"]
    lat = {k: {"p50": round(pct([r[k] for r in warm], 50)), "p99": round(pct([r[k] for r in warm], 99)),
               "mean": round(statistics.mean(r[k] for r in warm))} for k in keys}
    by_kind = {}
    for kind in sorted({r["kind"] for r in warm}):
        rs = [r for r in warm if r["kind"] == kind]
        by_kind[kind] = {"n": len(rs), "e2e_p50": round(pct([r["e2e_ms"] for r in rs], 50)),
                         "ttft_p50": round(pct([r["ttft_ms"] for r in rs], 50)),
                         "cost_mean": round(statistics.mean(r["cost_usd"] for r in rs), 6)}
    tok = {k: round(statistics.mean(r[k] for r in warm)) for k in ("in", "cache_read", "cache_write", "out")}
    cost = statistics.mean(r["cost_usd"] for r in warm)
    return {**meta, "requests": len(rows), "errors": len(rows) - len(warm), "build_ms": round(build_ms),
            "cold": {k: cold[k] for k in ("ttft_ms", "e2e_ms", "llm_ms", "tools_ms", "search_ms", "cost_usd")},
            "latency_ms": lat, "by_kind": by_kind, "tokens_per_request": tok,
            "steps_mean": round(statistics.mean(r["steps"] or 0 for r in warm), 2),
            "cost_per_request_usd": round(cost, 6), "cost_per_1000_usd": round(cost * 1000, 3),
            "stops": {s: sum(r["stop"] == s for r in warm) for s in sorted({r["stop"] for r in warm})},
            "error_samples": [f"{r['id']} r{r['run']}: {r['error']}" for r in rows if r.get("error")][:5]}


def to_md(s: dict) -> str:
    L = s["latency_ms"]
    lines = [f"# Бенчмарк `{s['label']}` — {s['date']}, модель `{s['model']}`, prompt cache: **{s['prompt_cache']}**",
             "", f"{s['runs']} прогони × {s['questions']} запитів = {s['requests']} (помилок: {s['errors']}), послідовно.",
             "", "## Холодний старт (окремо, не входить у p50/p99)", "",
             f"- збірка сервісів (моделі embedding і rerank, індекс, процес MCP): **{s['build_ms'] / 1000:.1f} с**",
             f"- перший запит після неї: TTFT {s['cold']['ttft_ms'] / 1000:.1f} с, e2e {s['cold']['e2e_ms'] / 1000:.1f} с "
             f"(модель {s['cold']['llm_ms'] / 1000:.1f} с, інструменти {s['cold']['tools_ms'] / 1000:.1f} с)", "",
             "## Затримка (теплі запити), мс", "", "| Етап | p50 | p99 | середнє |", "|---|---|---|---|"]
    names = {"ttft_ms": "TTFT (перший текст)", "ttft_answer_ms": "TTFT фінальної відповіді", "e2e_ms": "**end-to-end**",
             "llm_ms": "модель (сума кроків)", "tools_ms": "інструменти (сума)", "search_ms": "  search_corpus",
             "embed_ms": "    embedding запиту", "vector_ms": "    vector (Qdrant)", "bm25_ms": "    BM25",
             "rerank_ms": "    rerank", "mcp_ms": "  MCP (вакансії)", "overhead_ms": "API + цикл (решта)"}
    for k, n in names.items():
        lines.append(f"| {n} | {L[k]['p50']} | {L[k]['p99']} | {L[k]['mean']} |")
    lines += ["", "## За типом запиту", "", "| Тип | n | e2e p50 | TTFT p50 | $ на запит |", "|---|---|---|---|---|"]
    for k, v in s["by_kind"].items():
        lines.append(f"| {k} | {v['n']} | {v['e2e_p50']} | {v['ttft_p50']} | {v['cost_mean']:.5f} |")
    t = s["tokens_per_request"]
    lines += ["", "## Вартість", "",
              f"- токенів на запит: вхід без кешу {t['in']}, читання кешу {t['cache_read']}, запис кешу "
              f"{t['cache_write']}, вихід {t['out']}; кроків моделі {s['steps_mean']}",
              f"- **${s['cost_per_request_usd']:.5f} на запит → ${s['cost_per_1000_usd']:.2f} на 1000 запитів** "
              f"(ціни: {s['prices']}, перевірено {s['prices_checked']})",
              f"- причини зупинки: {s['stops']}"]
    if s["error_samples"]:
        lines += ["", "## Помилки (не входять у затримку й вартість)", ""] + [f"- {e}" for e in s["error_samples"]]
    return "\n".join(lines) + "\n"


async def main_async(args) -> int:
    import fakeredis
    import httpx

    from agent.llm import AnthropicChat, make_async_sdk, model_price
    from agent.loop import CFG
    from api import service
    from api.main import app, get_redis, get_services, get_settings
    from api.settings import Settings

    os.environ["RAG_INDEX_COPY"] = "1"
    questions = yaml.safe_load(Path(args.questions).read_text(encoding="utf-8"))
    if args.only:
        questions = [q for q in questions if q["id"] in args.only.split(",")]
    key = "bench-key"
    settings = Settings.load(env={"API_KEYS": f"{key}:bench"})
    settings.rpm, settings.daily_budget_usd = 10_000, 1_000.0
    redis = fakeredis.FakeAsyncRedis(decode_responses=True)
    sdk = make_async_sdk()

    t_build = time.perf_counter()

    def build():
        from agent.build import build_agent
        llm = AnthropicChat(CFG["model"], CFG["max_tokens"], sdk=sdk, prompt_cache=args.prompt_cache == "on")
        svc = service.Services(settings, redis, build_agent(llm=llm))
        from api.main import warmup
        warmup(svc)                                  # як у compose (API_WARMUP=1): моделі й індекс до першого запиту
        return svc

    svc = await asyncio.to_thread(build)
    build_ms = (time.perf_counter() - t_build) * 1000

    traces: dict = {}
    errors: dict = {}
    orig = svc.agent.arun

    async def arun(*a, **kw):
        try:
            res = await orig(*a, **kw)
        except Exception as e:                       # причину збою — у рядок бенчмарку (API віддає лише trace_id)
            errors[kw.get("trace_id")] = f"{type(e).__name__}: {e}"[:300]
            raise
        traces[kw.get("trace_id")] = res.trace
        return res
    svc.agent.arun = arun

    app.dependency_overrides = {get_settings: lambda: settings, get_redis: lambda: redis, get_services: lambda: svc}
    out_dir = ROOT / "bench" / "results" / args.label
    out_dir.mkdir(parents=True, exist_ok=True)
    rows = []
    # справжній uvicorn у цьому процесі: httpx.ASGITransport буферизує всю відповідь, і TTFT дорівнював би e2e
    import socket

    import uvicorn
    with socket.socket() as s_:
        s_.bind(("127.0.0.1", 0))
        port = s_.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning", lifespan="off"))
    serve = asyncio.create_task(server.serve())
    while not server.started:
        await asyncio.sleep(0.05)
    async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}") as client:
        cold = await one(client, svc, traces, errors, questions[0], key, run=0)
        print(f"cold: build {build_ms / 1000:.1f}s, first request e2e {cold['e2e_ms'] / 1000:.1f}s", file=sys.stderr)
        for run in range(1, args.runs + 1):
            for q in questions:
                r = await one(client, svc, traces, errors, q, key, run)
                rows.append(r)
                print(f"r{run} {q['id']} ttft {r['ttft_ms']:7.0f} e2e {r['e2e_ms']:7.0f} llm {r['llm_ms']:7.0f} "
                      f"tools {r['tools_ms']:6.0f} ${r['cost_usd']:.5f} {r['stop']}", file=sys.stderr)
    server.should_exit = True
    await serve
    with open(out_dir / "requests.jsonl", "w", encoding="utf-8") as f:
        for r in [{**cold, "cold": True}] + rows:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")
    price = model_price(CFG["model"])
    meta = {"label": args.label, "date": time.strftime("%Y-%m-%d"), "model": CFG["model"],
            "prompt_cache": args.prompt_cache, "runs": args.runs, "questions": len(questions),
            "prices": f"$/Mtok in {price.get('input')}, out {price.get('output')}, cache read "
                      f"{price.get('cache_read')}, cache write {price.get('cache_write')}",
            "prices_checked": "2026-12-06"}
    s = summarize(rows, cold, build_ms, meta)
    (out_dir / "summary.json").write_text(json.dumps(s, ensure_ascii=False, indent=1), encoding="utf-8")
    (out_dir / "summary.md").write_text(to_md(s), encoding="utf-8")
    print(to_md(s))
    await sdk.close()
    return 0


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--label", required=True)
    ap.add_argument("--prompt-cache", choices=["on", "off"], required=True)
    ap.add_argument("--runs", type=int, default=3)
    ap.add_argument("--questions", default=str(ROOT / "bench" / "questions.yaml"))
    ap.add_argument("--only", help="id через кому — для пробного прогону")
    return asyncio.run(main_async(ap.parse_args()))


if __name__ == "__main__":
    sys.exit(main())
