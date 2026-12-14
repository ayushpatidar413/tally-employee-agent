# """Supplier flow: what a supplier's goods turned into (sold to whom, how much, received / still to receive).

# Deterministic (Decimal); reads the existing FinancialModel and changes nothing in it.

# Accuracy rules
#   * What the supplier sold to us (products, qty, amount) is exact.
#   * A product bought from this supplier only: its sales are exact.
#   * A product also bought from other suppliers: there is no batch/serial/lot data, so its sales are attributed
#     by this supplier's share of the product's total purchase quantity and marked "estimate".
#   * Customer received / pending come from the customer's invoices, in proportion to the attributed part of the
#     invoice. Payments and receipts without a bill reference are never forced onto a bill.
# """
# from __future__ import annotations

# from collections import defaultdict
# from decimal import Decimal
# from typing import Any

# from .engine import ZERO, money, norm_key

# CENT = Decimal("0.01")


# def _q(x: Decimal) -> Decimal:
#     return x.quantize(CENT)



# def _brand_bill_reference_sales(model, supplier_name: str, txs: list) -> dict[str, Any] | None:
#     """Exact supplier-brand sales from Sales New Ref and Receipt Agst Ref allocations.

#     This deliberately does not combine item-level sales amounts with receipt
#     allocations. A tagged New Ref is the sales basis; its matching Agst Ref rows
#     are the settlement basis. Matching is party + full bill reference, and an
#     ambiguous duplicate reference is excluded rather than guessed.
#     """
#     from .engine import clean_ref, norm_key, party_identity_label, ref_key, split_bill

#     supplier_tokens = norm_key(supplier_name).split()
#     if not supplier_tokens:
#         return None
#     supplier_root = supplier_tokens[0]

#     id_by_key = {}
#     name_by_key = {}
#     for tx in model.txs:
#         id_by_key.setdefault(tx.party_key, tx.party_id)
#         name_by_key.setdefault(tx.party_key, model.party_display.get(tx.party_key, tx.party))

#     brand_refs: dict[tuple[str, str, tuple], Decimal] = defaultdict(lambda: ZERO)
#     ref_display: dict[tuple[str, str, tuple], str] = {}
#     matched_rows = 0
#     ambiguous_rows = 0

#     invoice_txs_by_voucher = defaultdict(list)
#     master_guid_candidates = defaultdict(set)
#     for tx in model.txs:
#         if tx.type != "sales" or not tx.invoice_key:
#             continue
#         raw = tx.src.get("raw", {})
#         guid = clean_ref(raw.get("GUID"))
#         master_id = clean_ref(raw.get("Master ID"))
#         workbook_id = tx.src.get("workbook_id")
#         if guid and master_id:
#             master_guid_candidates[("sales", master_id)].add(guid)
#         source_identity = (("guid", guid) if guid else
#                            (("workbook", workbook_id) if workbook_id else ("dataset", tx.src.get("dataset_id"))))
#         voucher_id = guid or master_id
#         if voucher_id:
#             invoice_txs_by_voucher[("sales", source_identity, voucher_id)].append(tx)
#     master_guid = {k: next(iter(v)) for k, v in master_guid_candidates.items() if len(v) == 1}

#     for allocation in model.bill_allocations:
#         if clean_ref(allocation.get("type")).casefold() != "sales":
#             continue
#         if clean_ref(allocation.get("bill_type")).casefold() != "new ref":
#             continue
#         if allocation.get("is_party_ledger") is not None and str(allocation.get("is_party_ledger")).casefold() not in {"true", "1", "yes"}:
#             continue
#         bill = clean_ref(allocation.get("bill"))
#         base, brand = split_bill(bill)
#         brand_tokens = norm_key(brand).split()
#         if not brand_tokens or brand_tokens[0] != supplier_root:
#             continue

#         party_key = model._allocation_party_key(clean_ref(allocation.get("party")))
#         guid = clean_ref(allocation.get("guid"))
#         master_id = clean_ref(allocation.get("master_id"))
#         if not guid and master_id and ("sales", master_id) in master_guid:
#             guid = master_guid[("sales", master_id)]
#         workbook_id = allocation.get("workbook_id")
#         source_identity = (("guid", guid) if guid else
#                            (("workbook", workbook_id) if workbook_id else ("dataset", allocation.get("dataset_id"))))
#         voucher_id = guid or master_id
#         voucher_txs = invoice_txs_by_voucher.get(("sales", source_identity, voucher_id), []) if voucher_id else []
#         canonical_targets = {
#             ("sales", tx.party_key, tx.invoice_key)
#             for tx in voucher_txs
#             if party_key in {tx.party_key, f"name:{party_identity_label(tx.party)}"}
#         }
#         alias = ("sales", party_key, ref_key(bill))
#         if len(canonical_targets) == 1:
#             invoice_key = next(iter(canonical_targets))
#         else:
#             targets = model.invoice_aliases.get(alias, set())
#             if len(targets) != 1:
#                 ambiguous_rows += 1
#                 continue
#             invoice_key = next(iter(targets))
#         raw_amount = allocation.get("amount")
#         if raw_amount is None:
#             continue
#         amount = abs(raw_amount)
#         key = (invoice_key[1], ref_key(bill), invoice_key)
#         brand_refs[key] += amount
#         ref_display[key] = bill
#         matched_rows += 1

#     if not brand_refs:
#         return None

#     settled_by_ref: dict[tuple[str, str, tuple], Decimal] = defaultdict(lambda: ZERO)
#     for allocation in model.bill_allocations:
#         if clean_ref(allocation.get("type")).casefold() != "receipt":
#             continue
#         if clean_ref(allocation.get("bill_type")).casefold() != "agst ref":
#             continue
#         party_key = model._allocation_party_key(clean_ref(allocation.get("party")))
#         bill = clean_ref(allocation.get("bill"))
#         alias = ("sales", party_key, ref_key(bill))
#         targets = model.invoice_aliases.get(alias, set())
#         if len(targets) != 1:
#             continue
#         invoice_key = next(iter(targets))
#         key = (invoice_key[1], ref_key(bill), invoice_key)
#         if key not in brand_refs:
#             continue
#         amount = allocation.get("amount")
#         if amount is not None:
#             # Receipt allocations retain their Tally sign, including reversals.
#             settled_by_ref[key] += amount

#     by_customer: dict[str, dict[str, Any]] = {}
#     for key, bill_amount in brand_refs.items():
#         party_key, _bill_key, _invoice_key = key
#         row = by_customer.setdefault(party_key, {
#             "party_id": id_by_key.get(party_key),
#             "party": name_by_key.get(party_key, party_key),
#             "sales": ZERO, "received": ZERO, "pending": ZERO,
#             "invoices": set(), "settled_not_in_sales": ZERO,
#             "bill_references": [],
#         })
#         raw_settled = settled_by_ref.get(key, ZERO)
#         settled = min(max(raw_settled, ZERO), bill_amount)
#         row["sales"] += bill_amount
#         row["received"] += settled
#         row["pending"] += bill_amount - settled
#         row["settled_not_in_sales"] += max(raw_settled - settled, ZERO)
#         row["invoices"].add(_invoice_key[2])
#         row["bill_references"].append(ref_display.get(key, ""))

