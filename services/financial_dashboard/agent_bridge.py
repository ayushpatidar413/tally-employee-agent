"""agent_bridge.py - answer accounting questions from the Financial Dashboard's reconciled data.

Flow:  query -> intent.build_plan (typo/Hinglish tolerant, no numbers)
             -> plan_exec.execute (pandas on clean_tables, or FinancialModel reads)
             -> answer with a Basis line (period, sheet, metric, GST basis)

Returns None (so the old dynamic_nodes path runs exactly as before) for:
  exports/downloads, HR sheets (attendance/salary/PF/leave/employee), no usable model,
  and questions with no accounting meaning at all.

Read-only: never modifies service.py, FinancialModel or supplier_flow.py.
"""
from __future__ import annotations

import threading
from collections import OrderedDict
from typing import Any, Optional

from services.financial_dashboard import service as svc
from services.financial_dashboard.clean_tables import get_tables
from services.financial_dashboard.intent import build_plan, is_financial
from services.financial_dashboard.plan_exec import execute
from services.financial_dashboard.answer_composer import enrich_basis
from services.financial_dashboard.reconcile_exec import summarize_sources

NL = chr(10)
_MAX_SESSIONS = 500
_SESSIONS: "OrderedDict[str, dict[str, Any]]" = OrderedDict()
_LOCK = threading.Lock()

NOT_UNDERSTOOD = (
    "I could not work out which report this question needs. Try naming what you want, for example: "
    "'top 5 products sold in April 2026', 'compare June and July sales', 'Pansari ka kitna baki hai', "
    "'total payable', or 'which products were sold but never purchased'."
)
FAILED = "Sorry, this answer could not be calculated from the uploaded data. Please rephrase or check the uploaded files."


def _get_ctx(session_id: Optional[str]) -> Optional[dict]:
    if not session_id:
        return None
    with _LOCK:
        return _SESSIONS.get(str(session_id))


def _set_ctx(session_id: Optional[str], ctx: dict) -> None:
    if not session_id or not ctx:
        return
    with _LOCK:
        _SESSIONS[str(session_id)] = ctx
        _SESSIONS.move_to_end(str(session_id))
        while len(_SESSIONS) > _MAX_SESSIONS:
            _SESSIONS.popitem(last=False)


def _is_export_request(q_lower: str) -> bool:
    return any(w in q_lower for w in ["download", "export", "excel file", "as csv", "as pdf", "pdf report"])


def _mentions_non_financial_sheet(q_lower: str) -> bool:
    terms = ["attendance", "salary", "payroll", "pf ", "provident fund", "leave balance", "employee",
             "staff", "designation", "joining date"]
    return any(t in q_lower for t in terms)


def _has_usable_financial_model() -> bool:
    try:
        m = svc.get_model()
        return m is not None and len(svc.list_parties_cached({})) > 0
    except Exception:
        return False


def _clean(v: Any) -> Any:
    if hasattr(v, "item"):  # numpy scalar -> plain python (JSON safe)
        v = v.item()
    return round(v, 2) if isinstance(v, float) else v


def _format_final(headline: str, bullets: list[str], table: list[dict[str, Any]], operation: str,
                  basis: str, confidence: str = "High", limit: int = 10) -> dict[str, Any]:
    lines = [headline] + [b for b in bullets if b] + [f"Basis: {basis} | Confidence: {confidence}"]
    return {"answer": NL.join(lines), "operation": operation, "table": [{k: _clean(v) for k, v in r.items()} for r in (table or [])[:limit]]}


def answer(query: str, model: Any, kpis_fn, session_id: Optional[str] = None) -> Optional[dict[str, Any]]:
    """Core logic, independent of service.py (used directly by tests)."""
    tables = get_tables(model)
    ctx = _get_ctx(session_id)
    plan = build_plan(query, tables, ctx)
    if not is_financial(plan):
        return None
    if plan.op == "unknown":
        return _format_final(NOT_UNDERSTOOD, [], [], "financial_not_understood", "no report matched", "Low")
    try:
        res = execute(plan, model, tables, kpis_fn, ctx)
    except Exception as exc:  # never show a stack trace to the user
        print("[WARNING] financial plan failed:", type(exc).__name__, exc)
        return _format_final(FAILED, [], [], "financial_error", f"plan={plan.op}", "Low")
    if res is None:
        return _format_final(NOT_UNDERSTOOD, [], [], "financial_not_understood", f"plan={plan.op}", "Low")
    _set_ctx(session_id, res.get("ctx") or {})
    enriched = enrich_basis(res["basis"], summarize_sources(model), getattr(plan, "typo_fixes", None))
    return _format_final(res["headline"], res["bullets"], res["table"], res["operation"], enriched,
                         "High", res.get("table_limit", 10))


def try_answer_financial_query(query: str, session_id: Optional[str] = None) -> Optional[dict[str, Any]]:
    q_lower = (query or "").lower().strip()
    if not q_lower or _is_export_request(q_lower) or _mentions_non_financial_sheet(q_lower):
        return None
    if not _has_usable_financial_model():
        return None
    try:
        model = svc.get_model()
    except Exception:
        return None
    return answer(query, model, lambda: (svc.compute_cached({}) or {}).get("kpis") or {}, session_id)
