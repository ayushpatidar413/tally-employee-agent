"""plan_exec.py - execute an intent.Plan deterministically (pandas / FinancialModel reads only).

Every answer returns: headline, bullets, table, operation, basis, and the context that a
follow-up question in the same session can use.
"""
from __future__ import annotations

from typing import Any, Callable, Optional

import pandas as pd

from services.financial_dashboard.intent import Plan
from services.financial_dashboard.reconcile_exec import bill_settlement_summary

GST_NOTE = "amounts incl. GST (dashboard basis), excl. GST shown alongside"


def inr(v: Any) -> str:
    if v is None:
        return "not available"
    try:
        n = float(v or 0)
    except (TypeError, ValueError):
        return "not available"
    sign, n = ("-" if n < 0 else ""), abs(n)
    whole, dec = f"{n:.2f}".split(".")
    if len(whole) > 3:
        head, tail, parts = whole[:-3], whole[-3:], []
        while len(head) > 2:
            parts.insert(0, head[-2:])
            head = head[:-2]
        if head:
            parts.insert(0, head)
        whole = ",".join(parts) + "," + tail
    return f"{sign}Rs.{whole}" + ("" if dec == "00" else f".{dec}")


def num(v: Any) -> str:
    v = float(v or 0)
    return f"{v:,.0f}" if v == int(v) else f"{v:,.2f}"


def _slice(df: pd.DataFrame, side: Optional[str], period) -> pd.DataFrame:
    out = df
    if side in ("sales", "purchase"):
        out = out[out["side"] == side]
    if period is not None:
        out = out[(out["date"] >= period.start) & (out["date"] <= period.end)]
    return out


def _plabel(plan: Plan) -> str:
    return ", ".join(p.label for p in plan.periods) or "all uploaded data"


def _side_word(side: str) -> str:
    return {"sales": "Sales", "purchase": "Purchase"}.get(side, side.title())


def _res(headline, table, op, basis, bullets=None, ctx=None):
    return {"headline": headline, "bullets": bullets or [], "table": table, "operation": op,
            "basis": basis, "ctx": ctx or {}}


def _empty(plan: Plan, what: str):
    return _res(f"No {what} found for {_plabel(plan)}. The uploaded data has no matching rows for this period.",
                [], "financial_no_rows", f"period={_plabel(plan)} | sheet={_side_word(plan.side or 'sales')}")