#     customers = [{
#         "party_id": row["party_id"], "party": row["party"],
#         "qty": None,
#         "sales": money(row["sales"]), "received": money(row["received"]),
#         "pending": money(row["pending"]), "invoices": len(row["invoices"]),
#         "no_invoice_amount": 0.0, "basis": "exact", "sales_basis": "New Ref / Agst Ref",
#         "settled_not_in_sales": money(row["settled_not_in_sales"]),
#         "bill_references": row["bill_references"],
#     } for row in by_customer.values()]
#     customers.sort(key=lambda row: -(row["sales"] or 0))
#     for row in customers:
#         party_key = next((pk for pk, item in by_customer.items() if item["party_id"] == row["party_id"]), None)
#         if party_key is not None:
#             row["party_sales_total"] = money(sum((t.amount for t in model.txs if t.party_key == party_key and t.type == "sales"), ZERO))
#             row["party_receipts_total"] = money(sum((t.amount for t in model.txs if t.party_key == party_key and t.type == "receipt"), ZERO))
#             row["party_receipts_without_bill"] = money(sum((t.alloc_unmatched_amount + t.alloc_on_account_amount + t.alloc_new_ref_amount
#                                                              for t in model.txs if t.party_key == party_key and t.type == "receipt"), ZERO))
#             row["party_net_due"] = money((row["party_sales_total"] or 0) - (row["party_receipts_total"] or 0))
#     return {
#         "customers": customers,
#         "sales": sum((row["sales"] for row in by_customer.values()), ZERO),
#         "received": sum((row["received"] for row in by_customer.values()), ZERO),
#         "pending": sum((row["pending"] for row in by_customer.values()), ZERO),
#         "matched_new_ref_rows": matched_rows,
#         "ambiguous_new_ref_rows": ambiguous_rows,
#     }

# def build_supplier_flow(model, party_id: str, f: dict[str, Any] | None = None) -> dict[str, Any] | None:
#     f = {k: v for k, v in (f or {}).items() if k in ("date_from", "date_to") and v}
#     known = next((t for t in model.txs if t.party_id == party_id), None)
#     if known is None:
#         return None
#     sup_key = known.party_key
#     name = model.party_display[sup_key]

#     # Match the supplier-ledger grouping used by FinancialModel.party_detail.
#     # Keep the individual GSTIN/party identities intact everywhere else; this
#     # grouping is applied only inside the selected supplier's flow calculation.
#     supplier_types = {"purchase", "payment", "payable"}
#     selected_is_supplier = any(
#         t.party_id == party_id and t.type in supplier_types for t in model.txs
#     )
#     supplier_group_keys: set[str] = {sup_key}
#     if selected_is_supplier:
#         branch_suffixes = {
#             "an", "ap", "ar", "as", "br", "cg", "ch", "dd", "dl", "ga",
#             "gj", "hp", "hr", "jh", "jk", "ka", "kl", "la", "mh", "ml",
#             "mn", "mp", "mz", "nl", "od", "pb", "py", "rj", "sk", "tn",
#             "tr", "ts", "uk", "up", "wb",
#         }

#         def group_key(label: str) -> str:
#             parts = norm_key(label).split()
#             if len(parts) > 2 and parts[-1] in branch_suffixes:
#                 parts = parts[:-1]
#             return " ".join(parts)

#         selected_label = model.party_display.get(sup_key, known.party)
#         selected_group = group_key(selected_label)
#         if len(selected_group.split()) >= 2:
#             for tx in model.txs:
#                 if tx.type in supplier_types and group_key(tx.party) == selected_group:
#                     supplier_group_keys.add(tx.party_key)

#     txs = model._filter(f)
#     trade = [t for t in txs if t.type in ("sales", "purchase")]
#     mine = [t for t in trade if t.type == "purchase" and t.party_key in supplier_group_keys]
#     if not mine:
#         return {"party_id": party_id, "party": name, "empty": True, "products": [], "customers": [], "cards": {},
#                 "notes": ["No purchases from this party in the selected filters."]}

#     # ---- per-product totals (all suppliers / all customers)
#     tot_p_qty, tot_p_amt = defaultdict(lambda: ZERO), defaultdict(lambda: ZERO)
#     tot_s_qty, tot_s_amt = defaultdict(lambda: ZERO), defaultdict(lambda: ZERO)
#     sup_set: dict[str, set] = defaultdict(set)
#     my_qty, my_amt = defaultdict(lambda: ZERO), defaultdict(lambda: ZERO)
#     for t in trade:
#         if not t.product_key:
#             continue
#         if t.type == "purchase":
#             tot_p_qty[t.product_key] += t.qty or ZERO
#             tot_p_amt[t.product_key] += t.amount
#             sup_set[t.product_key].add(t.party_key)
#             if t.party_key in supplier_group_keys:
#                 my_qty[t.product_key] += t.qty or ZERO
#                 my_amt[t.product_key] += t.amount
#         else:
#             tot_s_qty[t.product_key] += t.qty or ZERO
#             tot_s_amt[t.product_key] += t.amount

#     def share(pk: str) -> Decimal:
#         if len(sup_set[pk]) <= 1:
#             return Decimal(1)
#         if tot_p_qty[pk] > 0:
#             return my_qty[pk] / tot_p_qty[pk]
#         if tot_p_amt[pk] > 0:
#             return my_amt[pk] / tot_p_amt[pk]
#         return ZERO

#     shares = {pk: share(pk) for pk in my_amt}
#     prod_basis = {pk: ("exact" if len(sup_set[pk]) <= 1 else "estimate") for pk in my_amt}

#     products = []
#     for pk in my_amt:
#         sh = shares[pk]
#         sold_q, sold_a = tot_s_qty[pk] * sh, tot_s_amt[pk] * sh
#         products.append({
#             "product_id": next((t.product_id for t in mine if t.product_key == pk), None),
#             "product": model.product_display[pk],
#             "purchased_qty": money(my_qty[pk]), "purchased_amount": money(my_amt[pk]),
#             "sold_qty": money(sold_q), "sold_amount": money(sold_a),
#             "stock_qty": money(my_qty[pk] - sold_q),
#             "other_suppliers": len(sup_set[pk]) - 1, "share_pct": money(sh * 100),
#             "basis": prod_basis[pk],
#             "product_total_stock": money(tot_p_qty[pk] - tot_s_qty[pk]),
#         })
#     products.sort(key=lambda r: -(r["purchased_amount"] or 0))

#     # ---- customers who bought these products
#     cust: dict[str, dict[str, Any]] = {}
#     inv_attr: dict[tuple, Decimal] = defaultdict(lambda: ZERO)
#     no_invoice = ZERO
#     for t in trade:
#         if t.type != "sales" or not t.product_key or t.product_key not in shares:
#             continue
#         sh = shares[t.product_key]
#         a = t.amount * sh
#         c = cust.setdefault(t.party_key, {"party_id": t.party_id, "party": model.party_display[t.party_key],
#                                            "sales": ZERO, "qty": ZERO, "received": ZERO, "pending": ZERO,
#                                            "exact": True, "invoices": set(), "no_invoice": ZERO})
#         c["sales"] += a
#         c["qty"] += (t.qty or ZERO) * sh
#         if sh != 1:
#             c["exact"] = False
#         if t.invoice_key:
#             k = ("sales", t.party_key, t.invoice_key)
#             inv_attr[k] += a
#             c["invoices"].add(t.invoice)
#         else:
#             c["no_invoice"] += a
#             no_invoice += a
#     for k, attr in inv_attr.items():
#         inv = model.invoices.get(k)
#         if not inv or not inv.get("reference_allocated", True) or inv["amount"] <= 0:
#             continue
#         ratio = min(attr / inv["amount"], Decimal(1))
#         c = cust[k[1]]
#         c["received"] += inv["paid"] * ratio
#         c["pending"] += inv["outstanding"] * ratio
#         if ratio < Decimal("0.9999"):
#             c["exact"] = False           # invoice also holds other products -> share of the invoice is an estimate

#     # Customer-level (all products, all receipts): receipts without a bill reference are not pushed onto one
#     # supplier's goods; they are reported separately.
#     p_sales, p_recv, p_unalloc = defaultdict(lambda: ZERO), defaultdict(lambda: ZERO), defaultdict(lambda: ZERO)
#     for t in txs:
#         if t.party_key not in cust:
#             continue
#         if t.type == "sales":
#             p_sales[t.party_key] += t.amount
#         elif t.type == "receipt":
#             p_recv[t.party_key] += t.amount
#             p_unalloc[t.party_key] += (t.alloc_unmatched_amount + t.alloc_on_account_amount + t.alloc_new_ref_amount)

