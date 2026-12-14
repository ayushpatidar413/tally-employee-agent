"""Semantic report-type detection and column-role mapping with confidence.

No header name is mandatory: every role is scored from header tokens, the
actual sample values (date / numeric / text share) and sheet context.
Anything below the confidence threshold or ambiguous is flagged
`needs_confirmation` and is excluded from totals until confirmed.
"""
from __future__ import annotations

import re
from decimal import Decimal, InvalidOperation
from typing import Any

import pandas as pd

REPORT_TYPES = ["sales", "purchase", "receivable", "payable", "receipt", "payment"]
CONF_OK = 0.55          # minimum confidence to use a mapped column automatically
AMBIGUITY_GAP = 0.12    # top-2 candidates closer than this => ambiguous


def tokens(text: Any) -> list[str]:
    return [t for t in re.split(r"[^a-z0-9]+", str(text or "").lower()) if t]


# ---------------------------------------------------------------- values ---
def to_decimal(value: Any) -> Decimal | None:
    """Parse '1,23,456.50', '(500)', '1200 Dr', 'Rs. 99' -> Decimal; None if not numeric."""
    if value is None:
        return None
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float, Decimal)):
        if isinstance(value, float) and value != value:
            return None
        return Decimal(str(value))
    s = str(value).strip()
    if not s or s.lower() in {"nan", "none", "null", "-", "--"}:
        return None
    neg = s.startswith("(") and s.endswith(")")
    s = re.sub(r"(?i)\b(dr|cr)\.?$", lambda m: "", s).strip() if re.search(r"(?i)\b(dr|cr)\.?$", s) else s
    s = re.sub(r"(?i)(rs\.?|inr|₹|\$)", "", s)
    s = s.replace(",", "").replace("(", "").replace(")", "").strip()
    if not re.fullmatch(r"-?\d+(\.\d+)?", s):
        return None
    try:
        d = Decimal(s)
    except InvalidOperation:
        return None
    return -d if neg else d


def to_ledger_decimal(value: Any, *, credit_positive: bool = False) -> Decimal | None:
    """Parse Tally ledger balances with Dr/Cr polarity.

    Dr is positive and Cr negative by default (receivable-side convention).
    For supplier/payable reports pass credit_positive=True so Cr is positive.
    Plain numeric values retain their supplied sign.
    """
    if not isinstance(value, str):
        return to_decimal(value)
    match = re.search(r"(?i)\b(dr|cr)\.?\s*$", value.strip())
    amount = to_decimal(value)
    if amount is None or not match:
        return amount
    is_credit = match.group(1).casefold() == "cr"
    positive = is_credit if credit_positive else not is_credit
    return abs(amount) if positive else -abs(amount)


def to_date(value: Any) -> pd.Timestamp | None:
    if value is None or (isinstance(value, float) and value != value):
        return None
    if isinstance(value, pd.Timestamp):
        return value
    s = str(value).strip()
    if not s or s.lower() in {"nan", "nat", "none", "null"}:
        return None
    if re.fullmatch(r"\d{5}(\.\d+)?", s):  # excel serial
        try:
            return pd.Timestamp("1899-12-30") + pd.to_timedelta(float(s), unit="D")
        except Exception:
            return None
    if re.fullmatch(r"\d{1,6}(\.\d+)?", s):  # plain numbers are not dates
        return None
    iso = re.match(r"^\d{4}-\d{2}-\d{2}", s) is not None
    try:
        ts = pd.to_datetime(s, dayfirst=not iso, errors="coerce")
    except Exception:
        return None
    return None if pd.isna(ts) else ts


def _share(values: list[Any], fn) -> float:
    """Coverage across all sampled rows, including blanks.

    Excluding blanks made a column with only a handful of populated cells look
    100% numeric (e.g. Item Total in partially allocated GST exports).
    """
    if not values:
        return 0.0
    return sum(1 for v in values if v not in (None, "") and str(v).strip() and fn(v) is not None) / len(values)