# ------------------------------------------------------------------ operations
def rank(plan: Plan, t: dict) -> dict:
    period = plan.periods[0] if plan.periods else None
    side = plan.side if plan.side in ("sales", "purchase") else "sales"
    asc = plan.order == "asc"
    if plan.group == "party":
        if plan.metric == "qty":
            df = _slice(t["lines"], side, period)
            df = df[~df["unknown_party"]]
            g = df.groupby("party").agg(qty=("qty", "sum"), amount=("amount", "sum"),
                                         amount_excl_gst=("amount_excl_gst", "sum"), bills=("voucher_id", "nunique"))
            key = "qty"
        else:
            df = _slice(t["vouchers"], side, period)
            df = df[~df["unknown_party"]]
            g = df.groupby("party").agg(amount=("voucher_amount", "sum"),
                                         amount_excl_gst=("amount_excl_gst", "sum"), bills=("voucher_id", "nunique"))
            key = "amount"
        if g.empty:
            return _empty(plan, f"{side} parties")
        g = g.sort_values(key, ascending=asc).head(plan.top_n).reset_index()
        who = "customers" if side == "sales" else "suppliers"
        first = g.iloc[0]
        head = (f"{'Lowest' if asc else 'Top'} {len(g)} {who} by {'quantity' if key == 'qty' else 'amount'} "
                f"({_plabel(plan)}): #1 {first['party']} = "
                + (f"{num(first['qty'])} qty" if key == "qty" else f"{inr(first['amount'])} incl. GST ({inr(first['amount_excl_gst'])} excl. GST)") + ".")
        table = [{"rank": i + 1, "party": r["party"], **({"qty": r["qty"]} if key == "qty" else {}),
                  "amount_incl_gst": round(r["amount"], 2), "amount_excl_gst": round(r["amount_excl_gst"], 2),
                  "bills": int(r["bills"])} for i, r in g.iterrows()]
        return _res(head, table, f"financial_rank_{who}",
                    f"period={_plabel(plan)} | sheet={_side_word(side)} | metric={key} | {GST_NOTE}",
                    ctx={"kind": "party_list", "names": list(g["party"])})

    df = _slice(t["lines"], side, period)
    if df.empty:
        return _empty(plan, f"{side} item lines")
    g = df.groupby(["item", "product_id"]).agg(qty=("qty", "sum"), amount=("amount", "sum"),
                                              amount_excl_gst=("amount_excl_gst", "sum"),
                                              bills=("voucher_id", "nunique")).reset_index()
    key = plan.metric
    top = g.sort_values(key, ascending=asc).head(plan.top_n)
    # main party per product (by qty) - answers "... and which party"
    sub = df[df["item"].isin(top["item"])]
    pp = sub.groupby(["item", "party"]).agg(q=("qty", "sum"), b=("voucher_id", "nunique")).reset_index()
    pp = pp.sort_values("q", ascending=False).drop_duplicates("item").set_index("item")
    rows = []
    for i, (_, r) in enumerate(top.iterrows()):
        mp = pp.loc[r["item"]] if r["item"] in pp.index else None
        rows.append({"rank": i + 1, "product": r["item"], "qty": r["qty"],
                     "amount_incl_gst": round(r["amount"], 2), "amount_excl_gst": round(r["amount_excl_gst"], 2),
                     "bills": int(r["bills"]),
                     "main_party": None if mp is None else mp["party"],
                     "main_party_qty": None if mp is None else float(mp["q"]),
                     "main_party_bills": None if mp is None else int(mp["b"])})
    f = rows[0]
    word = "sold" if side == "sales" else "purchased"
    head = (f"{'Least' if asc else 'Top'} {len(rows)} products {word} by {'quantity' if key == 'qty' else 'amount'} "
            f"({_plabel(plan)}): #1 {f['product']} = "
            + (f"{num(f['qty'])} qty" if key == "qty" else f"{inr(f['amount_incl_gst'])} incl. GST ({inr(f['amount_excl_gst'])} excl. GST)")
            + f"; main {'customer' if side == 'sales' else 'supplier'} {f['main_party']} "
              f"({num(f['main_party_qty'])} qty, {f['main_party_bills']} bill(s)).")
    bullets = []
    other = "amount" if key == "qty" else "qty"
    alt = g.sort_values(other, ascending=asc).head(plan.top_n)
    bullets.append(f"By {'amount' if other == 'amount' else 'quantity'}: " + "; ".join(
        f"{r['item']} {inr(r['amount']) if other == 'amount' else num(r['qty'])}" for _, r in alt.iterrows()))
    return _res(head, rows, "financial_rank_products",
                f"period={_plabel(plan)} | sheet={_side_word(side)} item lines | metric={key} | {GST_NOTE}",
                bullets, ctx={"kind": "product", "id": top.iloc[0]["product_id"], "name": f["product"]})


def total(plan: Plan, t: dict) -> dict:
    side = plan.side if plan.side in ("sales", "purchase") else "sales"
    period = plan.periods[0] if plan.periods else None
    v = _slice(t["vouchers"], side, period)
    if v.empty:
        return _empty(plan, f"{side} vouchers")
    amt, ex = v["voucher_amount"].sum(), v["amount_excl_gst"].sum()
    head = f"Total {side} ({_plabel(plan)}): {inr(amt)} incl. GST ({inr(ex)} excl. GST), {v['voucher_id'].nunique()} bills."
    return _res(head, [{"period": _plabel(plan), "side": side, "amount_incl_gst": round(amt, 2),
                        "amount_excl_gst": round(ex, 2), "bills": int(v["voucher_id"].nunique())}],
                "financial_total", f"period={_plabel(plan)} | sheet={_side_word(side)} vouchers | {GST_NOTE}")


