import unittest
from decimal import Decimal
from unittest.mock import Mock, patch
from app.erpnext import posting, fields


class PostingTests(unittest.TestCase):
    def setUp(self):
        self.api = Mock()
        self.api.base = 'http://localhost:8080'
        self.cfg = dict(company='Classic Technologies', payable='Payable', item='M1001',
                        adjustment='Adjustment', cost_center='Main', rate=Decimal('130'))
        self.case = dict(po='CF25/PO1', supplier='Supplier', amount=Decimal('38.05'),
                         evidence={k: '1' for k in fields.LABELS})
        self.doc = posting.payload(self.case, self.cfg, 'SUP')
        self.doc.update(name='INV-1', supplier_name='Supplier', grand_total=Decimal('-38.05'),
                        net_total=Decimal('-38.05'), base_grand_total=Decimal('-4946.50'))

    def test_payload_and_readback(self):
        posting.verify_draft(self.doc, 'INV-1', self.case, self.cfg, 'SUP')
        self.assertEqual(self.doc['disable_rounded_total'], 1)
        self.assertEqual(self.doc['items'][0]['rate'], '38.05')
        self.assertEqual(self.doc['update_stock'], 0)

    def test_changed_total(self):
        self.doc['grand_total'] = Decimal('-38')
        with self.assertRaises(ValueError):
            posting.verify_draft(self.doc, 'INV-1', self.case, self.cfg, 'SUP')

    def test_authorization(self):
        with self.assertRaises(ValueError):
            posting.create(self.api, 'CF25/PO1')
        self.api.request.assert_not_called()

    def test_duplicate(self):
        with patch.object(posting, 'configuration', return_value=self.cfg), \
             patch.object(posting.poc, 'existing', return_value='INV-1'):
            with self.assertRaises(ValueError):
                posting.create(self.api, 'CF25/PO1', authorized=True)
        self.api.request.assert_not_called()

    def test_create_only(self):
        self.api.supplier_id.return_value = 'SUP'
        self.api.request.return_value = {'name': 'INV-1'}
        self.api.invoice.return_value = self.doc
        with patch.object(posting, 'configuration', return_value=self.cfg), \
             patch.object(posting.poc, 'existing', return_value=None), \
             patch.object(posting.poc, 'snapshot', return_value=self.case):
            result = posting.create(self.api, 'CF25/PO1', authorized=True)
        self.assertEqual(result['reference'], 'INV-1')
        self.api.request.assert_called_once()
        self.api.submit_purchase_return.assert_not_called()

    def test_disabled_configuration(self):
        with patch.dict('os.environ', {'ERPNEXT_LOCAL_POC':'1', 'LEDGERMIND_POSTING_DRAFTS':'0'}):
            with self.assertRaises(ValueError):
                posting.configuration(self.api)
        self.api.request.assert_not_called()