# ------------------------------------------------------------- role specs --
# strong tokens add 1.0, weak 0.5, negative subtract. Purely a scoring prior.
ROLES: dict[str, dict[str, Any]] = {
    "date": {
        "strong": {"date", "dated", "dt", "txn", "posting"},
        "weak": {"day", "period"},
        "neg": {"due", "delivery", "expiry", "maturity", "update", "updated"},
        "kind": "date",
    },
    "party": {
        "strong": {"party", "customer", "supplier", "vendor", "client", "buyer", "seller",
                   "debtor", "creditor", "ledger", "particulars", "account"},
        "weak": {"name", "from", "to", "payee", "payer", "received", "paid"},
        "neg": {"item", "product", "stock", "goods", "bank", "gst", "gstin", "id", "code", "type",
                "group", "city", "state", "address", "phone", "mobile", "email"},
        "kind": "text",
    },
    "product": {
        "strong": {"item", "product", "stock", "goods", "sku", "article", "material"},
        "weak": {"description", "name", "particulars"},
        "neg": {"group", "category", "code", "hsn", "unit", "party", "customer", "supplier", "ledger"},
        "kind": "text",
    },
    "invoice": {
        "strong": {"invoice", "inv", "bill", "voucher", "vch", "ref", "reference", "document", "doc"},
        "weak": {"no", "number", "num", "nbr", "id"},
        "neg": {"date", "type", "amount", "value", "gst", "gstin"},
        "kind": "text",
    },
    "qty": {
        "strong": {"qty", "quantity", "units", "pcs", "nos"},
        "weak": {"billed", "actual", "count"},
        "neg": {"rate", "price", "amount", "value", "total"},
        "kind": "numeric",
    },
    "amount": {
        "strong": {"amount", "amt", "value", "total", "net", "gross", "credit", "debit"},
        "weak": {"invoice", "bill", "sales", "purchase", "payment", "receipt", "paid", "received"},
        "neg": {"tax", "gst", "cgst", "sgst", "igst", "cess", "rate", "price", "discount", "qty",
                "quantity", "round", "roundoff", "freight", "balance", "pending", "outstanding", "due"},
        "kind": "numeric",
    },
    "outstanding": {  # receivable / payable reports: unpaid balance column
        "strong": {"pending", "outstanding", "balance", "remaining", "due", "closing", "unpaid", "os"},
        "weak": {"amount", "amt"},
        "neg": {"date", "days", "overdue_days", "age", "ageing", "aging"},
        "kind": "numeric",
    },
    "batch": {
        "strong": {"batch", "serial", "lot", "imei"},
        "weak": set(),
        "neg": set(),
        "kind": "text",
    },
    "voucher_type": {
        "strong": {"type", "category"},
        "weak": {"voucher", "vch", "transaction", "txn"},
        "neg": {"party", "item", "product", "customer", "supplier"},
        "kind": "text",
    },
}


def _score_header(role: str, header: str) -> float:
    spec = ROLES[role]
    toks = set(tokens(header))
    if not toks:
        return 0.0
    s = sum(1.0 for t in toks if t in spec["strong"]) + sum(0.5 for t in toks if t in spec["weak"])
    s -= sum(1.0 for t in toks if t in spec["neg"])
    return max(0.0, min(s, 2.0)) / 2.0  # 0..1


def _score_values(role: str, values: list[Any]) -> float:
    kind = ROLES[role]["kind"]
    if kind == "date":
        return _share(values, to_date)
    if kind == "numeric":
        return _share(values, to_decimal)
    vals = [str(v).strip() for v in values if v not in (None, "") and str(v).strip()]
    if not vals:
        return 0.0
    text_share = sum(1 for v in vals if to_decimal(v) is None and to_date(v) is None) / len(vals)
    if role == "invoice":  # invoice refs are mostly unique-ish strings incl. digits
        has_digit = sum(1 for v in vals if re.search(r"\d", v)) / len(vals)
        return 0.5 * has_digit + 0.5 * min(1.0, len(set(vals)) / max(1, len(vals)) + 0.3)
    if role == "voucher_type":
        return text_share if len(set(vals)) <= 12 else 0.0
    return text_share