def compare(plan: Plan, t: dict) -> dict:
    if len(plan.periods) >= 2:
        side = plan.side if plan.side in ("sales", "purchase") else "sales"
        ps = sorted(plan.periods[:2], key=lambda p: p.start)
        rows = []
        for p in ps:
            v = _slice(t["vouchers"], side, p)
            rows.append({"period": p.label, "amount_incl_gst": round(v["voucher_amount"].sum(), 2),
                         "amount_excl_gst": round(v["amount_excl_gst"].sum(), 2), "bills": int(v["voucher_id"].nunique())})
        a, b = rows
        ch, chx = b["amount_incl_gst"] - a["amount_incl_gst"], b["amount_excl_gst"] - a["amount_excl_gst"]
        pct = (ch / a["amount_incl_gst"] * 100) if a["amount_incl_gst"] else None
        pctx = (chx / a["amount_excl_gst"] * 100) if a["amount_excl_gst"] else None
        word = "up" if ch >= 0 else "down"
        head = (f"{_side_word(side)}: {a['period']} {inr(a['amount_incl_gst'])} -> {b['period']} {inr(b['amount_incl_gst'])}, "
                f"{word} {inr(abs(ch))}" + (f" ({pct:+.1f}%)" if pct is not None else "") + " incl. GST.")
        bullets = [f"Excl. GST: {inr(a['amount_excl_gst'])} -> {inr(b['amount_excl_gst'])}, change {inr(chx)}"
                   + (f" ({pctx:+.1f}%)" if pctx is not None else "")]
        rows.append({"period": "change", "amount_incl_gst": round(ch, 2), "amount_excl_gst": round(chx, 2),
                     "bills": rows[1]["bills"] - rows[0]["bills"]})
        return _res(head, rows, "financial_compare_periods",
                    f"period={a['period']} vs {b['period']} | sheet={_side_word(side)} vouchers | {GST_NOTE}", bullets)
    period = plan.periods[0] if plan.periods else None
    rows = []
    for side in ("sales", "purchase"):
        v = _slice(t["vouchers"], side, period)
        rows.append({"side": side, "amount_incl_gst": round(v["voucher_amount"].sum(), 2),
                     "amount_excl_gst": round(v["amount_excl_gst"].sum(), 2)})
    d = rows[0]["amount_incl_gst"] - rows[1]["amount_incl_gst"]
    head = (f"Sales {inr(rows[0]['amount_incl_gst'])} vs Purchase {inr(rows[1]['amount_incl_gst'])} "
            f"({_plabel(plan)}): difference {inr(d)} incl. GST.")
    return _res(head, rows, "financial_compare_sales_purchase", f"period={_plabel(plan)} | Sales & Purchase vouchers | {GST_NOTE}")


def monthly(plan: Plan, t: dict) -> dict:
    side = plan.side if plan.side in ("sales", "purchase") else "sales"
    v = _slice(t["vouchers"], side, None)
    if plan.periods:
        lo, hi = min(p.start for p in plan.periods), max(p.end for p in plan.periods)
        v = v[(v["date"] >= lo) & (v["date"] <= hi)]
    if v.empty:
        return _empty(plan, f"{side} vouchers")
    g = v.groupby("month").agg(amount=("voucher_amount", "sum"), ex=("amount_excl_gst", "sum"),
                               bills=("voucher_id", "nunique")).reset_index()
    rows = [{"month": str(r["month"]), "amount_incl_gst": round(r["amount"], 2),
             "amount_excl_gst": round(r["ex"], 2), "bills": int(r["bills"])} for _, r in g.iterrows()]
    best = max(rows, key=lambda r: r["amount_incl_gst"])
    head = f"Monthly {side}: {len(rows)} months, highest {best['month']} = {inr(best['amount_incl_gst'])} incl. GST."
    res = _res(head, rows, "financial_monthly", f"period={_plabel(plan)} | sheet={_side_word(side)} vouchers | {GST_NOTE}")
    res["table_limit"] = 24
    return res


def inventory(plan: Plan, t: dict) -> dict:
    ps = t["product_summary"].copy()
    for c in ("purchase_qty", "sales_qty", "stock"):
        ps[c] = pd.to_numeric(ps[c], errors="coerce").fillna(0)
    groups = {
        "Sold but never purchased": ps[(ps.purchase_qty == 0) & (ps.sales_qty > 0)],
        "Sold more than purchased": ps[(ps.purchase_qty > 0) & (ps.stock < 0)],
        "Purchased but never sold": ps[(ps.sales_qty == 0) & (ps.purchase_qty > 0)],
        "Unsold stock left (purchased > sold)": ps[(ps.sales_qty > 0) & (ps.stock > 0)],
    }
    bullets, table = [], []
    for label, g in groups.items():
        g = g.sort_values("stock", key=lambda s: s.abs(), ascending=False)
        bullets.append(f"{label}: {len(g)} products" + (" - e.g. " + ", ".join(g["product"].head(3)) if len(g) else ""))
        table += [{"category": label, "product": r["product"], "purchase_qty": r["purchase_qty"],
                   "sales_qty": r["sales_qty"], "stock": r["stock"]} for _, r in g.head(25).iterrows()]
    head = (f"Inventory check: {len(groups['Sold but never purchased'])} products were sold without any purchase in the "
            f"uploaded files, and {len(groups['Purchased but never sold'])} were purchased but never sold.")
    res = _res(head, table, "financial_inventory_report",
               "stock = purchase qty - sales qty from uploaded files only (no opening stock) | all periods", bullets)
    res["table_limit"] = 100
    return res


