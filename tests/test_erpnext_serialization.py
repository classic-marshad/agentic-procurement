"""JSON request boundary checks; no network, financial write, or email."""
import copy
import json
import unittest
from decimal import Decimal
from unittest.mock import Mock

import requests

from app.erpnext.client import ERPNext


class ERPNextSerializationTests(unittest.TestCase):
    def setUp(self):
        self.api = ERPNext.__new__(ERPNext)
        self.api.transport = "http://localhost:8080"
        self.api.session = Mock()
        response = Mock(status_code=200)
        response.json.return_value = {"data": {"name": "SYNTHETIC"},
                                      "message": {"name": "SYNTHETIC", "docstatus": 1}}
        self.api.session.request.return_value = response
        self.api.session.post.return_value = response

    def test_normal_payload_keeps_exact_jod_scale(self):
        payload = {"grand_total": Decimal("-89.200"), "conversion_rate": Decimal("1.000000")}
        self.api.request("Purchase Invoice", json=payload)
        sent = self.api.session.request.call_args.kwargs["json"]
        self.assertEqual(sent, {"grand_total": "-89.200", "conversion_rate": "1.000000"})
        self.assertIsInstance(payload["grand_total"], Decimal)
        prepared = requests.Request("POST", self.api.transport, json=sent).prepare()
        self.assertEqual(json.loads(prepared.body)["grand_total"], "-89.200")

    def test_submit_serializes_all_nested_item_account_numbers(self):
        draft = {"doctype": "Purchase Invoice", "name": "SYNTHETIC", "docstatus": 0,
                 "grand_total": Decimal("-89.200"),
                 "items": [{"qty": Decimal("-1"), "rate": Decimal("89.200"),
                            "accounts": [{"balance": Decimal("12345678901234567890.123456789")}]}],
                 "payment_schedule": [{"payment_amount": Decimal("-89.200")}],
                 "taxes": [{"tax_amount": Decimal("0.000")}], "optional": None}
        original = copy.deepcopy(draft)
        result = self.api.submit_invoice(draft)
        sent = self.api.session.post.call_args.kwargs["json"]
        prepared = requests.Request("POST", self.api.transport, json=sent).prepare()
        wire = json.loads(prepared.body)["doc"]
        self.assertEqual(wire["items"][0]["rate"], "89.200")
        self.assertEqual(wire["items"][0]["accounts"][0]["balance"], "12345678901234567890.123456789")
        self.assertEqual(wire["taxes"][0]["tax_amount"], "0.000")
        self.assertEqual(wire["payment_schedule"][0]["payment_amount"], "-89.200")
        self.assertEqual(draft, original)
        self.assertEqual(result["docstatus"], 1)
        self.api.session.post.assert_called_once()

    def test_existing_json_types_are_unchanged(self):
        payload = {"docstatus": 0, "enabled": True, "optional": None, "text": "89.200",
                   "items": [{"qty": -1, "rate": 89.2}], "empty": []}
        self.api.request("Purchase Invoice", json=payload)
        self.assertEqual(self.api.session.request.call_args.kwargs["json"], payload)

    def test_nonfinite_decimal_is_rejected_before_transport(self):
        for value in ("NaN", "Infinity", "-Infinity"):
            with self.assertRaisesRegex(ValueError, "non-finite Decimal"):
                self.api.request("Purchase Invoice", json={"items": [{"rate": Decimal(value)}]})
        self.api.session.request.assert_not_called()

    def test_unknown_submission_outcome_keeps_unconfirmed_without_retry(self):
        self.api.session.post.side_effect = requests.Timeout("synthetic timeout")
        with self.assertRaisesRegex(RuntimeError, "unconfirmed"):
            self.api.submit_invoice({"doctype": "Purchase Invoice", "name": "SYNTHETIC",
                                     "docstatus": 0, "grand_total": Decimal("-89.200")})
        self.api.session.post.assert_called_once()
