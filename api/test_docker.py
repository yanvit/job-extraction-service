"""Образ Docker містить усі локальні пакети, які імпортує код сервісу — без збірки образу.

    python -m pytest api/test_docker.py -q

Чому: `agent/match.py` імпортував `jobex` на верхньому рівні, а `jobex/` не потрапляв в образ (.dockerignore, немає
COPY). Локально все працювало, у compose MCP-сервер падав при старті («MCP server 'vacancies' did not start»).
"""
from __future__ import annotations

import ast
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
RUNTIME = ("agent", "api", "mcp_server", "rag")          # що запускається в контейнері (api, worker, MCP-сервер)


def local_packages() -> set[str]:
    return {p.parent.name for p in ROOT.glob("*/__init__.py")}


def imported_local(pkg: str, local: set[str]) -> dict[str, set[str]]:
    """{локальний пакет: {файли, що його імпортують}} — і на верхньому рівні, і всередині функцій."""
    out: dict[str, set[str]] = {}
    for f in (ROOT / pkg).rglob("*.py"):
        if f.name.startswith("test_"):
            continue
        for node in ast.walk(ast.parse(f.read_text(encoding="utf-8"))):
            names = ([a.name for a in node.names] if isinstance(node, ast.Import)
                     else [node.module] if isinstance(node, ast.ImportFrom) and node.module and not node.level else [])
            for n in names:
                top = n.split(".")[0]
                if top in local:
                    out.setdefault(top, set()).add(str(f.relative_to(ROOT)))
    return out


def test_every_local_package_used_at_runtime_is_in_the_image():
    copied = set(re.findall(r"^COPY\s+(\w+)/", (ROOT / "Dockerfile").read_text(encoding="utf-8"), re.M))
    ignored = {l.strip() for l in (ROOT / ".dockerignore").read_text(encoding="utf-8").splitlines()}
    local = local_packages()
    need: dict[str, set[str]] = {}
    for pkg in RUNTIME:
        for dep, files in imported_local(pkg, local).items():
            need.setdefault(dep, set()).update(files)
    missing = {dep: sorted(files)[:3] for dep, files in need.items() if dep not in copied or dep in ignored}
    assert not missing, f"пакети, яких немає в образі (Dockerfile COPY / .dockerignore): {missing}"