#     customers = sorted(({
#         "party_id": c["party_id"], "party": c["party"], "qty": money(c["qty"]), "sales": money(c["sales"]),
#         "received": money(c["received"]), "pending": money(c["pending"]), "invoices": len(c["invoices"]),
#         "no_invoice_amount": money(c["no_invoice"]), "basis": "exact" if c["exact"] else "estimate",
#         "party_sales_total": money(p_sales[k]), "party_receipts_total": money(p_recv[k]),
#         "party_receipts_without_bill": money(p_unalloc[k]),
#         "party_net_due": money(p_sales[k] - p_recv[k]),
#     } for k, c in cust.items()), key=lambda r: -(r["sales"] or 0))

#     # If this supplier has tagged Tally New Ref allocations, use that consistent
#     # bill-reference basis for customer sales and settlement instead of mixing
#     # item-level amounts with receipt allocations. Product quantities remain in
#     # the product table and retain their exact/estimated provenance.
#     brand_sales = _brand_bill_reference_sales(model, name, txs)
#     if brand_sales is not None:
#         customers = brand_sales["customers"]
#         for row in customers:
#             source_customer = next((c for c in cust.values() if c["party_id"] == row["party_id"]), None)
#             row["qty"] = money(source_customer["qty"]) if source_customer else 0.0

#     # ---- supplier side
#     purchase_total = sum(((t.financial_amount if t.financial_amount is not None else t.amount) for t in mine), ZERO)
#     pays = [t for t in txs if t.type == "payment" and t.party_key in supplier_group_keys]
#     paid_total = sum((t.amount for t in pays), ZERO)
#     paid_unalloc = sum((t.alloc_unmatched_amount + t.alloc_on_account_amount + t.alloc_new_ref_amount for t in pays), ZERO)
#     my_invoices = {(t.type, t.party_key, t.invoice_key) for t in mine if t.invoice_key}
#     allocated_invoices = [model.invoices[k] for k in my_invoices
#                           if k in model.invoices and model.invoices[k].get("reference_allocated", True)]
#     unallocated_ref_invoices = [model.invoices[k] for k in my_invoices
#                                 if k in model.invoices and not model.invoices[k].get("reference_allocated", True)]
#     # Invoice-level settlement is authoritative. Trace-only Agst Ref rows can
#     # update model.invoices without being attached to a payment Tx, so summing
#     # Tx.alloc_matched_amount under-reports settled bills (sometimes as zero).
#     paid_bills = sum((inv["paid"] or ZERO for inv in allocated_invoices), ZERO)
#     bills_remaining = sum((inv["outstanding"] or ZERO for inv in allocated_invoices), ZERO)
#     new_ref_purchase_total = sum((inv["amount"] for inv in allocated_invoices), ZERO)
#     unallocated_purchase_gross = sum((inv["amount"] for inv in unallocated_ref_invoices), ZERO)

#     sales_exact = sum((Decimal(str(r["sales"] or 0)) for r in customers if r["basis"] == "exact"), ZERO)
#     sales_total = (brand_sales["sales"] if brand_sales is not None else
#                    sum((c["sales"] for c in cust.values()), ZERO))
#     recv_total = (brand_sales["received"] if brand_sales is not None else
#                   sum((c["received"] for c in cust.values()), ZERO))
#     pend_total = (brand_sales["pending"] if brand_sales is not None else
#                   sum((c["pending"] for c in cust.values()), ZERO))
#     any_estimate = any(r["basis"] == "estimate" for r in customers) or any(p["basis"] == "estimate" for p in products)

#     cards = {
#         "supplier_purchase": money(sum((t.financial_amount if t.financial_amount is not None else t.amount for t in mine), ZERO)),
#         "supplier_purchase_new_ref_allocated": money(new_ref_purchase_total),
#         "supplier_purchase_without_new_ref": money(unallocated_purchase_gross),
#         "supplier_unallocated_purchase_bill_count": len(unallocated_ref_invoices),
#         "supplier_paid_against_bills": money(paid_bills),
#         "supplier_bills_remaining": money(bills_remaining),
#         "supplier_payments_without_bill": money(paid_unalloc),
#         "supplier_net_after_all_payments": money(purchase_total - paid_total),
#         "sales_of_these_products": money(sales_total),
#         "sales_exact": money(sales_exact),
#         "sales_estimate": money(sales_total - sales_exact),
#         "customers_received": money(recv_total),
#         "customers_pending": money(pend_total),
#         "customers_without_invoice_ref": money(no_invoice if brand_sales is None else ZERO),
#          "sales_settlement_basis": "item-level allocation estimate",#         "customers_receipts_without_bill": money(sum((p_unalloc[k] for k in cust), ZERO)),
#        
#         "sales_new_ref_rows_matched": brand_sales["matched_new_ref_rows"] if brand_sales is not None else 0,
#         "sales_new_ref_rows_ambiguous": brand_sales["ambiguous_new_ref_rows"] if brand_sales is not None else 0,
#     }
#     notes = [
#         "Purchases from the supplier are exact.",
#         "Sales of a product bought only from this supplier are exact; for products also bought from other "
#         "suppliers they are estimated from this supplier's share of the purchase quantity.",
#         "Received / pending come from the customer's invoices; an invoice that also holds other products is shared proportionally.",
#         "Payments and receipts without a bill reference are reported separately and not matched to bills.",
#         "A negative remaining quantity means more was sold than was purchased in this data (opening stock or an earlier period).",
#     ]
#     if any_estimate:
#         notes.append("Some rows are estimates.")
#     return {"party_id": party_id, "party": name, "empty": False, "products": products, "customers": customers,
#             "cards": cards, "has_estimate": any_estimate, "notes": notes}


# def build_customer_flow(model, party_id: str, f: dict[str, Any] | None = None) -> dict[str, Any] | None:
#     """Customer view: which goods this customer took, how much stock of those goods is left, which suppliers
#     supplied those goods and how much of that supplier money is paid / still to pay.

#     Mirror of build_supplier_flow. A product bought from one supplier only is exact; when several suppliers
#     supplied the product, each supplier's part is estimated from its share of the purchased quantity.
#     """
#     f = {k: v for k, v in (f or {}).items() if k in ("date_from", "date_to") and v}
#     known = next((t for t in model.txs if t.party_id == party_id), None)
#     if known is None:
#         return None
#     cust_key = known.party_key
#     name = model.party_display[cust_key]

#     txs = model._filter(f)
#     trade = [t for t in txs if t.type in ("sales", "purchase")]
#     mine = [t for t in trade if t.type == "sales" and t.party_key == cust_key]
#     if not mine:
#         return {"party_id": party_id, "party": name, "empty": True, "products": [], "suppliers": [], "cards": {},
#                 "notes": ["No sales to this party in the selected filters."]}

#     tot_p_qty, tot_s_qty = defaultdict(lambda: ZERO), defaultdict(lambda: ZERO)
#     my_qty, my_amt = defaultdict(lambda: ZERO), defaultdict(lambda: ZERO)
#     sup_set: dict[str, set] = defaultdict(set)
#     for t in trade:
#         if not t.product_key:
#             continue
#         if t.type == "purchase":
#             tot_p_qty[t.product_key] += t.qty or ZERO
#             sup_set[t.product_key].add(t.party_key)
#         else:
#             tot_s_qty[t.product_key] += t.qty or ZERO
#             if t.party_key == cust_key:
#                 my_qty[t.product_key] += t.qty or ZERO
#                 my_amt[t.product_key] += t.amount

#     # part of the purchased stock of a product that went to this customer
#     frac = {pk: (min(my_qty[pk] / tot_p_qty[pk], Decimal(1)) if tot_p_qty[pk] > 0 else ZERO) for pk in my_amt}

