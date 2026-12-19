import unittest
from unittest.mock import Mock, patch

from app.erpnext.sample import Sample
from chat import app


class ChatTests(unittest.TestCase):
    def setUp(self):
        self.client = app.test_client()
        self.client.get("/").close()
        api = Mock(wraps=Sample())
        api.link = Mock(return_value="http://localhost/test")
        api.original = api.invoice("INV-1")
        api.original["name"] = "ACC-PINV-2026-00123"
        self.api = api
        self.enterContext(patch("chat.ERPNext", return_value=api))
        self.write = self.enterContext(patch("chat.create_draft", return_value="Verified | http://localhost/test"))

    def send(self, **body):
        return self.client.post("/chat", json=body, headers={"X-Local-Chat": "1"}).get_json()

    def test_resume_once(self):
        r = self.send(question="Review ACC-PINV-2026-00123")
        self.assertIn("10,000", r["text"])
        self.assertNotIn("id", r)
        r = self.send(question="create a debit note")
        self.assertIn("ACC-PINV-2026-00123", r["text"])
        self.write.assert_not_called()
        self.assertIn("Verified", self.send(id=r["id"], decision="approve")["text"])
        self.send(id=r["id"], decision="approve")
        self.write.assert_called_once()

    def test_reject(self):
        r = self.send(question="Raise a debit note for ACC-PINV-2026-00123")
        self.assertIn("Rejected", self.send(id=r["id"], decision="reject")["text"])
        self.write.assert_not_called()

    def test_wrong_token(self):
        self.send(question="Create debit note ACC-PINV-2026-00123")
        self.send(id="bad", decision="approve")
        self.write.assert_not_called()

    def test_suppliers(self):
        with patch("chat.supplier_summary") as tool:
            tool.invoke.return_value = [{"supplier_name":"Steel", "orders":1, "recovery":42}]
            self.assertEqual(self.send(question="Which suppliers overbilled us?")["rows"][0][0], "Steel")
            self.write.assert_not_called()

    def test_databricks_clears_previous_selection(self):
        self.send(question="Review ACC-PINV-2026-00123")
        with patch("chat.supplier_summary") as tool:
            tool.invoke.return_value = []
            self.assertEqual(self.send(question="show me the power billing")["source"], "Databricks")
        self.api.recent = Mock(return_value=[])
        r = self.send(question="Create a debit note")
        self.api.recent.assert_called_once_with("Purchase Invoice")
        self.assertNotIn("id", r)
        self.write.assert_not_called()

    def test_list_drafts(self):
        self.api.recent = Mock(return_value=[])
        self.send(question="show draft debit notes")
        self.api.recent.assert_called_once_with("Debit Note")

    def test_no_reuse_after_new_request(self):
        r = self.send(question="Create debit note ACC-PINV-2026-00123")
        self.send(question="help")
        self.send(id=r["id"], decision="approve")
        self.write.assert_not_called()
