import unittest
from unittest.mock import Mock

from app.erpnext.debit_note import create_draft, investigate
from app.erpnext.sample import Sample
from main import workflow


class TestDebitNote(unittest.TestCase):
    def setUp(self):
        self.data = Sample()
        self.api = Mock(wraps=self.data)
        self.api.link = Mock(return_value="demo-link")
        self.api.request = Mock(return_value={"name": "DN-1"})
        self.case = investigate(self.api, "INV-1")

    def test_rejection(self):
        result = workflow(self.api, lambda _: "no").invoke({"invoice": "INV-1"})
        self.assertFalse(result["approved"])
        self.api.request.assert_not_called()

    def test_approval_required(self):
        with self.assertRaises(ValueError):
            create_draft(self.api, self.case)
        self.api.request.assert_not_called()

    def test_approved_and_repeat(self):
        def read(name):
            if name == "INV-1":
                return self.data.original
            payload = self.api.request.call_args.kwargs["json"]
            return dict(payload, name=name, net_total=-10000, grand_total=-10000)

        self.api.invoice.side_effect = read
        result = workflow(self.api, lambda _: "APPROVE").invoke({"invoice": "INV-1"})
        self.assertIn("DN-1", result["result"])
        draft = self.api.request.call_args.kwargs["json"]
        self.assertEqual(draft["return_against"], "INV-1")
        self.assertEqual((draft["docstatus"], draft["update_stock"]), (0, 0))
        self.assertEqual((draft["items"][0]["qty"], draft["items"][0]["rate"]), ("-1000", "10"))
        self.api.adjustments.return_value = [{"name": "DN-1", "docstatus": 0}]
        with self.assertRaisesRegex(ValueError, "Existing"):
            create_draft(self.api, self.case, approved=True)
        self.api.request.assert_called_once()

    def test_changed_after_review(self):
        self.data.original["modified"] = "changed"
        with self.assertRaisesRegex(ValueError, "changed"):
            create_draft(self.api, self.case, approved=True)
        self.api.request.assert_not_called()

    def test_wrong_quantity(self):
        self.data.receipt["items"][0]["qty"] = 999
        with self.assertRaisesRegex(ValueError, "qty"):
            investigate(self.api, "INV-1")

    def test_wrong_readback(self):
        self.api.invoice.side_effect = [self.data.original, dict(self.data.original, name="DN-1")]
        with self.assertRaisesRegex(RuntimeError, "unconfirmed"):
            create_draft(self.api, self.case, approved=True)
        self.api.request.assert_called_once()
