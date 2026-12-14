"""intent.py - turn any typed question (English / Hindi-in-Roman / Hinglish, with typos)
into a small structured Plan. No numbers are computed here.

Steps: normalise text -> fix typos against a known vocabulary -> map words to concepts
-> find period(s) -> find party / product names in the data (fuzzy) -> choose operation.
"""
from __future__ import annotations

import calendar
import difflib
import re
from dataclasses import dataclass, field
from typing import Any, Optional

import pandas as pd

# ------------------------------------------------------------------ vocabulary
CONCEPTS: dict[str, set[str]] = {
    "sales": {"sale", "sales", "sell", "selling", "sold", "bika", "bike", "biki", "bikri", "becha",
              "beche", "bechi", "bechna", "revenue", "turnover", "customer", "customers", "client",
              "clients", "grahak", "receivable", "receivables", "lena"},
    "purchase": {"purchase", "purchases", "purchased", "kharid", "kharida", "kharide", "kharidi",
                 "kharidna", "buy", "bought", "buying", "supplier", "suppliers", "vendor", "vendors",
                 "mangaya", "mangwaya", "payable", "payables", "dena"},
    "top": {"top", "best", "highest", "most", "max", "maximum", "sabse", "zyada", "jyada", "jada",
            "jyda", "zada", "ziyada", "largest", "biggest", "leading"},
    "low": {"lowest", "least", "minimum", "min", "worst", "kam", "smallest", "bottom"},
    "compare": {"compare", "comparison", "vs", "versus", "mukabla", "muqabla", "tulna", "difference",
                "farak", "fark", "farq", "against"},
    "monthly": {"monthly", "trend", "mahine", "mahina", "month-wise", "monthwise", "har", "growth"},
    "qty": {"qty", "quantity", "quantities", "units", "unit", "pieces", "pcs", "nag", "kitne", "volume"},
    "amount": {"amount", "value", "rupees", "rs", "inr", "paisa", "paise", "worth"},
    "balance": {"baki", "baaki", "bakaya", "bakaaya", "pending", "due", "dues", "outstanding", "balance",
                "udhar", "udhaar", "remaining", "owe", "owes", "lena", "dena", "payable", "receivable"},
    "paid": {"paid", "payment", "payments", "diya", "chukaya", "received", "receipt", "receipts", "mila", "aaya"},
    "total": {"total", "kitna", "kitni", "sum", "overall", "pura", "poora", "kul", "net"},
    "product": {"product", "products", "item", "items", "maal", "saman", "samaan", "goods", "sku", "brand"},
    "party": {"party", "parties", "customer", "customers", "supplier", "suppliers", "vendor", "vendors",
              "client", "clients", "kisne", "kisko", "kisse", "kaun", "kon", "who", "whom"},
    "stock": {"stock", "inventory", "available", "bacha", "bache", "remaining", "godown", "unsold"},
    "negation": {"not", "nahi", "nhi", "nai", "never", "na", "without", "bina", "no"},
    "followup": {"uska", "uski", "uske", "iska", "iski", "iske", "its", "it", "that", "same", "wahi", "usne", "unka"},
    "why": {"why", "kyu", "kyun", "kyon", "reason"},
}
FILLER = {"the", "a", "an", "of", "in", "on", "for", "to", "and", "or", "me", "my", "our", "i", "is", "are",
          "was", "were", "be", "ka", "ki", "ke", "ko", "se", "me", "mein", "mai", "main", "hai", "h", "hain",
          "tha", "thi", "kya", "kaunsa", "kaunse", "konsa", "konse", "which", "what", "give", "show", "tell",
          "list", "batao", "bata", "dikhao", "do", "de", "dedo", "please", "pls", "plz", "with", "by", "from",
          "all", "any", "aur", "bhi", "this", "these", "those", "have", "has", "think", "know", "want",
          "chahiye", "wala", "wale", "wali", "category", "categories", "sheet", "report", "data", "mujhe",
          "hame", "hume", "hamara", "mera", "humne", "maine", "ne", "par", "pe", "tak", "lekin", "but", "only",
          "sirf", "abhi", "about", "can", "could", "you", "get", "find", "check", "much", "many", "number",
          "between", "than", "month", "year", "mahine", "saal", "hua", "hue", "hui", "huye", "gaya", "gaye", "rha",
          "raha", "rhi", "rahi", "should", "sell", "selling", "kon", "kaun", "who"}
