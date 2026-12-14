"""spec_answer.py - the ONLY thing agent_bridge.py needs to call.

    from services.financial_dashboard.spec_answer import answer_with_spec
    ...
    hit = answer_with_spec(model, query)
    if hit:
        return _format_final(hit["headline"], [], hit["table"], hit["operation"], hit["basis"], "High")

Returns None whenever the query is not clearly a ranking / total / comparison / trend question,
so the rest of agent_bridge.py and graph/dynamic_nodes.py behave exactly as before.
"""
from __future__ import annotations

from typing import Any, Optional

import pandas as pd

from services.financial_dashboard.query_parse import spec_from_query
from services.financial_dashboard.query_spec import QuerySpec, run_spec

_COLS = ["date", "party", "item", "qty", "amount", "gst", "voucher_id"]
_CACHE: dict[str, Any] = {}


def _inr(v: Any) -> str:
    n = float(v or 0)
    sign, n = ("-" if n < 0 else ""), abs(n)
    whole, dec = f"{n:.2f}".split(".")
    if len(whole) > 3:
        head, tail = whole[:-3], whole[-3:]
        parts = []
        while len(head) > 2:
            parts.insert(0, head[-2:])
            head = head[:-2]
        if head:
            parts.insert(0, head)
        whole = ",".join(parts) + "," + tail
    return f"{sign}Rs.{whole}.{dec}"


def _rows(model: Any, products: list, key: str) -> pd.DataFrame:
    out = []
    for p in products:
        pid = p.get("product_id")
        if not pid:
            continue
        det = model.product_detail(pid, {}) or {}
        for r in ((det.get("tables") or {}).get(key) or []):
            out.append({
                "date": r.get("date"), "party": r.get("party") or "Unknown party",
                "item": p.get("product"), "qty": r.get("qty"), "amount": r.get("amount"),
                "gst": 0.0, "voucher_id": str(r.get("invoice") or r.get("invoice_no") or ""),
            })
    df = pd.DataFrame(out, columns=_COLS)
    df["date"] = pd.to_datetime(df["date"], errors="coerce")
    for c in ("qty", "amount", "gst"):
        df[c] = pd.to_numeric(df[c], errors="coerce")
    return df.dropna(subset=["date"])


def get_frames(model: Any) -> dict[str, pd.DataFrame]:
    """Built once per loaded model (id changes when new files are uploaded)."""
    if _CACHE.get("model_id") != id(model):
        products = model.list_products({})
        _CACHE["frames"] = {"sales": _rows(model, products, "sales"),
                            "purchase": _rows(model, products, "purchases")}
        _CACHE["model_id"] = id(model)
    return _CACHE["frames"]


def _headline(spec: QuerySpec, t: pd.DataFrame) -> str:
    side = "sales" if spec.side == "sales" else "purchase"
    money = spec.metric == "amount"
    fmt = (lambda v: _inr(v)) if money else (lambda v: f"{v:,.0f}")
    if len(spec.periods) == 2:
        a, b = spec.periods[0].label, spec.periods[1].label
        if spec.group_by == "none":
            r = t.iloc[0]
            return (f"{side.title()} {a}: {fmt(r[a])} -> {b}: {fmt(r[b])} "
                    f"(change {fmt(r['change'])}, {r['change_pct']}%).")
        r = t.iloc[0]
        return f"Biggest {spec.group_by} for {side} across {a} and {b}: **{r['name']}** ({a} {fmt(r[a])}, {b} {fmt(r[b])})."
    label = spec.periods[0].label if spec.periods else "full range"
    if spec.group_by == "none":
        return f"Total {side} for {label}: {fmt(t.iloc[0][spec.metric])}."
    if spec.group_by == "month":
        return f"Month-wise {side} ({label}): {len(t)} months, total {fmt(t[spec.metric].sum())}."
    r = t.iloc[0]
    word = "lowest" if spec.ascending else "top"
    noun = "product" if spec.group_by == "item" else ("customer" if spec.side == "sales" else "supplier")
    return f"{word.title()} {noun} in {side} for {label} by {spec.metric}: **{r['name']}** ({fmt(r[spec.metric])})."


def answer_with_spec(model: Any, query: str) -> Optional[dict[str, Any]]:
    try:
        frames = get_frames(model)
        dates = pd.concat([frames["sales"]["date"], frames["purchase"]["date"]])
        if dates.empty:
            return None
        spec = spec_from_query(query, int(dates.max().year))
        if spec is None or spec.metric == "count" or spec.gst == "incl":
            return None                       # not supported here -> dynamic_nodes handles it
        res = run_spec(spec, frames)
        if res is None or res.table.empty:
            return None
        t = res.table
        return {
            "headline": _headline(spec, t),
            "table": t.round(2).to_dict("records"),
            "basis": res.basis.replace("excl. GST", "gst=as per dashboard"),
            "operation": f"financial_{spec.side}_{spec.group_by}",
        }
    except Exception:
        return None                           # never break the old flow
