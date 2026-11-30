"""CLI агента.

    python -m agent "Знайди remote вакансії Rust і скажи, яка ставка податку для резидента Дія Сіті"
    FAULTS=search_corpus:503 python -m agent "…"      # перевірити поведінку на збої
    python -m agent --trace -  "…"                     # надрукувати trace
"""
from __future__ import annotations

import argparse
import json
import os
import sys

from .build import build_agent
from .memory import MemoryStore
from .tools import ToolContext


def ask_human(tool: str, args: dict) -> bool:
    print(f"\n⚠️  Агент хоче виконати дію з наслідками: {tool}({json.dumps(args, ensure_ascii=False)})")
    try:
        return input("Підтвердити? [y/N] ").strip().lower() in ("y", "yes", "т", "так")
    except EOFError:
        return False


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("question")
    ap.add_argument("--faults", help='напр. "search_corpus:503,find_vacancies:schema" (як змінна FAULTS)')
    ap.add_argument("--trace", help="шлях для trace (JSONL) або - для stdout")
    ap.add_argument("--no-cache", action="store_true")
    ap.add_argument("--user", default="default", help="чия довгострокова пам'ять (data/memory/<user>.json)")
    ap.add_argument("--no-memory", action="store_true")
    args = ap.parse_args()
    agent = build_agent(faults=args.faults if args.faults is not None else os.getenv("FAULTS"),
                        cache=not args.no_cache)
    memory = None if args.no_memory else MemoryStore(args.user)
    res = agent.run(args.question, ctx=ToolContext(approver=ask_human, memory=memory))
    print("\n" + res.answer + "\n")
    tools = ", ".join(f"{c['tool']}{'' if c['ok'] else '✗' + (c['error'] or '')}" for c in res.tool_calls) or "—"
    print(f"— stop: {res.stop_reason}{' (partial)' if res.partial else ''} · steps {res.steps} · tools: {tools} · "
          f"${res.cost_usd:.4f} · cites ok {len(res.citations)}, bad {len(res.bad_citations)}", file=sys.stderr)
    if args.trace:
        lines = "\n".join(json.dumps(e, ensure_ascii=False) for e in res.trace)
        if args.trace == "-":
            print(lines, file=sys.stderr)
        else:
            open(args.trace, "w", encoding="utf-8").write(lines + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