MONTHS = {m.lower(): i for i, m in enumerate(calendar.month_name) if m}
MONTHS.update({m.lower(): i for i, m in enumerate(calendar.month_abbr) if m})
MONTHS.update({"sept": 9, "janvari": 1, "farvari": 2, "aprail": 4, "julai": 7, "agast": 8})
VOCAB = sorted({w for s in CONCEPTS.values() for w in s} | set(MONTHS) | {"last", "previous", "pichle",
               "pichla", "this", "current", "is", "quarter"})


def _tokens(text: str) -> list[str]:
    return _tokenize(text)

from services.financial_dashboard.entity_resolver import resolve_candidates as _resolve_candidates
from services.financial_dashboard.query_normalize import normalize_tokens as _normalize_tokens, tokenize as _tokenize


def _tokens_and_fixes(text: str) -> tuple[list[str], list[tuple[str, str]]]:
    raw_toks = _tokenize(text)
    protected = set(FILLER) | set(MONTHS)
    return _normalize_tokens(raw_toks, VOCAB, protected=protected)


def _fix(tok: str) -> str:
    """Correct a typo only to a known keyword; numbers and short words are left alone."""
    if tok in VOCAB or tok.isdigit() or len(tok) < 4:
        return tok
    hit = difflib.get_close_matches(tok, VOCAB, n=1, cutoff=0.82)
    return hit[0] if hit else tok


def concepts_of(tokens: list[str]) -> set[str]:
    return {c for c, words in CONCEPTS.items() if any(t in words for t in tokens)}


# ------------------------------------------------------------------ periods
@dataclass
class Period:
    start: pd.Timestamp
    end: pd.Timestamp
    label: str


def _month_period(y: int, m: int) -> Period:
    s = pd.Timestamp(y, m, 1)
    return Period(s, s + pd.offsets.MonthEnd(0), f"{calendar.month_abbr[m]} {y}")


def find_periods(tokens: list[str], raw: str, data_months: list[pd.Period]) -> list[Period]:
    latest = max(data_months) if data_months else pd.Timestamp.today().to_period("M")
    years = [int(t) for t in tokens if re.fullmatch(r"20\d\d", t)]
    found: list[Period] = []
    for i, t in enumerate(tokens):
        if t not in MONTHS:
            continue
        if t == "may":  # "may I know" is not a month
            nxt = tokens[i + 1] if i + 1 < len(tokens) else ""
            prv = tokens[i - 1] if i else ""
            if nxt in {"i", "we", "you", "be", "have"} or (not years and prv not in {"in", "of", "for", "and", "vs", "se", "aur", "ki", "ka", "me", "mein", "month"} and nxt not in {"me", "mein", "mai", "month", "ki", "ka", "ke", "2026", "2025", "2027"}):
                continue
        m = MONTHS[t]
        nxt = tokens[i + 1] if i + 1 < len(tokens) else ""
        if re.fullmatch(r"20\d\d", nxt):
            y = int(nxt)
        elif len(years) == 1:
            y = years[0]
        else:  # latest year in the data that has this month
            cands = [p.year for p in data_months if p.month == m]
            y = max(cands) if cands else (latest.year if m <= latest.month else latest.year - 1)
        p = _month_period(y, m)
        if all(p.label != f.label for f in found):
            found.append(p)
    low = raw.lower()
    if not found and re.search(r"\b(last|previous|pichle|pichla|pichhle)\s+(month|mahine|mahina)\b", low):
        p = latest - 1
        found.append(_month_period(p.year, p.month))
    if re.search(r"\b(this|current|is)\s+(month|mahine|mahina)\b", low):
        found.append(_month_period(latest.year, latest.month))
    if not found and years:
        y = years[0]  # an FY-style full year request: calendar year
        found.append(Period(pd.Timestamp(y, 1, 1), pd.Timestamp(y, 12, 31), str(y)))
    return found


