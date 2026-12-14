
import os, sys, tempfile, unittest
from pathlib import Path
import openpyxl
ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))
def make_wb(path,sheets):
    wb=openpyxl.Workbook(); wb.remove(wb.active)
    for name,rows in sheets.items():
        ws=wb.create_sheet(name)
        for row in rows: ws.append(row)
    wb.save(path)
class TallyBillReferenceTest(unittest.TestCase):
 @classmethod
 def setUpClass(cls):
    cls.tmp=Path(tempfile.mkdtemp()); cls.old=os.getcwd(); os.chdir(cls.tmp)
    from services.dynamic_upload_service import process_uploaded_file
    p=cls.tmp/'TallyExport.xlsx'
    sheets={
      'Sales':[
       ['Date','Customer','Voucher No.','Voucher Type','Item Name','Qty','Item Amount','Voucher Gross Amount','Master ID'],
       ['2026-04-02','Acme Traders','S-001','Sales','Watch',1,1000,1000,'101']],
      'Purchase':[
       ['Date','Supplier','Voucher No.','Voucher Type','Item Name','Qty','Item Amount','Voucher Gross Amount','Master ID'],
       ['2026-04-03','Zed Supplies','P-001','Purchase','Watch',1,2000,2000,'201']],
      'Receipt':[
       ['Date','Party','Voucher No.','Voucher Type','Amount','Master ID'],
       ['2026-04-10','Acme Traders','R-001','Receipt',600,'301'],
       ['2026-05-10','Acme Traders','R-002','Receipt',1000,'302']],
      'Payment':[
       ['Date','Party','Voucher No.','Voucher Type','Amount','Master ID'],
       ['2026-04-11','Zed Supplies','PAY-001','Payment',500,'401']],
      'Invoice Bill Allocations':[
       ['Date','Voucher No.','Voucher Type','Kind','Party','Is Party Ledger','Bill Reference','Bill Type','Allocation Amount (Tally Signed)','Master ID'],
       ['2026-04-02','S-001','Sales','Sales','Acme Traders',True,'INV-ABC-01','New Ref',-1000,'101'],
       ['2026-04-03','P-001','Purchase','Purchase','Zed Supplies',True,'BILL-ZED-01','New Ref',2000,'201'],
       ['2026-04-10','R-001','Receipt','Receipt','Acme Traders',True,'INV-ABC-01','Agst Ref',600,'301'],
       ['2026-04-11','PAY-001','Payment','Payment','Zed Supplies',True,'BILL-ZED-01','Agst Ref',-500,'401'],
       ['2026-05-10','R-002','Receipt','Receipt','Acme Traders',True,'MS/25-26/OLD-001','Agst Ref',1000,'302'],
      ]}
    make_wb(p,sheets)
    r=process_uploaded_file(file_path=str(p),original_filename='TallyExport.xlsx',stored_filename='TallyExport.xlsx')
    from services.financial_dashboard import service
    cls.m=service.get_model(force=True)
 @classmethod
 def tearDownClass(cls):
    os.chdir(cls.old)
 def test_bill_ref_settlement(self):
    m=self.m
    inv={(x['side'],x['invoice']):x for x in m.compute({})['invoices']}
    self.assertIn(('sales','INV-ABC-01'),inv, inv)
    self.assertEqual(inv[('sales','INV-ABC-01')]['amount'],1000.0)
    self.assertEqual(inv[('sales','INV-ABC-01')]['paid'],600.0)
    self.assertEqual(inv[('sales','INV-ABC-01')]['outstanding'],400.0)
    self.assertEqual(inv[('purchase','BILL-ZED-01')]['amount'],2000.0)
    self.assertEqual(inv[('purchase','BILL-ZED-01')]['paid'],500.0)
    self.assertEqual(inv[('purchase','BILL-ZED-01')]['outstanding'],1500.0)
    acme = next(p for p in m.compute({})['customers'] if p['party'].startswith('Acme'))
    self.assertEqual(acme['settled_receipts'], 600.0)
    self.assertEqual(acme['prior_period_settled_receipts'], 1000.0)
    self.assertEqual(acme['receivable'], 400.0)
    chart_received = m.compute({})['charts']['paid_vs_pending']['receivable_side'][0]['value']
    self.assertEqual(chart_received, 600.0)
