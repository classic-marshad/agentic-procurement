import json
import tempfile
import unittest
from app.ledgermind.cli import reconcile
from app.ledgermind.workflow import Operations
from tests import test_posting


class ReconcileTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = Operations(tmp.name + '/ops.sqlite3')
        f = test_posting.PostingTests()
        f.setUp()
        self.api, self.po = f.api, f.case['po']
        self.doc = f.doc
        self.store.claim(self.po)
        self.store.advance(self.po, 'Preparing', 'Creating', evidence=json.dumps(
            dict(case=f.case, cfg=f.cfg, supplier='SUP'), default=str))
        self.api.request.return_value = [{'name': 'INV-1'}]
        self.api.invoice.return_value = self.doc

    def test_missing_reference_recovered(self):
        self.assertEqual(reconcile(self.api, self.store, self.po)['status'], 'Draft reconciled')
        self.assertEqual(self.store.get(self.po)['reference'], 'INV-1')
        self.api.submit_purchase_return.assert_not_called()
        self.assertNotIn('json', self.api.request.call_args.kwargs)

    def test_submitted_recovered(self):
        self.api.invoice.return_value = dict(self.doc, docstatus=1, outstanding_amount=self.doc['grand_total'])
        self.assertEqual(reconcile(self.api, self.store, self.po)['status'], 'Submitted')

    def test_ambiguous_blocked(self):
        self.api.request.return_value = [{'name':'INV-1'}, {'name':'INV-2'}]
        self.assertEqual(reconcile(self.api, self.store, self.po)['status'], 'Creating')
        self.api.invoice.assert_not_called()

    def test_wrong_amount_blocked(self):
        self.api.invoice.return_value = dict(self.doc, grand_total=0)
        with self.assertRaises(ValueError):
            reconcile(self.api, self.store, self.po)
        self.assertEqual(self.store.get(self.po)['status'], 'Creating')