# ------------------------------------------------------------------ entities
def _norm_name(s: str) -> list[str]:
    toks = _tokens(s)
    return [t for t in toks if t not in {"pvt", "private", "ltd", "limited", "llp", "co", "company", "m/s", "ms", "the"}]


def match_entities(tokens: list[str], names: dict[str, str], used: set[str]) -> list[tuple[str, float]]:
    """names: id -> display name. Returns [(id, score)] best first.
    Only content words (not keywords / fillers / months / numbers) can match a name."""
    skip_words = used | FILLER | set(MONTHS) | {"unsettled", "settled", "bakiya", "bakaya", "baki", "baaki"}
    content = [t for t in tokens if t not in skip_words and not t.isdigit() and len(t) >= 2]
    if not content:
        return []
    winners, _ = _resolve_candidates(content, names)
    if winners:
        return winners
    out = []
    for eid, name in names.items():
        nt = _norm_name(name)
        if not nt:
            continue
        hits, score = 0, 0.0
        for q in content:
            best = max((difflib.SequenceMatcher(None, q, w).ratio() for w in nt), default=0)
            if best >= 0.80:
                hits += 1
                score += best
        if hits:
            out.append((eid, score + (hits / len(nt))))
    out.sort(key=lambda x: -x[1])
    return out


# ------------------------------------------------------------------ plan
@dataclass
class Plan:
    op: str                       # ledger | product | rank | total | compare | monthly | inventory | kpi | followup | unknown
    side: Optional[str] = None    # sales | purchase
    group: str = "product"        # product | party
    metric: str = "amount"        # amount | qty
    order: str = "desc"
    top_n: int = 5
    periods: list = field(default_factory=list)
    party_ids: list = field(default_factory=list)
    product_ids: list = field(default_factory=list)
    with_party: bool = False      # also show the main party per product
    kpi: Optional[str] = None
    concepts: set = field(default_factory=set)
    typo_fixes: list = field(default_factory=list)
    query: str = ""


FINANCE_HINT = {"sales", "purchase", "balance", "paid", "product", "party", "stock", "top", "compare", "monthly"}


