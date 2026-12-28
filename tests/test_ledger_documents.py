import json
import tempfile
import unittest
from decimal import Decimal
from pathlib import Path
from unittest.mock import Mock, patch

from app.erpnext import posting, fields
from app.ledgermind.documents import generate_pdf
from app.ledgermind.workflow import Operations
from app.ledgermind import cli


class SubmittedDocumentTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = Operations(Path(tmp.name) / 'operations.sqlite3')
        self.output = Path(tmp.name) / 'pdfs'
        self.po = 'CF25/PO49028'
        self.name = 'ACC-PINV-2026-00036'
        evidence = dict(zip(fields.LABELS, [self.po, 'R-PAC & Partners <Test>', 'Buyer', '50280',
                       '1511.87', '50280', '1511.87', '50280', '0.00', '115.09',
                       '1231.92', '0.00', '1231.92']))
        self.case = dict(poc=True, po=self.po, invoice=self.po, currency='JOD',
                         supplier=evidence['supplier_name'], amount=Decimal('1231.92'),
                         gross=Decimal('1231.92'), adjusted=Decimal('0.00'), evidence=evidence)
        self.cfg = dict(company='Classic Technologies', payable='Payable', item='M1001',
                        adjustment='Adjustment', cost_center='Main', rate=Decimal('130'))
        self.supplier = 'SUP-1'
        self.doc = posting.payload(self.case, self.cfg, self.supplier)
        self.doc.update(name=self.name, supplier_name=self.case['supplier'], docstatus=1,
                        posting_date='2026-12-28', grand_total=Decimal('-1231.92'),
                        net_total=Decimal('-1231.92'), base_grand_total=Decimal('-160149.60'),
                        outstanding_amount=Decimal('-1231.92'))
        self.api = Mock(base='http://localhost:8080')
        self.api.request.return_value = [{'name': self.name}]
        self.api.invoice.return_value = self.doc
        self.store.claim(self.po)
        self.store.advance(self.po, 'Preparing', 'Submitted', reference=self.name,
                           evidence=self.saved_evidence())

    def saved_evidence(self):
        return json.dumps(dict(case=self.case, cfg=self.cfg, supplier=self.supplier), default=str)

    def export(self):
        return generate_pdf(self.api, self.store, self.po, directory=self.output)

    def blocked(self):
        with self.assertRaises(ValueError):
            self.export()
        self.assertFalse(self.output.exists())
        self.api.submit_purchase_return.assert_not_called()
        self.api.create_supplier.assert_not_called()

    def test_valid_submitted_pdf_is_read_only_and_repeatable(self):
        before = self.store.get(self.po)
        with patch.dict('os.environ', LEDGERMIND_AUTO_SUBMIT='0', LEDGERMIND_POSTING_DRAFTS='0'):
            result = self.export()
            path = Path(result['pdf'])
            self.assertEqual(path.name, f'LedgerMind-debit-note-{self.name}.pdf')
            self.assertEqual(result['amount'], '1231.92')
            self.assertEqual(result['status'], 'Submitted')
            self.assertTrue(path.read_bytes().startswith(b'%PDF-'))
            self.assertEqual(self.export()['pdf'], result['pdf'])
        self.assertEqual([entry.resolve() for entry in self.output.iterdir()], [path.resolve()])
        self.assertEqual(self.store.get(self.po), before)
        self.assertEqual(self.api.invoice.call_count, 2)
        for call in self.api.request.call_args_list:
            self.assertEqual(call.args, ('Purchase Invoice',))
            self.assertEqual(set(call.kwargs), {'params'})
            self.assertEqual(call.kwargs['params']['limit_page_length'], 2)
            self.assertIn(['bill_no', '=', 'POC-' + self.po], json.loads(call.kwargs['params']['filters']))
        self.api.submit_purchase_return.assert_not_called()
        self.api.create_supplier.assert_not_called()

    def test_missing_or_unconfirmed_operation(self):
        with self.assertRaises(ValueError):
            generate_pdf(self.api, self.store, 'CF25/PO999', directory=self.output)
        self.store.advance(self.po, 'Submitted', 'Unconfirmed')
        self.blocked()
        self.api.request.assert_not_called()

    def test_missing_or_unsafe_reference(self):
        for name in (None, '../unsafe', 'ACC-PINV-../../bad'):
            self.store.advance(self.po, 'Submitted', 'Submitted', reference=name)
            self.blocked()
        self.api.request.assert_not_called()

    def test_missing_or_corrupt_evidence(self):
        for value in (None, 'not json', '{}'):
            self.store.advance(self.po, 'Submitted', 'Submitted', evidence=value)
            self.blocked()
        self.api.request.assert_not_called()

    def test_inconsistent_saved_amount(self):
        self.case['amount'] = Decimal('100.00')
        self.store.advance(self.po, 'Submitted', 'Submitted', evidence=self.saved_evidence())
        self.blocked()
        self.api.request.assert_not_called()

    def test_remote_erpnext_blocked(self):
        self.api.base = 'https://erp.example.com'
        self.blocked()
        self.api.request.assert_not_called()

    def test_no_unique_matching_reference(self):
        for rows in ([], [{'name': 'ACC-PINV-other'}], [{'name': self.name}, {'name': 'ACC-PINV-other'}]):
            self.api.request.return_value = rows
            self.blocked()
        self.api.invoice.assert_not_called()

    def test_draft_cancelled_or_other_doctype(self):
        for changed in ({'docstatus': 0}, {'docstatus': 2}, {'doctype': 'Sales Invoice'}):
            self.api.invoice.return_value = dict(self.doc, **changed)
            self.blocked()

    def test_changed_fields_and_totals(self):
        for changed in ({'grand_total': '0'}, {'outstanding_amount': '0'},
                        {'base_grand_total': '-160149.59'}, {'update_stock': 1},
                        {'custom_dbx_po_number': 'CF25/PO2'}, {'supplier_name': 'Other'},
                        {'custom_dbx_overbilled_jod': '2000.00'}, {'net_total': 'NaN'}):
            with self.subTest(changed=changed):
                self.api.invoice.return_value = dict(self.doc, **changed)
                self.blocked()

    def test_failed_reverification_preserves_earlier_pdf(self):
        path = Path(self.export()['pdf'])
        previous = path.read_bytes()
        self.doc['docstatus'] = 2
        with self.assertRaises(ValueError):
            self.export()
        self.assertEqual(path.read_bytes(), previous)
        self.assertEqual([entry.resolve() for entry in self.output.iterdir()], [path.resolve()])

    def test_failed_atomic_write_removes_temporary_file(self):
        with patch('app.ledgermind.documents.os.replace', side_effect=OSError('locked')):
            with self.assertRaises(OSError):
                self.export()
        self.assertEqual(list(self.output.iterdir()), [])

    def test_cli_pdf_does_not_process_or_reconcile(self):
        with patch('sys.argv', ['cli', 'pdf', self.po]), \
             patch.object(cli, 'Operations', return_value=self.store), \
             patch.object(cli, 'ERPNext', return_value=self.api), \
             patch('app.ledgermind.documents.generate_pdf', return_value={'status': 'Submitted'}) as pdf, \
             patch.object(cli, 'process') as process, patch.object(cli, 'reconcile') as reconcile, \
             patch('builtins.print'):
            cli.main()
        pdf.assert_called_once_with(self.api, self.store, self.po)
        process.assert_not_called()
        reconcile.assert_not_called()


if __name__ == '__main__':
    unittest.main()
