"""query_spec.py - one parameterised executor instead of one handler per question.

Flow:  text -> (your existing parsers) -> QuerySpec -> run_spec() -> QueryResult
Anything that cannot be expressed as a QuerySpec returns None, so graph/dynamic_nodes.py
(and exports / custom sheets) stay as the fallback.

Frames contract (one DataFrame per side, built from FinancialModel or Excel):
    date (datetime), party (str), item (str|None), qty (float|None),
    amount (float, excl. GST), gst (float, default 0), voucher_id (str)
Sides: "sales", "purchase", "receipt", "payment".  receipt/payment frames only need
date, party, amount, voucher_id.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Dict, List, Optional

import numpy as np
import pandas as pd

GROUPS = {"item", "party", "month", "none"}
METRICS = {"qty", "amount", "count"}


@dataclass
class Period:
    start: pd.Timestamp
    end: pd.Timestamp  # exclusive
    label: str


@dataclass
class QuerySpec:
    side: str                       # sales | purchase | receipt | payment
    group_by: str = "item"          # item | party | month | none
    metric: str = "amount"          # qty | amount | count
    periods: List[Period] = field(default_factory=list)   # 0, 1 or 2 periods
    top_n: int = 5
    ascending: bool = False
    filters: Dict[str, str] = field(default_factory=dict)  # {"party": exact, "item": exact}
    gst: str = "excl"               # excl | incl
    confidence: float = 1.0         # set by the parser; below ~0.6 -> use fallback


@dataclass
class QueryResult:
    table: pd.DataFrame
    basis: str
    columns_note: str = ""


def _value(df: pd.DataFrame, metric: str, gst: str) -> pd.Series:
    if metric == "qty":
        return df["qty"].fillna(0)
    if metric == "count":
        return pd.Series(1, index=df.index)
    amt = df["amount"].fillna(0)
    return amt + df["gst"].fillna(0) if gst == "incl" else amt


def _slice(df: pd.DataFrame, spec: QuerySpec, period: Optional[Period]) -> pd.DataFrame:
    out = df
    if period is not None:
        out = out[(out["date"] >= period.start) & (out["date"] < period.end)]
    for col, val in spec.filters.items():
        out = out[out[col] == val]
    return out


def _aggregate(df: pd.DataFrame, spec: QuerySpec) -> pd.DataFrame:
    if spec.metric == "count":          # count of distinct vouchers
        key = "month" if spec.group_by == "month" else spec.group_by
        d = df.assign(month=df["date"].dt.strftime("%Y-%m"))
        if key == "none":
            return pd.DataFrame({"name": ["Total"], "value": [d["voucher_id"].nunique()]})
        return (d.groupby(key)["voucher_id"].nunique().rename("value").reset_index()
                .rename(columns={key: "name"}))
    d = df.assign(value=_value(df, spec.metric, spec.gst),
                  month=df["date"].dt.strftime("%Y-%m"))
    if spec.group_by == "none":
        return pd.DataFrame({"name": ["Total"], "value": [d["value"].sum()]})
    return (d.groupby(spec.group_by)["value"].sum().reset_index()
            .rename(columns={spec.group_by: "name"}))


def run_spec(spec: QuerySpec, frames: Dict[str, pd.DataFrame]) -> Optional[QueryResult]:
    df = frames.get(spec.side)
    if df is None or spec.group_by not in GROUPS or spec.metric not in METRICS:
        return None
    if spec.group_by == "item" and "item" not in df:
        return None
    if spec.metric == "qty" and spec.side in ("receipt", "payment"):
        return None                       # no quantity on money vouchers

    periods = spec.periods or [None]
    parts = []
    for p in periods:
        agg = _aggregate(_slice(df, spec, p), spec)
        agg["period"] = p.label if p else "All dates"
        parts.append(agg)

    if len(periods) == 1:
        t = parts[0].drop(columns="period")
        t = (t.sort_values("name") if spec.group_by == "month"
             else t.sort_values("value", ascending=spec.ascending))
        if spec.group_by != "month" and spec.group_by != "none":
            t = t.head(spec.top_n)
        t = t.rename(columns={"value": spec.metric}).reset_index(drop=True)
    else:                                 # two-period comparison
        a, b = parts
        t = (a.set_index("name")["value"].rename(periods[0].label).to_frame()
             .join(b.set_index("name")["value"].rename(periods[1].label), how="outer").fillna(0))
        t["change"] = t.iloc[:, 1] - t.iloc[:, 0]
        base = t.iloc[:, 0].astype(float).replace(0, np.nan)
        t["change_pct"] = (t["change"] / base * 100).round(1)
        if spec.group_by in ("item", "party"):
            t = t.reindex(t.iloc[:, 0:2].sum(axis=1).sort_values(ascending=False).index).head(spec.top_n)
        t = t.reset_index()

    basis = (f"{spec.side} | {spec.metric} | "
             f"{' vs '.join(p.label for p in periods if p) or 'all dates'} | "
             f"{'incl.' if spec.gst == 'incl' else 'excl.'} GST"
             + (f" | filters {spec.filters}" if spec.filters else ""))
    return QueryResult(table=t, basis=basis)


# ----- registry for the few answers that are not "group + metric" (ledger, stock, recon) -----
REPORTS = {}


def report(name):
    def deco(fn):
        REPORTS[name] = fn
        return fn
    return deco