def map_columns(columns: list[str], sample_rows: list[dict[str, Any]], report_type: str | None) -> dict[str, Any]:
    """Return {role: {column, confidence, candidates, ambiguous}} for a sheet."""
    sample = sample_rows[:400]
    cols_vals = {c: [r.get(c) for r in sample] for c in columns}
    result: dict[str, Any] = {}
    for role in ROLES:
        scored: list[tuple[float, str]] = []
        for c in columns:
            h = _score_header(role, c)
            if role == "outstanding" and report_type not in {"receivable", "payable"}:
                pass
            if role == "amount" and report_type in {"receivable", "payable"}:
                h *= 0.3  # for balance reports the balance column is the amount of interest
            v = _score_values(role, cols_vals[c])
            if ROLES[role]["kind"] in {"numeric", "date"} and v < 0.6:
                total = 0.0   # data type contradicts role
            elif role in {"party", "product", "invoice", "batch"} and h == 0 and role != "party":
                total = 0.0   # these need at least a header hint
            else:
                total = 0.6 * h + 0.4 * v if h > 0 else 0.25 * v if role == "party" else 0.0
            scored.append((round(total, 3), c))
        scored.sort(reverse=True)
        top = [s for s in scored if s[0] > 0][:3]
        if not top:
            result[role] = {"column": None, "confidence": 0.0, "candidates": [], "ambiguous": False}
            continue
        ambiguous = len(top) > 1 and (top[0][0] - top[1][0]) < AMBIGUITY_GAP and top[1][0] >= CONF_OK
        note = None
        if role == "amount" and ambiguous:
            # Tax-inclusive "...Total" column is what the party actually owes/pays and is what
            # receipts/payments settle; prefer it over a pre-tax "Item Amount"/"Taxable" column.
            tied = [(sc, c) for sc, c in top if top[0][0] - sc < AMBIGUITY_GAP]
            tot = [(sc, c) for sc, c in tied if "total" in tokens(c)]
            if len(tot) == 1 and len(tied) > 1:
                top = [tot[0]] + [x for x in top if x[1] != tot[0][1]]
                ambiguous = False
                note = f"auto-selected tax-inclusive '{tot[0][1]}' over {[c for _, c in tied if c != tot[0][1]]}"
        result[role] = {
            "column": top[0][1],
            "confidence": top[0][0],
            "candidates": [{"column": c, "score": s} for s, c in top],
            "ambiguous": ambiguous,
            **({"note": note} if note else {}),
        }
    # Prefer the report's accounting ledger amount over item extensions/tax-inclusive
    # helper columns. These exports may contain sparse Item Total cells when GST could
    # not be allocated to an individual item; those must never become report totals.
    preferred = {"sales": ("sales a/c", "sales account"),
                 "purchase": ("purchase a/c", "purchase account")}.get(report_type)
    if preferred:
        exact = [c for c in columns if str(c).strip().casefold() in preferred]
        if len(exact) == 1:
            c = exact[0]
            coverage = _score_values("amount", cols_vals[c])
            if coverage >= 0.80:
                result["amount"].update(column=c, confidence=max(0.90, result["amount"]["confidence"]),
                                        ambiguous=False, preferred_accounting_column=True)

    # Sales invoice identity is the Tally sales voucher number. Bill
    # Reference(s) may contain item-wise New Ref aliases used by settlement
    # allocations, but it must not replace the voucher number as the invoice
    # key. Keep the other candidates available for diagnostics/alias handling.
    if report_type == "sales":
        sales_voucher_candidates = [
            c for c in columns
            if (
                {"voucher", "vch"} & set(tokens(c))
                and {"no", "number", "num", "nbr"} & set(tokens(c))
                and "type" not in tokens(c)
            )
        ]
        if len(sales_voucher_candidates) == 1:
            c = sales_voucher_candidates[0]
            nonblank = sum(
                v is not None and str(v).strip().casefold() not in {"", "nan", "none", "null"}
                for v in cols_vals[c]
            )
            coverage = nonblank / max(len(cols_vals[c]), 1)
            if coverage >= 0.20:
                previous_candidates = result["invoice"].get("candidates", [])
                retained = [
                    item for item in previous_candidates
                    if item.get("column") != c
                ]
                result["invoice"].update(
                    column=c,
                    confidence=1.0,
                    ambiguous=False,
                    candidates=[{"column": c, "score": 1.0}, *retained],
                    preferred_sales_voucher_number=True,
                    note="Tally sales voucher number is the invoice identity; bill references remain settlement aliases",
                )

    # Purchase voucher numbers are often Tally's internal sequence, not the
    # supplier's invoice number. Prefer Tally's external REFERENCE field when
    # present so Payment -> Agst Ref can reconcile to the actual supplier bill.
    if report_type == "purchase":
        reference_candidates = [
            c for c in columns
            if str(c).strip().casefold() in {
                "reference", "bill reference", "supplier invoice reference",
                "supplier invoice no", "supplier invoice number",
                "vendor invoice no", "vendor invoice number",
            }
        ]
        if len(reference_candidates) == 1:
            c = reference_candidates[0]
            nonblank = sum(v is not None and str(v).strip().casefold() not in {"", "nan", "none", "null"}
                           for v in cols_vals[c])
            coverage = nonblank / max(len(cols_vals[c]), 1)
            if coverage >= 0.20:
                result["invoice"].update(
                    column=c, confidence=1.0, ambiguous=False,
                    candidates=[{"column": c, "score": 1.0}],
                    preferred_supplier_bill_reference=True,
                )

    # Transaction exports have explicit counterparty columns. Prefer them over
    # metadata such as "Party Ledger Match Status" even when that metadata
    # contains the strong token "Party" or "Ledger".
    preferred_party_tokens = {
        "sales": {"customer", "client", "buyer"},
        "purchase": {"supplier", "vendor"},
        "receipt": {"party", "customer", "received from"},
        "payment": {"party", "supplier", "paid to"},
        "receivable": {"party", "customer", "ledger"},
        "payable": {"party", "supplier", "ledger"},
    }.get(report_type, set())
    party_candidates = [c for c in columns if " ".join(tokens(c)) in preferred_party_tokens]
    if len(party_candidates) == 1:
        c = party_candidates[0]
        result["party"].update(column=c, confidence=1.0, ambiguous=False,
                               candidates=[{"column": c, "score": 1.0}],
                               preferred_counterparty_column=True)

    # a column can serve only one core role; party beats product on shared 'particulars'
    used: dict[str, str] = {}
    for role in ["date", "invoice", "amount", "outstanding", "qty", "party", "product", "batch", "voucher_type"]:
        col = result[role]["column"]
        if col and col in used and result[role]["confidence"] <= result[used[col]]["confidence"]:
            alt = [c for c in result[role]["candidates"] if c["column"] not in used]
            if alt:
                result[role].update(column=alt[0]["column"], confidence=alt[0]["score"])
            else:
                result[role].update(column=None, confidence=0.0)
        if result[role]["column"]:
            used[result[role]["column"]] = role
    return result


