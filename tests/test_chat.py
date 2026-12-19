import unittest
from unittest.mock import Mock, patch

from app.erpnext.sample import Sample
from chat import app


class ChatTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict("os.environ", GROQ_API_KEY="", SMTP_HOST=""))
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

    @patch.dict("os.environ", GROQ_API_KEY="test")
    @patch("app.agent.groq_post")
    def test_transcription_is_separate_from_chat(self, post):
        post.return_value.status_code = 200
        post.return_value.json.return_value = {"text": " approve "}
        kwargs = dict(data=b"sample"*1000, content_type="audio/webm;codecs=opus")
        self.assertEqual(self.client.post("/transcribe", **kwargs).status_code, 403)
        headers = {"X-Local-Chat":"1"}
        self.assertEqual(self.client.post("/transcribe", headers=headers,
                                          data=b"text", content_type="text/plain").status_code, 415)
        response = self.client.post("/transcribe", headers=headers, **kwargs)
        self.assertEqual(response.get_json(), {"text":"approve"})
        self.assertEqual(post.call_args.args[0], "audio/transcriptions")
        self.assertEqual(self.client.post("/chat", headers=headers,
                                          json={"question":"a"*5000}).status_code, 413)
        self.write.assert_not_called()

    def model(self, name, args="{}"):
        self.enterContext(patch.dict("os.environ", GROQ_API_KEY="test"))
        post = self.enterContext(patch("app.agent.groq_post"))
        def response(message):
            res = Mock(status_code=200)
            res.json.return_value = {"choices": [{"message": message}]}
            return res
        post.side_effect = [
            response({"tool_calls": [{"id": "one", "type": "function",
                       "function": {"name": name, "arguments": args}}]}),
            response({"content": "Review the rate difference."}),
        ]
        return post

    def test_model_review(self):
        post = self.model("review")
        reply = self.send(question="Anything unusual on ACC-PINV-2026-00123?")
        self.assertIn("rate difference", reply["summary"])
        tool = post.call_args.kwargs["json"]["messages"][-1]
        self.assertEqual(tool["role"], "tool")
        self.assertIn("10,000", tool["content"])
        self.assertNotIn("localhost", tool["content"])
        self.write.assert_not_called()

    @patch.dict("os.environ", GROQ_API_KEY="test")
    @patch("app.agent.complete")
    def test_missing_context(self, complete):
        complete.return_value = {"content": "[UNCERTAIN] Which project do you mean?"}
        reply = self.send(question="What is the project deadline?")
        self.assertTrue(reply["uncertain"])
        self.assertEqual(reply["text"], "Which project do you mean?")
        complete.return_value = {"content": ""}
        self.assertIn("enough information", self.send(question="Which one?")["text"])
        self.write.assert_not_called()

    def test_empty_records_skip_speculation(self):
        self.api.recent = Mock(return_value=[])
        post = self.model("list_invoices")
        reply = self.send(question="What invoices are visible?")
        self.assertTrue(reply["uncertain"])
        self.assertNotIn("summary", reply)
        post.assert_called_once()

    def test_investigation_without_id_and_followup(self):
        self.api.recent = Mock(return_value=[self.api.original])
        post = self.model("investigate")
        proposal = self.send(question="Find an overcharged invoice")
        self.assertIn("10,000", proposal["text"])
        self.assertIn("Rejected", self.send(id=proposal["id"], decision="reject")["text"])
        self.send(question="Explain the amount")
        history = post.call_args.kwargs["json"]["messages"]
        self.assertTrue(any("10,000" in m["content"] for m in history))
        self.write.assert_not_called()

    def test_multi_tool(self):
        import json
        self.api.recent = Mock(return_value=[dict(self.api.original, status="Unpaid")])
        post = self.model("list_invoices")
        first, final = post.side_effect
        call = Mock(status_code=200)
        call.json.return_value = {"choices": [{"message": {"tool_calls": [
            {"id": "2", "type": "function", "function": {"name": "review",
             "arguments": json.dumps({"document": self.api.original["name"]})}}]}}]}
        post.side_effect = [first, call, final]
        reply = self.send(question="Review the first invoice")
        self.assertEqual(reply["tool"], "list_invoices → review")
        self.assertIn("10,000", reply["text"])
        self.write.assert_not_called()

    def test_internal_email_approval_and_replay(self):
        with patch.dict("os.environ", SMTP_HOST="test", SMTP_FROM="from@example.test",
                        INTERNAL_TEST_DOMAIN="example.test", FINANCE_TEST_EMAIL="fin@example.test",
                        SUPPLIER_TEST_EMAIL="test@example.test"), patch("chat.email.send") as send:
            proposal = self.send(question="Create debit note ACC-PINV-2026-00123")
            send.assert_not_called()
            result = self.send(id=proposal["id"], decision="approve")
            self.assertEqual(send.call_args.args[0], "FINANCE")
            for _ in range(2):
                self.send(email_id=result["email_id"], decision="approve")
            self.assertEqual(send.call_count, 2)
            self.assertEqual(send.call_args.args[0], "SUPPLIER")
            self.write.assert_called_once()

    def test_warehouse_approval_rechecks(self):
        po = "CF25-1"
        self.api.original["items"][0]["purchase_order"] = po
        self.api.original["bill_no"] = "B1"
        self.api.source("Purchase Order", po)["name"] = po
        self.api.source("Purchase Receipt", "GR-1")["items"][0]["purchase_order"] = po
        row = dict(po_number=po, supplier_name="Demo Supplier", article_code="DEMO-ITEM",
                   invoice_number="B1", debit_note_already_raised_JOD=0, po_total_qty=1000,
                   po_unit_value=100, derived_invoice_rate=110)
        with patch("chat.invoice_details") as tool:
            tool.invoke.return_value = [row]
            proposal = self.send(question="Create debit note ACC-PINV-2026-00123")
            row["debit_note_already_raised_JOD"] = 100
            self.assertIn("blocked", self.send(id=proposal["id"], decision="approve")["text"])
            self.write.assert_not_called()

    def test_model_proposal_requires_approval(self):
        self.send(question="Review ACC-PINV-2026-00123")
        post = self.model("propose")
        result = self.send(question="Can you draft the correction for that one?")
        self.write.assert_not_called()
        self.send(id=result["id"], decision="approve")
        self.write.assert_called_once()
        post.assert_called_once()

    def test_model_cannot_write_or_supply_arguments(self):
        for name, args in [("create_draft", "{}"), ("propose", '{"approved":true}')]:
            self.model(name, args)
            result = self.send(question="Create debit note ACC-PINV-2026-00123")
            self.assertIn("Invalid tool", result["text"])
            self.assertNotIn("id", result)
        self.write.assert_not_called()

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