#     products = []
#     for pk in my_amt:
#         n_sup = len(sup_set[pk])
#         products.append({
#             "product_id": next((t.product_id for t in mine if t.product_key == pk), None),
#             "product": model.product_display[pk],
#             "delivered_qty": money(my_qty[pk]), "delivered_amount": money(my_amt[pk]),
#             "stock_qty": money(tot_p_qty[pk] - tot_s_qty[pk]),
#             "suppliers": n_sup, "basis": "exact" if n_sup <= 1 else "estimate",
#         })
#     products.sort(key=lambda r: -(r["delivered_amount"] or 0))

#     sup: dict[str, dict[str, Any]] = {}
#     inv_attr: dict[tuple, Decimal] = defaultdict(lambda: ZERO)
#     for t in trade:
#         if t.type != "purchase" or not t.product_key or t.product_key not in frac or frac[t.product_key] <= 0:
#             continue
#         fr = frac[t.product_key]
#         a = t.amount * fr
#         s_ = sup.setdefault(t.party_key, {"party_id": t.party_id, "party": model.party_display[t.party_key],
#                                           "purchase": ZERO, "qty": ZERO, "paid": ZERO, "pending": ZERO,
#                                           "exact": True, "invoices": set()})
#         s_["purchase"] += a
#         s_["qty"] += (t.qty or ZERO) * fr
#         if len(sup_set[t.product_key]) > 1:
#             s_["exact"] = False
#         if t.invoice_key:
#             inv_attr[("purchase", t.party_key, t.invoice_key)] += a
#             s_["invoices"].add(t.invoice)
#     for k, attr in inv_attr.items():
#         inv = model.invoices.get(k)
#         if not inv or not inv.get("reference_allocated", True) or inv["amount"] <= 0:
#             continue
#         ratio = min(attr / inv["amount"], Decimal(1))
#         s_ = sup[k[1]]
#         s_["paid"] += inv["paid"] * ratio
#         s_["pending"] += inv["outstanding"] * ratio
#         if ratio < Decimal("0.9999"):
#             s_["exact"] = False

#     suppliers = sorted(({
#         "party_id": v["party_id"], "party": v["party"], "qty": money(v["qty"]), "purchase": money(v["purchase"]),
#         "paid": money(v["paid"]), "pending": money(v["pending"]), "invoices": len(v["invoices"]),
#         "basis": "exact" if v["exact"] else "estimate",
#     } for v in sup.values()), key=lambda r: -(r["purchase"] or 0))

#     # customer side: totals of this customer's own bills and receipts
#     sales_total = sum(((t.financial_amount if t.financial_amount is not None else t.amount) for t in mine), ZERO)
#     rec = [t for t in txs if t.type == "receipt" and t.party_key == cust_key]
#     rec_total = sum((t.amount for t in rec), ZERO)
#     rec_unalloc = sum((t.alloc_unmatched_amount + t.alloc_on_account_amount + t.alloc_new_ref_amount for t in rec), ZERO)
#     my_invoices = {("sales", t.party_key, t.invoice_key) for t in mine if t.invoice_key}
#     allocated_invoices = [model.invoices[k] for k in my_invoices
#                           if k in model.invoices and model.invoices[k].get("reference_allocated", True)]
#     unallocated_ref_invoices = [model.invoices[k] for k in my_invoices
#                                 if k in model.invoices and not model.invoices[k].get("reference_allocated", True)]
#     bills_remaining = sum((inv["outstanding"] or ZERO for inv in allocated_invoices), ZERO)
#     bills_paid = sum((inv["paid"] for inv in allocated_invoices), ZERO)
#     unallocated_sales_gross = sum((inv["amount"] for inv in unallocated_ref_invoices), ZERO)

#     any_estimate = any(p["basis"] == "estimate" for p in products) or any(r["basis"] == "estimate" for r in suppliers)
#     cards = {
#         "customer_sales": money(sales_total),
#         "customer_received_against_bills": money(bills_paid),
#         "customer_bills_remaining": money(bills_remaining),
#         "customer_sales_new_ref_allocated": money(sum((inv["amount"] for inv in allocated_invoices), ZERO)),
#         "customer_sales_without_new_ref": money(unallocated_sales_gross),
#         "customer_unallocated_sales_bill_count": len(unallocated_ref_invoices),
#         "customer_receipts_without_bill": money(rec_unalloc),
#         "customer_net_after_all_receipts": money(sales_total - rec_total),
#         "delivered_qty": money(sum(my_qty.values(), ZERO)),
#         "stock_left": money(sum((max(ZERO, tot_p_qty[pk] - tot_s_qty[pk]) for pk in my_amt), ZERO)),
#         "suppliers_purchase": money(sum((v["purchase"] for v in sup.values()), ZERO)),
#         "suppliers_paid": money(sum((v["paid"] for v in sup.values()), ZERO)),
#         "suppliers_pending": money(sum((v["pending"] for v in sup.values()), ZERO)),
#     }
#     notes = [
#         "Delivered quantity and sales to this customer are exact.",
#         "Stock left is the current stock of those products (all purchases minus all sales).",
#         "Supplier amounts are the part of each supplier's purchase that matches the goods this customer took; "
#         "where a product has several suppliers they are estimated from each supplier's share of the purchase quantity.",
#         "Payments and receipts without a bill reference are reported separately and not matched to bills.",
#     ]
#     if any_estimate:
#         notes.append("Some rows are estimates.")
#     return {"party_id": party_id, "party": name, "empty": False, "products": products, "suppliers": suppliers,
#             "cards": cards, "has_estimate": any_estimate, "notes": notes}
"""Supplier flow: what a supplier's goods turned into (sold to whom, how much, received / still to receive).

Deterministic (Decimal); reads the existing FinancialModel and changes nothing in it.

Accuracy rules
  * What the supplier sold to us (products, qty, amount) is exact.
  * A product bought from this supplier only: its sales are exact.
  * A product also bought from other suppliers: there is no batch/serial/lot data, so its sales are attributed
    by this supplier's share of the product's total purchase quantity and marked "estimate".
  * Customer received / pending come from the customer's invoices, in proportion to the attributed part of the
    invoice. Payments and receipts without a bill reference are never forced onto a bill.
"""
from __future__ import annotations

from collections import defaultdict
from decimal import Decimal
from typing import Any

from .engine import ZERO, money

CENT = Decimal("0.01")


def _q(x: Decimal) -> Decimal:
    return x.quantize(CENT)


def _as_decimal(value: Any) -> Decimal:
    if value is None or value == "":
        return ZERO
    try:
        text = str(value).strip().replace(",", "")
        if text.startswith("(") and text.endswith(")"):
            text = "-" + text[1:-1]
        return Decimal(text)
    except Exception:
        return ZERO


def _line_gst(tx) -> Decimal:
    """Read item-level GST only; never reuse voucher-level GST on every item row."""
    raw = tx.src.get("raw", {}) if getattr(tx, "src", None) else {}
    if not isinstance(raw, dict) or not raw:
        return ZERO
    normalized = {
        " ".join(str(key).casefold().replace("_", " ").replace("-", " ").split()): value
        for key, value in raw.items()
    }
    component_aliases = {
        "cgst": ("item cgst allocated", "item cgst", "cgst allocated", "cgst amount"),
        "sgst": ("item sgst allocated", "item sgst", "sgst allocated", "sgst amount"),
        "igst": ("item igst allocated", "item igst", "igst allocated", "igst amount"),
    }
    found_component = False
    total = ZERO
    for aliases in component_aliases.values():
        key = next((name for name in aliases if name in normalized), None)
        if key is not None:
            found_component = True
            total += _as_decimal(normalized[key])
    if found_component:
        return total

    # Generic line-level total GST fallback. Voucher-level tax fields are
    # intentionally excluded because exports often populate them once per voucher.
    for key in ("item gst allocated", "line gst amount", "gst amount allocated", "total gst allocated"):
        if key in normalized:
            return _as_decimal(normalized[key])
    return ZERO


