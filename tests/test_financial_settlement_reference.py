"""Regression tests for Tally bill-reference settlement reconciliation."""
import unittest
from services.financial_dashboard.engine import FinancialModel


def _source(dataset_id, workbook_id, file, sheet, rows):
    columns = list(rows[0].keys()) if rows else []
    return {
        "dataset_id": dataset_id,
        "workbook_id": workbook_id,
        "file": file,
        "sheet": sheet,
        "columns": columns,
        "rows": [(i + 2, row) for i, row in enumerate(rows)],
    }


def _fixture_model():
    sales = _source(1, "sales-workbook", "Sales_Purchase.xlsx", "Sales", [{
        "Date": "2026-04-01", "Voucher No.": "INV-001", "Voucher Type": "Sales",
        "Customer": "Acme Traders", "Bill Reference(s)": "INV-001_BRAND_A; INV-001_BRAND_B",
        "Item Name": "Product A", "Qty": 1, "SALES A/C": 100,
        "Voucher Gross Amount": 100, "Master ID": 10, "GUID": "invoice-guid-10",
    }])
    purchase = _source(6, "sales-workbook", "Sales_Purchase.xlsx", "Purchase", [{
        "Date": "2026-04-01", "Voucher No.": "PV-001", "Reference": "SUP-001",
        "Voucher Type": "Purchase", "Supplier": "Vendor One", "Bill Reference(s)": "SUP-001_VENDOR",
        "Item Name": "Product A", "Qty": 1, "PURCHASE A/C": 80,
        "Voucher Gross Amount": 80, "Master ID": 11, "GUID": "purchase-guid-11",
    }])
    receipts = _source(2, "receipt-workbook", "Receipt_Payment.xlsx", "Receipt", [
        {"Date": "2026-04-02", "Voucher No.": "R-001", "Voucher Type": "Receipt",
         "Party": "Acme Traders", "Amount": 60, "Master ID": 20, "GUID": "receipt-guid-20"},
        {"Date": "2026-04-03", "Voucher No.": "R-002", "Voucher Type": "Receipt",
         "Party": "Acme Traders", "Amount": 50, "Master ID": 21, "GUID": "receipt-guid-21"},
        {"Date": "2026-04-04", "Voucher No.": "R-003", "Voucher Type": "Receipt",
         "Party": "Acme Traders", "Amount": 5, "Master ID": 22, "GUID": "receipt-guid-22"},
    ])
    payments = _source(7, "receipt-workbook", "Receipt_Payment.xlsx", "Payment", [
        {"Date": "2026-04-02", "Voucher No.": "P-001", "Voucher Type": "Payment",
         "Party": "Vendor One", "Amount": 50, "Master ID": 30, "GUID": "payment-guid-30"},
        {"Date": "2026-04-03", "Voucher No.": "P-002", "Voucher Type": "Payment",
         "Party": "Vendor One", "Amount": 20, "Master ID": 31, "GUID": "payment-guid-31"},
        {"Date": "2026-04-04", "Voucher No.": "P-003", "Voucher Type": "Payment",
         "Party": "Vendor One", "Amount": 5, "Master ID": 32, "GUID": "payment-guid-32"},
    ])
    invoice_allocations = _source(3, "sales-workbook", "Sales_Purchase.xlsx", "Invoice Bill Allocations", [
        {"Date": "2026-04-01", "Voucher No.": "INV-001", "Voucher Type": "Sales",
         "Kind": "Sales", "Party": "Acme Traders", "Bill Reference": "INV-001_BRAND_A",
         "Bill Type": "New Ref", "Allocation Amount (Tally Signed)": -60,
         "Master ID": 10, "GUID": "invoice-guid-10", "Is Party Ledger": True},
        {"Date": "2026-04-01", "Voucher No.": "INV-001", "Voucher Type": "Sales",
         "Kind": "Sales", "Party": "Acme Traders", "Bill Reference": "INV-001_BRAND_B",
         "Bill Type": "New Ref", "Allocation Amount (Tally Signed)": -40,
         "Master ID": 10, "GUID": "invoice-guid-10", "Is Party Ledger": True},
        # An Agst Ref on the invoice voucher is not a New Ref alias.
        {"Date": "2026-04-01", "Voucher No.": "INV-001", "Voucher Type": "Sales",
         "Kind": "Sales", "Party": "Acme Traders", "Bill Reference": "OLD-INV",
         "Bill Type": "Agst Ref", "Allocation Amount (Tally Signed)": -1000,
         "Master ID": 10, "GUID": "invoice-guid-10", "Is Party Ledger": True},
        {"Date": "2026-04-01", "Voucher No.": "PV-001", "Voucher Type": "Purchase",
         "Kind": "Purchase", "Party": "Vendor One", "Bill Reference": "SUP-001_VENDOR",
         "Bill Type": "New Ref", "Allocation Amount (Tally Signed)": -80,
         "Master ID": 11, "GUID": "purchase-guid-11", "Is Party Ledger": True},
    ])
    trace_rows = [
        {"Settlement Date": "2026-04-02", "Settlement Voucher No.": "R-001",
         "Settlement Voucher Type": "Receipt", "Settlement Kind": "Receipt", "Party": "Acme Traders",
         "Bill Reference": "INV-001_BRAND_A", "Bill Type": "Agst Ref", "Tally Signed Allocation": 60,
         "Settlement Effect (normalized)": 60, "Master ID": 20, "GUID": "receipt-guid-20"},
        {"Settlement Date": "2026-04-03", "Settlement Voucher No.": "R-002",
         "Settlement Voucher Type": "Receipt", "Settlement Kind": "Receipt", "Party": "Acme Traders",
         "Bill Reference": "INV-001_BRAND_B", "Bill Type": "Agst Ref", "Tally Signed Allocation": 60,
         "Settlement Effect (normalized)": 60, "Master ID": 21, "GUID": "receipt-guid-21"},
        {"Settlement Date": "2026-04-03", "Settlement Voucher No.": "R-002",
         "Settlement Voucher Type": "Receipt", "Settlement Kind": "Receipt", "Party": "Acme Traders",
         "Bill Reference": "INV-001_BRAND_B", "Bill Type": "Agst Ref", "Tally Signed Allocation": -10,
         "Settlement Effect (normalized)": -10, "Master ID": 21, "GUID": "receipt-guid-21"},
        {"Settlement Date": "2026-04-04", "Settlement Voucher No.": "R-003",
         "Settlement Voucher Type": "Receipt", "Settlement Kind": "Receipt", "Party": "Acme Traders",
         "Bill Reference": "OLD-INV", "Bill Type": "Agst Ref", "Tally Signed Allocation": 5,
         "Settlement Effect (normalized)": 5, "Master ID": 22, "GUID": "receipt-guid-22"},
    ]
    trace_rows.extend([
        {"Settlement Date": "2026-04-02", "Settlement Voucher No.": "P-001",
         "Settlement Voucher Type": "Payment", "Settlement Kind": "Payment", "Party": "Vendor One",
         "Bill Reference": "SUP-001_VENDOR", "Bill Type": "Agst Ref", "Tally Signed Allocation": -50,
         "Settlement Effect (normalized)": 50, "Master ID": 30, "GUID": "payment-guid-30"},
        {"Settlement Date": "2026-04-03", "Settlement Voucher No.": "P-002",
         "Settlement Voucher Type": "Payment", "Settlement Kind": "Payment", "Party": "Vendor One",
         "Bill Reference": "SUP-001_VENDOR", "Bill Type": "Agst Ref", "Tally Signed Allocation": -30,
         "Settlement Effect (normalized)": 30, "Master ID": 31, "GUID": "payment-guid-31"},
        {"Settlement Date": "2026-04-03", "Settlement Voucher No.": "P-002",
         "Settlement Voucher Type": "Payment", "Settlement Kind": "Payment", "Party": "Vendor One",
         "Bill Reference": "SUP-001_VENDOR", "Bill Type": "Agst Ref", "Tally Signed Allocation": 10,
         "Settlement Effect (normalized)": -10, "Master ID": 31, "GUID": "payment-guid-31"},
        {"Settlement Date": "2026-04-04", "Settlement Voucher No.": "P-003",
         "Settlement Voucher Type": "Payment", "Settlement Kind": "Payment", "Party": "Vendor One",
         "Bill Reference": "OLD-SUP", "Bill Type": "Agst Ref", "Tally Signed Allocation": -5,
         "Settlement Effect (normalized)": 5, "Master ID": 32, "GUID": "payment-guid-32"},
    ])
    trace = _source(4, "sales-workbook", "Sales_Purchase.xlsx", "Settlement Allocation Trace", trace_rows)
    # Legacy sheet has no GUID; it must join through Master ID and dedupe with the trace.
    legacy_rows = [{
        "Date": row["Settlement Date"], "Voucher No.": row["Settlement Voucher No."],
        "Voucher Type": "Receipt", "Party": row["Party"], "Bill Name": row["Bill Reference"],
        "Bill Type": row["Bill Type"], "Allocation Amount": row["Tally Signed Allocation"],
        "Master ID": row["Master ID"],
    } for row in trace_rows]
    legacy = _source(5, "receipt-workbook", "Receipt_Payment.xlsx", "Bill Allocations", legacy_rows)
    return FinancialModel([sales, purchase, receipts, payments, invoice_allocations, trace, legacy])


