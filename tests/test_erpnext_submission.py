import json
import os
import unittest
from decimal import Decimal
from unittest.mock import Mock, patch

from app.erpnext.client import ERPNext, _document_json


class SubmissionTransportTests(unittest.TestCase):
    def setUp(self):
        self.api = ERPNext.__new__(ERPNext)
        self.api.base = self.api.transport = 'http://127.0.0.1:8080'
        self.api.session = Mock()
        self.doc = dict(doctype='Purchase Invoice', name='TEST-1', docstatus=0,
                        is_return=1, update_stock=0, grand_total=Decimal('-89.200'),
                        items=[dict(rate=Decimal('0.1234567890123456789'))])
        env = patch.dict(os.environ, {'ERPNEXT_LOCAL_POC':'1', 'LEDGERMIND_AUTO_SUBMIT':'1'})
        env.start()
        self.addCleanup(env.stop)

    def test_payload_and_endpoint(self):
        response = self.api.session.request.return_value
        response.status_code = 200
        response.json.return_value = {'message': {'name':'TEST-1', 'docstatus':1}}
        self.api.submit_purchase_return(self.doc, authorized=True)
        args, kwargs = self.api.session.request.call_args
        self.assertEqual(args, ('POST', self.api.transport + '/api/method/frappe.client.submit'))
        self.assertEqual(json.loads(kwargs['json']['doc'], parse_float=Decimal), self.doc)
        self.assertFalse(kwargs['allow_redirects'])

    def test_blocked_documents(self):
        for changes in ({'docstatus':1}, {'docstatus':2}, {'is_return':0},
                        {'update_stock':1}, {'return_against':'INV'}, {'remarks':'DO NOT SUBMIT'}):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                self.api.submit_purchase_return({**self.doc, **changes}, authorized=True)
        self.api.session.request.assert_not_called()

    def test_authorization(self):
        with self.assertRaises(ValueError):
            self.api.submit_purchase_return(self.doc)
        with patch.dict(os.environ, {'LEDGERMIND_AUTO_SUBMIT':'0'}), self.assertRaises(ValueError):
            self.api.submit_purchase_return(self.doc, authorized=True)
        self.api.session.request.assert_not_called()

    def test_permission_error_no_retry(self):
        self.api.session.request.return_value.status_code = 403
        with self.assertRaisesRegex(RuntimeError, '403'):
            self.api.submit_purchase_return(self.doc, authorized=True)
        self.api.session.request.assert_called_once()

    def test_nonfinite(self):
        with self.assertRaises(ValueError):
            _document_json({'rate': Decimal('NaN')})
