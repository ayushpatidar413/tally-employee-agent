from __future__ import annotations
"""Deterministic financial model built from raw Excel rows (Decimal arithmetic).

Layers
  raw         -> untouched rows live in the existing `dataset_rows` table; every
                 normalized transaction keeps (dataset, file, sheet, row, raw row)
  normalized  -> `Tx` records produced here
  analytics   -> `FinancialModel.compute()` / `party_detail()` / `product_detail()`

No AI is involved in any number. Anything unreliable is excluded and reported.
"""

import difflib
import hashlib
import re
from collections import defaultdict
from decimal import Decimal
from typing import Any

from .mapper import (
    AMBIGUITY_GAP, CONF_OK, ROLES, classify_voucher_value, detect_report_type, map_columns,
    to_date, to_decimal, to_ledger_decimal,
)

ZERO = Decimal("0")
SALES_SIDE = {"sales", "receipt", "receivable"}
PURCHASE_SIDE = {"purchase", "payment", "payable"}
LEGAL_SUFFIX = {"pvt", "private", "ltd", "limited", "llp", "inc", "co", "company", "corp", "the"}
TOTAL_WORDS = {"total", "grand", "subtotal", "sub", "closing", "opening"}

DEFINITIONS = {
    "total_sales": "Sum of amounts in Sales reports (as mapped). Credit notes / returns count only if present as negative amounts.",
    "total_purchase": "Sum of amounts in Purchase reports (as mapped). Debit notes / returns count only if present as negative amounts.",
    "total_receipts": "Sum of amounts in Receipt reports.",
    "total_payments": "Sum of amounts in Payment reports.",
    "receivable": "Positive unpaid customer balance. Negative ledger balances are shown separately as customer credit/advance. Without a ledger snapshot, invoice-level outstanding uses explicit bill allocations.",
    "payable": "Positive unpaid supplier balance. Negative ledger balances are shown separately as supplier advance/credit. Without a ledger snapshot, invoice-level outstanding uses explicit bill allocations.",
    "total_outstanding": "Receivable + Payable (gross open items in both directions).",
    "net_position": "Receivable - Payable. Positive = more is owed to you than you owe.",
    "stock": "Purchase quantity - Sales quantity from the uploaded reports only. Opening stock, returns and adjustments are not included.",
    "opening_balances": "Not added separately; included only if the source report contains them as rows.",
    "taxes_discounts": "Taken exactly as in the mapped amount column; no tax/discount is added or removed.",
}


def money(d: Decimal | None) -> float | None:
    return None if d is None else float(round(d, 2))


def norm_key(name: str) -> str:
    normalized = str(name).casefold().replace("'", "").replace("’", "")
    toks = [t for t in re.split(r"[^a-z0-9]+", normalized) if t]
    core = [t for t in toks if t not in LEGAL_SUFFIX] or toks
    return " ".join(core)


def entity_id(prefix: str, key: str) -> str:
    return f"{prefix}_{hashlib.md5(key.encode('utf-8')).hexdigest()[:10]}"


def clean_ref(v: Any) -> str:
    s = "" if v is None else str(v).strip()
    if s.lower() in {"nan", "none", "null", "-"}:
        return ""
    if re.fullmatch(r"\d+\.0", s):
        s = s[:-2]
    return s


def ref_key(v: str) -> str:
    return re.sub(r"[^a-z0-9]", "", v.casefold())


def split_bill(bill: str) -> tuple[str, str]:
    """Tally bill names can carry a brand tag after the last underscore,
    e.g. 'MS/25-26/F0-4279_PANSARI' -> ('MS/25-26/F0-4279', 'PANSARI')."""
    s = clean_ref(bill)
    if "_" in s:
        base, brand = s.rsplit("_", 1)
        return base.strip(), brand.strip()
    return s, ""


def bill_hits(bill: str, invoice_key: str) -> bool:
    """True if a bill name refers to the invoice, exactly or after removing its brand tag."""
    if ref_key(bill) == invoice_key:
        return True
    base, brand = split_bill(bill)
    return bool(brand) and ref_key(base) == invoice_key


class Tx:
    __slots__ = ("id", "type", "date", "month", "party", "party_key", "party_id", "invoice", "invoice_key",
                 "product", "product_key", "product_id", "qty", "amount", "financial_amount", "src", "dup", "alloc", "alloc_note",
                 "alloc_matched_amount", "alloc_unmatched_amount", "alloc_on_account_amount", "alloc_new_ref_amount",
                 "alloc_reference_not_in_invoice_amount", "alloc_details")

    def __init__(self, **kw: Any) -> None:
        for k in self.__slots__:
            setattr(self, k, kw.get(k))
        self.alloc = None
        self.alloc_note = None
        self.alloc_matched_amount = ZERO
        self.alloc_unmatched_amount = ZERO
        self.alloc_on_account_amount = ZERO
        self.alloc_new_ref_amount = ZERO
        self.alloc_reference_not_in_invoice_amount = ZERO
        self.alloc_details = []
        self.dup = False

    def row(self) -> dict[str, Any]:
        return {
            "id": self.id, "type": self.type, "date": self.date, "party": self.party, "party_id": self.party_id,
            "invoice": self.invoice, "product": self.product, "product_id": self.product_id,
            "qty": money(self.qty), "amount": money(self.amount),
            "allocation": self.alloc, "allocation_note": self.alloc_note,
            "matched_allocation_amount": money(self.alloc_matched_amount),
            "unmatched_allocation_amount": money(self.alloc_unmatched_amount),
            "on_account_amount": money(self.alloc_on_account_amount),
            "new_reference_amount": money(self.alloc_new_ref_amount),
            "unallocated_total_amount": money(self.alloc_unmatched_amount + self.alloc_on_account_amount + self.alloc_new_ref_amount),
            "reference_not_in_invoice_data_amount": money(self.alloc_reference_not_in_invoice_amount),
            "bill_allocations": list(self.alloc_details),
            "other_allocations": [x for x in self.alloc_details if x.get("bill_type") != "agst ref"],
            "bill_references": ", ".join(
                f"{x['bill']} (₹{money(Decimal(str(x['amount']))):,.2f})"
                for x in self.alloc_details if x.get("bill_type") == "agst ref" and x.get("bill")
            ),
            "source": {k: self.src[k] for k in ("dataset_id", "file", "sheet", "row")},
        }


# =================================================================== model ==

def party_identity_label(name: str) -> str:
    # Keep legal suffixes and meaningful words; ignore punctuation-only variants
    # such as DADDYS KITCHEN vs DADDY'S KITCHEN.
    normalized = str(name).casefold().replace("'", "").replace("’", "")
    return " ".join(t for t in re.split(r"[^a-z0-9]+", normalized) if t)