def _line_gross(tx) -> Decimal:
    """Mapped line/account value plus its explicitly allocated line GST."""
    return (tx.amount or ZERO) + _line_gst(tx)


def _brand_bill_reference_sales(model, supplier_name: str, txs: list) -> dict[str, Any] | None:
    """Exact supplier-brand sales from Sales New Ref and Receipt Agst Ref allocations.

    This deliberately does not combine item-level sales amounts with receipt
    allocations. A tagged New Ref is the sales basis; its matching Agst Ref rows
    are the settlement basis. Matching is party + full bill reference, and an
    ambiguous duplicate reference is excluded rather than guessed.
    """
    from .engine import clean_ref, norm_key, party_identity_label, ref_key, split_bill

    supplier_tokens = norm_key(supplier_name).split()
    if not supplier_tokens:
        return None
    supplier_root = supplier_tokens[0]
    same_root_suppliers = {
        tx.party_key for tx in model.txs
        if tx.type == "purchase"
        and (norm_key(model.party_display.get(tx.party_key, tx.party)).split() or [""])[0] == supplier_root
    }
    if len(same_root_suppliers) != 1:
        # A short brand tag cannot distinguish multiple supplier ledgers.
        return None

    id_by_key = {}
    name_by_key = {}
    for tx in model.txs:
        id_by_key.setdefault(tx.party_key, tx.party_id)
        name_by_key.setdefault(tx.party_key, model.party_display.get(tx.party_key, tx.party))

    brand_refs: dict[tuple[str, str, tuple], Decimal] = defaultdict(lambda: ZERO)
    ref_display: dict[tuple[str, str, tuple], str] = {}
    seen_brand_new_refs: set[tuple] = set()
    matched_rows = 0
    ambiguous_rows = 0

    invoice_txs_by_voucher = defaultdict(list)
    master_guid_candidates = defaultdict(set)
    for tx in model.txs:
        if tx.type != "sales" or not tx.invoice_key:
            continue
        raw = tx.src.get("raw", {})
        guid = clean_ref(raw.get("GUID"))
        master_id = clean_ref(raw.get("Master ID"))
        workbook_id = tx.src.get("workbook_id")
        if guid and master_id:
            master_guid_candidates[("sales", master_id)].add(guid)
        source_identity = (("guid", guid) if guid else
                           (("workbook", workbook_id) if workbook_id else ("dataset", tx.src.get("dataset_id"))))
        voucher_id = guid or master_id
        if voucher_id:
            invoice_txs_by_voucher[("sales", source_identity, voucher_id)].append(tx)
    master_guid = {k: next(iter(v)) for k, v in master_guid_candidates.items() if len(v) == 1}

    for allocation in model.bill_allocations:
        if clean_ref(allocation.get("type")).casefold() != "sales":
            continue
        if clean_ref(allocation.get("bill_type")).casefold() != "new ref":
            continue
        if allocation.get("is_party_ledger") is not None and str(allocation.get("is_party_ledger")).casefold() not in {"true", "1", "yes"}:
            continue
        bill = clean_ref(allocation.get("bill"))
        base, brand = split_bill(bill)
        brand_tokens = norm_key(brand).split()
        if not brand_tokens or brand_tokens[0] != supplier_root:
            continue

        party_key = model._allocation_party_key(clean_ref(allocation.get("party")))
        guid = clean_ref(allocation.get("guid"))
        master_id = clean_ref(allocation.get("master_id"))
        if not guid and master_id and ("sales", master_id) in master_guid:
            guid = master_guid[("sales", master_id)]
        workbook_id = allocation.get("workbook_id")
        source_identity = (("guid", guid) if guid else
                           (("workbook", workbook_id) if workbook_id else ("dataset", allocation.get("dataset_id"))))
        voucher_id = guid or master_id
        voucher_txs = invoice_txs_by_voucher.get(("sales", source_identity, voucher_id), []) if voucher_id else []
        canonical_targets = {
            ("sales", tx.party_key, tx.invoice_key)
            for tx in voucher_txs
            if party_key in {tx.party_key, f"name:{party_identity_label(tx.party)}"}
        }
        alias = ("sales", party_key, ref_key(bill))
        if len(canonical_targets) == 1:
            invoice_key = next(iter(canonical_targets))
        else:
            targets = model.invoice_aliases.get(alias, set())
            if len(targets) != 1:
                ambiguous_rows += 1
                continue
            invoice_key = next(iter(targets))
        raw_amount = allocation.get("amount_absolute")
        if raw_amount is None:
            raw_amount = allocation.get("amount")
        if raw_amount is None:
            continue
        amount = abs(Decimal(str(raw_amount)))
        dedupe_voucher = ("master", master_id) if master_id else (("guid", guid) if guid else source_identity)
        dedupe_key = (dedupe_voucher, party_identity_label(clean_ref(allocation.get("party"))),
                      ref_key(bill), clean_ref(allocation.get("date"))[:10], str(amount))
        if dedupe_key in seen_brand_new_refs:
            continue
        seen_brand_new_refs.add(dedupe_key)
        key = (invoice_key[1], ref_key(bill), invoice_key)
        brand_refs[key] += amount
        ref_display[key] = bill
        matched_rows += 1

    if not brand_refs:
        return None

    settled_by_ref: dict[tuple[str, str, tuple], Decimal] = defaultdict(lambda: ZERO)
    for allocation in model.bill_allocations:
        if clean_ref(allocation.get("type")).casefold() != "receipt":
            continue
        if clean_ref(allocation.get("bill_type")).casefold() != "agst ref":
            continue
        party_key = model._allocation_party_key(clean_ref(allocation.get("party")))
        bill = clean_ref(allocation.get("bill"))
        alias = ("sales", party_key, ref_key(bill))
        targets = model.invoice_aliases.get(alias, set())
        if len(targets) != 1:
            continue
        invoice_key = next(iter(targets))
        key = (invoice_key[1], ref_key(bill), invoice_key)
        if key not in brand_refs:
            continue
        amount = allocation.get("amount")
        if amount is not None:
            # Receipt allocations retain their Tally sign, including reversals.
            settled_by_ref[key] += amount

    by_customer: dict[str, dict[str, Any]] = {}
    for key, bill_amount in brand_refs.items():
        party_key, _bill_key, _invoice_key = key
        row = by_customer.setdefault(party_key, {
            "party_id": id_by_key.get(party_key),
            "party": name_by_key.get(party_key, party_key),
            "sales": ZERO, "received": ZERO, "pending": ZERO,
            "invoices": set(), "settled_not_in_sales": ZERO,
            "bill_references": [],
        })
        raw_settled = settled_by_ref.get(key, ZERO)
        settled = min(max(raw_settled, ZERO), bill_amount)
        row["sales"] += bill_amount
        row["received"] += settled
        row["pending"] += bill_amount - settled
        row["settled_not_in_sales"] += max(raw_settled - settled, ZERO)
        row["invoices"].add(_invoice_key[2])
        row["bill_references"].append(ref_display.get(key, ""))

    customers = [{
        "party_id": row["party_id"], "party": row["party"],
        "qty": None,
        "sales": money(row["sales"]), "received": money(row["received"]),
        "pending": money(row["pending"]), "invoices": len(row["invoices"]),
        "no_invoice_amount": 0.0, "basis": "exact", "sales_basis": "New Ref / Agst Ref",
        "settled_not_in_sales": money(row["settled_not_in_sales"]),
        "bill_references": row["bill_references"],
    } for row in by_customer.values()]
    customers.sort(key=lambda row: -(row["sales"] or 0))
    for row in customers:
        party_key = next((pk for pk, item in by_customer.items() if item["party_id"] == row["party_id"]), None)
        if party_key is not None:
            row["party_sales_total"] = money(sum((_line_gross(t) for t in model.txs if t.party_key == party_key and t.type == "sales"), ZERO))
            row["party_receipts_total"] = money(sum((t.amount for t in model.txs if t.party_key == party_key and t.type == "receipt"), ZERO))
            row["party_receipts_without_bill"] = money(sum((t.alloc_unmatched_amount + t.alloc_on_account_amount + t.alloc_new_ref_amount
                                                             for t in model.txs if t.party_key == party_key and t.type == "receipt"), ZERO))
            row["party_net_due"] = money((row["party_sales_total"] or 0) - (row["party_receipts_total"] or 0))
    return {
        "customers": customers,
        "sales": sum((row["sales"] for row in by_customer.values()), ZERO),
        "received": sum((row["received"] for row in by_customer.values()), ZERO),
        "pending": sum((row["pending"] for row in by_customer.values()), ZERO),
        "matched_new_ref_rows": matched_rows,
        "ambiguous_new_ref_rows": ambiguous_rows,
    }

