import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from app import agent
from app.erpnext.fields import LABELS
from chat import app

HEADERS = {"X-Local-Chat": "1"}
THREAD = "ab10abea-f475-46f5-bcee-97dd0710555a"


class ContextTests(unittest.TestCase):
    def setUp(self):
        db = self.enterContext(tempfile.NamedTemporaryFile(dir=Path.cwd(), suffix=".sqlite", delete_on_close=False))
        db.close()
        self.enterContext(patch.dict(app.config, HISTORY_PATH=db.name))
        self.enterContext(patch.dict(os.environ, GROQ_API_KEY="test"))
        self.enterContext(patch("chat.agent.enabled", return_value=False))
        self.client = app.test_client()
        self.client.get("/").close()
        self.model = self.enterContext(patch("app.agent.complete", side_effect=AssertionError))
        self.api = self.enterContext(patch("chat.ERPNext")).return_value
        self.api.recent.return_value = [dict(name="ACC-PINV-"+n, status="Draft", currency="JOD",
                                            supplier="Steel", grand_total=-40) for n in ("1","2")]
        self.api.invoice.return_value = dict(self.api.recent.return_value[1], is_return=1,
            bill_no="POC-CF25/PO2", custom_dbx_po_number="CF25/PO2")
        self.api.link.return_value = "http://localhost/test"
        self.query = self.enterContext(patch("app.mapping.get_overbilling_cases"))
        row = dict.fromkeys(LABELS, 0)
        row.update(po_number="CF25/PO2", supplier_name="Steel", net_potential_recovery_JOD=40)
        self.query.invoke.return_value = [row]

    def ask(self, question):
        response = self.client.post("/chat", headers=HEADERS, json=dict(thread=THREAD, question=question))
        return response.get_json()

    def test_reopen_and_match_after_clarification(self):
        self.ask("Show ERPNext debit notes")
        saved = self.client.get("/history/"+THREAD, headers=HEADERS).get_json()
        self.assertEqual(len(saved["turns"]), 1)
        self.assertTrue(self.ask("Show its corresponding data")["uncertain"])
        self.query.invoke.assert_not_called()
        result = self.ask("Show corresponding ERPNext data for the second one")
        self.assertIn("CF25/PO2", result["text"])
        self.api.invoice.assert_called_once_with("ACC-PINV-2")
        self.assertEqual(len(result["rows"]), 13)
        self.model.assert_not_called()
        other = app.test_client()
        other.get("/").close()
        self.assertEqual(other.get("/history/"+THREAD, headers=HEADERS).get_json()["turns"], [])
        self.client.delete("/history/"+THREAD, headers=HEADERS)
        self.assertEqual(self.client.get("/history", headers=HEADERS).get_json()["chats"], [])

    def test_reverse_and_conflict(self):
        self.api.request.return_value = [{"name":"ACC-PINV-2"}]
        self.api.invoices_for_po.return_value = []
        self.assertIn("ACC-PINV-2", self.ask("Corresponding ERPNext data for CF25/PO2")["text"])
        self.api.invoice.return_value["custom_dbx_po_number"] = "CF25/OTHER"
        self.assertTrue(self.ask("show corresponding data for ACC-PINV-2")["uncertain"])
        self.api.invoice.return_value["custom_dbx_po_number"] = "CF25/PO2"
        self.api.invoice.return_value["supplier"] = "Other company"
        self.assertTrue(self.ask("show corresponding data for ACC-PINV-2")["uncertain"])

    def test_quota(self):
        with patch.object(agent, "quota", {}):
            agent.record_quota(Mock(headers={"x-ratelimit-limit-requests":"100",
                "x-ratelimit-remaining-requests":"0", "x-ratelimit-remaining-tokens":"2500"}))
            quota = self.client.get("/mode").get_json()["quota"]
            self.assertEqual(quota["remaining_requests"], 0)
            self.assertEqual(quota["remaining_tokens"], 2500)

    def test_unsupported_figures_and_ids(self):
        evidence = "ACC-PINV-2 for JOD 1,234.50"
        self.assertTrue(agent.grounded("JOD 1234.50 · ACC-PINV-2", evidence))
        self.assertFalse(agent.grounded("ACC-PINV-20", evidence))
        self.assertFalse(agent.grounded("JOD 1234.51", evidence))
        self.assertFalse(agent.grounded("INR 1234.50", evidence))
