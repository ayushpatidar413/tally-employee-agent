"""reconcile_exec.py - deterministic multi-source & settlement helpers."""
from __future__ import annotations

from typing import Any

import pandas as pd


def summarize_sources(model: Any) -> dict[str, Any]:
    """Summarize loaded sources/sheets from FinancialModel safely."""
    sources = getattr(model, "sources", None) or getattr(model, "loaded_sources", None) or []
    names: list[str] = []
    if isinstance(sources, dict):
        names = [str(k) for k in sources.keys()]
    elif isinstance(sources, (list, tuple, set)):
        for s in sources:
            if isinstance(s, dict):
                n = s.get("filename") or s.get("name") or s.get("source") or s.get("sheet")
                if n:
                    names.append(str(n))
            else:
                n = getattr(s, "filename", None) or getattr(s, "name", None) or getattr(s, "source", None)
                if n:
                    names.append(str(n))
                elif isinstance(s, str):
                    names.append(s)
    unique = list(dict.fromkeys(names))
    return {"count": len(unique), "names": unique[:8]}


def bill_settlement_summary(model: Any, side: str = "payable") -> dict[str, Any]:
    """Compute bill-reference vs ledger totals deterministically if model exposes bills."""
    bills = getattr(model, "bills", None) or []
    if not bills:
        return {"has_bills": False, "count": 0, "unsettled_total": None}
    rows = []
    unsettled = 0.0
    for b in bills:
        if not isinstance(b, dict):
            continue
        b_side = str(b.get("side") or b.get("type") or "").lower()
        if side == "payable" and b_side and "pay" not in b_side and "purch" not in b_side:
            continue
        if side == "receivable" and b_side and "rec" not in b_side and "sale" not in b_side:
            continue
        pending = b.get("pending") if b.get("pending") is not None else b.get("balance")
        try:
            val = float(pending or 0.0)
        except (TypeError, ValueError):
            val = 0.0
        if abs(val) > 0.005:
            unsettled += val
            rows.append({
                "party": b.get("party") or "Unknown",
                "bill_ref": b.get("bill_ref") or b.get("ref") or b.get("invoice") or "-",
                "pending": round(val, 2),
            })
    rows.sort(key=lambda r: -abs(float(r["pending"])))
    return {
        "has_bills": True,
        "count": len(rows),
        "unsettled_total": round(unsettled, 2),
        "top_bills": rows[:10],
    }


def safe_sum(df: pd.DataFrame, col: str) -> float:
    if df is None or df.empty or col not in df.columns:
        return 0.0
    return float(pd.to_numeric(df[col], errors="coerce").fillna(0.0).sum())
