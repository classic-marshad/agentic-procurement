"""ERPNext submit and print transport tests; no network calls."""
import unittest
from unittest.mock import Mock

from app.erpnext.client import ERPNext


class SubmitTransportTests(unittest.TestCase):
    def setUp(self):
        self.api = ERPNext.__new__(ERPNext)
        self.api.transport = "http://127.0.0.1:8080"
        self.api.session = Mock()
        self.draft = {"name": "DN-SYN", "doctype": "Purchase Invoice", "docstatus": 0}

    def test_submit_posts_full_draft_to_frappe_method(self):
        response = Mock(status_code=200)
        response.json.return_value = {"message": {"name": "DN-SYN", "docstatus": 1}}
        self.api.session.post.return_value = response
        result = self.api.submit_invoice(self.draft)
        self.assertEqual(result["docstatus"], 1)
        args, kwargs = self.api.session.post.call_args
        self.assertTrue(args[0].endswith("/api/method/frappe.client.submit"))
        self.assertEqual(kwargs["json"]["doc"], self.draft)
        self.assertFalse(kwargs["allow_redirects"])

    def test_rejected_and_uncertain_submission_are_distinct(self):
        self.api.session.post.return_value = Mock(status_code=417)
        with self.assertRaisesRegex(ValueError, "rejected"):
            self.api.submit_invoice(self.draft)
        self.api.session.post.return_value = Mock(status_code=500)
        with self.assertRaisesRegex(RuntimeError, "unconfirmed"):
            self.api.submit_invoice(self.draft)

    def test_pdf_requires_submitted_note_and_pdf_bytes(self):
        self.api.invoice = Mock(return_value={"docstatus": 1, "is_return": 1})
        self.api.session.get.return_value = Mock(status_code=200, content=b"%PDF-synthetic")
        self.assertEqual(self.api.submitted_pdf("DN-SYN"), b"%PDF-synthetic")
        self.api.invoice.return_value["docstatus"] = 0
        with self.assertRaisesRegex(ValueError, "submitted"):
            self.api.submitted_pdf("DN-SYN")
        self.api.invoice.return_value["docstatus"] = 1
        self.api.session.get.return_value = Mock(status_code=200, content=b"<html>login</html>")
        with self.assertRaisesRegex(RuntimeError, "unavailable"):
            self.api.submitted_pdf("DN-SYN")