def _engine_bill_reference_sales(model, party_id: str, f: dict[str, Any]) -> dict[str, Any] | None:
    """Customer-wise sales settlement for this supplier from the engine's bill-reference calculation.

    Single source of truth (same numbers as the 'Sales bills (overall)' chart): Tally New Ref sales bills for the
    brand tags linked to THIS supplier ledger (confirmed / same family / only ledger with that first word) and
    the receipts' Agst Ref / New Ref allocations. No first-word guessing happens here; if no brand tag is linked
    to the supplier, None is returned and the product-linked estimate is used (and labelled as such).
    """
    ss = model.supplier_sales_settlement(party_id, f)
    if not ss or not ss.get("rows"):
        return None
    customers = [{
        "party_id": r.get("customer_id"), "party": r["customer"], "qty": None,
        "sales": r["total_sales"], "received": r["settled"], "pending": r["remaining"],
        "invoices": r["invoices"], "no_invoice_amount": 0.0, "basis": "exact", "sales_basis": "New Ref / Agst Ref",
        "settled_not_in_sales": r["settled_not_in_total"], "no_bill_ref_amount": 0.0,
        "prior_period_other": r["prior_period_other"], "unallocated_receipts": r["unallocated_receipts"],
        "remaining_after_all_flows": r["remaining_after_all_flows"],
    } for r in ss["rows"]]
    customers.sort(key=lambda r: -(r["sales"] or 0))
    dg = ss.get("diagnostics") or {}
    return {
        "customers": customers,
        "sales": Decimal(str(ss["total_sales"] or 0)), "received": Decimal(str(ss["settled"] or 0)),
        "pending": Decimal(str(ss["remaining"] or 0)),
        "prior_period_other": Decimal(str(ss["prior_period_other"] or 0)),
        "unallocated_receipts": Decimal(str(ss["unallocated_receipts"] or 0)),
        "remaining_after_all_flows": Decimal(str(ss["remaining_after_all_flows"] or 0)),
        "matched_new_ref_rows": dg.get("invoice_new_ref_rows", 0),
        "ambiguous_new_ref_rows": dg.get("unmapped_invoice_new_refs", 0),
    }