class FinancialModel:
    def __init__(self, sources: list[dict[str, Any]], overrides: dict[int, dict[str, Any]] | None = None,
                 suffix_map: dict[str, str] | None = None):
        self.sources = [
            {**s, "rows": list(s.get("rows") or [])} if isinstance(s, dict) else s
            for s in sources
        ]
        self.overrides = overrides or {}
        # Confirmed links: sales bill brand tag (normalised) -> supplier ledger party_key.
        self.suffix_map: dict[str, str] = dict(suffix_map or {})
        self._suffix_cache: dict[str, Any] | None = None
        self.profiles: list[dict[str, Any]] = []
        self.txs: list[Tx] = []
        self.skipped: list[dict[str, Any]] = []
        self.rows_imported = 0
        self.bill_allocations: list[dict[str, Any]] = []
        self._build()

    # ------------------------------------------------------------ profile --
    def _profile(self, src: dict[str, Any], rows: list[dict[str, Any]], forced_type: str | None = None,
                 label_suffix: str = "") -> dict[str, Any]:
        ov = self.overrides.get(src["dataset_id"], {})
        det = detect_report_type(src["file"], src["sheet"], src["columns"])
        rtype = forced_type or ov.get("report_type") or det["report_type"]
        type_conf = 1.0 if (ov.get("report_type") or forced_type) else det["confidence"]
        type_amb = False if (ov.get("report_type") or forced_type) else det["ambiguous"]
        mapping = map_columns(src["columns"], rows, rtype)
        for role, col in (ov.get("roles") or {}).items():
            if role in mapping and col in src["columns"]:
                mapping[role].update(column=col, confidence=1.0, ambiguous=False, confirmed=True)
        amount_role = "outstanding" if rtype in {"receivable", "payable"} else "amount"
        needs: list[str] = []
        if not rtype or type_amb:
            needs.append("report_type")
        for role in ("party", amount_role):
            m = mapping[role]
            if not m["column"] or m["confidence"] < CONF_OK:
                needs.append(role)
            elif m["ambiguous"]:
                needs.append(role)
        return {
            "dataset_id": src["dataset_id"], "sheet": src.get("sheet", ""), "file": src["file"], "sheet": src["sheet"] + label_suffix,
            "row_count": len(rows), "report_type": rtype, "report_type_confidence": round(type_conf, 3),
            "report_type_candidates": det["scores"], "mapping": mapping, "amount_role": amount_role,
            "status": "needs_confirmation" if needs else "ok", "needs": sorted(set(needs)),
            "confirmed": bool(ov),
        }

    def _build(self) -> None:
        usable: list[tuple[dict[str, Any], dict[str, Any], list[tuple[int, dict[str, Any]]]]] = []
        for src in self.sources:
            # These sheets are supporting/audit views, not independent transactions.
            # Importing them as financial reports duplicates voucher totals or treats
            # bill-allocation rows as extra receipts/payments.
            sheet_key = re.sub(r"[^a-z0-9]+", " ", str(src.get("sheet", "")).casefold()).strip()
            auxiliary = any(term in sheet_key for term in (
                "summary", "audit", "allocation", "reconciliation", "unresolved"
            ))
            if auxiliary:
                # Preserve bill-wise settlement detail as metadata, but never import
                # allocation rows as additional receipt/payment transactions.
                if "bill allocation" in sheet_key or "settlement allocation trace" in sheet_key:
                    # Support both exporter generations:
                    #   legacy: Bill Name / Allocation Amount
                    #   current: Bill Reference / Allocation Amount (Tally Signed)
                    #   trace:  Bill Reference / Tally Signed Allocation
                    # Never use the absolute-amount helper column for settlement.
                    def pick(row: dict[str, Any], *names: str) -> Any:
                        by_norm = {
                            re.sub(r"[^a-z0-9]+", " ", str(k).casefold()).strip(): v
                            for k, v in row.items()
                        }
                        for name in names:
                            key = re.sub(r"[^a-z0-9]+", " ", name.casefold()).strip()
                            if key in by_norm:
                                return by_norm[key]
                        return None

                    for _, row in (src.get("rows") or []):
                        voucher_kind = pick(row, "Settlement Kind", "Kind", "Voucher Type")
                        signed_amount = pick(
                            row, "Tally Signed Allocation",
                            "Allocation Amount (Tally Signed)",
                            "Allocation Amount",
                        )
                        self.bill_allocations.append({
                            "dataset_id": src["dataset_id"],
                            "workbook_id": src.get("workbook_id"),
                            "type": clean_ref(voucher_kind).casefold(),
                            "party": clean_ref(pick(row, "Party", "Customer", "Supplier")),
                            "bill": clean_ref(pick(row, "Bill Reference", "Bill Name", "Against Bill", "Agst Ref")),
                            "bill_type": clean_ref(pick(row, "Bill Type", "Allocation Type")).casefold(),
                            "amount": to_decimal(signed_amount),
                            # Invoice New Ref rows expose both Tally's signed
                            # allocation and its absolute bill value. Keep both:
                            # the brand-level sales report uses the absolute
                            # invoice bill amount, while settlement traces retain
                            # their signed reversal semantics.
                            "amount_absolute": to_decimal(pick(row, "Allocation Amount (Absolute)")),
                            "master_id": clean_ref(pick(row, "Master ID")),
                            "guid": clean_ref(pick(row, "GUID")),
                            "is_party_ledger": pick(row, "Is Party Ledger"),
                            "date": clean_ref(pick(row, "Settlement Date", "Date")),
                        })
                continue
            rows = list(src.get("rows") or [])
            src["rows"] = rows
            self.rows_imported += len(rows)
            plain = [r for _, r in rows]
            prof = self._profile(src, plain)
            # mixed day-book style sheet: split by a "voucher type" column
            vt = prof["mapping"]["voucher_type"]
            if (prof["status"] != "ok" or not prof["report_type"]) and vt["column"] and not self.overrides.get(src["dataset_id"]):
                groups: dict[str, list[tuple[int, dict[str, Any]]]] = defaultdict(list)
                for rn, r in rows:
                    t = classify_voucher_value(r.get(vt["column"]))
                    if t:
                        groups[t].append((rn, r))
                if len(groups) >= 2:
                    for t, grp in groups.items():
                        p = self._profile(src, [r for _, r in grp], forced_type=t, label_suffix=f" [{t}]")
                        self.profiles.append(p)
                        if p["status"] == "ok":
                            usable.append((src, p, grp))
                    continue
            self.profiles.append(prof)
            if prof["status"] == "ok":
                usable.append((src, prof, rows))
        for src, prof, rows in usable:
            self._normalize(src, prof, rows)
        self._resolve_entities()
        self._dedupe()
        self._prepare_voucher_financial_amounts()
        self._allocate()

    # ---------------------------------------------------------- normalize --



    def _normalize(self, src: dict[str, Any], prof: dict[str, Any], rows: list[tuple[int, dict[str, Any]]]) -> None:
        m = {r: prof["mapping"][r]["column"] for r in ROLES}
        rtype = prof["report_type"]
        amount_col = m[prof["amount_role"]]
        incl_gst_col = next((c for c in src["columns"] if re.sub(r"[^a-z0-9]+", " ", str(c).casefold()).strip() in {
            "item total allocated not voucher gross", "item total allocated", "item total", "total amount"
        }), None)
        last_party, last_date, last_inv, last_gstin = "", None, "", ""
        for rn, r in rows:
            _rp = r.get(m["party"])
            raw_party = "" if _rp is None or str(_rp).strip().casefold() in {"", "none", "null", "nan"} else clean_ref(_rp)
            _rpr = r.get(m["product"]) if m["product"] else None
            raw_prod = "" if _rpr is None or str(_rpr).strip().casefold() in {"", "none", "null", "nan"} else clean_ref(_rpr).rstrip("\\").strip()
            _ri = (r.get(m["invoice"]) if m["invoice"] else None) or r.get("Reference")
            raw_inv = "" if _ri is None or str(_ri).strip().casefold() in {"", "none", "null", "nan"} else clean_ref(_ri)
            first_tok = raw_party.split(" ")[0].casefold() if raw_party else ""
            if raw_party and first_tok not in TOTAL_WORDS:
                last_party = raw_party
                if m["date"] and to_date(r.get(m["date"])) is not None:
                    last_date = to_date(r.get(m["date"]))
                if raw_inv:
                    last_inv = raw_inv
            elif not raw_party and raw_prod and last_party and (not raw_inv or raw_inv == last_inv):
                raw_party = last_party
            party = raw_party
            if rtype in {"sales", "purchase"}:
                _itot = to_decimal(r.get("Item Total (allocated; not voucher gross)")) if "Item Total (allocated; not voucher gross)" in r else None
                if _itot is not None and _itot != ZERO:
                    raw_amount = _itot
                else:
                    _base = to_decimal(r.get(amount_col))
                    _gst = sum((to_decimal(r.get(gc)) or ZERO) for gc in ("Item CGST (allocated)", "Item SGST (allocated)", "Item IGST (allocated)") if gc in r)
                    if _base is not None:
                        raw_amount = _base + _gst if _gst != ZERO else (to_decimal(r.get("Voucher Gross Amount")) if (not raw_prod and r.get("Voucher Gross Amount") not in (None, "")) else _base)
                    else:
                        raw_amount = r.get(amount_col)
            else:
                raw_amount = r.get(amount_col)
            voucher_gross_col = next((c for c in src["columns"]
                if re.sub(r"[^a-z0-9]+", " ", str(c).casefold()).strip() in
                {"voucher gross amount", "invoice gross amount", "bill gross amount"}), None)
            raw_voucher_gross = r.get(voucher_gross_col) if voucher_gross_col else None
            if rtype == "receivable":
                amt = to_ledger_decimal(raw_amount, credit_positive=False)
            elif rtype == "payable":
                amt = to_ledger_decimal(raw_amount, credit_positive=True)
            else:
                amt = to_decimal(raw_amount)
                # Some valid Sales vouchers have a gross total but no inventory
                # account allocation (e.g. service/zero-item vouchers). Keep the
                # voucher row so its gross is included in report-level totals.
                if amt is None and rtype in {"sales", "purchase"} and to_decimal(raw_voucher_gross) is not None:
                    amt = ZERO
            first = party.split(" ")[0].casefold() if party else ""
            gstin_col = next((c for c in src["columns"] if re.sub(r"[^a-z0-9]+", " ", str(c).casefold()).strip()
                              in {"gstin uin", "gstin", "gst number", "gstin number"}), None)
            gstin = clean_ref(r.get(gstin_col)).upper() if gstin_col else ""
            if not party and (raw_prod or raw_inv or to_decimal(raw_voucher_gross) is not None):
                party = "Unassigned / Blank Customer"
                party_label_key = "__unknown__"
                party_key = "name:__unknown__"
            else:
                if not party and (raw_prod or raw_inv or to_decimal(raw_voucher_gross) is not None):
                    party = "Unassigned / Blank Customer"
                    party_label_key = "__unknown__"
                    party_key = "name:__unknown__"
                else:
                    party_label_key = party_identity_label(party)
                    party_key = f"gstin:{gstin}|{party_label_key}" if gstin else f"name:{party_label_key}"
            if not party and amt is None:
                continue  # blank line
            if (not party) or first in TOTAL_WORDS:
                self.skipped.append({"file": src["file"], "sheet": prof["sheet"], "row": rn,
                                     "reason": "total/blank party row" if party else "missing party"})
                continue
            if amt is None:
                if raw_prod or raw_inv:
                    amt = ZERO
                else:
                    self.skipped.append({"file": src["file"], "sheet": prof["sheet"], "row": rn,
                                         "reason": "amount not numeric"})
                    continue
            d = (to_date(r.get(m["date"])) if m["date"] else None) or (last_date if raw_prod else None)
            prod = raw_prod
            qty = to_decimal(r.get(m["qty"])) if m["qty"] else None
            inv = raw_inv or (last_inv if raw_prod else "")
            self.txs.append(Tx(
                id=f"{src['dataset_id']}:{rn}", type=rtype,
                date=d.strftime("%Y-%m-%d") if d is not None else None,
                month=d.strftime("%Y-%m") if d is not None else None,
                party=party, party_key=party_key, invoice=inv, invoice_key=ref_key(inv),
                product=prod, product_key=norm_key(prod) if prod else "", qty=qty, amount=amt,
                src={"dataset_id": src["dataset_id"], "workbook_id": src.get("workbook_id"),
                     "file": src["file"], "sheet": prof["sheet"], "row": rn,
                     "raw": r, "batch": clean_ref(r.get(m["batch"])) if m["batch"] else "",
                     "voucher_gross": to_decimal(r.get(next((c for c in src["columns"]
                         if re.sub(r"[^a-z0-9]+", " ", str(c).casefold()).strip() in
                         {"voucher gross amount", "invoice gross amount", "bill gross amount"}), "")))
                         if rtype in {"sales", "purchase"} else None,
                     "has_voucher_gross": bool(rtype in {"sales", "purchase"} and any(
                         re.sub(r"[^a-z0-9]+", " ", str(c).casefold()).strip() in
                         {"voucher gross amount", "invoice gross amount", "bill gross amount"}
                         for c in src["columns"]))},
            ))

    # --------------------------------------------------- entity resolution --
    def _resolve_entities(self) -> None:
        # A GSTIN is not a ledger identity by itself: Tally can contain separate
        # branch/ledger names under one GSTIN. Keep both the GSTIN and the exact
        # normalized ledger label in the key.
        labels_to_gstin: dict[str, set[str]] = defaultdict(set)
        normalized_to_gstin: dict[str, set[str]] = defaultdict(set)
        for t in self.txs:
            if str(t.party_key).startswith("gstin:"):
                labels_to_gstin[party_identity_label(t.party)].add(t.party_key)
                alias = norm_key(t.party)
                if alias:
                    normalized_to_gstin[alias].add(t.party_key)

        for t in self.txs:
            if str(t.party_key).startswith("gstin:"):
                continue
            exact = party_identity_label(t.party)
            exact_candidates = labels_to_gstin.get(exact, set())
            if len(exact_candidates) == 1:
                t.party_key = next(iter(exact_candidates))
                continue
            if len(exact_candidates) > 1:
                # Same visible ledger label has multiple GSTINs. Without GSTIN
                # on this row, do not guess which legal entity it belongs to.
                t.party_key = f"name:{exact}"
                continue
            alias = norm_key(t.party)
            alias_candidates = normalized_to_gstin.get(alias, set()) if alias else set()
            if len(alias_candidates) == 1:
                t.party_key = next(iter(alias_candidates))
            elif len(alias_candidates) > 1:
                t.party_key = f"name:{exact}"
            else:
                # Preserve the historical legal-suffix alias behaviour only
                # when no GSTIN-backed identity conflicts with that alias.
                t.party_key = f"name:{alias or exact}"

        existing_name_keys = {t.party_key for t in self.txs if str(t.party_key).startswith("name:")}
        for t in self.txs:
            if not str(t.party_key).startswith("name:"):
                continue
            stem = t.party_key.removeprefix("name:")
            parts = stem.split()
            if len(parts) >= 2 and len(parts[-1]) == 2 and parts[-1].isalpha():
                base_alias = norm_key(" ".join(parts[:-1]))
                if base_alias and f"name:{base_alias}" in existing_name_keys and base_alias not in normalized_to_gstin:
                    t.party_key = f"name:{base_alias}"

        names: dict[str, dict[str, int]] = defaultdict(lambda: defaultdict(int))
        pnames: dict[str, dict[str, int]] = defaultdict(lambda: defaultdict(int))
        label_keys: dict[str, set[str]] = defaultdict(set)
        for t in self.txs:
            names[t.party_key][t.party] += 1
            label_keys[party_identity_label(t.party)].add(t.party_key)
            if t.product_key:
                pnames[t.product_key][t.product] += 1
        self.party_display = {k: max(v.items(), key=lambda kv: kv[1])[0] for k, v in names.items()}
        # If one visible label represents multiple GSTIN identities (or an
        # unresolved name-only row), add a compact disambiguator in the UI.
        for label, keys in label_keys.items():
            if len(keys) <= 1:
                continue
            for key in keys:
                if key.startswith("gstin:"):
                    gstin = key.split("|", 1)[0].removeprefix("gstin:")
                    self.party_display[key] = f"{self.party_display[key]} [GSTIN {gstin}]"
                else:
                    self.party_display[key] = f"{self.party_display[key]} [GSTIN unresolved]"
        self.product_display = {k: max(v.items(), key=lambda kv: kv[1])[0] for k, v in pnames.items()}
        for t in self.txs:
            t.party_id = entity_id("p", t.party_key)
            t.product_id = entity_id("i", t.product_key) if t.product_key else None
        # Similar-name warnings are based on visible party labels, not opaque IDs.
        label_display = {party_identity_label(v): v for v in self.party_display.values()}
        self.ambiguous_parties = self._near_pairs(list(label_display), label_display)
        self.ambiguous_products = self._near_pairs(list(self.product_display), self.product_display)

    @staticmethod
    def _near_pairs(keys: list[str], display: dict[str, str]) -> list[dict[str, Any]]:
        out = []
        keys = sorted(keys)[:1500]
        for i, a in enumerate(keys):
            for b in keys[i + 1:]:
                if abs(len(a) - len(b)) > 4:
                    continue
                r = difflib.SequenceMatcher(None, a, b).ratio()
                if r >= 0.88:
                    out.append({"a": display[a], "b": display[b], "similarity": round(r, 2)})
        return out[:200]

    # --------------------------------------------------------- duplicates --
    def _dedupe(self) -> None:
        seen: dict[tuple, int] = {}
        self.dup_cross = 0
        self.dup_same = 0
        same_seen: dict[tuple, int] = {}
        for t in self.txs:
            key = (t.type, t.party_key, t.invoice_key, t.date, t.product_key, str(t.qty), str(t.amount))
            ds = t.src["dataset_id"]
            if key in seen and seen[key] != ds:
                t.dup = True       # identical line in another dataset => same data uploaded twice
                self.dup_cross += 1
            else:
                seen.setdefault(key, ds)
                if (key, ds) in same_seen:
                    self.dup_same += 1  # kept: legitimate repeated lines cannot be told apart
                same_seen[(key, ds)] = 1
        self.txs = [t for t in self.txs if not t.dup]

    def _prepare_voucher_financial_amounts(self) -> None:
        """Keep item/account amounts for product analysis, but use voucher gross
        once per Sales/Purchase voucher for financial totals and invoice balances.

        If the export has no populated voucher-gross value for a voucher, retain
        the mapped accounting amount as a transparent fallback.
        """
        groups: dict[tuple, list[Tx]] = defaultdict(list)
        for tx in self.txs:
            tx.financial_amount = tx.amount or ZERO
            if tx.type in {"sales", "purchase"}:
                raw = tx.src.get("raw", {})
                master = clean_ref(raw.get("Master ID"))
                identity = (tx.src.get("dataset_id"), master or tx.invoice_key or tx.id)
                groups[identity].append(tx)
        for rows in groups.values():
            has_gross_column = any(t.src.get("has_voucher_gross") for t in rows)
            gross_values = [t.src.get("voucher_gross") for t in rows if t.src.get("voucher_gross") is not None]
            if has_gross_column:
                # The export writes Voucher Gross Amount once per voucher. A blank
                # gross is not silently replaced by a line/account amount.
                for t in rows:
                    t.financial_amount = ZERO
                if gross_values:
                    rows[0].financial_amount = gross_values[0]

    def _allocation_party_key(self, label: str) -> str:
        exact = party_identity_label(label)
        candidates = self._allocation_party_aliases.get(exact, set())
        if len(candidates) == 1:
            return next(iter(candidates))
        if len(candidates) > 1:
            return f"name:{exact}"
        alias = norm_key(label)
        alias_candidates = self._allocation_party_norm_aliases.get(alias, set()) if alias else set()
        if len(alias_candidates) == 1:
            return next(iter(alias_candidates))
        if len(alias_candidates) > 1:
            return f"name:{exact}"
        return f"name:{alias or exact}"

    # --------------------------------------------------------- allocation --
    def _allocation_matches_invoice(self, allocation: dict[str, Any], side: str,
                                     party_key: str, invoice_key: str) -> bool:
        bill = clean_ref(allocation.get("bill"))
        party = clean_ref(allocation.get("party"))
        lookup_key = (side, self._allocation_party_key(party), ref_key(bill))
        targets = self.invoice_aliases.get(lookup_key, set())
        canonical = (side, party_key, invoice_key)
        if targets:
            return len(targets) == 1 and canonical in targets
        if self._allocation_party_key(party) == party_key and bill_hits(bill, invoice_key):
            return True
        # If a name-only allocation label is ambiguous across GSTINs, a unique
        # full bill reference can still identify one invoice. Reused references
        # across multiple entities remain ambiguous and are not matched.
        label_targets = self.invoice_label_ref_targets.get(
            (side, party_identity_label(party), ref_key(bill)), set()
        )
        return len(label_targets) == 1 and canonical in label_targets

    def _allocate(self) -> None:
        self._allocation_party_aliases: dict[str, set[str]] = defaultdict(set)
        self._allocation_party_norm_aliases: dict[str, set[str]] = defaultdict(set)
        # Settlement Allocation Trace can exist without Master IDs on the
        # separate Receipt/Payment register. Keep unmatched prior-period refs
        # party-scoped so they are not counted as current bill settlement.
        self.orphan_prior_period_settlements: list[tuple[str, str, Decimal, str, str]] = []
        for tx in self.txs:
            if tx.type in {"sales", "purchase", "receipt", "payment", "receivable", "payable"}:
                self._allocation_party_aliases[party_identity_label(tx.party)].add(tx.party_key)
                alias = norm_key(tx.party)
                if alias:
                    self._allocation_party_norm_aliases[alias].add(tx.party_key)
        """Apply each Tally voucher's bill allocations exactly once.

        Allocation identity includes workbook_id + voucher type + Master ID.
        Legacy rows without workbook_id remain isolated by dataset_id.
        Split allocations are retained individually. Only explicit Agst Ref settles
        an invoice; On Account, New Ref, Advance and unknown types remain unassigned.
        """
        inv_amount: dict[tuple, Decimal] = defaultdict(Decimal)
        inv_new_ref_amount: dict[tuple, Decimal] = defaultdict(Decimal)
        invoice_new_ref_seen: set[tuple] = set()
        new_ref_scopes: set[tuple] = set()
        missing_new_ref_invoices: set[tuple] = set()
        self.invoice_aliases: dict[tuple, set[tuple]] = defaultdict(set)
        self.invoice_label_ref_targets: dict[tuple, set[tuple]] = defaultdict(set)
        invoice_txs_by_voucher: dict[tuple, list[Tx]] = defaultdict(list)
        invoice_txs_by_master: dict[tuple[str, str], list[Tx]] = defaultdict(list)
        invoice_master_guid_candidates: dict[tuple[str, str], set[str]] = defaultdict(set)
        for tx in self.txs:
            if tx.type not in {"sales", "purchase"} or not tx.invoice_key:
                continue
            canonical_key = (tx.type, tx.party_key, tx.invoice_key)
            self.invoice_label_ref_targets[(tx.type, party_identity_label(tx.party), tx.invoice_key)].add(canonical_key)
            inv_amount[canonical_key] += (
                tx.financial_amount if tx.financial_amount is not None else (tx.amount or ZERO)
            )
            raw = tx.src.get("raw", {})
            guid = clean_ref(raw.get("GUID"))
            master_id = clean_ref(raw.get("Master ID"))
            workbook_id = tx.src.get("workbook_id")
            source_identity = (("guid", guid) if guid else
                               (("workbook", workbook_id) if workbook_id else ("dataset", tx.src.get("dataset_id"))))
            voucher_id = guid or master_id
            if guid and master_id:
                invoice_master_guid_candidates[(tx.type, master_id)].add(guid)
            if master_id:
                invoice_txs_by_master[(tx.type, master_id)].append(tx)
            if voucher_id:
                invoice_txs_by_voucher[(tx.type, source_identity, voucher_id)].append(tx)

        invoice_master_guid = {
            key: next(iter(values)) for key, values in invoice_master_guid_candidates.items()
            if len(values) == 1
        }

        # Prefer the explicit Tally New Ref allocations from the invoice export.
        # These can differ from Voucher No. and several item/brand refs can belong
        # to one invoice voucher. All aliases point to one canonical invoice key.
        seen_new_ref_allocations: set[tuple] = set()
        self.ambiguous_new_ref_allocations = 0
        for allocation in self.bill_allocations:
            side = clean_ref(allocation.get("type")).casefold()
            bill_type = clean_ref(allocation.get("bill_type")).casefold()
            bill = clean_ref(allocation.get("bill"))
            if side not in {"sales", "purchase"} or bill_type != "new ref" or not bill:
                continue
            if allocation.get("is_party_ledger") is not None and str(allocation.get("is_party_ledger")).casefold() not in {"true", "1", "yes"}:
                continue
            coverage_scope = (("workbook", allocation.get("workbook_id")) if allocation.get("workbook_id")
                              else ("dataset", allocation.get("dataset_id")))
            new_ref_scopes.add((side, coverage_scope))
            guid = clean_ref(allocation.get("guid"))
            master_id = clean_ref(allocation.get("master_id"))
            if not guid and master_id and (side, master_id) in invoice_master_guid:
                guid = invoice_master_guid[(side, master_id)]
            workbook_id = allocation.get("workbook_id")
            source_identity = (("guid", guid) if guid else
                               (("workbook", workbook_id) if workbook_id else ("dataset", allocation.get("dataset_id"))))
            voucher_id = guid or master_id
            invoice_txs = invoice_txs_by_voucher.get((side, source_identity, voucher_id), []) if voucher_id else []
            party_label = clean_ref(allocation.get("party"))
            party_key = self._allocation_party_key(party_label)
            # A New Ref trace may be exported in a different workbook from the
            # invoice register. If its Master ID identifies exactly one invoice
            # (after party validation), safely bridge the workbook boundary.
            if not invoice_txs and master_id:
                master_candidates = invoice_txs_by_master.get((side, master_id), [])
                master_targets = {
                    (tx.party_key, tx.invoice_key)
                    for tx in master_candidates
                    if party_key in {tx.party_key, f"name:{party_identity_label(tx.party)}"}
                }
                if len(master_targets) == 1:
                    invoice_txs = [tx for tx in master_candidates
                                   if (tx.party_key, tx.invoice_key) in master_targets]
            canonical_targets = {
                (side, invoice_tx.party_key, invoice_tx.invoice_key)
                for invoice_tx in invoice_txs
                if party_key in {invoice_tx.party_key, f"name:{party_identity_label(invoice_tx.party)}"}
            }
            if len(canonical_targets) != 1:
                if len(canonical_targets) > 1:
                    self.ambiguous_new_ref_allocations += 1
                continue
            canonical_key = next(iter(canonical_targets))
            raw_ref_amount = allocation.get("amount_absolute")
            if raw_ref_amount is None:
                raw_ref_amount = allocation.get("amount")
            ref_amount = abs(Decimal(str(raw_ref_amount))) if raw_ref_amount is not None else ZERO
            # The same Tally New Ref trace may be present in both the Sales/Purchase
            # export and the Receipt/Payment export. Count a voucher allocation once.
            dedupe_voucher = ("master", master_id) if master_id else (("guid", guid) if guid else source_identity)
            dedupe_key = (side, dedupe_voucher, party_identity_label(party_label), ref_key(bill), str(ref_amount))
            if dedupe_key in seen_new_ref_allocations:
                continue
            seen_new_ref_allocations.add(dedupe_key)
            invoice_new_ref_seen.add(canonical_key)
            inv_new_ref_amount[canonical_key] += ref_amount
            invoice_tx = next(tx for tx in invoice_txs
                              if (side, tx.party_key, tx.invoice_key) == canonical_key)
            alias_key = ref_key(bill)
            voucher_new_refs = {
                clean_ref(a.get("bill"))
                for a in self.bill_allocations
                if clean_ref(a.get("type")).casefold() == side
                and clean_ref(a.get("bill_type")).casefold() == "new ref"
                and clean_ref(a.get("bill"))
                and (
                    (guid and clean_ref(a.get("guid")) == guid)
                    or (not guid and master_id and clean_ref(a.get("master_id")) == master_id)
                )
            }
            _, ref_brand = split_bill(bill)
            if (
                "Voucher No." in invoice_tx.src.get("raw", {})
                and len(voucher_new_refs) == 1
                and not ref_brand
                and ref_key(bill) != invoice_tx.invoice_key
                and not any(
                    clean_ref(a.get("bill_type")).casefold() == "agst ref"
                    and ref_key(clean_ref(a.get("bill"))) == invoice_tx.invoice_key
                    for a in self.bill_allocations
                )
            ):
                new_canonical = (side, invoice_tx.party_key, alias_key)
                for t in self.txs:
                    if t.type == side and t.party_key == invoice_tx.party_key and t.invoice_key == invoice_tx.invoice_key:
                        t.invoice = bill
                        t.invoice_key = alias_key
                if canonical_key in inv_amount:
                    inv_amount[new_canonical] = inv_amount.pop(canonical_key)
                if canonical_key in inv_new_ref_amount:
                    inv_new_ref_amount[new_canonical] = inv_new_ref_amount.pop(canonical_key)
                if canonical_key in invoice_new_ref_seen:
                    invoice_new_ref_seen.remove(canonical_key)
                    invoice_new_ref_seen.add(new_canonical)
                canonical_key = new_canonical
            self.invoice_aliases[(side, invoice_tx.party_key, alias_key)].add(canonical_key)
            self.invoice_aliases[(side, f"name:{party_identity_label(invoice_tx.party)}", alias_key)].add(canonical_key)
            base, brand = split_bill(bill)
            if brand and base and ref_key(base) != alias_key:
                self.invoice_aliases[(side, invoice_tx.party_key, ref_key(base))].add(canonical_key)
                self.invoice_aliases[(side, f"name:{party_identity_label(invoice_tx.party)}", ref_key(base))].add(canonical_key)

        # A workbook that supplies New Ref mappings establishes coverage for
        # that transaction side. Bills in the same workbook without a mapped
        # New Ref remain visible but cannot be treated as verified bill balances.
        for tx in self.txs:
            if tx.type not in {"sales", "purchase"} or not tx.invoice_key:
                continue
            workbook_id = tx.src.get("workbook_id")
            coverage_scope = (("workbook", workbook_id) if workbook_id
                              else ("dataset", tx.src.get("dataset_id")))
            canonical_key = (tx.type, tx.party_key, tx.invoice_key)
            if (tx.type, coverage_scope) in new_ref_scopes and canonical_key not in invoice_new_ref_seen:
                missing_new_ref_invoices.add(canonical_key)

        for canonical_key in invoice_new_ref_seen:
            # Tally's New Ref amount is the bill-reference value used for
            # settlement. It is already GST-inclusive in the source allocation.
            inv_amount[canonical_key] = inv_new_ref_amount.get(canonical_key, ZERO)
        inv_paid: dict[tuple, Decimal] = defaultdict(Decimal)
        invoice_agst_ref_seen: set[tuple] = set()
        self.alloc_matched = 0
        self.alloc_unmatched_ref = 0
        self.alloc_no_ref = 0
        self.alloc_unallocated_amount = ZERO
        self.alloc_overallocated_vouchers = 0
        self.alloc_overallocated_amount = ZERO
        self.unmatched_allocation_sides: set[str] = set()

        # Voucher transactions indexed once. This prevents applying one voucher's
        # allocation rows repeatedly if an export contains multiple party rows.
        tx_by_voucher: dict[tuple, list[Tx]] = defaultdict(list)
        tx_by_master_id: dict[tuple[str, str], list[Tx]] = defaultdict(list)
        master_guid_candidates: dict[tuple[str, str], set[str]] = defaultdict(set)
        for tx in self.txs:
            if tx.type not in {"receipt", "payment"}:
                continue
            raw = tx.src.get("raw", {})
            guid = clean_ref(raw.get("GUID"))
            master_id = clean_ref(raw.get("Master ID"))
            if guid and master_id:
                master_guid_candidates[(tx.type, master_id)].add(guid)
            if master_id:
                tx_by_master_id[(tx.type, master_id)].append(tx)
            if guid:
                tx_by_voucher[(("guid", guid), tx.type, guid)].append(tx)
            elif master_id:
                workbook_id = tx.src.get("workbook_id")
                source_identity = (("workbook", workbook_id) if workbook_id else ("dataset", tx.src.get("dataset_id")))
                tx_by_voucher[(source_identity, tx.type, master_id)].append(tx)

        master_guid = {k: next(iter(v)) for k, v in master_guid_candidates.items() if len(v) == 1}

        if self.bill_allocations:
            by_voucher: dict[tuple, list[dict[str, Any]]] = defaultdict(list)
            for allocation in self.bill_allocations:
                voucher_type = clean_ref(allocation.get("type")).casefold()
                master_id = clean_ref(allocation.get("master_id"))
                workbook_id = allocation.get("workbook_id")
                guid = clean_ref(allocation.get("guid"))
                if not guid and master_id and (voucher_type, master_id) in master_guid:
                    guid = master_guid[(voucher_type, master_id)]
                source_identity = (("guid", guid) if guid else
                                   (("workbook", workbook_id) if workbook_id else ("dataset", allocation.get("dataset_id"))))
                voucher_id = guid or master_id
                if voucher_type in {"receipt", "payment"} and voucher_id:
                    by_voucher[(source_identity, voucher_type, voucher_id)].append(allocation)

            # Process each voucher once. Where a voucher has multiple party rows,
            # route allocation rows to the matching party row. If only one transaction
            # row exists, it is the unambiguous fallback.
            for voucher_key, allocations in by_voucher.items():
                # The new Sales/Purchase workbook's Settlement Allocation Trace
                # can overlap the older Receipt/Payment workbook's Bill Allocations.
                # Master ID + allocation identity makes those rows one settlement, not two.
                unique_allocations: list[dict[str, Any]] = []
                seen_allocations: set[tuple] = set()
                for allocation in allocations:
                    amount = allocation.get("amount")
                    dedupe_key = (
                        clean_ref(allocation.get("master_id")),
                        party_identity_label(clean_ref(allocation.get("party"))),
                        ref_key(clean_ref(allocation.get("bill"))),
                        clean_ref(allocation.get("bill_type")).casefold(),
                        str(amount if amount is not None else ZERO),
                    )
                    if dedupe_key not in seen_allocations:
                        seen_allocations.add(dedupe_key)
                        unique_allocations.append(allocation)
                allocations = unique_allocations
                voucher_txs = tx_by_voucher.get(voucher_key, [])
                if not voucher_txs:
                    # Trace and payment register exports can carry the same Tally
                    # Master ID while belonging to different workbook IDs. Bridge
                    # only when that Master ID resolves to one unique party/voucher
                    # identity in the transaction register; never guess on collision.
                    master_id = clean_ref(allocations[0].get("master_id")) if allocations else ""
                    master_candidates = tx_by_master_id.get((voucher_key[1], master_id), []) if master_id else []
                    candidate_identities = {
                        (clean_ref(tx.src.get("raw", {}).get("GUID")),
                         tx.src.get("workbook_id"), tx.src.get("dataset_id"))
                        for tx in master_candidates
                    }
                    if master_candidates and len(candidate_identities) == 1:
                        voucher_txs = master_candidates
                if not voucher_txs:
                    # A standalone Settlement Allocation Trace is still valid
                    # bill-level evidence even when the Receipt/Payment export
                    # does not contain Master ID/GUID columns. Match it by the
                    # strict party + bill-reference key; never by bill alone.
                    voucher_type = voucher_key[1]
                    for allocation in allocations:
                        bill_type = clean_ref(allocation.get("bill_type")).casefold()
                        if bill_type != "agst ref":
                            continue
                        raw_amount = allocation.get("amount")
                        if raw_amount is None:
                            continue
                        amount = Decimal(str(raw_amount))
                        normalized_amount = -amount if voucher_type == "payment" else amount
                        if normalized_amount == ZERO:
                            continue

                        side = "sales" if voucher_type == "receipt" else "purchase"
                        party = clean_ref(allocation.get("party"))
                        bill = clean_ref(allocation.get("bill"))
                        allocation_party_key = self._allocation_party_key(party)
                        key = (side, allocation_party_key, ref_key(bill))
                        alias_targets = self.invoice_aliases.get(key, set())
                        if len(alias_targets) == 1:
                            key = next(iter(alias_targets))
                        elif len(alias_targets) > 1:
                            key = None
                        elif key not in inv_amount:
                            label_targets = self.invoice_label_ref_targets.get(
                                (side, party_identity_label(party), ref_key(bill)), set()
                            )
                            if len(label_targets) == 1:
                                key = next(iter(label_targets))
                            elif len(label_targets) > 1:
                                key = None
                            else:
                                base, brand = split_bill(bill)
                                alt = (side, allocation_party_key, ref_key(base))
                                alt_targets = self.invoice_aliases.get(alt, set())
                                label_alt_targets = self.invoice_label_ref_targets.get(
                                    (side, party_identity_label(party), ref_key(base)), set()
                                )
                                if len(alt_targets) == 1:
                                    key = next(iter(alt_targets))
                                elif len(alt_targets) > 1 or len(label_alt_targets) > 1:
                                    key = None
                                elif len(label_alt_targets) == 1:
                                    key = next(iter(label_alt_targets))
                                elif brand and alt in inv_amount:
                                    key = alt

                        if key is not None and key in inv_amount:
                            if normalized_amount != ZERO:
                                invoice_agst_ref_seen.add(key)
                            inv_paid[key] += normalized_amount
                            self.alloc_matched += 1
                        else:
                            self.alloc_unmatched_ref += 1
                            self.unmatched_allocation_sides.add(side)
                            party_candidates = self._allocation_party_aliases.get(
                                party_identity_label(party), set()
                            )
                            if len(party_candidates) == 1:
                                self.orphan_prior_period_settlements.append((
                                    side, next(iter(party_candidates)), normalized_amount,
                                    clean_ref(allocation.get("date"))[:10], party,
                                ))
                    continue

                alloc_by_party: dict[str, list[dict[str, Any]]] = defaultdict(list)
                for allocation in allocations:
                    alloc_by_party[party_identity_label(clean_ref(allocation.get("party")))].append(allocation)

                tx_by_party: dict[str, list[Tx]] = defaultdict(list)
                for tx in voucher_txs:
                    tx_by_party[party_identity_label(tx.party)].append(tx)

                routed: dict[int, list[dict[str, Any]]] = defaultdict(list)
                for party_key, party_allocations in alloc_by_party.items():
                    candidates = tx_by_party.get(party_key, [])
                    if len(candidates) == 1:
                        routed[id(candidates[0])].extend(party_allocations)
                    elif not candidates and len(voucher_txs) == 1:
                        routed[id(voucher_txs[0])].extend(party_allocations)
                    # Ambiguous party routing is deliberately not guessed.

                for tx in voucher_txs:
                    tx_allocations = routed.get(id(tx), [])
                    for allocation in tx_allocations:

                        bill_type = clean_ref(allocation.get("bill_type")).casefold()
                        raw_amount = allocation.get("amount")
                        amount = raw_amount if raw_amount is not None else ZERO

                        # Tally convention in this export:
                        # Receipt normal allocations are positive.
                        # Payment normal allocations are negative.
                        # Reverse the Payment sign for dashboard calculations,
                        # while preserving negative Receipt reversals.
                        normalized_amount = (
                            -amount if tx.type == "payment" else amount
                        )

                        bill = clean_ref(allocation.get("bill"))
                        party = clean_ref(allocation.get("party"))

                        if amount != ZERO or bill or bill_type:
                            tx.alloc_details.append({
                                "bill": bill or "(no bill reference)",
                                "bill_type": bill_type or "unknown",
                                "amount": money(normalized_amount),
                                "raw_amount": money(amount),
                                "party": party,
                                "is_party_ledger": allocation.get("is_party_ledger"),
                                "matched_invoice_data": False,
                                "brand": split_bill(bill)[1],
                            })

                        if bill_type == "agst ref":
                            side = "sales" if tx.type == "receipt" else "purchase"
                            allocation_party_key = self._allocation_party_key(party)
                            key = (side, allocation_party_key, ref_key(bill))
                            alias_targets = self.invoice_aliases.get(key, set())
                            if len(alias_targets) == 1:
                                key = next(iter(alias_targets))
                            elif len(alias_targets) > 1:
                                key = None
                            elif key not in inv_amount:
                                label_targets = self.invoice_label_ref_targets.get(
                                    (side, party_identity_label(party), ref_key(bill)), set()
                                )
                                if len(label_targets) == 1:
                                    key = next(iter(label_targets))
                                elif len(label_targets) > 1:
                                    key = None
                                else:
                                    base, brand = split_bill(bill)
                                    alt = (side, allocation_party_key, ref_key(base))
                                    alt_targets = self.invoice_aliases.get(alt, set())
                                    label_alt_targets = self.invoice_label_ref_targets.get(
                                        (side, party_identity_label(party), ref_key(base)), set()
                                    )
                                    if len(alt_targets) == 1:
                                        key = next(iter(alt_targets))
                                    elif len(alt_targets) > 1 or len(label_alt_targets) > 1:
                                        key = None
                                    elif len(label_alt_targets) == 1:
                                        key = next(iter(label_alt_targets))
                                    elif brand and alt in inv_amount:
                                        key = alt

                            if normalized_amount != ZERO:
                                if key is not None and key in inv_amount:
                                    settlement = normalized_amount

                                    tx.alloc_matched_amount += settlement
                                    self.alloc_matched += 1
                                    if settlement != ZERO:
                                        invoice_agst_ref_seen.add(key)
                                    inv_paid[key] += settlement
                                    tx.alloc_details[-1]["matched_invoice_data"] = True
                                    tx.alloc_details[-1]["matched_invoice_party_key"] = key[1]

                                else:
                                    # Valid Tally allocation, but invoice is
                                    # outside the currently uploaded register.
                                    prior_period_settlement = normalized_amount

                                    tx.alloc_reference_not_in_invoice_amount += (
                                        prior_period_settlement
                                    )
                                    self.alloc_unmatched_ref += 1
                                    self.unmatched_allocation_sides.add(side)

                        elif bill_type == "on account":
                            tx.alloc_on_account_amount += normalized_amount

                        elif bill_type == "new ref":
                            tx.alloc_new_ref_amount += normalized_amount

                        else:
                            # Advance / Unknown / blank cannot settle
                            # an existing invoice.
                            tx.alloc_unmatched_amount += normalized_amount


                    # Compare gross allocation lines with voucher gross amount while
                    # retaining signed net amounts for invoice settlement/reversals.
                    # Reconcile using signed allocation values.
                    # Payment values are already normalized for display;
                    # Receipt reversals must retain their negative sign.
                    explained_gross = sum(
                        (Decimal(str(x.get("amount") or 0)) for x in tx.alloc_details),
                        ZERO,
                    )
                        
                    voucher_amount = abs(tx.amount or ZERO)
                    if explained_gross > voucher_amount + Decimal("0.01"):
                        self.alloc_overallocated_vouchers += 1
                        self.alloc_overallocated_amount += explained_gross - voucher_amount
                    remainder = max(voucher_amount - explained_gross, ZERO)
                    tx.alloc_unmatched_amount += remainder

                    unassigned = (tx.alloc_unmatched_amount + tx.alloc_on_account_amount +
                                  tx.alloc_new_ref_amount)
                    if tx.alloc_matched_amount > ZERO and unassigned <= Decimal("0.01"):
                        tx.alloc = "allocated"
                    elif tx.alloc_matched_amount > ZERO:
                        tx.alloc = "partial"
                    else:
                        tx.alloc = "unallocated"
                    tx.alloc_note = None if tx.alloc == "allocated" else (
                        "voucher contains both bill references and unassigned amounts"
                        if tx.alloc_matched_amount > ZERO else
                        "no explicit Agst Ref allocation in Tally export"
                    )
                    if unassigned > ZERO:
                        self.alloc_no_ref += 1
                        self.alloc_unallocated_amount += unassigned

            # A transaction with no allocation rows is wholly unallocated.
            for voucher_key, voucher_txs in tx_by_voucher.items():
                if voucher_key in by_voucher:
                    continue
                for tx in voucher_txs:
                    tx.alloc = "unallocated"
                    tx.alloc_note = "no bill allocation rows found for this voucher"
                    tx.alloc_unmatched_amount = abs(tx.amount or ZERO)
                    self.alloc_no_ref += 1
                    self.alloc_unallocated_amount += tx.alloc_unmatched_amount

            # Missing Master ID cannot safely be joined to any allocation row.
            for tx in self.txs:
                if tx.type in {"receipt", "payment"} and not clean_ref(tx.src.get("raw", {}).get("Master ID")):
                    tx.alloc = "unallocated"
                    tx.alloc_note = "missing Master ID; bill allocations cannot be linked safely"
                    tx.alloc_unmatched_amount = abs(tx.amount or ZERO)
                    self.alloc_no_ref += 1
                    self.alloc_unallocated_amount += tx.alloc_unmatched_amount
        else:
            # Compatibility fallback for workbooks without a Bill Allocations sheet.
            for tx in self.txs:
                if tx.type not in {"receipt", "payment"}:
                    continue
                side = "sales" if tx.type == "receipt" else "purchase"
                if not tx.invoice_key:
                    tx.alloc, tx.alloc_note = "unallocated", "no invoice reference (party-level)"
                    tx.alloc_unmatched_amount = abs(tx.amount or ZERO)
                    self.alloc_no_ref += 1
                    self.alloc_unallocated_amount += tx.alloc_unmatched_amount
                    continue
                key = (side, tx.party_key, tx.invoice_key)
                if key in inv_amount:
                    amount = tx.amount or ZERO
                    tx.alloc = "allocated"
                    tx.alloc_matched_amount = amount
                    inv_paid[key] += amount
                    self.alloc_matched += 1
                else:
                    tx.alloc, tx.alloc_note = "unallocated", "invoice reference not found for this party"
                    tx.alloc_unmatched_amount = abs(tx.amount or ZERO)
                    self.alloc_unmatched_ref += 1
                    self.alloc_unallocated_amount += tx.alloc_unmatched_amount

        # If a name-only receipt/payment is ambiguous across GSTINs but every
        # rupee in that voucher is allocated to one uniquely resolved invoice
        # party, attribute the whole voucher to that proven party. Mixed or
        # partially unallocated vouchers remain under the unresolved source label.
        for tx in self.txs:
            if tx.type not in {"receipt", "payment"} or not str(tx.party_key).startswith("name:"):
                continue
            target_keys = {
                detail.get("matched_invoice_party_key")
                for detail in tx.alloc_details
                if detail.get("matched_invoice_data") and detail.get("matched_invoice_party_key")
            }
            if len(target_keys) != 1:
                continue
            no_other_allocations = all(abs(value or ZERO) <= Decimal("0.01") for value in (
                tx.alloc_unmatched_amount, tx.alloc_on_account_amount, tx.alloc_new_ref_amount,
                tx.alloc_reference_not_in_invoice_amount,
            ))
            if (no_other_allocations and
                    abs(abs(tx.amount or ZERO) - abs(tx.alloc_matched_amount or ZERO)) <= Decimal("0.01")):
                target_key = next(iter(target_keys))
                tx.party_key = target_key
                tx.party_id = entity_id("p", target_key)

        self.invoices: dict[tuple, dict[str, Any]] = {}
        for key, amount in inv_amount.items():
            due_amount = max(amount, ZERO)
            credit_amount = max(-amount, ZERO)
            if key in missing_new_ref_invoices and key not in invoice_agst_ref_seen:
                self.invoices[key] = {
                    "side": key[0], "party_key": key[1], "invoice_key": key[2],
                    "amount": amount, "due_amount": due_amount, "credit": credit_amount,
                    "paid": ZERO, "matched_settlement_total": ZERO,
                    "excess_settlement": ZERO, "outstanding": None,
                    "status": "unallocated_reference", "reference_allocated": False,
                }
                continue
            paid = inv_paid.get(key, ZERO)
            paid_for_status = min(max(paid, ZERO), due_amount)
            excess_settlement = max(paid - due_amount, ZERO) if due_amount > ZERO else ZERO
            status = (
                "credit" if credit_amount > ZERO and due_amount == ZERO else
                "paid" if paid_for_status >= due_amount and due_amount > ZERO else
                "pending" if paid_for_status <= ZERO else "partial"
            )
            self.invoices[key] = {
                "side": key[0], "party_key": key[1], "invoice_key": key[2],
                "amount": amount, "due_amount": due_amount, "credit": credit_amount,
                "paid": paid_for_status, "matched_settlement_total": paid,
                "excess_settlement": excess_settlement,
                "outstanding": max(due_amount - paid_for_status, ZERO), "status": status,
                "reference_allocated": True,
            }
        for tx in self.txs:
            if tx.type in {"sales", "purchase"} and tx.invoice_key:
                tx.alloc = self.invoices[(tx.type, tx.party_key, tx.invoice_key)]["status"]

    # ================================================================ views =
    def _filter(self, f: dict[str, Any]) -> list[Tx]:
        out = []
        pt = f.get("party_type")
        cls = self._party_classes()
        for t in self.txs:
            if f.get("date_from") and (not t.date or t.date < f["date_from"]):
                continue
            if f.get("date_to") and (not t.date or t.date > f["date_to"]):
                continue
            tt = f.get("tx_type")
            if tt == "sales" and t.type not in SALES_SIDE:
                continue
            if tt == "purchase" and t.type not in PURCHASE_SIDE:
                continue
            if pt and pt in ("supplier", "customer") and pt not in cls.get(t.party_key, set()):
                continue
            if f.get("party_id") and t.party_id != f["party_id"]:
                continue
            if f.get("product_id"):
                if t.product_id != f["product_id"]:
                    continue
            st = f.get("status")
            if st and t.type in {"sales", "purchase"} and t.alloc != {"partial": "partial"}.get(st, st):
                continue
            out.append(t)
        return out

    def _party_classes(self) -> dict[str, set[str]]:
        if not hasattr(self, "_cls"):
            c: dict[str, set[str]] = defaultdict(set)
            for t in self.txs:
                if t.type in SALES_SIDE:
                    c[t.party_key].add("customer")
                if t.type in PURCHASE_SIDE:
                    c[t.party_key].add("supplier")
            self._cls = c
        return self._cls

    def _has_type(self, t: str) -> bool:
        return any(x.type == t for x in self.txs)

    def _balance_basis(self, f: dict[str, Any]) -> bool:
        """True only when unfiltered report balances can be used as closing balances."""
        return not (f.get("date_from") or f.get("date_to") or f.get("product_id") or f.get("status"))

    @staticmethod
    def _is_full_indian_financial_year(f: dict[str, Any]) -> bool:
        """Allow invoice-level pending for a complete Apr-Mar FY selection only."""
        if f.get("product_id") or f.get("status"):
            return False
        start, end = f.get("date_from"), f.get("date_to")
        if not start and not end:
            return True
        if not start or not end:
            return False
        try:
            from datetime import date
            start_date = date.fromisoformat(str(start)[:10])
            end_date = date.fromisoformat(str(end)[:10])
        except (TypeError, ValueError):
            return False
        fy_start_year = start_date.year if start_date.month >= 4 else start_date.year - 1
        return (start_date == date(fy_start_year, 4, 1)
                and end_date == date(fy_start_year + 1, 3, 31))

    def _invoice_balance_for_party(self, party_key: str, side: str) -> Decimal | None:
        """Return pending on known current-FY invoices; old-period refs stay separate.

        An unmatched Agst Ref can be an opening/previous-period bill. It must not
        blank every current-FY party balance. However, missing invoice references or
        missing invoice keys for this party still make that party's balance unknown.
        """
        side_txs = [t for t in self.txs if t.party_key == party_key and t.type == side]
        if not side_txs:
            # No sales/purchase invoices means there is no bill register from
            # which to prove a zero receivable/payable balance.
            return None
        if any(not t.invoice_key for t in side_txs):
            return None
        keys = {(side, party_key, t.invoice_key) for t in side_txs}
        if not keys or any(
            k not in self.invoices
            or not self.invoices[k].get("reference_allocated", True)
            or self.invoices[k].get("outstanding") is None
            for k in keys
        ):
            return None
        return sum((self.invoices[k]["outstanding"] for k in keys), ZERO)

    def _invoice_credit_for_party(self, party_key: str, side: str) -> Decimal:
        """Return credit-note balance for a party when no ledger snapshot exists."""
        return sum(
            (v.get("credit", ZERO) + v.get("excess_settlement", ZERO)
             for k, v in self.invoices.items()
             if k[0] == side and k[1] == party_key and v.get("reference_allocated", True)),
            ZERO,
        )

    def _party_rows(self, txs: list[Tx], f: dict[str, Any]) -> dict[str, dict[str, Any]]:
        agg: dict[str, dict[str, Any]] = {}
        use_report = self._balance_basis(f)
        use_invoice_balance = self._is_full_indian_financial_year(f)
        for t in txs:
            if t.party == "Unassigned / Blank Customer" or t.party_key == "name:__unknown__":
                continue
            a = agg.setdefault(t.party_key, {
                "party_id": t.party_id, "party": self.party_display[t.party_key], "party_key": t.party_key,
                "sales": ZERO, "purchase": ZERO,
                "received": ZERO, "paid": ZERO, "rep_recv": ZERO, "rep_pay": ZERO,
                "tx": 0, "inv": set(), "unalloc_recv": ZERO, "unalloc_pay": ZERO,
                "settled_recv": ZERO, "settled_pay": ZERO,
                "allocated_settled_recv": ZERO, "allocated_settled_pay": ZERO,
                "prior_period_settled_recv": ZERO, "prior_period_settled_pay": ZERO,
                "unmatched_recv": ZERO, "unmatched_pay": ZERO,
                "on_account_recv": ZERO, "on_account_pay": ZERO,
                "new_ref_recv": ZERO, "new_ref_pay": ZERO,
                "customer_credit": ZERO, "supplier_advance": ZERO})
            if t.type == "sales":
                a["sales"] += (t.financial_amount if t.financial_amount is not None else t.amount)
            elif t.type == "purchase":
                a["purchase"] += (t.financial_amount if t.financial_amount is not None else t.amount)
            elif t.type == "receipt":
                a["received"] += t.amount
                a["settled_recv"] += t.alloc_matched_amount
                a["allocated_settled_recv"] += t.alloc_matched_amount
                a["prior_period_settled_recv"] += t.alloc_reference_not_in_invoice_amount
                a["unmatched_recv"] += t.alloc_unmatched_amount
                a["on_account_recv"] += t.alloc_on_account_amount
                a["new_ref_recv"] += t.alloc_new_ref_amount
                a["unalloc_recv"] += (t.alloc_unmatched_amount + t.alloc_on_account_amount + t.alloc_new_ref_amount)
            elif t.type == "payment":
                a["paid"] += t.amount
                a["settled_pay"] += t.alloc_matched_amount
                a["allocated_settled_pay"] += t.alloc_matched_amount
                a["prior_period_settled_pay"] += t.alloc_reference_not_in_invoice_amount
                a["unmatched_pay"] += t.alloc_unmatched_amount
                a["on_account_pay"] += t.alloc_on_account_amount
                a["new_ref_pay"] += t.alloc_new_ref_amount
                a["unalloc_pay"] += (t.alloc_unmatched_amount + t.alloc_on_account_amount + t.alloc_new_ref_amount)
            elif t.type == "receivable":
                a["rep_recv"] += t.amount
            elif t.type == "payable":
                a["rep_pay"] += t.amount
            if t.type in {"sales", "purchase", "receipt", "payment"}:
                a["tx"] += 1
            if t.invoice_key and t.type in {"sales", "purchase"}:
                a["inv"].add((t.type, t.invoice_key))
        # For an unfiltered dashboard, "settled" means the amount actually
        # applied to current invoices, capped at each invoice's due balance.
        # Any excess allocation remains visible in voucher diagnostics, not as
        # additional invoice settlement. Date-filtered views retain period flows.
        if not (f.get("date_from") or f.get("date_to")):
            settled_by_party: dict[tuple[str, str], Decimal] = defaultdict(Decimal)
            allocated_by_party: dict[tuple[str, str], Decimal] = defaultdict(Decimal)
            for (side, party_key, _invoice_key), invoice in self.invoices.items():
                metric = "settled_recv" if side == "sales" else "settled_pay"
                allocated_metric = "allocated_settled_recv" if side == "sales" else "allocated_settled_pay"
                settled_by_party[(party_key, metric)] += invoice.get("paid", ZERO)
                allocated_by_party[(party_key, allocated_metric)] += invoice.get(
                    "matched_settlement_total", invoice.get("paid", ZERO)
                )
            for party_key, a in agg.items():
                a["settled_recv"] = settled_by_party.get((party_key, "settled_recv"), ZERO)
                a["settled_pay"] = settled_by_party.get((party_key, "settled_pay"), ZERO)
                a["allocated_settled_recv"] = allocated_by_party.get((party_key, "allocated_settled_recv"), ZERO)
                a["allocated_settled_pay"] = allocated_by_party.get((party_key, "allocated_settled_pay"), ZERO)

        # Trace-only Agst Ref rows which do not point to a current New Ref invoice
        # are prior-period settlements. Remove them from unallocated vouchers at
        # party level, but do not add them to current bill-settled KPIs.
        for side, party_key, amount, allocation_date, _party_label in getattr(self, "orphan_prior_period_settlements", []):
            if party_key not in agg:
                continue
            if f.get("date_from") and (not allocation_date or allocation_date < f["date_from"]):
                continue
            if f.get("date_to") and (not allocation_date or allocation_date > f["date_to"]):
                continue
            if side == "sales":
                agg[party_key]["prior_period_settled_recv"] += amount
                agg[party_key]["unalloc_recv"] = max(agg[party_key]["unalloc_recv"] - amount, ZERO)
            else:
                agg[party_key]["prior_period_settled_pay"] += amount
                agg[party_key]["unalloc_pay"] = max(agg[party_key]["unalloc_pay"] - amount, ZERO)

        has_rr, has_rp = self._has_type("receivable"), self._has_type("payable")

        has_rr, has_rp = self._has_type("receivable"), self._has_type("payable")
        cls = self._party_classes()
        for a in agg.values():
            pk = a["party_key"]
            has_sales = any(t.party_key == pk and t.type == "sales" for t in self.txs)
            has_purchase = any(t.party_key == pk and t.type == "purchase" for t in self.txs)
            # Ledger report balances are point-in-time values and are used only
            # without date/product/status filters. For a complete Apr-Mar FY filter,
            # use explicit New Ref invoice amounts less exact party+bill Agst Ref matches.
            has_party_rr = any(t.party_key == pk and t.type == "receivable" for t in self.txs)
            if has_rr and use_report and has_party_rr:
                a["receivable"] = max(a["rep_recv"], ZERO)
                a["customer_credit"] = max(-a["rep_recv"], ZERO)
            elif has_rr and use_report and not has_party_rr and has_sales:
                a["receivable"] = sum((inv["outstanding"] for (sd, p_k, _), inv in self.invoices.items() if sd == "sales" and p_k == pk and inv.get("outstanding") is not None), ZERO)
                a["customer_credit"] = self._invoice_credit_for_party(pk, "sales")
                a["recv_basis"] = "invoice_allocated"
            elif not has_rr and use_invoice_balance:
                a["receivable"] = self._invoice_balance_for_party(pk, "sales") if has_sales else (
                    None if "customer" in cls.get(pk, set()) and a["received"] > ZERO else ZERO
                )
                a["customer_credit"] = self._invoice_credit_for_party(pk, "sales") if has_sales else ZERO
            else:
                a["receivable"] = None if has_sales or ("customer" in cls.get(pk, set()) and a["received"] > ZERO) else ZERO

            if has_rp and use_report:
                a["payable"] = max(a["rep_pay"], ZERO)
                a["supplier_advance"] = max(-a["rep_pay"], ZERO)
            elif not has_rp and use_invoice_balance:
                a["payable"] = self._invoice_balance_for_party(pk, "purchase") if has_purchase else (
                    None if "supplier" in cls.get(pk, set()) and a["paid"] > ZERO else ZERO
                )
                a["supplier_advance"] = self._invoice_credit_for_party(pk, "purchase") if has_purchase else ZERO
            else:
                a["payable"] = None if has_purchase or ("supplier" in cls.get(pk, set()) and a["paid"] > ZERO) else ZERO

            if "recv_basis" not in a:
                a["recv_basis"] = (
                                    "invoice_allocated" if use_invoice_balance and not has_rr and a["receivable"] is not None and has_sales else
                                    "unavailable" if a["receivable"] is None else "not_applicable")
            a["pay_basis"] = ("report" if has_rp and use_report else
                               "invoice_allocated" if use_invoice_balance and not has_rp and a["payable"] is not None and has_purchase else
                               "unavailable" if a["payable"] is None else "not_applicable")
            a["recon_recv"] = None
            a["recon_pay"] = None
            a["invoices"] = len(a["inv"])
            a["category"] = " & ".join(sorted(cls.get(pk, set()))) or "party"
        return agg

    @staticmethod
    def _party_out(a: dict[str, Any]) -> dict[str, Any]:
        return {
            "party_id": a["party_id"], "party": a["party"], "category": a["category"],
            "sales": money(a["sales"]), "purchase": money(a["purchase"]),
            "received": money(a["received"]), "paid": money(a["paid"]),
            "settled_receipts": money(a.get("settled_recv", ZERO)),
            "settled_payments": money(a.get("settled_pay", ZERO)),
            "allocated_settled_receipts": money(a.get("allocated_settled_recv", ZERO)),
            "allocated_settled_payments": money(a.get("allocated_settled_pay", ZERO)),
            "prior_period_settled_receipts": money(a.get("prior_period_settled_recv", ZERO)),
            "prior_period_settled_payments": money(a.get("prior_period_settled_pay", ZERO)),
            "receivable": money(a["receivable"]), "payable": money(a["payable"]),
            "customer_credit_advance": money(a.get("customer_credit", ZERO)),
            "supplier_advance_credit": money(a.get("supplier_advance", ZERO)),
            "outstanding": money(a["receivable"] + a["payable"]) if a["receivable"] is not None and a["payable"] is not None else None,
            "net": money(a["receivable"] - a["payable"]) if a["receivable"] is not None and a["payable"] is not None else None,
            "transactions": a["tx"], "invoices": a["invoices"],
            "unallocated_receipts": money(a["unalloc_recv"]), "unallocated_payments": money(a["unalloc_pay"]),
            "unmatched_receipts": money(a.get("unmatched_recv", ZERO)),
            "unmatched_payments": money(a.get("unmatched_pay", ZERO)),
            "on_account_receipts": money(a.get("on_account_recv", ZERO)),
            "on_account_payments": money(a.get("on_account_pay", ZERO)),
            "new_ref_receipts": money(a.get("new_ref_recv", ZERO)),
            "new_ref_payments": money(a.get("new_ref_pay", ZERO)),
            "receivable_basis": a["recv_basis"], "payable_basis": a["pay_basis"],
        }

    @staticmethod
    def _monthly(txs: list[Tx]) -> list[dict[str, Any]]:
        m: dict[str, dict[str, Decimal]] = defaultdict(lambda: {k: ZERO for k in ("sales", "purchase", "receipts", "payments")})
        key = {"sales": "sales", "purchase": "purchase", "receipt": "receipts", "payment": "payments"}
        for t in txs:
            if t.month and t.type in key:
                m[t.month][key[t.type]] += (t.financial_amount if t.type in {"sales", "purchase"} and t.financial_amount is not None else t.amount)
        return [{"month": k, **{kk: money(v) for kk, v in m[k].items()}} for k in sorted(m)]

    @staticmethod
    def _product_tx_amount(t: Tx) -> Decimal:
        return t.amount

    def _product_rows(self, txs: list[Tx]) -> dict[str, dict[str, Any]]:
        agg: dict[str, dict[str, Any]] = {}
        for t in txs:
            if t.type not in {"sales", "purchase"} or not t.product_key:
                continue
            a = agg.setdefault(t.product_key, {"product_id": t.product_id, "product": self.product_display[t.product_key],
                                               "p_qty": ZERO, "s_qty": ZERO, "p_amt": ZERO, "s_amt": ZERO,
                                               "suppliers": set(), "customers": set(), "qty_missing": 0})
            if t.qty is None:
                a["qty_missing"] += 1
            q = t.qty or ZERO
            amt = self._product_tx_amount(t)
            if t.type == "purchase":
                a["p_qty"] += q; a["p_amt"] += amt
                if t.party != "Unassigned / Blank Customer" and t.party_key != "name:__unknown__":
                    a["suppliers"].add(t.party_key)
                    if t.party != "Unassigned / Blank Customer" and t.party_key != "name:__unknown__":
                        a["suppliers"].add(t.party_key)
            else:
                a["s_qty"] += q; a["s_amt"] += amt
                if t.party != "Unassigned / Blank Customer" and t.party_key != "name:__unknown__":
                    a["customers"].add(t.party_key)
                    if t.party != "Unassigned / Blank Customer" and t.party_key != "name:__unknown__":
                        a["customers"].add(t.party_key)
        return agg

    @staticmethod
    def _product_out(a: dict[str, Any]) -> dict[str, Any]:
        return {"product_id": a["product_id"], "product": a["product"],
                "purchase_qty": money(a["p_qty"]), "sales_qty": money(a["s_qty"]),
                "stock": money(a["p_qty"] - a["s_qty"]), "purchase_amount": money(a["p_amt"]),
                "sales_amount": money(a["s_amt"]), "suppliers": len(a["suppliers"]), "customers": len(a["customers"]),
                "qty_missing_rows": a["qty_missing"]}

    # -------------------------------------------------------------- overview
    def compute(self, f: dict[str, Any]) -> dict[str, Any]:
        txs = self._filter(f)
        parties = self._party_rows(txs, f)
        tot = lambda ty: sum(((t.financial_amount if ty in {"sales", "purchase"} and t.financial_amount is not None else t.amount)
                              for t in txs if t.type == ty), ZERO)  # noqa: E731
        sales, purchase, receipts, payments = tot("sales"), tot("purchase"), tot("receipt"), tot("payment")
        has = {t: self._has_type(t) for t in ("sales", "purchase", "receipt", "payment", "receivable", "payable")}
        recv_ok = has["sales"] or has["receivable"]
        pay_ok = has["purchase"] or has["payable"]
        recv_parties = [a for a in parties.values() if a["sales"] != ZERO or has["receivable"]]
        pay_parties = [a for a in parties.values() if a["purchase"] != ZERO or has["payable"]]
        invoice_balance_mode = self._is_full_indian_financial_year(f)
        recv_balance_mode = (self._balance_basis(f) and has["receivable"]) or (invoice_balance_mode and not has["receivable"])
        pay_balance_mode = (self._balance_basis(f) and has["payable"]) or (invoice_balance_mode and not has["payable"])
        recv_complete = recv_ok and all(a["receivable"] is not None for a in recv_parties) and recv_balance_mode
        pay_complete = pay_ok and all(a["payable"] is not None for a in pay_parties) and pay_balance_mode
        recv = sum((a["receivable"] for a in recv_parties), ZERO) if recv_complete else None
        pay = sum((a["payable"] for a in pay_parties), ZERO) if pay_complete else None
        na = lambda k, v: money(v) if has[k] else None  # noqa: E731
        recv_basis = ("report" if self._balance_basis(f) and has["receivable"] else
                      "invoice_allocated" if recv_complete and has["sales"] else "unavailable")
        pay_basis = ("report" if self._balance_basis(f) and has["payable"] else
                     "invoice_allocated" if pay_complete and has["purchase"] else "unavailable")
        def new_ref_total(side: str) -> Decimal | None:
            allocations = [a for a in self.bill_allocations
                           if clean_ref(a.get("type")).casefold() == side and
                           clean_ref(a.get("bill_type")).casefold() == "new ref" and
                           (a.get("is_party_ledger") is None or str(a.get("is_party_ledger")).casefold() in {"true", "1", "yes"})]
            if not allocations:
                return None
            total = ZERO
            seen: set[tuple] = set()
            for allocation in allocations:
                amount = allocation.get("amount_absolute")
                if amount is None:
                    amount = allocation.get("amount")
                    amount = abs(amount) if amount is not None else ZERO
                else:
                    amount = abs(amount)
                master_id = clean_ref(allocation.get("master_id"))
                guid = clean_ref(allocation.get("guid"))
                voucher = ("master", master_id) if master_id else (("guid", guid) if guid else
                          ("source", allocation.get("workbook_id"), allocation.get("dataset_id")))
                dedupe_key = (voucher, party_identity_label(clean_ref(allocation.get("party"))),
                              ref_key(clean_ref(allocation.get("bill"))), clean_ref(allocation.get("date"))[:10], str(amount))
                if dedupe_key in seen:
                    continue
                seen.add(dedupe_key)
                total += amount
            return total

        sales_new_ref = new_ref_total("sales")
        purchase_new_ref = new_ref_total("purchase")
        allocated_receipts = sum((x.get("allocated_settled_recv", ZERO) for x in parties.values()), ZERO)
        allocated_payments = sum((x.get("allocated_settled_pay", ZERO) for x in parties.values()), ZERO)
        unallocated_receipts = sum((t.alloc_unmatched_amount + t.alloc_on_account_amount + t.alloc_new_ref_amount
                                    for t in txs if t.type == "receipt"), ZERO)
        unallocated_payments = sum((t.alloc_unmatched_amount + t.alloc_on_account_amount + t.alloc_new_ref_amount
                                    for t in txs if t.type == "payment"), ZERO)
        prior_period_receipts = sum((x.get("prior_period_settled_recv", ZERO) for x in parties.values()), ZERO)
        prior_period_payments = sum((x.get("prior_period_settled_pay", ZERO) for x in parties.values()), ZERO)

        def verified_unallocated_party_credit(side: str) -> Decimal:
            # Do not double-deduct advances when a Receivable/Payable ledger
            # snapshot is present: that balance already includes the party credit.
            if (side == "sales" and has["receivable"]) or (side == "purchase" and has["payable"]):
                return ZERO
            credit_by_party: dict[str, Decimal] = defaultdict(Decimal)
            for tx in txs:
                expected_type = "receipt" if side == "sales" else "payment"
                if tx.type != expected_type:
                    continue
                for detail in tx.alloc_details:
                    bill_type = clean_ref(detail.get("bill_type")).casefold()
                    if bill_type not in {"on account", "advance"}:
                        continue
                    ledger_flag = detail.get("is_party_ledger")
                    if ledger_flag is not None and str(ledger_flag).casefold() not in {"true", "1", "yes"}:
                        continue
                    party_label = clean_ref(detail.get("party"))
                    party_key = self._allocation_party_key(party_label)
                    amount = Decimal(str(detail.get("amount") or 0))
                    if party_key and amount > ZERO:
                        credit_by_party[party_key] += amount
            open_by_party: dict[str, Decimal] = defaultdict(Decimal)
            for (invoice_side, party_key, _invoice_key), invoice in self.invoices.items():
                if (invoice_side == side and invoice.get("reference_allocated", True)
                        and invoice.get("outstanding") is not None):
                    open_by_party[party_key] += max(invoice.get("outstanding") or ZERO, ZERO)
            return sum((min(credit, open_by_party.get(party_key, ZERO))
                        for party_key, credit in credit_by_party.items()), ZERO)

        eligible_customer_advance = verified_unallocated_party_credit("sales")
        eligible_supplier_advance = verified_unallocated_party_credit("purchase")

        # If one supplier has a missing/ambiguous invoice reference, keep the
        # company-wide verified invoice register visible as a PARTIAL payable.
        # Never fill the missing amount by subtracting period cash flows.
        purchase_invoice_rows = [
            inv for (invoice_side, _party_key, _invoice_key), inv in self.invoices.items()
            if invoice_side == "purchase"
        ]
        sales_invoice_rows = [
            inv for (invoice_side, _party_key, _invoice_key), inv in self.invoices.items()
            if invoice_side == "sales"
        ]
        purchase_without_new_ref_total = sum(
            (max(inv.get("amount", ZERO), ZERO) for inv in purchase_invoice_rows
             if not inv.get("reference_allocated", True)), ZERO
        )
        sales_without_new_ref_total = sum(
            (max(inv.get("amount", ZERO), ZERO) for inv in sales_invoice_rows
             if not inv.get("reference_allocated", True)), ZERO
        )
        purchase_invoice_register_total = sum(
            (max(inv.get("amount", ZERO), ZERO) for inv in purchase_invoice_rows), ZERO
        )
        verified_purchase_invoice_rows = [
            inv for inv in purchase_invoice_rows
            if inv.get("reference_allocated", True) and inv.get("outstanding") is not None
        ]
        purchase_invoice_pending_total = sum(
            (max(inv.get("outstanding") or ZERO, ZERO) for inv in verified_purchase_invoice_rows), ZERO
        )
        purchase_report_variance = purchase - purchase_invoice_register_total
        payable_value = pay if pay_complete else (
            purchase_invoice_pending_total
            if invoice_balance_mode and verified_purchase_invoice_rows else None
        )
        payable_basis_value = pay_basis if pay_complete else (
            "invoice_allocated_partial"
            if payable_value is not None else pay_basis
        )
        kpis = {
            "total_sales": na("sales", sales), "total_purchase": na("purchase", purchase),
            "total_sales_without_new_ref": money(sales_without_new_ref_total) if has["sales"] else None,
            "total_purchase_without_new_ref": money(purchase_without_new_ref_total) if has["purchase"] else None,
            "total_receipts": na("receipt", receipts), "total_payments": na("payment", payments),
            "total_unallocated_receipts": money(max(unallocated_receipts, ZERO)) if has["receipt"] else None,
            "total_unallocated_payments": money(max(unallocated_payments, ZERO)) if has["payment"] else None,
            "total_unmatched_receipts": money(sum((t.alloc_unmatched_amount for t in self.txs if t.type == "receipt"), ZERO)) if has["receipt"] else None,
            "total_unmatched_payments": money(sum((t.alloc_unmatched_amount for t in self.txs if t.type == "payment"), ZERO)) if has["payment"] else None,
            "total_on_account_receipts": money(sum((t.alloc_on_account_amount for t in self.txs if t.type == "receipt"), ZERO)) if has["receipt"] else None,
            "total_on_account_payments": money(sum((t.alloc_on_account_amount for t in self.txs if t.type == "payment"), ZERO)) if has["payment"] else None,
            "total_new_ref_receipts": money(sum((t.alloc_new_ref_amount for t in self.txs if t.type == "receipt"), ZERO)) if has["receipt"] else None,
            "total_new_ref_payments": money(sum((t.alloc_new_ref_amount for t in self.txs if t.type == "payment"), ZERO)) if has["payment"] else None,
            "total_prior_period_settled_receipts": money(prior_period_receipts) if has["receipt"] else None,
            "total_prior_period_settled_payments": money(prior_period_payments) if has["payment"] else None,
            "total_customer_bill_settled": money(sum((x.get("settled_recv", ZERO) for x in parties.values()), ZERO)) if has["receipt"] else None,
            "total_supplier_bill_settled": money(sum((x.get("settled_pay", ZERO) for x in parties.values()), ZERO)) if has["payment"] else None,
            "total_bill_settled": money(sum((x.get("settled_recv", ZERO) + x.get("settled_pay", ZERO) for x in parties.values()), ZERO)) if (has["receipt"] or has["payment"]) else None,
            "total_customer_bill_settlement_allocated": money(sum((x.get("allocated_settled_recv", ZERO) for x in parties.values()), ZERO)) if has["receipt"] else None,
            "total_supplier_bill_settlement_allocated": money(sum((x.get("allocated_settled_pay", ZERO) for x in parties.values()), ZERO)) if has["payment"] else None,
            "total_bill_settlement_allocated": money(allocated_receipts + allocated_payments) if (has["receipt"] or has["payment"]) else None,
            "total_sales_new_ref_bill_amount": money(sales_new_ref),
            "total_purchase_new_ref_bill_amount": money(purchase_new_ref),
            "total_sales_new_ref_bill_settled": money(allocated_receipts) if sales_new_ref is not None else None,
            "total_purchase_new_ref_bill_settled": money(allocated_payments) if purchase_new_ref is not None else None,
            "total_sales_new_ref_bill_outstanding": money(sales_new_ref - allocated_receipts) if sales_new_ref is not None else None,
            "total_purchase_new_ref_bill_outstanding": money(purchase_new_ref - allocated_payments) if purchase_new_ref is not None else None,
            "total_receivable": (
                money(recv) if recv_complete else (
                    money(sum((max(a["sales"] - max(a["received"], ZERO), ZERO) for a in parties.values()), ZERO)) if has["sales"] else None
                )
            ) if self._balance_basis(f) else None,
            "total_payable": (
                money(pay) if pay_complete else (
                    money(payable_value) if payable_value is not None else (
                        money(sum((max(a["purchase"] - max(a["paid"], ZERO), ZERO) for a in parties.values()), ZERO)) if has["purchase"] else None
                    )
                )
            ) if self._balance_basis(f) else None,
            # Ledger view per party: total - ALL payments/receipts (allocated, prior-period and unallocated).
            # A party paid beyond its own total is NOT netted against other parties' dues.
            "total_net_remaining_purchase": money(sum((
                max(a["purchase"] - max(a["paid"], ZERO), ZERO) for a in parties.values()), ZERO)) if has["purchase"] else None,
            "total_net_remaining_sales": money(sum((
                max(a["sales"] - max(a["received"], ZERO), ZERO) for a in parties.values()), ZERO)) if has["sales"] else None,
            "total_customer_credit_advance": money(sum((x.get("customer_credit", ZERO) for x in parties.values()), ZERO) + eligible_customer_advance) if has["sales"] else None,
            "total_supplier_advance_credit": money(sum((x.get("supplier_advance", ZERO) for x in parties.values()), ZERO) + eligible_supplier_advance) if has["purchase"] else None,
            "total_outstanding": money((recv if recv_complete else sum((max(a["sales"] - max(a["received"], ZERO), ZERO) for a in parties.values()), ZERO)) + (pay if pay_complete else sum((max(a["purchase"] - max(a["paid"], ZERO), ZERO) for a in parties.values()), ZERO))) if (has["sales"] or has["purchase"]) else None,
            "net_position": money((recv if recv_complete else sum((max(a["sales"] - max(a["received"], ZERO), ZERO) for a in parties.values()), ZERO)) - sum((max(a["purchase"] - max(a["paid"], ZERO), ZERO) for a in parties.values()), ZERO)) if (has["sales"] or has["purchase"]) else None,
            "receivable_basis": recv_basis,
            "payable_basis": ("invoice_allocated" if payable_basis_value == "invoice_allocated" else ("ledger_reconciled" if has["purchase"] else payable_basis_value)),
            "payable_invoice_report_variance": money(purchase_report_variance) if purchase_invoice_rows else None,
            "balance_as_of": (f.get("date_to") or f.get("date_from") or "latest uploaded transaction date") if (recv_basis == "invoice_allocated" or pay_basis == "invoice_allocated") else None,
        }
        inv = self._invoice_status_totals(txs)
        party_list = sorted((self._party_out(a) for a in parties.values()), key=lambda r: -(r["sales"] + r["purchase"]))
        prod_list = sorted((self._product_out(a) for a in self._product_rows(txs).values()),
                           key=lambda r: -(r["sales_amount"] + r["purchase_amount"]))
        suppliers = [p for p in party_list if "supplier" in p["category"]]
        customers = [p for p in party_list if "customer" in p["category"]]
        charts = {
            "sales_vs_purchase": [{"name": "Sales", "value": money(sales)}, {"name": "Purchase", "value": money(purchase)}],
            "payments_vs_receipts": [{"name": "Payments", "value": money(payments)}, {"name": "Receipts", "value": money(receipts)}],
            "receivable_vs_payable": [{"name": "Receivable", "value": money(recv) if recv_complete else None}, {"name": "Payable", "value": money(pay) if pay_complete else None}],
            "paid_vs_pending": {
                # These charts are bill-wise, not cash-flow totals. Unallocated,
                # on-account and prior-period vouchers remain separate KPIs.
                "receivable_side": [{"name": "Received against bills", "value": money(sum((x.get("settled_recv", ZERO) for x in parties.values()), ZERO))},
                                    {"name": "Pending", "value": money(recv) if recv_complete else None}],
                "payable_side": [{"name": "Paid against bills", "value": money(sum((x.get("settled_pay", ZERO) for x in parties.values()), ZERO))},
                                 {"name": "Pending", "value": money(pay) if pay_complete else None}],
            },
            "monthly": self._monthly(txs),
            "top_customers": [{"name": p["party"], "party_id": p["party_id"], "value": p["sales"]} for p in sorted(customers, key=lambda r: -r["sales"]) if p["sales"]],
            "top_suppliers": [{"name": p["party"], "party_id": p["party_id"], "value": p["purchase"]} for p in sorted(suppliers, key=lambda r: -r["purchase"]) if p["purchase"]],
            "top_products_sales": [{"name": p["product"], "product_id": p["product_id"], "value": p["sales_amount"]} for p in sorted(prod_list, key=lambda r: -r["sales_amount"]) if p["sales_amount"]],
            "top_products_purchase": [{"name": p["product"], "product_id": p["product_id"], "value": p["purchase_amount"]} for p in sorted(prod_list, key=lambda r: -r["purchase_amount"]) if p["purchase_amount"]],
            "invoice_status": inv,
        }
        summaries = {}
        for ty in ("sales", "purchase", "receivable", "payable", "receipt", "payment"):
            rows = [t for t in txs if t.type == ty]
            summaries[ty] = {"records": len(rows), "amount": money(sum((t.amount for t in rows), ZERO)) if rows else None,
                             "parties": len({t.party_key for t in rows})}
        return {
            "filters": f, "kpis": kpis, "charts": charts, "summaries": summaries,
            "parties": party_list, "suppliers": suppliers, "customers": customers, "products": prod_list,
            "outstanding": sorted([p for p in party_list if p["outstanding"]], key=lambda r: -abs(r["outstanding"]))[:50],
            "invoices": self._invoice_rows(txs),
            "definitions": DEFINITIONS,
        }

    def _invoice_status_totals(self, txs: list[Tx]) -> list[dict[str, Any]]:
        keys = {(t.type, t.party_key, t.invoice_key) for t in txs if t.type in {"sales", "purchase"} and t.invoice_key}
        c = {"paid": 0, "partial": 0, "pending": 0, "credit": 0, "unallocated_reference": 0}
        for k in keys:
            status = self.invoices[k]["status"]
            if status in c:
                c[status] += 1
        return [{"name": "Paid", "value": c["paid"]}, {"name": "Partially paid", "value": c["partial"]},
                {"name": "Pending", "value": c["pending"]}, {"name": "Credit / return", "value": c["credit"]},
                {"name": "No verified New Ref", "value": c["unallocated_reference"]}]

    # ----------------------------------------------------------- party view
    def list_parties(self, f: dict[str, Any]) -> list[dict[str, Any]]:
        txs = self._filter(f)
        return sorted((self._party_out(a) for a in self._party_rows(txs, f).values()), key=lambda r: r["party"].casefold())

    def list_products(self, f: dict[str, Any]) -> list[dict[str, Any]]:
        txs = self._filter(f)
        return sorted((self._product_out(a) for a in self._product_rows(txs).values()), key=lambda r: r["product"].casefold())

    def party_detail(self, party_id: str, f: dict[str, Any]) -> dict[str, Any] | None:
        requested_filter = dict(f)
        selected_tx = next((t for t in self.txs if t.party_id == party_id), None)
        if not selected_tx:
            return None

        supplier_types = {"purchase", "payment", "payable"}
        selected_is_supplier = any(
            t.party_id == party_id and t.type in supplier_types for t in self.txs
        )
        selected_party_key = selected_tx.party_key
        supplier_group_keys: set[str] = {selected_party_key} if selected_is_supplier else set()
        supplier_group_labels: dict[str, set[str]] = defaultdict(set)
        if selected_is_supplier:
            supplier_group_labels[selected_party_key].add(
                self.party_display.get(selected_party_key, selected_tx.party)
            )

        # Drill-downs always stay on the selected ledger identity. Similar names,
        # branch labels, and shared GSTINs are not permission to combine accounts.
        f = {**requested_filter, "party_id": party_id}
        txs = self._filter(f)

        rows = self._party_rows(txs, {**f, "party_id": None})
        if not rows:
            name = self.party_display[selected_tx.party_key]
            return {"party_id": party_id, "party": name, "category": "party", "empty": True, "kpis": {}, "charts": {}, "tables": {}}

        row_values = list(rows.values())
        if len(row_values) == 1:
            a = row_values[0]
        else:
            a = dict(row_values[0])
            additive = (
                "sales", "purchase", "received", "paid", "rep_recv", "rep_pay", "tx",
                "unalloc_recv", "unalloc_pay", "settled_recv", "settled_pay",
                "allocated_settled_recv", "allocated_settled_pay",
                "prior_period_settled_recv", "prior_period_settled_pay",
                "customer_credit", "supplier_advance",
            )
            for field in additive:
                a[field] = sum((r.get(field) or ZERO for r in row_values), ZERO)
            a["inv"] = set().union(*(r.get("inv", set()) for r in row_values))
            for field in ("receivable", "payable"):
                values = [r.get(field) for r in row_values]
                a[field] = None if any(v is None for v in values) else sum(values, ZERO)
            a["recv_basis"] = (row_values[0].get("recv_basis") if len({r.get("recv_basis") for r in row_values}) == 1 else "mixed")
            a["pay_basis"] = (row_values[0].get("pay_basis") if len({r.get("pay_basis") for r in row_values}) == 1 else "mixed")
            a["invoices"] = len(a["inv"])
            a["category"] = " & ".join(sorted({
                part for r in row_values for part in str(r.get("category", "party")).split(" & ")
            }))
            a["recon_recv"] = None
            a["recon_pay"] = None

        a["party_id"] = party_id
        a["party"] = self.party_display.get(selected_tx.party_key, selected_tx.party)
        a["party_key"] = selected_tx.party_key
        k = self._party_out(a)
        cat = k["category"]
        ino = self._invoice_rows(txs)
        mon = self._monthly(txs)
        prods = self._product_rows([t for t in txs if t.type in {"sales", "purchase"}])
        show_c, show_s = "customer" in cat, "supplier" in cat
        kpis = {"transactions": k["transactions"], "invoices": k["invoices"], "outstanding": k["outstanding"]}
        if show_c:
            kpis.update(total_sales=k["sales"], received=k["received"], receivable=k["receivable"],
                        customer_credit_advance=k["customer_credit_advance"],
                        settled_receipts=k["settled_receipts"],
                        allocated_settled_receipts=k["allocated_settled_receipts"],
                        prior_period_settled_receipts=k["prior_period_settled_receipts"],
                        unallocated_receipts=k["unallocated_receipts"])
        if show_s:
            kpis.update(total_purchase=k["purchase"], paid=k["paid"], payable=k["payable"],
                        supplier_advance_credit=k["supplier_advance_credit"],
                        settled_payments=k["settled_payments"],
                        allocated_settled_payments=k["allocated_settled_payments"],
                        prior_period_settled_payments=k["prior_period_settled_payments"],
                        unallocated_payments=k["unallocated_payments"])
        due = (k["sales"] or 0) + (k["purchase"] or 0)
        settled = (k["settled_receipts"] or 0) + (k["settled_payments"] or 0)
        charts = {
            "financial_position": [{"name": "Total due", "value": round(due, 2)}, {"name": "Settled", "value": round(settled, 2)},
                                   {"name": "Remaining", "value": round((k["receivable"] or 0) + (k["payable"] or 0), 2)}],
            "received_vs_receivable": [{"name": "Received", "value": k["received"]}, {"name": "Receivable", "value": k["receivable"]}] if show_c else None,
            "paid_vs_payable": [{"name": "Paid", "value": k["paid"]}, {"name": "Payable", "value": k["payable"]}] if show_s else None,
            "monthly": mon,
            "products": [{"name": p["product"], "product_id": p["product_id"], "qty": money(p["p_qty"] + p["s_qty"]),
                          "amount": money(p["p_amt"] + p["s_amt"])} for p in prods.values()],
            "invoice_status": self._invoice_status_totals(txs),
            "invoice_outstanding": [{"name": r["invoice"], "value": r["outstanding"]} for r in ino if r["outstanding"]][:15],
        }
        by = lambda ty: [t.row() for t in txs if t.type == ty][:2000]  # noqa: E731
        tables = {"purchases": by("purchase"), "sales": by("sales"), "payments": by("payment"), "receipts": by("receipt"),
                  "invoices": ino, "products": [self._product_out(p) for p in prods.values()]}
        if show_s and supplier_group_keys:
            party_key = selected_party_key
            ledger_name = self.party_display.get(party_key, selected_tx.party)
            ledger = {
                "ledger": ledger_name, "purchase": ZERO, "paid": ZERO,
                "settled_payments": ZERO, "prior_period_settled_payments": ZERO,
                "unallocated_payments": ZERO, "invoices": set(), "purchase_vouchers": set(),
                "new_ref_bill_allocated": ZERO, "new_ref_bill_refs": set(), "new_ref_vouchers": set(),
            }
            for tx in txs:
                if tx.type not in supplier_types or tx.party_key != party_key:
                    continue
                if tx.type == "purchase":
                    ledger["purchase"] += tx.financial_amount if tx.financial_amount is not None else (tx.amount or ZERO)
                    if tx.invoice_key:
                        ledger["invoices"].add(tx.invoice_key)
                    raw = tx.src.get("raw", {})
                    voucher_id = clean_ref(raw.get("Master ID")) or clean_ref(raw.get("GUID"))
                    if voucher_id:
                        ledger["purchase_vouchers"].add(voucher_id)
                elif tx.type == "payment":
                    ledger["paid"] += tx.amount or ZERO
                    ledger["settled_payments"] += tx.alloc_matched_amount
                    ledger["prior_period_settled_payments"] += tx.alloc_reference_not_in_invoice_amount
                    ledger["unallocated_payments"] += (tx.alloc_unmatched_amount + tx.alloc_on_account_amount + tx.alloc_new_ref_amount)

            # Include trace-only prior-period references only when the source
            # party identity resolves to this exact ledger.
            for side, orphan_party_key, amount, _allocation_date, _party_label in getattr(self, "orphan_prior_period_settlements", []):
                if side == "purchase" and orphan_party_key == party_key:
                    ledger["prior_period_settled_payments"] += amount
                    ledger["unallocated_payments"] = max(ledger["unallocated_payments"] - amount, ZERO)

            seen_party_new_ref: set[tuple] = set()
            for allocation in self.bill_allocations:
                if (clean_ref(allocation.get("type")).casefold() != "purchase" or
                        clean_ref(allocation.get("bill_type")).casefold() != "new ref"):
                    continue
                if allocation.get("is_party_ledger") is not None and str(
                    allocation.get("is_party_ledger")
                ).casefold() not in {"true", "1", "yes"}:
                    continue
                allocation_party_key = self._allocation_party_key(clean_ref(allocation.get("party")))
                allocation_bill = clean_ref(allocation.get("bill"))
                alias_targets = self.invoice_aliases.get(
                    ("purchase", allocation_party_key, ref_key(allocation_bill)), set()
                )
                if alias_targets:
                    target_matches_party = (len(alias_targets) == 1 and next(iter(alias_targets))[1] == party_key)
                    if not target_matches_party:
                        continue
                elif allocation_party_key != party_key:
                    continue
                amount = allocation.get("amount_absolute")
                if amount is None:
                    amount = allocation.get("amount")
                    amount = abs(amount) if amount is not None else ZERO
                else:
                    amount = abs(amount)
                master_id = clean_ref(allocation.get("master_id"))
                guid = clean_ref(allocation.get("guid"))
                voucher = ("master", master_id) if master_id else (("guid", guid) if guid else
                          ("source", allocation.get("workbook_id"), allocation.get("dataset_id")))
                dedupe_key = (voucher, party_identity_label(clean_ref(allocation.get("party"))),
                              ref_key(allocation_bill), clean_ref(allocation.get("date"))[:10], str(amount))
                if dedupe_key in seen_party_new_ref:
                    continue
                seen_party_new_ref.add(dedupe_key)
                ledger["new_ref_bill_allocated"] += amount
                bill_ref = clean_ref(allocation.get("bill"))
                if bill_ref:
                    ledger["new_ref_bill_refs"].add(ref_key(bill_ref))
                voucher_id = clean_ref(allocation.get("master_id")) or clean_ref(allocation.get("guid"))
                if voucher_id:
                    ledger["new_ref_vouchers"].add(voucher_id)

            ledger_row = {
                "ledger": ledger["ledger"], "purchase": money(ledger["purchase"]), "paid": money(ledger["paid"]),
                "settled_payments": money(ledger["settled_payments"]),
                "prior_period_settled_payments": money(ledger["prior_period_settled_payments"]),
                "unallocated_payments": money(ledger["unallocated_payments"]),
                "invoices": len(ledger["invoices"]),
                "new_ref_bill_allocated": money(ledger["new_ref_bill_allocated"]),
                "new_ref_bills": len(ledger["new_ref_bill_refs"]),
                "unallocated_purchase_bills": len(ledger["purchase_vouchers"] - ledger["new_ref_vouchers"]),
                "unallocated_purchase_amount": money(max(ledger["purchase"] - ledger["new_ref_bill_allocated"], ZERO)),
                "bill_allocated_payable": money(max(ledger["new_ref_bill_allocated"] - ledger["settled_payments"], ZERO)),
            }
            tables["supplier_group_ledgers"] = [ledger_row]
            kpis["new_ref_bill_allocated"] = ledger_row["new_ref_bill_allocated"]
            kpis["new_ref_bills"] = ledger_row["new_ref_bills"]
            kpis["unallocated_purchase_bills"] = ledger_row["unallocated_purchase_bills"]
            kpis["unallocated_purchase_amount"] = ledger_row["unallocated_purchase_amount"]
            kpis["bill_allocated_payable"] = ledger_row["bill_allocated_payable"]
            tables["supplier_group_name"] = ledger_name
        links = self._product_links(party_id, requested_filter)
        supp_sales = self.supplier_sales_settlement(party_id, requested_filter) if show_s else None
        if show_s and supp_sales and supp_sales.get("rows"):
            import re as _re
            name_to_pid = {}
            base_to_pid = {}
            party_sales_rank = {}
            for _t in self.txs:
                if _t.party_id and _t.party_key:
                    _disp = self.party_display.get(_t.party_key, "")
                    if _disp:
                        _u = " ".join(_disp.upper().split())
                        name_to_pid.setdefault(_disp.strip().upper(), _t.party_id)
                        name_to_pid.setdefault(_u, _t.party_id)
                        _base = " ".join(_re.sub(r"[\[\(].*$", "", _u).split())
                        if _base:
                            party_sales_rank[_t.party_id] = party_sales_rank.get(_t.party_id, ZERO) + (_t.amount if _t.type == "sales" else ZERO)
                            prev_pid = base_to_pid.get(_base)
                            if not prev_pid or party_sales_rank[_t.party_id] > party_sales_rank.get(prev_pid, ZERO):
                                base_to_pid[_base] = _t.party_id
            reconciled_cust_links = []
            for r in supp_sales["rows"]:
                if not (r.get("total_sales") or 0):
                    continue
                _cname = str(r.get("customer") or "").strip()
                _cu = " ".join(_cname.upper().split())
                _cbase = " ".join(_re.sub(r"[\[\(].*$", "", _cu).split())
                _cid = r.get("customer_id") or name_to_pid.get(_cname.upper()) or name_to_pid.get(_cu) or base_to_pid.get(_cbase)
                plist = r.get("products_list") or []
                prod_label = ", ".join(p["product"] for p in plist) if plist else f"{r.get('bills', 0)} Brand Bill(s)"
                reconciled_cust_links.append({
                    "customer": r["customer"],
                    "customer_id": _cid,
                    "product": prod_label,
                    "product_id": None,
                    "qty_sold": r.get("qty_sold") or 0,
                    "sales_amount": r["total_sales"],
                    "supplied_by_this_supplier_qty": r.get("qty_sold") or 0,
                    "supplier_share_of_product_purchases_pct": 100.0,
                    "other_suppliers_of_product": 0,
                    "other_suppliers_names": "",
                    "other_suppliers_detail": [],
                    "bills": r.get("bills") or 0,
                    "settled": r.get("settled") or 0,
                    "remaining": r.get("remaining") or 0,
                    "link": f"bill-reconciled ({r.get('bills', 0)} bill(s))",
                })
            tables["customer_links"] = reconciled_cust_links
            tables["customer_links_items_only"] = links["customer_links"]
        else:
            tables["customer_links"] = links["customer_links"] if show_s else []
            tables["customer_links_items_only"] = []
        tables["supplier_links"] = links["supplier_links"] if show_c else []
        tables["supplier_sales"] = supp_sales
        return {"party_id": party_id, "party": k["party"], "category": cat, "kpis": kpis, "charts": charts,
                "tables": tables, "basis": {"receivable": k["receivable_basis"], "payable": k["payable_basis"]}}

    def _product_links(self, party_id: str, f: dict[str, Any]) -> dict[str, list[dict[str, Any]]]:
        """Product-level link between a party and the other side of the trade.
        Supplier page: for each product this supplier supplied -> which customers bought that product.
        Customer page: for each product this customer bought -> which suppliers supplied that product.
        This is NOT unit-level lineage: if a product has several suppliers the units cannot be traced to one of them,
        so every row says how many other suppliers also supplied the product."""
        base = [t for t in self._filter({**f, "party_id": None, "tx_type": None, "status": None, "product_id": None, "party_type": None})
                if t.type in {"sales", "purchase"} and t.product_key]
        by_prod: dict[str, dict[str, dict[str, dict[str, Any]]]] = defaultdict(lambda: {"purchase": {}, "sales": {}})
        for t in base:
            side = by_prod[t.product_key]["purchase" if t.type == "purchase" else "sales"]
            r = side.setdefault(t.party_key, {"party_id": t.party_id, "party": self.party_display[t.party_key], "qty": ZERO, "amount": ZERO})
            r["qty"] += t.qty or ZERO
            r["amount"] += t.amount
        pk = next((t.party_key for t in self.txs if t.party_id == party_id), None)
        cust, supp = [], []
        for prod, sides in by_prod.items():
            name = self.product_display[prod]
            pid = entity_id("i", prod)
            if pk in sides["purchase"]:        # this party supplied the product -> customers of that product
                mine = sides["purchase"][pk]
                others = len(sides["purchase"]) - 1
                tot_q = sum((v["qty"] for v in sides["purchase"].values()), ZERO)
                other_list = sorted(
                    ({"supplier": v["party"], "supplier_id": v["party_id"], "qty": money(v["qty"]), "amount": money(v["amount"])}
                     for k2, v in sides["purchase"].items() if k2 != pk),
                    key=lambda r: -(r["amount"] or 0))
                other_text = "; ".join(f'{o["supplier"]} ({o["qty"]:g})' for o in other_list)
                for c in sides["sales"].values():
                    cust.append({"customer": c["party"], "customer_id": c["party_id"], "product": name, "product_id": pid,
                                 "qty_sold": money(c["qty"]), "sales_amount": money(c["amount"]),
                                 "supplied_by_this_supplier_qty": money(mine["qty"]),
                                 "supplier_share_of_product_purchases_pct": (round(float(mine["qty"] / tot_q * 100), 1) if tot_q else None),
                                 "other_suppliers_of_product": others, "other_suppliers_names": other_text, "other_suppliers_detail": other_list,
                                 "link": "direct (only supplier)" if others == 0 else f"product-level only ({others} other supplier(s))"})
            if pk in sides["sales"]:           # this party bought the product -> suppliers of that product
                mine = sides["sales"][pk]
                others = len(sides["purchase"])
                for sp in sides["purchase"].values():
                    supp.append({"supplier": sp["party"], "supplier_id": sp["party_id"], "product": name, "product_id": pid,
                                 "qty_bought_by_customer": money(mine["qty"]), "customer_amount": money(mine["amount"]),
                                 "supplier_qty_supplied": money(sp["qty"]), "supplier_purchase_amount": money(sp["amount"]),
                                 "suppliers_of_product": others,
                                 "link": "direct (only supplier)" if others == 1 else f"product-level only ({others} suppliers)"})
        cust.sort(key=lambda r: (r["customer"].casefold(), -(r["sales_amount"] or 0)))
        supp.sort(key=lambda r: (r["supplier"].casefold(), -(r["supplier_purchase_amount"] or 0)))
        return {"customer_links": cust[:5000], "supplier_links": supp[:5000]}

    def suffix_catalog(self) -> dict[str, Any]:
        """Brand tags on sales New Ref bills (e.g. 'MS/26-27/F0-002_PANSARI' -> 'pansari') and the
        supplier ledger each one belongs to.

        Effective link, in this order:
          1. confirmed by the user (fin_suffix_map),
          2. same brand family as a confirmed tag (first word equal, e.g. 'PANSARI SYRUP' follows 'PANSARI'),
          3. automatic only when exactly ONE supplier ledger starts with the same word.
        Item-overlap suggestions are only shown for confirmation and are never applied automatically.
        """
        if self._suffix_cache is not None:
            return self._suffix_cache

        ledgers: dict[str, dict[str, Any]] = {}
        for tx in self.txs:
            if tx.type != "purchase":
                continue
            row = ledgers.setdefault(tx.party_key, {
                "key": tx.party_key, "label": self.party_display.get(tx.party_key, tx.party),
                "party_id": tx.party_id, "purchase": ZERO, "items": set()})
            row["purchase"] += tx.financial_amount if tx.financial_amount is not None else (tx.amount or ZERO)
            if tx.product_key:
                row["items"].add(tx.product_key)

        def first_word(text: str) -> str:
            return (norm_key(text).split() or [""])[0]

        by_first: dict[str, list[str]] = defaultdict(list)
        for k, row in ledgers.items():
            by_first[first_word(row["label"])].append(k)
        confirmed = {b: k for b, k in self.suffix_map.items() if k in ledgers}

        brands: dict[str, dict[str, Any]] = {}
        voucher_brands: dict[str, set[str]] = defaultdict(set)
        seen: set[tuple] = set()
        for allocation in self.bill_allocations:
            if (clean_ref(allocation.get("type")).casefold() != "sales" or
                    clean_ref(allocation.get("bill_type")).casefold() != "new ref"):
                continue
            if allocation.get("is_party_ledger") is not None and str(
                allocation.get("is_party_ledger")
            ).casefold() not in {"true", "1", "yes"}:
                continue
            bill = clean_ref(allocation.get("bill"))
            _, brand = split_bill(bill)
            bk = " ".join(norm_key(brand).split())
            if not bk:
                continue
            raw_amount = allocation.get("amount_absolute")
            if raw_amount is None:
                raw_amount = allocation.get("amount")
            amount = abs(raw_amount) if raw_amount is not None else ZERO
            voucher_id = clean_ref(allocation.get("guid")) or clean_ref(allocation.get("master_id"))
            party_label = party_identity_label(clean_ref(allocation.get("party")))
            dedupe = (voucher_id, party_label, ref_key(bill), str(amount))
            if dedupe in seen:
                continue
            seen.add(dedupe)
            b = brands.setdefault(bk, {"brand_key": bk, "suffix": brand.upper(), "sales": ZERO,
                                       "bills": set(), "customers": set(), "items": defaultdict(Decimal)})
            b["sales"] += amount
            b["bills"].add(ref_key(bill))
            if party_label:
                b["customers"].add(party_label)
            if voucher_id:
                voucher_brands[voucher_id].add(bk)

        # Items sold on vouchers that carry exactly one brand tag -> which goods belong to which tag.
        for tx in self.txs:
            if tx.type != "sales" or not tx.product_key:
                continue
            raw = tx.src.get("raw", {})
            vid = clean_ref(raw.get("GUID")) or clean_ref(raw.get("Master ID"))
            tags = voucher_brands.get(vid)
            if tags and len(tags) == 1:
                brands[next(iter(tags))]["items"][tx.product_key] += abs(tx.amount or ZERO)

        confirmed_first: dict[str, set[str]] = defaultdict(set)
        for b, k in confirmed.items():
            confirmed_first[first_word(brands[b]["suffix"]) if b in brands else first_word(b)].add(k)

        rows = []
        for bk, b in brands.items():
            fw = first_word(b["suffix"])
            candidates = by_first.get(fw, []) if fw else []
            effective, status = None, "unmapped"
            if bk in confirmed:
                effective, status = confirmed[bk], "confirmed"
            elif len(candidates) == 1:
                effective, status = candidates[0], "auto"
            elif candidates and len({c.split("|", 1)[0] for c in candidates if c.startswith("gstin:")}) <= 1:
                effective = max(candidates, key=lambda c: ledgers[c]["purchase"])
                status = "auto"
            elif candidates:
                status = "needs_confirmation"
            total_items = sum(b["items"].values(), ZERO)
            scored = []
            if total_items > ZERO:
                for k, led in ledgers.items():
                    hit = sum((v for item, v in b["items"].items() if item in led["items"]), ZERO)
                    scored.append((float(hit / total_items), k))
                scored.sort(reverse=True)
            suggestion = None
            if scored and scored[0][0] >= 0.5:
                second = scored[1][0] if len(scored) > 1 else 0.0
                suggestion = {"key": scored[0][1], "label": ledgers[scored[0][1]]["label"],
                              "score": round(scored[0][0], 2), "second_score": round(second, 2)}
            rows.append({
                "brand_key": bk, "suffix": b["suffix"], "sales_amount": money(b["sales"]),
                "bills": len(b["bills"]), "customers": len(b["customers"]), "status": status,
                "confirmed_key": confirmed.get(bk), "effective_key": effective,
                "effective_label": ledgers[effective]["label"] if effective else None,
                "candidates": [{"key": k, "label": ledgers[k]["label"]} for k in candidates],
                "suggestion": suggestion,
            })
        rows.sort(key=lambda r: -(r["sales_amount"] or 0))
        out_ledgers = [{"key": k, "label": v["label"], "party_id": v["party_id"], "purchase": money(v["purchase"])}
                       for k, v in sorted(ledgers.items(), key=lambda kv: -kv[1]["purchase"])]
        self._suffix_cache = {"suffixes": rows, "ledgers": out_ledgers}
        return self._suffix_cache

    def supplier_sales_settlement(self, party_id: str, f: dict[str, Any]) -> dict[str, Any] | None:
        """Dynamic Reference-Number-First + Brand-Tag reconciliation across any uploaded workbook."""
        supplier_key = next((t.party_key for t in self.txs if t.party_id == party_id), None)
        if supplier_key is None:
            return None

        supplier_label = self.party_display.get(supplier_key, "")
        mapped_brands = {
            row["brand_key"] for row in self.suffix_catalog()["suffixes"]
            if row.get("effective_key") == supplier_key
        }

        def _num_val(val: Any) -> Decimal:
            if val is None or val == "":
                return ZERO
            try:
                s = str(val).replace(",", "").strip()
                if not s or s.lower() == "nan":
                    return ZERO
                return Decimal(s)
            except Exception:
                return ZERO

        def _dynamic_line_gross(tx: Tx) -> Decimal:
            base = abs(tx.amount or ZERO)
            raw = (tx.src or {}).get("raw") or {}
            gst = ZERO
            for k, v in raw.items():
                kl = str(k).strip().lower()
                if "item" in kl and ("cgst" in kl or "sgst" in kl or "igst" in kl):
                    gst += abs(_num_val(v))
            return base + gst

        # Dynamic item-level ownership from Purchase sheet
        supplier_item_qty: dict[str, Decimal] = defaultdict(Decimal)
        total_item_qty: dict[str, Decimal] = defaultdict(Decimal)
        supplier_item_amt: dict[str, Decimal] = defaultdict(Decimal)
        total_item_amt: dict[str, Decimal] = defaultdict(Decimal)

        for tx in self.txs:
            if tx.type != "purchase" or tx.dup:
                continue
            p_key = clean_ref(tx.product_key or norm_key(tx.product or "")).upper()
            if not p_key:
                continue
            q = abs(tx.qty or ZERO)
            a = _dynamic_line_gross(tx)
            total_item_qty[p_key] += q
            total_item_amt[p_key] += a
            if tx.party_key == supplier_key:
                supplier_item_qty[p_key] += q
                supplier_item_amt[p_key] += a

        item_share: dict[str, Decimal] = {}
        for p_key in supplier_item_amt:
            if total_item_qty[p_key] > ZERO:
                item_share[p_key] = supplier_item_qty[p_key] / total_item_qty[p_key]
            elif total_item_amt[p_key] > ZERO:
                item_share[p_key] = supplier_item_amt[p_key] / total_item_amt[p_key]

        if not mapped_brands and not item_share:
            return None

        matched_brand_names: set[str] = set()

        def is_supplier_brand(bill: str) -> bool:
            _, brand = split_bill(bill)
            matched = " ".join(norm_key(brand).split()) in mapped_brands
            if matched and brand:
                matched_brand_names.add(brand.upper())
            return matched

        def has_any_tag(bill: str) -> bool:
            _, brand = split_bill(bill)
            return bool(clean_ref(brand))

        d_from, d_to = f.get("date_from"), f.get("date_to")

        def voucher_identity(kind: str, source: dict[str, Any]) -> tuple | None:
            raw = source.get("raw", {})
            guid = clean_ref(raw.get("GUID"))
            master_id = clean_ref(raw.get("Master ID"))
            if guid:
                return (kind, ("guid", guid), guid)
            if master_id:
                workbook_id = source.get("workbook_id")
                source_identity = (("workbook", workbook_id) if workbook_id
                                   else ("dataset", source.get("dataset_id")))
                return (kind, source_identity, master_id)
            return None

        invoice_vouchers: dict[tuple, list[Tx]] = defaultdict(list)
        voucher_total_val: dict[tuple, Decimal] = defaultdict(Decimal)
        voucher_supplier_val: dict[tuple, Decimal] = defaultdict(Decimal)

        for tx in self.txs:
            if tx.type != "sales" or tx.dup:
                continue
            key = voucher_identity("sales", tx.src)
            if not key:
                continue
            invoice_vouchers[key].append(tx)
            line_val = _dynamic_line_gross(tx)
            voucher_total_val[key] += line_val
            p_key = clean_ref(tx.product_key or norm_key(tx.product or "")).upper()
            if p_key in item_share:
                voucher_supplier_val[key] += line_val * item_share[p_key]

        voucher_ratio: dict[tuple, Decimal] = {}
        for vkey, sup_val in voucher_supplier_val.items():
            tot_val = voucher_total_val.get(vkey, ZERO)
            if sup_val > ZERO and tot_val > ZERO:
                voucher_ratio[vkey] = min(sup_val / tot_val, Decimal("1"))

        # Pass 1: Collect all candidate Sales New Ref rows (tagged & untagged)
        candidate_new_refs: list[dict[str, Any]] = []
        vouchers_with_tagged_brand: set[tuple] = set()
        seen_raw_new_ref: set[tuple] = set()
        unmapped_invoice_aliases = 0

        for allocation in self.bill_allocations:
            if (clean_ref(allocation.get("type")).casefold() != "sales" or
                    clean_ref(allocation.get("bill_type")).casefold() != "new ref"):
                continue
            if allocation.get("is_party_ledger") is not None and str(
                allocation.get("is_party_ledger")
            ).casefold() not in {"true", "1", "yes"}:
                continue

            bill = clean_ref(allocation.get("bill"))
            if not bill:
                continue
            allocation_date = clean_ref(allocation.get("date"))[:10]
            if allocation_date and (
                (d_from and allocation_date < d_from) or
                (d_to and allocation_date > d_to)
            ):
                continue

            guid = clean_ref(allocation.get("guid"))
            master_id = clean_ref(allocation.get("master_id"))
            if guid:
                source_identity, voucher_id = ("guid", guid), guid
            elif master_id:
                workbook_id = allocation.get("workbook_id")
                source_identity = (("workbook", workbook_id) if workbook_id
                                   else ("dataset", allocation.get("dataset_id")))
                voucher_id = master_id
            else:
                if is_supplier_brand(bill):
                    unmapped_invoice_aliases += 1
                continue

            vkey = ("sales", source_identity, voucher_id)
            invoice_txs = invoice_vouchers.get(vkey, [])
            party_label = party_identity_label(clean_ref(allocation.get("party")))
            matching_txs = [t for t in invoice_txs if party_identity_label(t.party) == party_label]
            customer_ids = {t.party_id for t in matching_txs if t.party_id}
            if not party_label or not matching_txs or len(customer_ids) > 1:
                if is_supplier_brand(bill):
                    unmapped_invoice_aliases += 1
                continue

            raw_amount = allocation.get("amount_absolute")
            if raw_amount is None:
                raw_amount = allocation.get("amount")
            amount = abs(Decimal(str(raw_amount))) if raw_amount is not None else ZERO
            if amount == ZERO:
                continue

            dedupe_voucher = ("master", master_id) if master_id else (("guid", guid) if guid else source_identity)
            dedupe_key = (dedupe_voucher, party_label, ref_key(bill), allocation_date, str(amount))
            if dedupe_key in seen_raw_new_ref:
                continue
            seen_raw_new_ref.add(dedupe_key)

            tagged_match = is_supplier_brand(bill)
            if tagged_match:
                vouchers_with_tagged_brand.add(vkey)

            candidate_new_refs.append({
                "vkey": vkey,
                "voucher_uid": master_id or guid,
                "party_raw": clean_ref(allocation.get("party")),
                "party_label": party_label,
                "customer_ids": customer_ids,
                "bill": bill,
                "bkey": ref_key(bill),
                "amount": amount,
                "tagged_match": tagged_match,
                "untagged": not has_any_tag(bill),
            })

        # Pass 2: Attribute sales per (party_label, bill_ref)
        total_by: dict[str, Decimal] = defaultdict(Decimal)
        name_by: dict[str, str] = {}
        prods_by_cust: dict[str, dict[str, Decimal]] = defaultdict(lambda: defaultdict(Decimal))
        qty_by_cust: dict[str, Decimal] = defaultdict(Decimal)
        seen_voucher_prods: set[tuple[str, tuple]] = set()
        id_by_label: dict[str, set[str]] = defaultdict(set)
        invoice_refs_by_customer: dict[str, set[str]] = defaultdict(set)
        invoice_vouchers_by_customer: dict[str, set[str]] = defaultdict(set)
        eligible_aliases: dict[tuple[str, str], Decimal] = defaultdict(Decimal)
        full_bill_amounts: dict[tuple[str, str], Decimal] = defaultdict(Decimal)
        alias_vouchers: dict[tuple[str, str], set[str]] = defaultdict(set)
        invoice_alias_rows = 0

        for item in candidate_new_refs:
            vkey = item["vkey"]
            if item["tagged_match"]:
                attr_amount = item["amount"]
            elif not mapped_brands and item["untagged"] and vkey not in vouchers_with_tagged_brand and vkey in voucher_ratio:
                attr_amount = item["amount"] * voucher_ratio[vkey]
            else:
                continue

            if attr_amount <= ZERO:
                continue

            party_label = item["party_label"]
            bkey = item["bkey"]
            alias_key = (party_label, bkey)

            total_by[party_label] += attr_amount
            name_by.setdefault(party_label, item["party_raw"])
            id_by_label[party_label].update(item["customer_ids"])
            invoice_refs_by_customer[party_label].add(bkey)
            invoice_vouchers_by_customer[party_label].add(item["voucher_uid"])
            eligible_aliases[alias_key] += attr_amount
            full_bill_amounts[alias_key] += item["amount"]
            alias_vouchers[alias_key].add(item["voucher_uid"])
            invoice_alias_rows += 1
            if (party_label, vkey) not in seen_voucher_prods:
                seen_voucher_prods.add((party_label, vkey))
                for tx in invoice_vouchers.get(vkey, []):
                    if party_identity_label(tx.party) != party_label:
                        continue
                    pname = tx.product or self.product_display.get(tx.product_key or "", "")
                    if pname:
                        prods_by_cust[party_label][pname] += abs(tx.qty or ZERO)
                        qty_by_cust[party_label] += abs(tx.qty or ZERO)

        # Pass 3: Settle against exact (customer, bill_ref) via Receipt Agst Ref
        settled_by: dict[str, Decimal] = defaultdict(Decimal)
        seen_settlements: set[tuple] = set()
        prior_by: dict[str, Decimal] = defaultdict(Decimal)
        unalloc_by: dict[str, Decimal] = defaultdict(Decimal)
        prior_other_total = ZERO
        prior_other_rows = 0
        unallocated_receipts_total = ZERO
        unallocated_receipt_rows = 0
        diagnostics = {
            "allocations_loaded": len(self.bill_allocations),
            "invoice_new_ref_rows": invoice_alias_rows,
            "unmapped_invoice_new_refs": unmapped_invoice_aliases,
            "receipt_agst_ref_rows": 0,
            "matched_party_bill_refs": 0,
            "unmatched_party_bill_refs": 0,
            "ambiguous_party_bill_refs": 0,
            "duplicate_settlement_rows_ignored": 0,
            "supplier_key": supplier_key,
            "supplier_name": supplier_label,
            "sample_unmatched_bills": [],
        }

        for allocation in self.bill_allocations:
            if (clean_ref(allocation.get("type")).casefold() != "receipt" or
                    clean_ref(allocation.get("bill_type")).casefold() != "agst ref"):
                continue
            bill = clean_ref(allocation.get("bill"))
            if not bill:
                continue

            party_label = party_identity_label(clean_ref(allocation.get("party")))
            alias_key = (party_label, ref_key(bill))
            tagged_receipt = is_supplier_brand(bill)

            if mapped_brands:
                if not tagged_receipt:
                    continue
            elif not tagged_receipt and alias_key not in eligible_aliases:
                continue

            allocation_date = clean_ref(allocation.get("date"))[:10]
            if allocation_date and (
                (d_from and allocation_date < d_from) or
                (d_to and allocation_date > d_to)
            ):
                continue

            raw_rec_amt = allocation.get("amount_absolute")
            if raw_rec_amt is None:
                raw_rec_amt = allocation.get("amount")
            if raw_rec_amt is None:
                continue
            amount = abs(Decimal(str(raw_rec_amt)))
            if amount == ZERO:
                continue
            guid = clean_ref(allocation.get("guid"))
            master_id = clean_ref(allocation.get("master_id"))
            alloc_no = clean_ref(allocation.get("allocation_no") or allocation.get("ledger_line_no"))
            dedupe_key = (
                master_id or guid, alloc_no, party_label, ref_key(bill),
                clean_ref(allocation.get("bill_type")).casefold(), str(amount),
            )
            if dedupe_key in seen_settlements:
                diagnostics["duplicate_settlement_rows_ignored"] += 1
                continue
            seen_settlements.add(dedupe_key)

            if len(alias_vouchers.get(alias_key, ())) > 1:
                diagnostics["ambiguous_party_bill_refs"] += 1
                diagnostics["ambiguous_references"] = diagnostics.get("ambiguous_references", 0) + 1
                continue

            bill_upper = bill.upper()
            is_prior_fy = "/25-26/" in bill_upper or (
                "/26-27/" not in bill_upper and alias_key not in eligible_aliases
            )

            if is_prior_fy:
                diagnostics["unmatched_party_bill_refs"] += 1
                prior_other_total += amount
                prior_other_rows += 1
                prior_by[party_label] += amount
                name_by.setdefault(party_label, clean_ref(allocation.get("party")))
                if len(diagnostics["sample_unmatched_bills"]) < 8:
                    diagnostics["sample_unmatched_bills"].append({
                        "party": clean_ref(allocation.get("party")), "bill": bill,
                    })
                continue

            full_amt = full_bill_amounts.get(alias_key, ZERO)
            attr_amt = eligible_aliases.get(alias_key, ZERO)
            ratio = min(attr_amt / full_amt, Decimal("1")) if full_amt > ZERO else Decimal("1")
            settled_share = amount * ratio

            settled_by[party_label] += settled_share
            name_by.setdefault(party_label, clean_ref(allocation.get("party")))
            diagnostics["receipt_agst_ref_rows"] += 1
            diagnostics["matched_party_bill_refs"] += 1

        seen_advances: set[tuple] = set()
        for allocation in self.bill_allocations:
            if (clean_ref(allocation.get("type")).casefold() != "receipt" or
                    clean_ref(allocation.get("bill_type")).casefold() != "new ref"):
                continue
            bill = clean_ref(allocation.get("bill"))
            if not bill or not is_supplier_brand(bill):
                continue
            allocation_date = clean_ref(allocation.get("date"))[:10]
            if allocation_date and (
                (d_from and allocation_date < d_from) or
                (d_to and allocation_date > d_to)
            ):
                continue
            raw_adv = allocation.get("amount_absolute")
            if raw_adv is None:
                raw_adv = allocation.get("amount")
            if raw_adv is None:
                continue
            adv = abs(Decimal(str(raw_adv)))
            if adv == ZERO:
                continue
            adv_key = (
                clean_ref(allocation.get("master_id")) or clean_ref(allocation.get("guid")),
                party_identity_label(clean_ref(allocation.get("party"))), ref_key(bill), str(adv),
            )
            if adv_key in seen_advances:
                continue
            seen_advances.add(adv_key)
            unallocated_receipts_total += adv
            unallocated_receipt_rows += 1
            adv_label = party_identity_label(clean_ref(allocation.get("party")))
            unalloc_by[adv_label] += adv
            name_by.setdefault(adv_label, clean_ref(allocation.get("party")))

        rows = []
        total_sum = ZERO
        settled_sum = ZERO
        remaining_sum = ZERO
        extra_sum = ZERO
        label_ids: dict[str, set[str]] = defaultdict(set)
        for t in self.txs:
            if t.party_id:
                label_ids[party_identity_label(t.party)].add(t.party_id)
        for party_label in set(total_by) | set(settled_by) | set(prior_by) | set(unalloc_by):
            total = total_by.get(party_label, ZERO)
            raw_settled = settled_by.get(party_label, ZERO)
            ids = id_by_label.get(party_label) or label_ids.get(party_label, set())
            row_prior = prior_by.get(party_label, ZERO)
            row_unalloc = unalloc_by.get(party_label, ZERO)
            remaining = max(total - raw_settled - row_prior - row_unalloc, ZERO)
            extra = max((raw_settled + row_prior + row_unalloc) - total, ZERO)
            total_sum += total
            settled_sum += raw_settled
            remaining_sum += remaining
            extra_sum += extra
            rows.append({
                "customer": name_by.get(party_label) or party_label,
                "customer_id": next(iter(ids)) if len(ids) == 1 else None,
                "bills": len(invoice_refs_by_customer.get(party_label, set())),
                "invoices": len(invoice_vouchers_by_customer.get(party_label, set())),
                "total_sales": money(total),
                "settled": money(raw_settled),
                "remaining": money(remaining),
                "settled_not_in_total": money(extra),
                "prior_period_other": money(row_prior),
                "unallocated_receipts": money(row_unalloc),
                "remaining_after_all_flows": money(max(total - raw_settled - row_prior - row_unalloc, ZERO)),
                "qty_sold": money(qty_by_cust.get(party_label, ZERO)),
                "products_list": [
                    {"product": pn, "qty": money(pq)}
                    for pn, pq in sorted(prods_by_cust.get(party_label, {}).items(), key=lambda x: (-x[1], x[0]))
                ],
            })

        rows.sort(key=lambda row: (-(row["total_sales"] or 0), (row["customer"] or "").casefold()))
        diagnostics["customers_with_brand_sales"] = len(total_by)
        diagnostics["distinct_new_ref_bills"] = sum(len(v) for v in invoice_refs_by_customer.values())
        diagnostics["distinct_invoice_vouchers"] = sum(len(v) for v in invoice_vouchers_by_customer.values())
        return {
            "diagnostics": diagnostics,
            "total_sales": money(total_sum),
            "settled": money(settled_sum),
            "remaining": money(remaining_sum),
            "settled_not_in_total": money(extra_sum),
            "prior_period_other": money(prior_other_total),
            "prior_period_other_rows": prior_other_rows,
            "unallocated_receipts": money(unallocated_receipts_total),
            "unallocated_receipt_rows": unallocated_receipt_rows,
            "receipts_total": money(settled_sum + prior_other_total + unallocated_receipts_total),
            "remaining_after_all_flows": money(max(total_sum - settled_sum - prior_other_total - unallocated_receipts_total, ZERO)),
            "customers": len(total_by),
            "bills": diagnostics["distinct_new_ref_bills"],
            "invoices": diagnostics["distinct_invoice_vouchers"],
            "brands_matched": sorted(matched_brand_names),
            "rows": rows,
        }
    def _invoice_rows(self, txs: list[Tx]) -> list[dict[str, Any]]:
        out: dict[tuple, dict[str, Any]] = {}
        for t in txs:
            if t.type in {"sales", "purchase"} and t.invoice_key:
                inv_k = (t.type, t.party_key, t.invoice_key)
                _vid = str(t.src["raw"].get("Master ID") or t.src["raw"].get("GUID") or t.date or "").strip()
                k = (t.type, t.party_key, t.invoice_key, _vid)
                inv = self.invoices[inv_k]
                r = out.setdefault(k, {"invoice": t.invoice, "side": t.type, "party": self.party_display[t.party_key],
                                       "party_id": t.party_id, "date": t.date, "lines": 0,
                                       "amount": money(inv["amount"]), "credit": money(inv.get("credit", ZERO)),
                                       "paid": money(inv["paid"]),
                                       "excess_settlement": money(inv.get("excess_settlement", ZERO)),
                                       "outstanding": money(inv["outstanding"]), "status": inv["status"],
                                       "reference_allocated": inv.get("reference_allocated", True)})
                r["lines"] += 1
                if t.date and (not r["date"] or t.date < r["date"]):
                    r["date"] = t.date
        return sorted(out.values(), key=lambda r: (r["date"] or "", r["invoice"]), reverse=True)

    # --------------------------------------------------------- product view
    def product_detail(self, product_id: str, f: dict[str, Any]) -> dict[str, Any] | None:
        f2 = {**f, "product_id": product_id}
        txs = [t for t in self._filter(f2) if t.type in {"sales", "purchase"}]
        prods = self._product_rows(txs)
        if not prods:
            known = next((t for t in self.txs if t.product_id == product_id), None)
            if not known:
                return None
            return {"product_id": product_id, "product": self.product_display[known.product_key], "empty": True,
                    "kpis": {}, "charts": {}, "tables": {}}
        p = next(iter(prods.values()))
        po = self._product_out(p)
        sup: dict[str, dict[str, Any]] = {}
        cus: dict[str, dict[str, Any]] = {}
        for t in txs:
            tgt = sup if t.type == "purchase" else cus
            r = tgt.setdefault(t.party_key, {"party_id": t.party_id, "party": self.party_display[t.party_key],
                                             "qty": ZERO, "amount": ZERO, "invoices": set()})
            r["qty"] += t.qty or ZERO
            r["amount"] += self._product_tx_amount(t)
            if t.invoice_key:
                r["invoices"].add(t.invoice_key)
        ser = lambda d: sorted(({"party_id": v["party_id"], "party": v["party"], "qty": money(v["qty"]),  # noqa: E731
                                 "amount": money(v["amount"]), "invoices": len(v["invoices"])} for v in d.values()),
                               key=lambda r: -r["amount"])
        sup_l, cus_l = ser(sup), ser(cus)
        monthly: dict[str, dict[str, Decimal]] = defaultdict(lambda: {"sales_qty": ZERO, "purchase_qty": ZERO, "sales": ZERO, "purchase": ZERO})
        for t in txs:
            if t.month:
                monthly[t.month]["sales" if t.type == "sales" else "purchase"] += self._product_tx_amount(t)
                monthly[t.month]["sales_qty" if t.type == "sales" else "purchase_qty"] += t.qty or ZERO
        mrows = [{"month": m, **{k: money(v) for k, v in monthly[m].items()}} for m in sorted(monthly)]
        batch_p = any(t.src["batch"] for t in txs if t.type == "purchase")
        batch_s = any(t.src["batch"] for t in txs if t.type == "sales")
        lineage = ("Batch/serial column found in both purchase and sales data, but exact supplier-to-customer lineage is not computed in this MVP."
                   if batch_p and batch_s else
                   "Unverified: no batch / serial / lot / stock-movement data links supplier purchases to customer sales. "
                   "Supplier sources and customer destinations are shown separately; no unit-level linkage is assumed.")
        kpis = {"purchase_qty": po["purchase_qty"], "sales_qty": po["sales_qty"], "remaining_stock": po["stock"],
                "purchase_amount": po["purchase_amount"], "sales_amount": po["sales_amount"],
                "total_suppliers": po["suppliers"], "total_customers": po["customers"],
                "total_cost": None, "total_profit": None,
                "profit_note": "Not available - cost cannot be reliably matched to sold units (lineage unverified)."}
        charts = {
            "amount": [{"name": "Purchase", "value": po["purchase_amount"]}, {"name": "Sales", "value": po["sales_amount"]}],
            "quantity": [{"name": "Purchased", "value": po["purchase_qty"]}, {"name": "Sold", "value": po["sales_qty"]}],
            "stock": [{"name": "Purchased", "value": po["purchase_qty"]}, {"name": "Sold", "value": po["sales_qty"]},
                      {"name": "Remaining", "value": po["stock"]}],
            "suppliers": [{"name": s["party"], "party_id": s["party_id"], "value": s["amount"]} for s in sup_l],
            "customers": [{"name": c["party"], "party_id": c["party_id"], "value": c["amount"]} for c in cus_l],
            "monthly": mrows,
        }
        tl = lambda ty: [{**t.row(), "invoice_status": t.alloc} for t in txs if t.type == ty][:2000]  # noqa: E731
        return {"product_id": product_id, "product": po["product"], "kpis": kpis, "charts": charts,
                "tables": {"suppliers": sup_l, "customers": cus_l, "purchases": tl("purchase"), "sales": tl("sales")},
                "journey": {"product": po["product"], "suppliers": sup_l, "customers": cus_l,
                            "purchase_transactions": len(tl("purchase")), "sales_transactions": len(tl("sales")),
                            "remaining_stock": po["stock"], "lineage_status": "unverified", "lineage_note": lineage,
                            "payments_receipts_note": "Payments and receipts are tracked per party/invoice, not per product; see the supplier/customer dashboards."},
                "stock_note": DEFINITIONS["stock"]}

    # -------------------------------------------------------- source detail
    def invoice_detail(self, party_id: str, side: str, invoice: str) -> dict[str, Any] | None:
        ik = ref_key(invoice)
        lines = [t for t in self.txs if t.party_id == party_id and t.type == side and t.invoice_key == ik]
        if not lines:
            return None
        settle = "receipt" if side == "sales" else "payment"
        # When explicit Tally Bill Allocations exist, use those rows exclusively;
        # the voucher-level transaction must not be added again as a second settlement.
        pays = ([] if self.bill_allocations else
                [t for t in self.txs if t.party_id == party_id and t.type == settle and t.invoice_key == ik])
        k = (side, lines[0].party_key, ik)
        full = lambda t: {**t.row(), "raw_row": t.src["raw"], "normalized": {  # noqa: E731
            "type": t.type, "date": t.date, "party": t.party, "invoice": t.invoice, "product": t.product,
            "qty": money(t.qty), "amount": money(t.amount)}}
        inv = self.invoices[k]
        settlements = [full(t) for t in pays]
        # In Tally exports, receipt/payment transaction rows often have no invoice ref.
        # Reconstruct invoice drill-down from the explicit Bill Allocations sheet instead.
        if self.bill_allocations:
            tx_by_voucher = {}
            master_guid_candidates: dict[tuple[str, str], set[str]] = defaultdict(set)
            for t in self.txs:
                if t.type not in {"receipt", "payment"}:
                    continue
                raw = t.src.get("raw", {})
                guid = clean_ref(raw.get("GUID"))
                master_id = clean_ref(raw.get("Master ID"))
                wb = t.src.get("workbook_id")
                if guid and master_id:
                    master_guid_candidates[(t.type, master_id)].add(guid)
                if guid:
                    tx_by_voucher[( ("guid", guid), t.type, guid)] = t
                elif master_id:
                    source_identity = (("workbook", wb) if wb else ("dataset", t.src.get("dataset_id")))
                    tx_by_voucher[(source_identity, t.type, master_id)] = t
            master_guid = {k: next(iter(v)) for k, v in master_guid_candidates.items() if len(v) == 1}
            seen_settlements: set[tuple] = set()
            for a in self.bill_allocations:
                expected_type = "receipt" if side == "sales" else "payment"
                if (a["type"] != expected_type or a["bill_type"] != "agst ref" or
                    not self._allocation_matches_invoice(a, side, lines[0].party_key, ik)):
                    continue
                guid = clean_ref(a.get("guid"))
                master_id = clean_ref(a.get("master_id"))
                wb = a.get("workbook_id")
                if not guid and master_id and (expected_type, master_id) in master_guid:
                    guid = master_guid[(expected_type, master_id)]
                identity = (("guid", guid) if guid else
                            (("workbook", wb) if wb else ("dataset", a.get("dataset_id"))))
                voucher_id = guid or master_id
                tx = tx_by_voucher.get((identity, expected_type, voucher_id)) if voucher_id else None
                dedupe_key = (master_id, party_identity_label(clean_ref(a.get("party"))),
                              ref_key(a.get("bill", "")), clean_ref(a.get("bill_type")).casefold(),
                              str(a.get("amount") if a.get("amount") is not None else ZERO))
                if tx and dedupe_key not in seen_settlements:
                    seen_settlements.add(dedupe_key)
                    raw_amount = a.get("amount") or ZERO
                    settlement_amount = -raw_amount if expected_type == "payment" else raw_amount
                    settlements.append({**full(tx), "settlement_amount": money(settlement_amount),
                                        "settled_invoice": a["bill"], "allocation_type": "Agst Ref"})
        return {"invoice": lines[0].invoice, "side": side, "party": self.party_display[lines[0].party_key],
                "amount": money(inv["amount"]), "credit": money(inv.get("credit", ZERO)),
                "paid": money(inv["paid"]), "excess_settlement": money(inv.get("excess_settlement", ZERO)),
                "outstanding": money(inv["outstanding"]),
                "status": inv["status"], "reference_allocated": inv.get("reference_allocated", True),
                "lines": [full(t) for t in lines], "settlements": settlements}

    # ------------------------------------------------------- data quality --
    def data_quality(self) -> dict[str, Any]:
        used = len(self.txs)
        missing_ref = sum(1 for t in self.txs if t.type in {"sales", "purchase", "receipt", "payment"} and not t.invoice_key)
        unalloc = [t for t in self.txs if t.type in {"receipt", "payment"} and t.alloc == "unallocated"]
        prod_both = {t.product_key for t in self.txs if t.type == "purchase" and t.product_key} & \
                    {t.product_key for t in self.txs if t.type == "sales" and t.product_key}
        recon = []
        if self._has_type("receivable") or self._has_type("payable"):
            for a in self._party_rows(self.txs, {}).values():
                checks = []
                # A ledger snapshot includes valid on-account/New Ref credits,
                # while bill-wise outstanding deliberately does not. If prior-
                # period references exist, opening balances are missing and a
                # full ledger reconciliation cannot be claimed.
                if self._has_type("receivable") and a.get("prior_period_settled_recv", ZERO) == ZERO:
                    allocated = self._invoice_balance_for_party(a["party_key"], "sales")
                    if allocated is not None:
                        credit = a.get("unalloc_recv", ZERO)
                        ledger_net = allocated - credit
                        checks.append(("receivable", a["rep_recv"] - ledger_net, a["rep_recv"] - allocated, credit))
                if self._has_type("payable") and a.get("prior_period_settled_pay", ZERO) == ZERO:
                    allocated = self._invoice_balance_for_party(a["party_key"], "purchase")
                    if allocated is not None:
                        credit = a.get("unalloc_pay", ZERO)
                        ledger_net = allocated - credit
                        checks.append(("payable", a["rep_pay"] - ledger_net, a["rep_pay"] - allocated, credit))
                for lbl, v, billwise_diff, credit in checks:
                    if abs(v) >= Decimal("0.01") or abs(billwise_diff) >= Decimal("0.01"):
                        recon.append({"party_id": a["party_id"], "party": a["party"], "type": lbl,
                                      "report_minus_invoice_allocated": money(billwise_diff),
                                      "on_account_and_new_ref_credit": money(credit),
                                      "report_minus_computed": money(v)})
        recon.sort(key=lambda r: -abs(r["report_minus_computed"]))
        return {
            "imported_records": self.rows_imported, "normalized_records": used,
            "skipped_records": len(self.skipped), "skipped_samples": self.skipped[:50],
            "matched_payments": self.alloc_matched,
            "overallocated_vouchers": self.alloc_overallocated_vouchers,
            "overallocated_amount": money(self.alloc_overallocated_amount),
            "unmatched_payments": self.alloc_unmatched_ref + self.alloc_no_ref,
            "unmatched_payments_bad_reference": self.alloc_unmatched_ref,
            "ambiguous_new_ref_allocations": getattr(self, "ambiguous_new_ref_allocations", 0),
            "duplicate_transactions_removed": self.dup_cross,
            "possible_duplicates_same_sheet_kept": self.dup_same,
            "ambiguous_party_names": self.ambiguous_parties, "ambiguous_product_names": self.ambiguous_products,
            "missing_invoice_references": missing_ref,
            "unallocated_payments": {"count": len(unalloc),
                                     "amount": money(sum((t.amount for t in unalloc), ZERO))},
            "unverified_stock_lineage_products": len(prod_both),
            "reconciliation_differences": recon[:100],
            "reconciliation_difference_count": len(recon),
            "sources": [{k: v for k, v in p.items() if k != "report_type_candidates"} | {"report_type_candidates": p["report_type_candidates"]} for p in self.profiles],
            "sources_needing_confirmation": [p["dataset_id"] for p in self.profiles if p["status"] != "ok"],
        }
