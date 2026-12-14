"""End-to-end test: real Excel files -> existing upload service -> SQLite -> financial model.

Run from the project root:  python -m unittest tests.test_financial_dashboard -v
Uses a throw-away working directory so the real database/ is never touched.
"""
import os
import shutil
import sys
import tempfile
import unittest
from decimal import Decimal
from pathlib import Path

import openpyxl

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


def make_wb(path, sheets):
    wb = openpyxl.Workbook()
    wb.remove(wb.active)
    for name, rows in sheets.items():
        ws = wb.create_sheet(name)
        for r in rows:
            ws.append(r)
    wb.save(path)


class FinancialDashboardE2E(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp())
        cls.old_cwd = os.getcwd()
        os.chdir(cls.tmp)
        from services.dynamic_upload_service import process_uploaded_file
        up = cls.tmp / "uploads"; up.mkdir()
        files = {
            "Sales_Report.xlsx": {"Sales": [
                ["Bill Date", "Customer Name", "Bill No", "Item", "Qty", "Net Amount"],
                ["2026-04-05", "Acme Traders", "S-001", "Watch", 10, 10000],
                ["2026-04-05", "Acme Traders", "S-001", "Belt", 5, 2500],
                ["2026-05-10", "Beta Stores Pvt Ltd", "S-002", "Watch", 4, 4400],
                ["2026-05-20", "Gamma Co", "S-003", "Watch", 6, 6600],
                ["Total", None, None, None, 25, 23500]]},
            "Purchase_Payment_Book.xlsx": {
                "Purchase": [["Date", "Supplier", "Invoice No", "Product", "Quantity", "Total Amount"],
                             ["2026-03-20", "Zed Supplies", "P-100", "Watch", 30, 21000],
                             ["2026-04-15", "Yak Imports", "P-200", "Watch", 10, 8000],
                             ["2026-04-15", "Yak Imports", "P-200", "Belt", 20, 3000]],
                "Payments": [["Payment Date", "Supplier Name", "Against Bill", "Amount"],
                             ["2026-04-01", "Zed Supplies", "P-100", 10000],
                             ["2026-05-01", "Zed Supplies", None, 5000],
                             ["2026-05-05", "Yak Imports", "P-200", 11000]]},
            "Receipts.xlsx": {"Sheet1": [["Receipt Date", "Customer", "Invoice Ref", "Amount Received"],
                                         ["2026-04-20", "Acme Traders", "S-001", 12500],
                                         ["2026-05-25", "Beta Stores", "S-002", 2000],
                                         ["2026-06-01", "Gamma Co.", None, 1000]]},
            "Receivable Report.xlsx": {"Debtors": [["Party Name", "Pending Amount"],
                                                   ["Acme Traders", 0], ["Beta Stores Pvt Ltd", 2400], ["Gamma Co", 5500]]},
            "Payable.xlsx": {"Creditors": [["Supplier", "Outstanding"], ["Zed Supplies", 6000], ["Yak Imports", 0]]},
            "Book1.xlsx": {"Sheet1": [["Name", "Value", "Total"], ["Mystery Ltd", 100, 118]]},
        }
        cls.results = {}
        for fn, sheets in files.items():
            p = up / fn
            make_wb(p, sheets)
            cls.results[fn] = process_uploaded_file(file_path=str(p), original_filename=fn, stored_filename=fn)
        cls.sd = staticmethod(process_uploaded_file)
        cls.up = up
        from services.financial_dashboard import service
        cls.svc = service
        cls.m = service.get_model(force=True)

    @classmethod
    def tearDownClass(cls):
        os.chdir(cls.old_cwd)
        shutil.rmtree(cls.tmp, ignore_errors=True)

    # -- helpers
    def pid(self, name):
        return next(p["party_id"] for p in self.m.list_parties({}) if p["party"].startswith(name))

    def test_01_existing_upload_pipeline_still_works(self):
        for fn, r in self.results.items():
            self.assertTrue(r.get("success"), (fn, r))

    def test_02_multi_file_multi_sheet_discovery_and_types(self):
        types = {(p["file"], p["sheet"]): p["report_type"] for p in self.m.profiles}
        self.assertEqual(types[("Purchase_Payment_Book.xlsx", "Purchase")], "purchase")
        self.assertEqual(types[("Purchase_Payment_Book.xlsx", "Payments")], "payment")
        self.assertEqual(types[("Sales_Report.xlsx", "Sales")], "sales")
        self.assertEqual(types[("Receipts.xlsx", "Sheet1")], "receipt")
        self.assertEqual(types[("Receivable Report.xlsx", "Debtors")], "receivable")
        self.assertEqual(types[("Payable.xlsx", "Creditors")], "payable")

    def test_03_ambiguous_sheet_is_excluded_not_guessed(self):
        mystery = next(p for p in self.m.profiles if p["file"] == "Book1.xlsx")
        self.assertEqual(mystery["status"], "needs_confirmation")
        self.assertNotIn("Mystery Ltd", {p["party"] for p in self.m.list_parties({})})

    def test_04_totals_reconcile_with_source(self):
        k = self.m.compute({})["kpis"]
        self.assertEqual(k["total_sales"], 23500.0)       # 10000+2500+4400+6600 (Total row skipped)
        self.assertEqual(k["total_purchase"], 32000.0)
        self.assertEqual(k["total_receipts"], 15500.0)
        self.assertEqual(k["total_payments"], 26000.0)

    def test_05_receivable_payable_from_reports_and_net(self):
        k = self.m.compute({})["kpis"]
        self.assertEqual((k["total_receivable"], k["total_payable"]), (7900.0, 6000.0))
        self.assertEqual(k["total_outstanding"], 13900.0)
        self.assertEqual(k["net_position"], 1900.0)
        self.assertEqual(k["receivable_basis"], "report")

    def test_06_party_variants_merge_and_ambiguity_not_automatic(self):
        names = [p["party"] for p in self.m.list_parties({})]
        self.assertEqual(len([n for n in names if n.startswith("Beta")]), 1)   # "Beta Stores" == "Beta Stores Pvt Ltd"
        self.assertEqual(len([n for n in names if n.startswith("Gamma")]), 1)  # "Gamma Co." == "Gamma Co"
        from services.financial_dashboard.engine import FinancialModel
        pairs = FinancialModel._near_pairs(["beta stores", "beta store", "zed"], {"beta stores": "Beta Stores", "beta store": "Beta Store", "zed": "Zed"})
        self.assertEqual(len(pairs), 1)

    def test_07_allocation_and_invoice_status(self):
        acme = self.m.party_detail(self.pid("Acme"), {})
        st = {i["invoice"]: i["status"] for i in acme["tables"]["invoices"]}
        self.assertEqual(st, {"S-001": "paid"})
        beta = self.m.party_detail(self.pid("Beta"), {})
        self.assertEqual(beta["tables"]["invoices"][0]["status"], "partial")
        self.assertEqual(beta["tables"]["invoices"][0]["outstanding"], 2400.0)
        gamma = self.m.party_detail(self.pid("Gamma"), {})
        self.assertEqual(gamma["tables"]["invoices"][0]["status"], "pending")
        self.assertEqual(gamma["kpis"]["unallocated_receipts"], 1000.0)   # not forced onto S-003
        zed = self.m.party_detail(self.pid("Zed"), {})
        self.assertEqual(zed["tables"]["invoices"][0]["status"], "partial")
        self.assertEqual(zed["kpis"]["unallocated_payments"], 5000.0)

    def test_08_party_drilldown_returns_only_its_transactions(self):
        yak = self.m.party_detail(self.pid("Yak"), {})
        self.assertEqual(len(yak["tables"]["purchases"]), 2)
        self.assertEqual(yak["tables"]["sales"], [])
        self.assertEqual(yak["category"], "supplier")
        self.assertNotIn("total_sales", yak["kpis"])        # only applicable metrics shown
        self.assertEqual(yak["kpis"]["total_purchase"], 11000.0)

    def test_09_product_drilldown_and_unverified_lineage(self):
        watch = next(p for p in self.m.list_products({}) if p["product"] == "Watch")
        d = self.m.product_detail(watch["product_id"], {})
        k = d["kpis"]
        self.assertEqual((k["purchase_qty"], k["sales_qty"], k["remaining_stock"]), (40.0, 20.0, 20.0))
        self.assertEqual((k["purchase_amount"], k["sales_amount"]), (29000.0, 21000.0))
        self.assertEqual((k["total_suppliers"], k["total_customers"]), (2, 3))
        self.assertIsNone(k["total_profit"])
        self.assertEqual(d["journey"]["lineage_status"], "unverified")

    def test_10_date_filter_updates_kpis_and_charts_consistently(self):
        f = {"date_from": "2026-04-01", "date_to": "2026-04-30"}
        r = self.m.compute(f)
        k = r["kpis"]
        self.assertEqual((k["total_sales"], k["total_purchase"], k["total_receipts"], k["total_payments"]),
                         (12500.0, 11000.0, 12500.0, 10000.0))
        self.assertEqual(k["receivable_basis"], "unavailable")
        self.assertIsNone(k["total_receivable"])
        self.assertIsNone(k["total_payable"])  # A date slice is not a current outstanding snapshot.
        m = r["charts"]["monthly"]
        self.assertEqual([x["month"] for x in m], ["2026-04"])
        self.assertEqual(sum(x["sales"] for x in m), k["total_sales"])      # chart == KPI
        self.assertEqual(sum(p["sales"] for p in r["parties"]), k["total_sales"])  # table == KPI

    def test_10b_invoice_allocated_balances_ignore_unallocated_settlements(self):
        from services.financial_dashboard.engine import FinancialModel
        sources = [x for x in self.m.sources if "receivable" not in x["file"].casefold() and "payable" not in x["file"].casefold()]
        model = FinancialModel(sources)
        k = model.compute({})["kpis"]
        self.assertEqual(k["receivable_basis"], "invoice_allocated")
        self.assertEqual(k["payable_basis"], "invoice_allocated")
        self.assertEqual(k["total_receivable"], 9000.0)  # Gamma's unallocated receipt is not assigned to S-003.
        self.assertEqual(k["total_payable"], 11000.0)
        self.assertEqual(k["total_outstanding"], 20000.0)
        self.assertEqual(model.compute({})["charts"]["paid_vs_pending"]["receivable_side"][0]["value"], 14500.0)
        self.assertEqual(model.compute({})["charts"]["paid_vs_pending"]["payable_side"][0]["value"], 21000.0)

    def test_11_charts_and_tables_share_totals_unfiltered(self):
        r = self.m.compute({})
        self.assertEqual(sum(x["sales"] for x in r["charts"]["monthly"]), r["kpis"]["total_sales"])
        self.assertEqual(sum(x["purchase"] for x in r["charts"]["monthly"]), r["kpis"]["total_purchase"])
        self.assertEqual(sum(x["value"] for x in r["charts"]["top_customers"]), r["kpis"]["total_sales"])

    def test_12_duplicate_upload_not_double_counted(self):
        p = self.up / "Sales_Report_copy.xlsx"
        shutil.copy(self.up / "Sales_Report.xlsx", p)
        self.sd(file_path=str(p), original_filename="Sales_Report.xlsx", stored_filename="Sales_Report_copy.xlsx")
        m2 = self.svc.get_model(force=True)
        self.assertEqual(m2.compute({})["kpis"]["total_sales"], 23500.0)
        self.assertGreaterEqual(m2.data_quality()["duplicate_transactions_removed"], 4)
        self.__class__.m = m2

    def test_13_manual_confirmation_includes_mystery_sheet(self):
        ds = next(p["dataset_id"] for p in self.m.profiles if p["file"] == "Book1.xlsx")
        self.svc.save_override(ds, "sales", {"party": "Name", "amount": "Total"})
        m3 = self.svc.get_model()
        self.assertEqual(m3.compute({})["kpis"]["total_sales"], 23618.0)
        self.svc.clear_override(ds)
        self.__class__.m = self.svc.get_model()

    def test_14_data_quality_report(self):
        dq = self.m.data_quality()
        self.assertEqual(dq["unallocated_payments"]["count"], 2)                 # Zed 5000 + Gamma 1000
        self.assertEqual(dq["unallocated_payments"]["amount"], 6000.0)
        self.assertGreaterEqual(dq["skipped_records"], 1)                        # the 'Total' row
        diffs = {(d["party"], d["type"]): d["report_minus_computed"] for d in dq["reconciliation_differences"]}
        self.assertEqual(diffs[("Gamma Co", "receivable")], -100.0)              # report 5500 vs computed 5600
        self.assertTrue(dq["sources_needing_confirmation"])

    def test_15_traceability(self):
        d = self.m.invoice_detail(self.pid("Beta"), "sales", "S-002")
        self.assertEqual(d["lines"][0]["source"]["file"], "Sales_Report.xlsx")
        self.assertEqual(d["lines"][0]["source"]["sheet"], "Sales")
        self.assertIn("row", d["lines"][0]["source"])
        self.assertEqual(d["lines"][0]["raw_row"]["Net Amount"], 4400)
        self.assertEqual(len(d["settlements"]), 1)
        self.assertEqual(d["settlements"][0]["source"]["file"], "Receipts.xlsx")

    def test_16_no_data_is_safe(self):
        from services.financial_dashboard.engine import FinancialModel
        r = FinancialModel([]).compute({})
        self.assertIsNone(r["kpis"]["total_sales"])
        self.assertEqual(r["parties"], [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