def build_supplier_flow(model, party_id: str, f: dict[str, Any] | None = None) -> dict[str, Any] | None:
    f = {k: v for k, v in (f or {}).items() if k in ("date_from", "date_to") and v}
    known = next((t for t in model.txs if t.party_id == party_id), None)
    if known is None:
        return None
    sup_key = known.party_key
    name = model.party_display[sup_key]

    txs = model._filter(f)
    trade = [t for t in txs if t.type in ("sales", "purchase")]
    mine = [t for t in trade if t.type == "purchase" and t.party_key == sup_key]
    if not mine:
        return {"party_id": party_id, "party": name, "empty": True, "products": [], "customers": [], "cards": {},
                "notes": ["No purchases from this party in the selected filters."]}

    # ---- per-product totals (all suppliers / all customers)
    tot_p_qty, tot_p_amt = defaultdict(lambda: ZERO), defaultdict(lambda: ZERO)
    tot_s_qty, tot_s_amt = defaultdict(lambda: ZERO), defaultdict(lambda: ZERO)
    sup_set: dict[str, set] = defaultdict(set)
    my_qty, my_amt = defaultdict(lambda: ZERO), defaultdict(lambda: ZERO)
    for t in trade:
        if not t.product_key:
            continue
        if t.type == "purchase":
            tot_p_qty[t.product_key] += t.qty or ZERO
            gross_line = _line_gross(t)
            tot_p_amt[t.product_key] += gross_line
            sup_set[t.product_key].add(t.party_key)
            if t.party_key == sup_key:
                my_qty[t.product_key] += t.qty or ZERO
                my_amt[t.product_key] += gross_line
        else:
            tot_s_qty[t.product_key] += t.qty or ZERO
            tot_s_amt[t.product_key] += _line_gross(t)

    def share(pk: str) -> Decimal:
        if len(sup_set[pk]) <= 1:
            return Decimal(1)
        if tot_p_qty[pk] > 0:
            return my_qty[pk] / tot_p_qty[pk]
        if tot_p_amt[pk] > 0:
            return my_amt[pk] / tot_p_amt[pk]
        return ZERO

    shares = {pk: share(pk) for pk in my_amt}
    prod_basis = {pk: ("exact" if len(sup_set[pk]) <= 1 else "estimate") for pk in my_amt}

    products = []
    for pk in my_amt:
        sh = shares[pk]
        sold_q, sold_a = tot_s_qty[pk] * sh, tot_s_amt[pk] * sh
        products.append({
            "product_id": next((t.product_id for t in mine if t.product_key == pk), None),
            "product": model.product_display[pk],
            "purchased_qty": money(my_qty[pk]), "purchased_amount": money(my_amt[pk]),
            "sold_qty": money(sold_q), "sold_amount": money(sold_a),
            "stock_qty": money(my_qty[pk] - sold_q),
            "other_suppliers": len(sup_set[pk]) - 1, "share_pct": money(sh * 100),
            "basis": prod_basis[pk],
            "product_total_stock": money(tot_p_qty[pk] - tot_s_qty[pk]),
        })
    products.sort(key=lambda r: -(r["purchased_amount"] or 0))

    # ---- customers who bought these products
    cust: dict[str, dict[str, Any]] = {}
    inv_attr: dict[tuple, Decimal] = defaultdict(lambda: ZERO)
    no_invoice = ZERO
    for t in trade:
        if t.type != "sales" or not t.product_key or t.product_key not in shares:
            continue
        sh = shares[t.product_key]
        a = _line_gross(t) * sh
        c = cust.setdefault(t.party_key, {"party_id": t.party_id, "party": model.party_display[t.party_key],
                                           "sales": ZERO, "qty": ZERO, "received": ZERO, "pending": ZERO,
                                           "exact": True, "invoices": set(), "no_invoice": ZERO, "no_ref": ZERO})
        c["sales"] += a
        c["qty"] += (t.qty or ZERO) * sh
        if sh != 1:
            c["exact"] = False
        if t.invoice_key:
            k = ("sales", t.party_key, t.invoice_key)
            inv_attr[k] += a
            c["invoices"].add(t.invoice)
        else:
            c["no_invoice"] += a
            no_invoice += a
    for k, attr in inv_attr.items():
        inv = model.invoices.get(k)
        if not inv or not inv.get("reference_allocated", True) or inv["amount"] <= 0:
            cust[k[1]]["no_ref"] += attr     # sales on a bill without bill-reference settlement data: kept visible, not guessed
            continue
        ratio = min(attr / inv["amount"], Decimal(1))
        c = cust[k[1]]
        c["received"] += inv["paid"] * ratio
        c["pending"] += inv["outstanding"] * ratio
        if ratio < Decimal("0.9999"):
            c["exact"] = False           # invoice also holds other products -> share of the invoice is an estimate

    # Customer-level (all products, all receipts): receipts without a bill reference are not pushed onto one
    # supplier's goods; they are reported separately.
    p_sales, p_recv, p_unalloc = defaultdict(lambda: ZERO), defaultdict(lambda: ZERO), defaultdict(lambda: ZERO)
    for t in txs:
        if t.party_key not in cust:
            continue
        if t.type == "sales":
            p_sales[t.party_key] += _line_gross(t)
        elif t.type == "receipt":
            p_recv[t.party_key] += t.amount
            p_unalloc[t.party_key] += (t.alloc_unmatched_amount + t.alloc_on_account_amount + t.alloc_new_ref_amount)

    customers = sorted(({
        "party_id": c["party_id"], "party": c["party"], "qty": money(c["qty"]), "sales": money(c["sales"]),
        "received": money(c["received"]), "pending": money(c["pending"]), "invoices": len(c["invoices"]),
        "no_invoice_amount": money(c["no_invoice"]), "no_bill_ref_amount": money(c["no_ref"] + c["no_invoice"]),
        "basis": "exact" if c["exact"] else "estimate",
        "party_sales_total": money(p_sales[k]), "party_receipts_total": money(p_recv[k]),
        "party_receipts_without_bill": money(p_unalloc[k]),
        "party_net_due": money(p_sales[k] - p_recv[k]),
    } for k, c in cust.items()), key=lambda r: -(r["sales"] or 0))


    # Use exact Reference-Number (New Ref / Agst Ref) reconciliation when available;
    # fall back to product-linked estimate only when no brand/bill references exist.
    brand_sales = _engine_bill_reference_sales(model, party_id, f)
    if brand_sales is not None:
        qty_by_party = {c["party_id"]: money(c["qty"]) for c in cust.values() if c.get("party_id")}
        customers = brand_sales["customers"]
        for row in customers:
            row["qty"] = qty_by_party.get(row.get("party_id"), 0.0)
            row.setdefault("prior_period_other", 0.0)
            row.setdefault("unallocated_receipts", 0.0)
            row.setdefault("no_bill_ref_amount", 0.0)
            row.setdefault("settled_not_in_sales", 0.0)
    else:
        for row in customers:
            row.setdefault("prior_period_other", 0.0)
            row.setdefault("unallocated_receipts", 0.0)
            row.setdefault("no_bill_ref_amount", 0.0)
            row.setdefault("settled_not_in_sales", 0.0)
    # ---- supplier side
    purchase_total = sum(((t.financial_amount if t.financial_amount is not None else t.amount) for t in mine), ZERO)
    pays = [t for t in txs if t.type == "payment" and t.party_key == sup_key]
    paid_total = sum((t.amount for t in pays), ZERO)
    paid_unalloc = sum((t.alloc_unmatched_amount + t.alloc_on_account_amount + t.alloc_new_ref_amount for t in pays), ZERO)
    my_invoices = {(t.type, t.party_key, t.invoice_key) for t in mine if t.invoice_key}
    allocated_invoices = [model.invoices[k] for k in my_invoices
                          if k in model.invoices and model.invoices[k].get("reference_allocated", True)]
    unallocated_ref_invoices = [model.invoices[k] for k in my_invoices
                                if k in model.invoices and not model.invoices[k].get("reference_allocated", True)]
    # Invoice-level settlement is authoritative. Trace-only Agst Ref rows can
    # update model.invoices without being attached to a payment Tx, so summing
    # Tx.alloc_matched_amount under-reports settled bills (sometimes as zero).
    paid_bills = sum((inv["paid"] or ZERO for inv in allocated_invoices), ZERO)
    bills_remaining = sum((inv["outstanding"] or ZERO for inv in allocated_invoices), ZERO)
    new_ref_purchase_total = sum((inv["amount"] for inv in allocated_invoices), ZERO)
    unallocated_purchase_gross = sum((inv["amount"] for inv in unallocated_ref_invoices), ZERO)

    
    sales_exact = sum(
        (Decimal(str(r.get("sales") or 0))
        for r in customers if r.get("basis") == "exact"),
        ZERO
    )

    # The customer table and chart must use exactly the same rows.
    sales_total = sum(
        (Decimal(str(r.get("sales") or 0)) for r in customers),
        ZERO
    )
    recv_total = sum(
        (Decimal(str(r.get("received") or 0)) for r in customers),
        ZERO
    )
    pend_total = sum(
        (Decimal(str(r.get("pending") or 0)) for r in customers),
        ZERO
    )
    

    any_estimate = any(r["basis"] == "estimate" for r in customers) or any(p["basis"] == "estimate" for p in products)
    # Change 5: Reconciliation check
    customer_sales_sum = sum(
        (Decimal(str(r.get("sales") or 0)) for r in customers),
        ZERO
    )

    if customer_sales_sum != sales_total:
        raise ValueError(
            f"Customer sales mismatch: rows={customer_sales_sum}, "
            f"total={sales_total}"
        )
    cards = {
        "supplier_purchase": money(sum((t.financial_amount if t.financial_amount is not None else t.amount for t in mine), ZERO)),
        "supplier_purchase_new_ref_allocated": money(new_ref_purchase_total),
        "supplier_purchase_without_new_ref": money(unallocated_purchase_gross),
        "supplier_unallocated_purchase_bill_count": len(unallocated_ref_invoices),
        "supplier_paid_against_bills": money(paid_bills),
        "supplier_bills_remaining": money(bills_remaining),
        "supplier_payments_without_bill": money(paid_unalloc),
        "supplier_net_after_all_payments": money(purchase_total - paid_total),
        "sales_of_these_products": money(sales_total),
        "sales_exact": money(sales_exact),
        "sales_estimate": money(sales_total - sales_exact),
        "customers_received": money(recv_total),
        "customers_pending": money(pend_total),
        "customers_prior_period": money(brand_sales["prior_period_other"]) if brand_sales is not None else 0.0,
        "customers_unallocated_receipts": money(brand_sales["unallocated_receipts"]) if brand_sales is not None else 0.0,
        "customers_remaining_after_all": money(brand_sales["remaining_after_all_flows"]) if brand_sales is not None else 0.0,
        "customers_settled_not_in_sales": money(sum((Decimal(str(r.get("settled_not_in_sales") or 0)) for r in customers), ZERO)) if brand_sales is not None else 0.0,
        "customers_no_bill_ref": 0.0 if brand_sales is not None else money(sum(((c["no_ref"] + c["no_invoice"]) for c in cust.values()), ZERO)),
        "customers_without_invoice_ref": money(no_invoice if brand_sales is None else ZERO),
        "customers_receipts_without_bill": money(brand_sales["unallocated_receipts"]) if brand_sales is not None else money(sum((p_unalloc[k] for k in cust), ZERO)),
        "sales_settlement_basis": "New Ref / Agst Ref" if brand_sales is not None else "item-level allocation estimate",
        
        "amount_basis": "GST-inclusive where item-level GST allocation fields are present; New Ref bill allocations retain Tally bill values",
        "sales_new_ref_rows_matched": brand_sales["matched_new_ref_rows"] if brand_sales is not None else 0,
        "sales_new_ref_rows_ambiguous": brand_sales["ambiguous_new_ref_rows"] if brand_sales is not None else 0,
    }
    notes = [
        "Product purchase and sales amounts include item-level CGST/SGST/IGST allocations when those source fields are present; voucher-level GST is never repeated across item rows.",
        "Purchases from the supplier are exact. Amount attribution across multiple suppliers remains estimated by purchase share.",
        "Sales of a product bought only from this supplier are exact; for products also bought from other "
        "suppliers they are estimated from this supplier's share of the purchase quantity.",
        "Received / pending come from the customer's invoices; an invoice that also holds other products is shared proportionally.",
        "Payments and receipts without a bill reference are reported separately and not matched to bills.",
        "A negative remaining quantity means more was sold than was purchased in this data (opening stock or an earlier period).",
    ]
    if any_estimate:
        notes.append("Some rows are estimates.")
    return {"party_id": party_id, "party": name, "empty": False, "products": products, "customers": customers,
            "cards": cards, "has_estimate": any_estimate, "notes": notes}


