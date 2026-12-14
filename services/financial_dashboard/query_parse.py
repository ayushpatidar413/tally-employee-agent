"""query_parse.py - free text -> QuerySpec, or None (=> let graph/dynamic_nodes.py answer).

Returning None is the normal, safe outcome for anything not clearly understood.
"""
from __future__ import annotations

import calendar
import re
from typing import Optional

import pandas as pd

from services.financial_dashboard.query_spec import Period, QuerySpec

MONTHS = {m.lower(): i for i, m in enumerate(calendar.month_abbr) if m}
MONTHS.update({m.lower(): i for i, m in enumerate(calendar.month_name) if m})
MONTHS["sept"] = 9
_MONTH_RE = re.compile(r"\b(" + "|".join(sorted(MONTHS, key=len, reverse=True)) + r")\b(?:\s+(20\d{2}))?")
_INTENT = ("top", "most", "highest", "best", "lowest", "least", "total", "compare", "vs", "versus",
           "month wise", "monthly", "trend", "sabse", "kitna", "kitni", "how much", "growth")


def _period(y: int, m: int, m2: Optional[int] = None) -> Period:
    m2 = m2 or m
    start = pd.Timestamp(y, m, 1)
    end = pd.Timestamp(y, m2, 1) + pd.offsets.MonthBegin(1)
    label = start.strftime("%b %Y") if m == m2 else f"{start.strftime('%b')}-{pd.Timestamp(y, m2, 1).strftime('%b %Y')}"
    return Period(start, end, label)


def _periods(q: str, default_year: int) -> Optional[list]:
    found = []
    for m in _MONTH_RE.finditer(q):
        name, year = m.group(1), m.group(2)
        if name in ("may", "mar") and not year and not re.search(r"\b(in|of|for|during|month)\s+" + name, q):
            continue                                   # "may I know..." is not a month
        found.append((MONTHS[name], int(year) if year else None))
    if not found:
        return []
    years = [y for _, y in found if y]
    year = years[0] if years else default_year
    months = [m for m, _ in found]
    if len(months) == 1:
        return [_period(year, months[0])]
    if re.search(r"\b(to|se|between|till|through)\b", q) and not re.search(r"\b(compare|vs|versus)\b", q):
        return [_period(year, months[0], months[-1])]
    return sorted([_period(year, months[0]), _period(year, months[1])], key=lambda p: p.start)  # old -> new


def spec_from_query(query: str, default_year: int) -> Optional[QuerySpec]:
    q = (query or "").lower()
    if re.search(r"payable|receivable|outstanding|pending|baaki|dena|lena|balance|due|advance|receipts?|received|payments?|paid", q):
        return None                                    # ledger questions stay with the old handlers
    periods = _periods(q, default_year)
    if not periods and not any(w in q for w in _INTENT):
        return None
    has_s = re.search(r"\b(sales?|sold|customers?|bika|bike|becha)\b", q)
    has_p = re.search(r"\b(purchase[sd]?|bought|suppliers?|vendors?|kharida|kharide)\b", q)
    if bool(has_s) == bool(has_p):
        return None                                    # neither or both -> do not guess
    side = "sales" if has_s else "purchase"

    if re.search(r"\b(products?|items?|maal|categor\w*)\b", q):
        group = "item"
    elif re.search(r"\b(customers?|suppliers?|vendors?|part(?:y|ies))\b", q):
        group = "party"
    elif re.search(r"month wise|monthly|trend|month by month", q):
        group = "month"
    else:
        group = "none"

    metric = "qty" if re.search(r"\b(qty|quantity|units|pcs|most (sold|purchased|bought)|sabse (zyada|jyada) (bika|kharida))\b", q) else "amount"
    if re.search(r"how many (bills|invoices)|number of (bills|invoices)", q):
        metric = "count"

    n = re.search(r"\btop\s+(\d{1,2})\b", q)
    spec = QuerySpec(
        side=side, group_by=group, metric=metric,
        periods=periods,
        top_n=int(n.group(1)) if n else (5 if "top" in q else 10),
        ascending=bool(re.search(r"\b(lowest|least|worst|bottom)\b", q)),
        gst="incl" if re.search(r"incl\w*\s+gst|with gst|gst (ke )?saath", q) else "excl",
    )
    return spec