def ledger(plan: Plan, model: Any, t: dict) -> dict:
    pl = t["party_ledger"].set_index("party_id")
    ids = [i for i in plan.party_ids if i in pl.index]
    act = (pd.to_numeric(pl.loc[ids, "sales"], errors="coerce").fillna(0)
           + pd.to_numeric(pl.loc[ids, "purchase"], errors="coerce").fillna(0))
    pid = act.idxmax()
    filters = {}
    if plan.periods:
        filters = {"date_from": min(p.start for p in plan.periods).strftime("%Y-%m-%d"),
                   "date_to": max(p.end for p in plan.periods).strftime("%Y-%m-%d")}
    detail_fn = getattr(model, "party_detail", None)
    d = detail_fn(pid, filters) if callable(detail_fn) else {}
    k = d.get("kpis") or {}
    name, cat = d.get("party") or pl.loc[pid, "party"], d.get("category") or ""
    bullets, rows = [], []
    if "supplier" in cat:
        pur, paid, pay = k.get("total_purchase"), k.get("paid"), k.get("payable")
        extra = max((paid or 0) - (pur or 0), 0)
        bullets.append(f"Purchase {inr(pur)} | Paid {inr(paid)} | Payable {inr(pay) if pay is not None else 'not available (bill references incomplete)'}")
        if extra > 0.005:
            bullets.append(f"Paid more than purchase by {inr(extra)} (advance / prior-period bills), shown separately - not netted.")
        rows.append({"side": "supplier", "purchase": pur, "paid": paid, "payable": pay,
                     "advance_or_excess_paid": round(extra, 2)})
    if "customer" in cat:
        sal, rec, rcv = k.get("total_sales"), k.get("received"), k.get("receivable")
        extra = max((rec or 0) - (sal or 0), 0)
        bullets.append(f"Sales {inr(sal)} | Received {inr(rec)} | Receivable {inr(rcv) if rcv is not None else 'not available (bill references incomplete)'}")
        if extra > 0.005:
            bullets.append(f"Received more than sales by {inr(extra)} (advance / prior-period bills), shown separately.")
        rows.append({"side": "customer", "sales": sal, "received": rec, "receivable": rcv,
                     "advance_or_excess_received": round(extra, 2)})
    main = rows[0] if rows else {}
    bal = main.get("payable", main.get("receivable"))
    head = f"{name}: balance {'payable' if 'payable' in main else 'receivable'} = {inr(bal) if bal is not None else 'not available'}."
    others = [pl.loc[i, "party"] for i in ids if i != pid]
    if others:
        bullets.append("Similar ledgers (kept separate, as in the dashboard): " + ", ".join(others[:4]))
    return _res(head, rows, "financial_party_ledger",
                f"party ledger from Financial Dashboard engine | period={_plabel(plan)} | GST incl.", bullets,
                ctx={"kind": "party", "id": pid, "name": name})