class TestFinancialSettlementReference(unittest.TestCase):
    def test_sales_voucher_uses_voucher_no_but_settlement_uses_new_ref_aliases(self):
        model = _fixture_model()
        sales_profile = next(p for p in model.profiles if p["report_type"] == "sales")
        self.assertEqual(sales_profile["mapping"]["invoice"]["column"], "Voucher No.")
        party_id = next(t.party_id for t in model.txs if t.type == "sales")
        detail = model.invoice_detail(party_id, "sales", "INV-001")
        self.assertIsNotNone(detail)
        self.assertEqual(detail["paid"], 100)
        self.assertEqual(detail["outstanding"], 0)
        self.assertEqual(detail["excess_settlement"], 10)
        self.assertEqual(len(detail["settlements"]), 3)
        self.assertEqual(sum(x["settlement_amount"] for x in detail["settlements"]), 110)

    def test_old_agst_ref_is_not_misclassified_as_invoice_new_ref(self):
        model = _fixture_model()
        invoice = next(v for k, v in model.invoices.items() if k[0] == "sales")
        self.assertEqual(invoice["paid"], 100)
        receipt_rows = [t for t in model.txs if t.type == "receipt"]
        self.assertEqual(sum(t.alloc_matched_amount for t in receipt_rows), 110)
        self.assertEqual(sum(t.alloc_reference_not_in_invoice_amount for t in receipt_rows), 5)

    def test_customer_settled_total_is_capped_and_excess_is_credit(self):
        model = _fixture_model()
        result = model.compute({})
        self.assertEqual(result["kpis"]["total_customer_bill_settled"], 100)
        customer = next(p for p in result["customers"] if p["party"] == "Acme Traders")
        self.assertEqual(customer["settled_receipts"], 100)
        self.assertEqual(customer["customer_credit_advance"], 10)

    def test_supplier_payment_partial_settlement_and_reversal(self):
        model = _fixture_model()
        purchase_profile = next(p for p in model.profiles if p["report_type"] == "purchase")
        self.assertEqual(purchase_profile["mapping"]["invoice"]["column"], "Reference")
        purchase_tx = next(t for t in model.txs if t.type == "purchase")
        detail = model.invoice_detail(purchase_tx.party_id, "purchase", "SUP-001")
        self.assertIsNotNone(detail)
        self.assertEqual(detail["paid"], 70)
        self.assertEqual(detail["outstanding"], 10)
        self.assertEqual(sum(x["settlement_amount"] for x in detail["settlements"]), 70)
        result = model.compute({})
        supplier = next(p for p in result["suppliers"] if p["party"] == "Vendor One")
        self.assertEqual(supplier["settled_payments"], 70)
        self.assertEqual(supplier["prior_period_settled_payments"], 5)

    def test_trace_and_legacy_allocation_rows_are_not_double_counted(self):
        model = _fixture_model()
        receipt_rows = [t for t in model.txs if t.type == "receipt"]
        self.assertEqual(sum(t.alloc_matched_amount for t in receipt_rows), 110)
        self.assertEqual(model.alloc_overallocated_vouchers, 0)

    def test_supplier_brand_sales_use_new_ref_and_party_scoped_agst_ref(self):
        sales = _source(11, "sales-workbook", "Sales.xlsx", "Sales", [
            {"Date": "2026-04-01", "Voucher No.": "V-1", "Voucher Type": "Sales",
             "Customer": "Alpha Foods", "Item Name": "Product X", "Qty": 1,
             "SALES A/C": 1000, "Voucher Gross Amount": 1000, "Master ID": 101, "GUID": "sales-101"},
            {"Date": "2026-04-02", "Voucher No.": "V-2", "Voucher Type": "Sales",
             "Customer": "Beta Foods", "Item Name": "Product X", "Qty": 1,
             "SALES A/C": 500, "Voucher Gross Amount": 500, "Master ID": 102, "GUID": "sales-102"},
        ])
        purchase = _source(12, "sales-workbook", "Sales.xlsx", "Purchase", [
            {"Date": "2026-04-01", "Voucher No.": "P-1", "Voucher Type": "Purchase",
             "Supplier": "PANSARI INDUSTRIES", "Item Name": "Product X", "Qty": 10,
             "PURCHASE A/C": 800, "Voucher Gross Amount": 800, "Master ID": 103, "GUID": "purchase-103"},
            {"Date": "2026-04-02", "Voucher No.": "P-2", "Voucher Type": "Purchase",
             "Supplier": "PANSARI INDUSTRIES PVT LTD", "Item Name": "Product Y", "Qty": 5,
             "PURCHASE A/C": 200, "Voucher Gross Amount": 200, "Master ID": 104, "GUID": "purchase-104"},
            {"Date": "2026-04-03", "Voucher No.": "P-3", "Voucher Type": "Purchase",
             "Supplier": "Pansari Industries - MH", "Item Name": "Product Z", "Qty": 2,
             "PURCHASE A/C": 100, "Voucher Gross Amount": 100, "Master ID": 105, "GUID": "purchase-105"},
        ])
        allocations = _source(13, "sales-workbook", "Sales.xlsx", "Settlement Allocation Trace", [
            {"Date": "2026-04-01", "Voucher No.": "V-1", "Kind": "Sales", "Party": "Alpha Foods",
             "Bill Reference": "DUP_PANSARI", "Bill Type": "New Ref",
             "Tally Signed Allocation": -600, "Master ID": 101, "GUID": "sales-101", "Is Party Ledger": True},
            {"Date": "2026-04-01", "Voucher No.": "V-1", "Kind": "Sales", "Party": "Alpha Foods",
             "Bill Reference": "V-1_OTHER", "Bill Type": "New Ref",
             "Tally Signed Allocation": -400, "Master ID": 101, "GUID": "sales-101", "Is Party Ledger": True},
            {"Date": "2026-04-02", "Voucher No.": "V-2", "Kind": "Sales", "Party": "Beta Foods",
             "Bill Reference": "DUP_PANSARI", "Bill Type": "New Ref",
             "Tally Signed Allocation": -500, "Master ID": 102, "GUID": "sales-102", "Is Party Ledger": True},
            {"Date": "2026-04-01", "Voucher No.": "P-1", "Kind": "Purchase", "Party": "PANSARI INDUSTRIES",
             "Bill Reference": "P-1_PANSARI", "Bill Type": "New Ref",
             "Tally Signed Allocation": -800, "Master ID": 103, "GUID": "purchase-103", "Is Party Ledger": True},
            {"Date": "2026-04-02", "Voucher No.": "P-2", "Kind": "Purchase", "Party": "PANSARI INDUSTRIES PVT LTD",
             "Bill Reference": "P-2_PANSARI", "Bill Type": "New Ref",
             "Tally Signed Allocation": -200, "Master ID": 104, "GUID": "purchase-104", "Is Party Ledger": True},
        ])
        receipts = _source(14, "receipt-workbook", "Receipts.xlsx", "Receipt", [
            {"Date": "2026-04-03", "Voucher No.": "R-1", "Voucher Type": "Receipt",
             "Party": "Alpha Foods", "Amount": 200, "Master ID": 201, "GUID": "receipt-201"},
            {"Date": "2026-04-04", "Voucher No.": "R-2", "Voucher Type": "Receipt",
             "Party": "Beta Foods", "Amount": 100, "Master ID": 202, "GUID": "receipt-202"},
        ])
        trace = _source(15, "receipt-workbook", "Receipts.xlsx", "Settlement Allocation Trace", [
            {"Settlement Date": "2026-04-03", "Settlement Voucher No.": "R-1",
             "Settlement Kind": "Receipt", "Party": "Alpha Foods", "Bill Reference": "DUP_PANSARI",
             "Bill Type": "Agst Ref", "Tally Signed Allocation": 200, "Master ID": 201, "GUID": "receipt-201"},
            {"Settlement Date": "2026-04-04", "Settlement Voucher No.": "R-2",
             "Settlement Kind": "Receipt", "Party": "Beta Foods", "Bill Reference": "DUP_PANSARI",
             "Bill Type": "Agst Ref", "Tally Signed Allocation": 100, "Master ID": 202, "GUID": "receipt-202"},
        ])
        model = FinancialModel([sales, purchase, allocations, receipts, trace])
        supplier = next(t for t in model.txs if t.type == "purchase")
        result = model.supplier_sales_settlement(supplier.party_id, {})

        # Sales use supplier-tagged New Ref values (600 + 500), not voucher/item totals.
        self.assertEqual(result["total_sales"], 1100.0)
        # The same bill reference on two different customers remains party-scoped.
        self.assertEqual(result["settled"], 300.0)
        self.assertEqual(result["remaining"], 800.0)
        self.assertEqual({r["customer"]: r["settled"] for r in result["rows"]},
                         {"Alpha Foods": 200.0, "Beta Foods": 100.0})

        # Three Pansari ledger labels consolidate when there are no conflicting GSTINs.
        supplier_party_ids = {t.party_id for t in model.txs if t.type == "purchase"}
        self.assertEqual(len(supplier_party_ids), 1)

        # The third purchase voucher has no New Ref; it is not silently shown as a zero-due bill.
        p3 = model.invoice_detail(supplier.party_id, "purchase", "P-3")
        self.assertEqual(p3["status"], "unallocated_reference")
        self.assertIsNone(p3["outstanding"])
        self.assertFalse(p3["reference_allocated"])

    def test_duplicate_same_party_bill_reference_is_not_guessed(self):
        sales = _source(21, "sales-workbook", "Sales.xlsx", "Sales", [
            {"Date": "2026-04-01", "Voucher No.": "V-1", "Voucher Type": "Sales",
             "Customer": "Alpha Foods", "Item Name": "X", "Qty": 1,
             "SALES A/C": 1000, "Voucher Gross Amount": 1000, "Master ID": 301, "GUID": "s301"},
            {"Date": "2026-04-02", "Voucher No.": "V-2", "Voucher Type": "Sales",
             "Customer": "Alpha Foods", "Item Name": "X", "Qty": 1,
             "SALES A/C": 700, "Voucher Gross Amount": 700, "Master ID": 302, "GUID": "s302"},
        ])
        purchase = _source(22, "sales-workbook", "Sales.xlsx", "Purchase", [
            {"Date": "2026-04-01", "Voucher No.": "P-1", "Voucher Type": "Purchase",
             "Supplier": "Pansari Industries", "Item Name": "X", "Qty": 1,
             "PURCHASE A/C": 1, "Voucher Gross Amount": 1, "Master ID": 303, "GUID": "p303"},
        ])
        allocations = _source(23, "sales-workbook", "Sales.xlsx", "Settlement Allocation Trace", [
            {"Date": "2026-04-01", "Kind": "Sales", "Party": "Alpha Foods", "Bill Reference": "DUP_PANSARI",
             "Bill Type": "New Ref", "Tally Signed Allocation": -600, "Master ID": 301, "GUID": "s301", "Is Party Ledger": True},
            {"Date": "2026-04-02", "Kind": "Sales", "Party": "Alpha Foods", "Bill Reference": "DUP_PANSARI",
             "Bill Type": "New Ref", "Tally Signed Allocation": -700, "Master ID": 302, "GUID": "s302", "Is Party Ledger": True},
            {"Date": "2026-04-01", "Kind": "Purchase", "Party": "Pansari Industries", "Bill Reference": "P-1_PANSARI",
             "Bill Type": "New Ref", "Tally Signed Allocation": -1, "Master ID": 303, "GUID": "p303", "Is Party Ledger": True},
        ])
        receipts = _source(24, "receipt-workbook", "Receipts.xlsx", "Receipt", [
            {"Date": "2026-04-03", "Voucher No.": "R-1", "Voucher Type": "Receipt",
             "Party": "Alpha Foods", "Amount": 300, "Master ID": 401, "GUID": "r401"},
        ])
        trace = _source(25, "receipt-workbook", "Receipts.xlsx", "Settlement Allocation Trace", [
            {"Settlement Date": "2026-04-03", "Settlement Voucher No.": "R-1",
             "Settlement Kind": "Receipt", "Party": "Alpha Foods", "Bill Reference": "DUP_PANSARI",
             "Bill Type": "Agst Ref", "Tally Signed Allocation": 300, "Master ID": 401, "GUID": "r401"},
        ])
        model = FinancialModel([sales, purchase, allocations, receipts, trace])
        supplier = next(t for t in model.txs if t.type == "purchase")
        result = model.supplier_sales_settlement(supplier.party_id, {})
        self.assertEqual(result["total_sales"], 1300.0)
        self.assertEqual(result["settled"], 0.0)
        self.assertEqual(result["remaining"], 1300.0)
        self.assertGreater(result["diagnostics"]["ambiguous_references"], 0)