# ------------------------------------------------------------ report type --
TYPE_KEYWORDS = {
    "sales": {"sale", "sales", "customer", "outward", "sold", "debtor"},
    "purchase": {"purchase", "purchases", "supplier", "vendor", "inward", "bought", "creditor"},
    "receivable": {"receivable", "receivables", "debtors", "debtor", "outstanding_r"},
    "payable": {"payable", "payables", "creditors", "creditor"},
    "receipt": {"receipt", "receipts", "received", "collection", "collections"},
    "payment": {"payment", "payments", "paid", "disbursement"},
}


def classify_text(text: str) -> dict[str, float]:
    toks = tokens(text)
    s = {t: 0.0 for t in REPORT_TYPES}
    for rt, kws in TYPE_KEYWORDS.items():
        s[rt] = float(sum(1 for t in toks if t in kws))
    return s


def detect_report_type(file_name: str, sheet_name: str, columns: list[str]) -> dict[str, Any]:
    ctx = classify_text(f"{file_name} {sheet_name}")
    hdr = classify_text(" ".join(columns))
    score = {t: 3.0 * ctx[t] + 1.5 * hdr[t] for t in REPORT_TYPES}
    # "Sales Receipt"/"Payment Receipt" style tie-breaks: party-side words decide
    ranked = sorted(score.items(), key=lambda kv: kv[1], reverse=True)
    best, second = ranked[0], ranked[1]
    total = sum(score.values()) or 1.0
    conf = round(best[1] / total, 3) if best[1] > 0 else 0.0
    ambiguous = best[1] <= 0 or (best[1] - second[1]) < 1.0
    return {
        "report_type": None if best[1] <= 0 else best[0],
        "confidence": conf,
        "ambiguous": ambiguous,
        "scores": {k: round(v, 2) for k, v in score.items() if v > 0},
    }


def classify_voucher_value(value: Any) -> str | None:
    s = classify_text(str(value))
    best = max(s.items(), key=lambda kv: kv[1])
    return best[0] if best[1] > 0 and list(s.values()).count(best[1]) == 1 else None
