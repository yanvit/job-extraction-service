"""Сьогоднішня дата для інструментів і пам'яті.

Дата потрапляє в запит до моделі (message_id добірки — хеш з датою, «(з YYYY-MM-DD)» у блоці пам'яті), а отже й у
ключ кешу LLM. Без фіксації evals з кешу щодня промахувались би на задачах з добіркою й пам'яттю (a17, a18, a20,
a26, a27) і йшли в API. AGENT_TODAY=YYYY-MM-DD фіксує дату; evals.agent_run ставить її сам, продакшн — ні."""
from __future__ import annotations

import os
from datetime import date


def today() -> str:
    return os.environ.get("AGENT_TODAY") or date.today().isoformat()
