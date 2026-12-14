import unittest

from services.financial_dashboard.engine import FinancialModel


def make_source(dataset_id, filename, sheet, rows, workbook_id="regression-workbook"):
    return {
        "dataset_id": dataset_id,
        "workbook_id": workbook_id,
        "file": filename,
        "sheet": sheet,
        "columns": list(rows[0].keys()),
        "rows": [(index + 2, row) for index, row in enumerate(rows)],
    }


class FinancialPartyRegressionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        purchase_rows = [
            {"Supplier": "ACME MAIN", "Amount": 600, "Date": "2026-04-01", "Invoice No": "INV-100", "GSTIN/UIN": "27AAAAA1111A1Z1", "Master ID": "100", "GUID": "G100"},
            {"Supplier": "ACME MAIN", "Amount": 400, "Date": "2026-04-01", "Invoice No": "INV-100", "GSTIN/UIN": "27AAAAA1111A1Z1", "Master ID": "100", "GUID": "G100"},
            {"Supplier": "ACME MH", "Amount": 500, "Date": "2026-04-02", "Invoice No": "INV-101", "GSTIN/UIN": "27AAAAA1111A1Z1", "Master ID": "101", "GUID": "G101"},
            {"Supplier": "ACME MH", "Amount": 300, "Date": "2026-04-03", "Invoice No": "INV-102", "GSTIN/UIN": "27BBBBB2222B1Z2", "Master ID": "102", "GUID": "G102"},
            {"Supplier": "ACME PVT LTD", "Amount": 200, "Date": "2026-04-04", "Invoice No": "INV-103", "GSTIN/UIN": "27CCCCC3333C1Z3", "Master ID": "103", "GUID": "G103"},
            {"Supplier": "ACME MAIN", "Amount": 150, "Date": "2026-04-05", "Invoice No": "INV-999", "GSTIN/UIN": "27AAAAA1111A1Z1", "Master ID": "104", "GUID": "G104"},
        ]
        payment_rows = [
            {"Supplier": "ACME MH", "Amount": 500, "Date": "2026-04-15", "Master ID": "200", "GUID": "G200"},
            {"Supplier": "ACME MH", "Amount": 50, "Date": "2026-04-16", "Master ID": "201", "GUID": "G201"},
            {"Supplier": "ACME MAIN", "Amount": 25, "Date": "2026-04-17", "Master ID": "202", "GUID": "G202"},
        ]
        allocation_rows = [
            {"Settlement Kind": "Purchase", "Party": "ACME MAIN", "Bill Reference": "ALT-100", "Bill Type": "New Ref", "Allocation Amount (Tally Signed)": -1000, "Allocation Amount (Absolute)": 1000, "Master ID": "100", "GUID": "G100", "Is Party Ledger": True, "Settlement Date": "2026-04-01"},
            # Same trace row repeated: it must not multiply the bill amount.
            {"Settlement Kind": "Purchase", "Party": "ACME MAIN", "Bill Reference": "ALT-100", "Bill Type": "New Ref", "Allocation Amount (Tally Signed)": -1000, "Allocation Amount (Absolute)": 1000, "Master ID": "100", "GUID": "G100", "Is Party Ledger": True, "Settlement Date": "2026-04-01"},
            {"Settlement Kind": "Payment", "Party": "ACME MH", "Bill Reference": "INV-101", "Bill Type": "Agst Ref", "Allocation Amount (Tally Signed)": -500, "Allocation Amount (Absolute)": 500, "Master ID": "200", "GUID": "G200", "Is Party Ledger": True, "Settlement Date": "2026-04-15"},
            # Suffix-only "999" must not match the full invoice ref INV-999.
            {"Settlement Kind": "Payment", "Party": "ACME MAIN", "Bill Reference": "999", "Bill Type": "Agst Ref", "Allocation Amount (Tally Signed)": -25, "Allocation Amount (Absolute)": 25, "Master ID": "202", "GUID": "G202", "Is Party Ledger": True, "Settlement Date": "2026-04-17"},
        ]
        sales_rows = [
            {"Customer": "Beta Stores Pvt Ltd", "Amount": 700, "Date": "2026-04-01", "Invoice No": "BETA-1"}
        ]
        receipt_rows = [
            {"Customer": "Beta Stores", "Amount": 200, "Date": "2026-04-10", "Master ID": "R1"}
        ]
        sources = [
            make_source(1, "purchase.xlsx", "Purchase Register", purchase_rows),
            make_source(2, "payment.xlsx", "Payment Register", payment_rows),
            make_source(3, "audit.xlsx", "Settlement Allocation Trace", allocation_rows),
            make_source(4, "sales.xlsx", "Sales Register", sales_rows),
            make_source(5, "receipt.xlsx", "Receipt Register", receipt_rows),
        ]
        overrides = {
            1: {"report_type": "purchase", "roles": {"party": "Supplier", "amount": "Amount", "date": "Date", "invoice": "Invoice No"}},
            2: {"report_type": "payment", "roles": {"party": "Supplier", "amount": "Amount", "date": "Date"}},
            4: {"report_type": "sales", "roles": {"party": "Customer", "amount": "Amount", "date": "Date", "invoice": "Invoice No"}},
            5: {"report_type": "receipt", "roles": {"party": "Customer", "amount": "Amount", "date": "Date"}},
        }
        cls.model = FinancialModel(sources, overrides)
        cls.invoice_rows = {row["invoice"]: row for row in cls.model._invoice_rows(cls.model.txs)}

    def test_same_gstin_different_ledger_names_stay_separate(self):
        purchase_keys = {tx.party: tx.party_key for tx in self.model.txs if tx.type == "purchase"}
        self.assertNotEqual(purchase_keys["ACME MAIN"], purchase_keys["ACME MH"])
        self.assertNotEqual(purchase_keys["ACME MH"], purchase_keys["ACME PVT LTD"])

    def test_unique_bill_reference_can_resolve_name_only_payment(self):
        invoice = self.invoice_rows["INV-101"]
        self.assertTrue(invoice["reference_allocated"])
        self.assertEqual(invoice["paid"], 500.0)
        party = next(p for p in self.model.list_parties({}) if p["party"].startswith("ACME MH [GSTIN 27AAAAA"))
        self.assertEqual(party["paid"], 500.0)
        self.assertEqual(party["settled_payments"], 500.0)

    def test_new_ref_is_counted_once_and_missing_refs_are_unknown(self):
        invoice = self.invoice_rows["INV-100"]
        self.assertEqual(invoice["amount"], 1000.0)
        self.assertTrue(invoice["reference_allocated"])
        self.assertFalse(self.invoice_rows["INV-102"]["reference_allocated"])
        self.assertIsNone(self.invoice_rows["INV-102"]["outstanding"])

    def test_suffix_only_reference_is_not_a_bill_match(self):
        invoice = self.invoice_rows["INV-999"]
        self.assertFalse(invoice["reference_allocated"])
        self.assertEqual(invoice["paid"], 0.0)
        self.assertIsNone(invoice["outstanding"])

    def test_legacy_legal_suffix_alias_without_gstin_conflict_is_preserved(self):
        beta = [p for p in self.model.list_parties({}) if p["party"].casefold().startswith("beta stores")]
        self.assertEqual(len(beta), 1)
        self.assertEqual(beta[0]["sales"], 700.0)
        self.assertEqual(beta[0]["received"], 200.0)
        self.assertEqual(beta[0]["receivable"], 700.0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
