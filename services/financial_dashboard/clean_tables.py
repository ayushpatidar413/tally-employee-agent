"""clean_tables.py - the dashboard's own reconciled data as pandas tables for the agent.

READ-ONLY: it only reads FinancialModel attributes (txs, party_display, product_display)
and calls list_parties / list_products. It never changes the model, so dashboard
numbers cannot change.

Tables
  lines           one row per sales/purchase ITEM line (product questions)
  vouchers        one row per sales/purchase VOUCHER (period / party totals, same as dashboard)
  party_ledger    model.list_parties({})  (balances: receivable, payable, paid, received ...)
  product_summary model.list_products({}) (purchase_qty, sales_qty, stock ...)

GST basis
  amount           = dashboard basis, INCL. GST (Item Total, else Item Amount + item GST)
  amount_excl_gst  = raw 'Item Amount' (taxable value)
  voucher_amount   = voucher gross incl. GST, counted once per voucher (dashboard totals)
"""
from __future__ import annotations

from decimal import Decimal
from typing import Any

import pandas as pd

UNKNOWN = "Unassigned / Blank Customer"
_CACHE: dict[str, Any] = {}


def _f(v: Any) -> float:
    if v is None:
        return 0.0
    try:
        return float(v)
    except (TypeError, ValueError):
        try:
            return float(Decimal(str(v).replace(",", "")))
        except Exception:
            return 0.0


def _build(model: Any) -> dict[str, pd.DataFrame]:
    lines, vouchers = [], {}
    pdisp = getattr(model, "party_display", {}) or {}
    idisp = getattr(model, "product_display", {}) or {}
    for t in model.txs:
        if t.type not in ("sales", "purchase") or not t.date:
            continue
        raw = (t.src or {}).get("raw") or {}
        vid = str(raw.get("Master ID") or raw.get("GUID") or t.invoice or t.id)
        party = pdisp.get(t.party_key, t.party) or UNKNOWN
        is_unknown = t.party_key == "name:__unknown__" or party == UNKNOWN
        excl = raw.get("Item Amount")
        if t.product_key:
            lines.append({
                "side": t.type, "date": t.date, "party": party, "party_id": t.party_id,
                "unknown_party": is_unknown, "item": idisp.get(t.product_key, t.product),
                "product_id": t.product_id, "qty": _f(t.qty), "amount": _f(t.amount),
                "amount_excl_gst": _f(excl) if excl not in (None, "") else _f(t.amount),
                "voucher_id": vid,
            })
        fin = t.financial_amount if t.financial_amount is not None else t.amount
        key = (t.type, vid)
        v = vouchers.setdefault(key, {
            "side": t.type, "date": t.date, "party": party, "party_id": t.party_id,
            "unknown_party": is_unknown, "voucher_id": vid, "invoice": t.invoice,
            "voucher_amount": 0.0, "amount_excl_gst": 0.0})
        v["voucher_amount"] += _f(fin)
        if excl not in (None, ""):
            v["amount_excl_gst"] += _f(excl)

    ln = pd.DataFrame(lines, columns=["side", "date", "party", "party_id", "unknown_party", "item",
                                      "product_id", "qty", "amount", "amount_excl_gst", "voucher_id"])
    vo = pd.DataFrame(list(vouchers.values()),
                      columns=["side", "date", "party", "party_id", "unknown_party", "voucher_id",
                               "invoice", "voucher_amount", "amount_excl_gst"])
    for df in (ln, vo):
        df["date"] = pd.to_datetime(df["date"], errors="coerce")
        df["month"] = df["date"].dt.to_period("M")
    return {
        "lines": ln,
        "vouchers": vo,
        "party_ledger": pd.DataFrame(model.list_parties({})),
        "product_summary": pd.DataFrame(model.list_products({})),
    }


def get_tables(model: Any) -> dict[str, pd.DataFrame]:
    """Built once per loaded model (a new upload creates a new model object)."""
    if _CACHE.get("model_id") != id(model):
        _CACHE["tables"] = _build(model)
        _CACHE["model_id"] = id(model)
    return _CACHE["tables"]
