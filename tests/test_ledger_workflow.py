import tempfile
import unittest
from unittest.mock import Mock, patch
from app.ledgermind.workflow import Operations, process
from tests import test_posting


class WorkflowTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store = Operations(self.tmp.name + '/ops.sqlite3')
        fixture = test_posting.PostingTests()
        fixture.setUp()
        self.api, self.cfg, self.case, self.doc = fixture.api, fixture.cfg, fixture.case, fixture.doc
        self.po = self.case['po']
        self.api.supplier_id.return_value = 'SUP'
        self.api.request.return_value = {'name': 'INV-1'}
        self.submitted = dict(self.doc, docstatus=1, outstanding_amount=-self.case['amount'])
        for target, value in [('configuration', self.cfg), ('poc.existing', None), ('poc.snapshot', self.case)]:
            p = patch('app.erpnext.posting.' + target, return_value=value)
            p.start()
            self.addCleanup(p.stop)
        p = patch.dict('os.environ', {'LEDGERMIND_AUTO_SUBMIT':'1'})
        p.start()
        self.addCleanup(p.stop)

    def run_case(self):
        return process(self.api, self.store, self.po, authorized=True)

    def test_success_and_replay(self):
        self.api.invoice.side_effect = [self.doc, self.doc, self.submitted]
        self.assertEqual(self.run_case()['status'], 'Submitted')
        self.assertEqual(self.run_case()['reference'], 'INV-1')
        self.api.submit_purchase_return.assert_called_once()
        self.api.request.assert_called_once()

    def test_timeout_reconciled(self):
        self.api.invoice.side_effect = [self.doc, self.doc, self.submitted]
        self.api.submit_purchase_return.side_effect = TimeoutError()
        self.assertEqual(self.run_case()['status'], 'Submitted')

    def test_unconfirmed_not_replayed(self):
        self.api.invoice.return_value = self.doc
        self.api.submit_purchase_return.side_effect = TimeoutError()
        self.assertEqual(self.run_case()['status'], 'Unconfirmed')
        self.assertEqual(self.run_case()['reference'], 'INV-1')
        self.api.submit_purchase_return.assert_called_once()

    def test_wrong_outstanding(self):
        self.api.invoice.side_effect = [self.doc, self.doc, dict(self.submitted, outstanding_amount=0)]
        self.assertEqual(self.run_case()['status'], 'Unconfirmed')

    def test_interrupted_claim(self):
        self.store.claim(self.po)
        self.assertEqual(self.run_case()['status'], 'Preparing')
        self.api.request.assert_not_called()

    def test_unauthorized(self):
        with self.assertRaises(ValueError):
            process(self.api, self.store, self.po)
        self.assertIsNone(self.store.get(self.po))