def build_plan(query: str, tables: dict[str, Any], ctx: Optional[dict] = None) -> Plan:
    raw = query or ""
    base_tokens, typo_fixes = _tokens_and_fixes(raw.replace("'", ""))
    tokens = []
    seen_pairs = set(typo_fixes)
    for t in base_tokens:
        fixed = _fix(t)
        if fixed != t and (t, fixed) not in seen_pairs:
            typo_fixes.append((t, fixed))
            seen_pairs.add((t, fixed))
        tokens.append(fixed)
    c = concepts_of(tokens)
    low = " ".join(tokens)
    if re.search(r"\bhow (much|many)\b", low):
        c.add("total")
    lines, vouchers = tables["lines"], tables["vouchers"]
    data_months = sorted(set(vouchers["month"].dropna()))
    periods = find_periods(tokens, low, data_months)

    used = {w for words in CONCEPTS.values() for w in words} | {"last", "previous", "pichle", "current"}
    pl = tables["party_ledger"]
    parties = dict(zip(pl["party_id"], pl["party"])) if len(pl) else {}
    prods = dict(zip(tables["product_summary"]["product_id"], tables["product_summary"]["product"])) \
        if len(tables["product_summary"]) else {}
    party_hits = match_entities(tokens, parties, used)
    prod_hits = match_entities(tokens, prods, used)
    # keep only the clear winners (allow equal-score variants of the same name)
    if party_hits:
        top = party_hits[0][1]
        party_hits = [h for h in party_hits if h[1] >= top - 0.05]
    if prod_hits:
        top = prod_hits[0][1]
        prod_hits = [h for h in prod_hits if h[1] >= top - 0.05]
    # a product name word also inside a party name (or the reverse): keep the stronger one
    if party_hits and prod_hits:
        if prod_hits[0][1] >= party_hits[0][1]:
            party_hits = []
        else:
            prod_hits = []

    side = None
    if "sales" in c and "purchase" not in c:
        side = "sales"
    elif "purchase" in c and "sales" not in c:
        side = "purchase"
    elif "sales" in c and "purchase" in c:
        side = "both"

    n = next((int(t) for t in tokens if t.isdigit() and 0 < int(t) <= 100 and not re.fullmatch(r"20\d\d", t)), None)
    metric = "qty" if ("qty" in c or re.search(r"\b(most|sabse|zyada|jyada)\s+(sold|purchased|bika|kharida|kharide|bike)\b", low)
                       or re.search(r"\b(sold|purchased|bika|kharida)\s+(most|sabse)\b", low)) and "amount" not in c else "amount"
    explicit_party_noun = bool(set(tokens) & {"customer", "customers", "supplier", "suppliers", "vendor", "vendors", "client", "clients"})
    explicit_prod_noun = bool(set(tokens) & {"product", "products", "item", "items", "sku", "skus"})
    if ("party" in c or explicit_party_noun) and not explicit_prod_noun:
        group = "party"
    else:
        group = "product"
    plan = Plan(op="unknown", side=side, group=group, metric=metric, top_n=n or 5, periods=periods,
                party_ids=[h[0] for h in party_hits], product_ids=[h[0] for h in prod_hits],
                with_party=("party" in c and "product" in c), concepts=c, query=raw, typo_fixes=typo_fixes)
    if "low" in c and "top" not in c:
        plan.order = "asc"

    # ---- choose operation (most specific first)
    if "negation" in c and not party_hits and ("stock" in c or ("sales" in c and "purchase" in c)
                                              or ("product" in c and ({"sales", "purchase"} & c))):
        plan.op = "inventory"
    elif "followup" in c and not party_hits and not prod_hits:
        plan.op = "followup"
    elif party_hits and not ({"top", "compare", "monthly"} & c):
        plan.op = "ledger"
    elif prod_hits and not ({"top", "compare"} & c):
        plan.op = "product"
    elif "compare" in c and (len(periods) >= 2 or side == "both"):
        plan.op = "compare"
    elif "monthly" in c and ({"sales", "purchase"} & c or "total" in c):
        plan.op = "monthly"
    elif {"top", "low"} & c or n:
        plan.op = "rank"
    elif "balance" in c or (("total" in c or "paid" in c) and not periods and not side):
        plan.op = "kpi"
    elif "total" in c or (side and periods):
        plan.op = "total"
    elif ("product" in c or "party" in c) and side:
        plan.op = "rank"
    elif "stock" in c:
        plan.op = "inventory"
    if plan.op in {"rank", "total", "compare", "monthly"} and not plan.side:
        plan.side = "sales"  # business default; stated in the Basis line
    if plan.op == "kpi":
        if "balance" in c and "purchase" in c and "sales" not in c:
            plan.kpi = "payable"
        elif "balance" in c and "sales" in c and "purchase" not in c:
            plan.kpi = "receivable"
        elif "payable" in tokens or "dena" in tokens:
            plan.kpi = "payable"
        elif "receivable" in tokens or "lena" in tokens:
            plan.kpi = "receivable"
        else:
            plan.kpi = "overview"
    return plan


def is_financial(plan: Plan) -> bool:
    return plan.op != "unknown" or bool(plan.concepts & FINANCE_HINT)