def product(plan: Plan, model: Any, t: dict, want: Optional[str] = None) -> dict:
    if len(plan.product_ids) > 1:
        ps = t["product_summary"].set_index("product_id")
        ids = [i for i in plan.product_ids if i in ps.index][:10]
        rows = [{"product": ps.loc[i, "product"], "purchase_qty": ps.loc[i, "purchase_qty"],
                 "sales_qty": ps.loc[i, "sales_qty"], "stock": ps.loc[i, "stock"]} for i in ids]
        return _res(f"{len(rows)} products match your words. Summary below; ask with the exact name for full detail: "
                    + "; ".join(r["product"] for r in rows[:5]) + ".", rows, "financial_product_matches",
                    "product summary | all uploaded data | GST incl.", ctx={"kind": "product", "id": ids[0], "name": rows[0]["product"]})
    pid = plan.product_ids[0]
    filters = {}
    if plan.periods:
        filters = {"date_from": min(p.start for p in plan.periods).strftime("%Y-%m-%d"),
                   "date_to": max(p.end for p in plan.periods).strftime("%Y-%m-%d")}
    d = model.product_detail(pid, filters) or {}
    k, tb = d.get("kpis") or {}, d.get("tables") or {}
    name = d.get("product") or pid
    want = want or ("suppliers" if plan.side == "purchase" else "customers" if plan.side == "sales" else None)
    if want:
        rows = [{"party": r.get("party"), "qty": r.get("qty"), "amount_incl_gst": r.get("amount"),
                 "bills": r.get("invoices")} for r in (tb.get(want) or [])]
        rows.sort(key=lambda r: -(r["qty"] or 0))
        head = (f"{want.title()} of {name} ({_plabel(plan)}): "
                + (", ".join(f"{r['party']} ({num(r['qty'])} qty)" for r in rows[:3]) or "none") + ".")
        return _res(head, rows, f"financial_product_{want}", f"product detail | period={_plabel(plan)} | GST incl.",
                    ctx={"kind": "product", "id": pid, "name": name})
    head = (f"{name} ({_plabel(plan)}): purchased {num(k.get('purchase_qty'))} qty ({inr(k.get('purchase_amount'))}), "
            f"sold {num(k.get('sales_qty'))} qty ({inr(k.get('sales_amount'))}), stock {num(k.get('remaining_stock'))}.")
    bullets = [f"Suppliers: {k.get('total_suppliers')} | Customers: {k.get('total_customers')}"]
    if (k.get("remaining_stock") or 0) < 0:
        bullets.append("Negative stock: sold more than purchased in the uploaded files (opening stock not included).")
    return _res(head, [{"product": name, **{x: k.get(x) for x in ("purchase_qty", "sales_qty", "remaining_stock",
                                                                    "purchase_amount", "sales_amount")}}],
                "financial_product_detail", f"product detail | period={_plabel(plan)} | GST incl.", bullets,
                ctx={"kind": "product", "id": pid, "name": name})


def kpi(plan: Plan, kpis: dict) -> dict:
    labels = {"payable": ("total_payable", "Total payable (to suppliers)"),
              "receivable": ("total_receivable", "Total receivable (from customers)")}
    if plan.kpi in labels:
        key, lbl = labels[plan.kpi]
        return _res(f"{lbl}: {inr(kpis.get(key))}.", [{"kpi": lbl, "value": kpis.get(key)}],
                    f"financial_kpi_{plan.kpi}", "same figure as the Financial Dashboard card | GST incl.")
    show = [("Total sales", "total_sales"), ("Total purchase", "total_purchase"), ("Receipts", "total_receipts"),
            ("Payments", "total_payments"), ("Receivable", "total_receivable"), ("Payable", "total_payable")]
    rows = [{"kpi": a, "value": kpis.get(b)} for a, b in show]
    return _res("Business overview: " + "; ".join(f"{r['kpi']} {inr(r['value'])}" for r in rows) + ".",
                rows, "financial_kpi_overview", "same figures as the Financial Dashboard cards | GST incl.")


def execute(plan: Plan, model: Any, tables: dict, kpis_fn: Callable[[], dict], ctx: Optional[dict] = None) -> Optional[dict]:
    op = plan.op
    if op == "followup" and not ctx:
        return _res("Which product or party do you mean? Please name it once (e.g. 'Cremica ketchup sachet ka supplier'), "
                    "then follow-up questions like 'uska supplier' will work.", [], "financial_followup_needs_context",
                    "no earlier product/party in this chat")
    if op == "followup" and ctx:
        if ctx.get("kind") == "product":
            plan.product_ids = [ctx["id"]]
            want = "suppliers" if (plan.side == "purchase" or "supplier" in plan.query.lower()) else "customers"
            return product(plan, model, tables, want)
        if ctx.get("kind") == "party":
            plan.party_ids = [ctx["id"]]
            return ledger(plan, model, tables)
        return None
    if op == "ledger":
        return ledger(plan, model, tables)
    if op == "product":
        return product(plan, model, tables)
    if op == "rank":
        return rank(plan, tables)
    if op == "total":
        return total(plan, tables)
    if op == "compare":
        return compare(plan, tables)
    if op == "monthly":
        return monthly(plan, tables)
    if op == "inventory":
        return inventory(plan, tables)
    if op == "kpi":
        return kpi(plan, kpis_fn() or {})
    return None