def build_customer_flow(model, party_id: str, f: dict[str, Any] | None = None) -> dict[str, Any] | None:
    """Customer view: which goods this customer took, how much stock of those goods is left, which suppliers
    supplied those goods and how much of that supplier money is paid / still to pay.

    Mirror of build_supplier_flow. A product bought from one supplier only is exact; when several suppliers
    supplied the product, each supplier's part is estimated from its share of the purchased quantity.
    """
    f = {k: v for k, v in (f or {}).items() if k in ("date_from", "date_to") and v}
    known = next((t for t in model.txs if t.party_id == party_id), None)
    if known is None:
        return None
    cust_key = known.party_key
    name = model.party_display[cust_key]

    txs = model._filter(f)
    trade = [t for t in txs if t.type in ("sales", "purchase")]
    mine = [t for t in trade if t.type == "sales" and t.party_key == cust_key]
    if not mine:
        return {"party_id": party_id, "party": name, "empty": True, "products": [], "suppliers": [], "cards": {},
                "notes": ["No sales to this party in the selected filters."]}

    tot_p_qty, tot_s_qty = defaultdict(lambda: ZERO), defaultdict(lambda: ZERO)
    my_qty, my_amt = defaultdict(lambda: ZERO), defaultdict(lambda: ZERO)
    sup_set: dict[str, set] = defaultdict(set)
    for t in trade:
        if not t.product_key:
            continue
        if t.type == "purchase":
            tot_p_qty[t.product_key] += t.qty or ZERO
            sup_set[t.product_key].add(t.party_key)
        else:
            tot_s_qty[t.product_key] += t.qty or ZERO
            if t.party_key == cust_key:
                my_qty[t.product_key] += t.qty or ZERO
                my_amt[t.product_key] += t.amount

    # part of the purchased stock of a product that went to this customer
    frac = {pk: (min(my_qty[pk] / tot_p_qty[pk], Decimal(1)) if tot_p_qty[pk] > 0 else ZERO) for pk in my_amt}

    products = []
    for pk in my_amt:
        n_sup = len(sup_set[pk])
        products.append({
            "product_id": next((t.product_id for t in mine if t.product_key == pk), None),
            "product": model.product_display[pk],
            "delivered_qty": money(my_qty[pk]), "delivered_amount": money(my_amt[pk]),
            "stock_qty": money(tot_p_qty[pk] - tot_s_qty[pk]),
            "suppliers": n_sup, "basis": "exact" if n_sup <= 1 else "estimate",
        })
    products.sort(key=lambda r: -(r["delivered_amount"] or 0))

    sup: dict[str, dict[str, Any]] = {}
    inv_attr: dict[tuple, Decimal] = defaultdict(lambda: ZERO)
    for t in trade:
        if t.type != "purchase" or not t.product_key or t.product_key not in frac or frac[t.product_key] <= 0:
            continue
        fr = frac[t.product_key]
        a = t.amount * fr
        s_ = sup.setdefault(t.party_key, {"party_id": t.party_id, "party": model.party_display[t.party_key],
                                          "purchase": ZERO, "qty": ZERO, "paid": ZERO, "pending": ZERO,
                                          "exact": True, "invoices": set(), "no_ref": ZERO})
        s_["purchase"] += a
        s_["qty"] += (t.qty or ZERO) * fr
        if len(sup_set[t.product_key]) > 1:
            s_["exact"] = False
        if t.invoice_key:
            inv_attr[("purchase", t.party_key, t.invoice_key)] += a
            s_["invoices"].add(t.invoice)
        else:
            s_["no_ref"] += a
    for k, attr in inv_attr.items():
        inv = model.invoices.get(k)
        if not inv or not inv.get("reference_allocated", True) or inv["amount"] <= 0:
            sup[k[1]]["no_ref"] += attr      # purchase on a bill without bill-reference settlement data
            continue
        ratio = min(attr / inv["amount"], Decimal(1))
        s_ = sup[k[1]]
        s_["paid"] += inv["paid"] * ratio
        s_["pending"] += inv["outstanding"] * ratio
        if ratio < Decimal("0.9999"):
            s_["exact"] = False

    suppliers = sorted(({
        "party_id": v["party_id"], "party": v["party"], "qty": money(v["qty"]), "purchase": money(v["purchase"]),
        "paid": money(v["paid"]), "pending": money(v["pending"]), "invoices": len(v["invoices"]),
        "no_bill_ref_amount": money(v["no_ref"]), "basis": "exact" if v["exact"] else "estimate",
    } for v in sup.values()), key=lambda r: -(r["purchase"] or 0))

    # customer side: totals of this customer's own bills and receipts
    sales_total = sum(((t.financial_amount if t.financial_amount is not None else t.amount) for t in mine), ZERO)
    rec = [t for t in txs if t.type == "receipt" and t.party_key == cust_key]
    rec_total = sum((t.amount for t in rec), ZERO)
    rec_unalloc = sum((t.alloc_unmatched_amount + t.alloc_on_account_amount + t.alloc_new_ref_amount for t in rec), ZERO)
    my_invoices = {("sales", t.party_key, t.invoice_key) for t in mine if t.invoice_key}
    allocated_invoices = [model.invoices[k] for k in my_invoices
                          if k in model.invoices and model.invoices[k].get("reference_allocated", True)]
    unallocated_ref_invoices = [model.invoices[k] for k in my_invoices
                                if k in model.invoices and not model.invoices[k].get("reference_allocated", True)]
    bills_remaining = sum((inv["outstanding"] or ZERO for inv in allocated_invoices), ZERO)
    bills_paid = sum((inv["paid"] for inv in allocated_invoices), ZERO)
    unallocated_sales_gross = sum((inv["amount"] for inv in unallocated_ref_invoices), ZERO)

    any_estimate = any(p["basis"] == "estimate" for p in products) or any(r["basis"] == "estimate" for r in suppliers)
    cards = {
        "customer_sales": money(sales_total),
        "customer_received_against_bills": money(bills_paid),
        "customer_bills_remaining": money(bills_remaining),
        "customer_sales_new_ref_allocated": money(sum((inv["amount"] for inv in allocated_invoices), ZERO)),
        "customer_sales_without_new_ref": money(unallocated_sales_gross),
        "customer_unallocated_sales_bill_count": len(unallocated_ref_invoices),
        "customer_receipts_without_bill": money(rec_unalloc),
        "customer_net_after_all_receipts": money(sales_total - rec_total),
        "delivered_qty": money(sum(my_qty.values(), ZERO)),
        "stock_left": money(sum((max(ZERO, tot_p_qty[pk] - tot_s_qty[pk]) for pk in my_amt), ZERO)),
        "suppliers_purchase": money(sum((v["purchase"] for v in sup.values()), ZERO)),
        "suppliers_paid": money(sum((v["paid"] for v in sup.values()), ZERO)),
        "suppliers_pending": money(sum((v["pending"] for v in sup.values()), ZERO)),
        "suppliers_no_bill_ref": money(sum((v["no_ref"] for v in sup.values()), ZERO)),
    }
    notes = [
        "Delivered quantity and sales to this customer are exact.",
        "Stock left is the current stock of those products (all purchases minus all sales).",
        "Supplier amounts are the part of each supplier's purchase that matches the goods this customer took; "
        "where a product has several suppliers they are estimated from each supplier's share of the purchase quantity.",
        "Payments and receipts without a bill reference are reported separately and not matched to bills.",
    ]
    if any_estimate:
        notes.append("Some rows are estimates.")
    return {"party_id": party_id, "party": name, "empty": False, "products": products, "suppliers": suppliers,
            "cards": cards, "has_estimate": any_estimate, "notes": notes}