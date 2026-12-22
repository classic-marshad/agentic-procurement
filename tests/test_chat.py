import unittest
from unittest.mock import Mock, patch

from app.erpnext.sample import Sample
from chat import app


class ChatTests(unittest.TestCase):
    def test_email_html_escapes_supplier_name(self):
        from app.notifications.email import poc_email_html
        message = poc_email_html("CF25/PO1", "A&B <Ltd>", "DRAFT-1", 42)
        self.assertIn("A&amp;B &lt;Ltd&gt;", message)
        self.assertNotIn("<Ltd>", message)

    def test_edited_html_uses_approved_body_and_escapes_it(self):
        from app.notifications.email import poc_email_html
        body = "Dear team,\n\nPlease review CF25/PO1 and DRAFT-1 for JOD 42.00. <script>alert(1)</script>\n\nInternal test only. No supplier has been contacted."
        html = poc_email_html("CF25/PO1", "Example", "DRAFT-1", 42, body)
        self.assertIn("Please review CF25/PO1", html)
        self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt;", html)
        self.assertNotIn("<script>", html)
        self.assertIn("background-color:#163b63", html)
        self.assertEqual(html.count("Internal test only. No supplier has been contacted."), 1)

    def setUp(self):
        self.enterContext(patch.dict("os.environ", GROQ_API_KEY="", SMTP_HOST="", SUPPLIER_MAIL_PROVIDER="smtp"))
        self.client = app.test_client()
        self.client.get("/").close()
        api = Mock(wraps=Sample())
        api.link = Mock(return_value="http://localhost/test")
        api.original = api.invoice("INV-1")
        api.original["name"] = "ACC-PINV-2026-00123"
        self.api = api
        self.enterContext(patch("chat.ERPNext", return_value=api))
        self.enterContext(patch("chat.exclude_linked_po_rows", side_effect=lambda rows, _: rows))
        self.cases = self.enterContext(patch("chat.get_overbilling_cases"))
        self.cases.invoke.return_value = []
        self.write = self.enterContext(patch("chat.create_draft", return_value="Verified | http://localhost/test"))

    def send(self, **body):
        return self.client.post("/chat", json=body, headers={"X-Local-Chat": "1"}).get_json()

    def test_progress_reports_real_erpnext_step(self):
        request_id = "e7ff8fb0-49b6-4bb6-b4a8-19c04f6054be"
        self.send(question="List ERPNext invoices", request_id=request_id)
        response = self.client.get("/chat/progress/" + request_id,
                                   headers={"X-Local-Chat": "1"})
        self.assertEqual(response.status_code, 200)
        self.assertIn("Reading recent purchase invoice records in ERPNext",
                      response.get_json()["steps"])
        self.assertEqual(self.client.get("/chat/progress/" + request_id).status_code, 403)

    def test_explicit_erpnext_po_count_reports_visible_rows(self):
        self.api.recent = Mock(return_value=[{
            "name": "PUR-ORD-1", "supplier": "Demo", "status": "Completed",
            "currency": "INR", "grand_total": 1000}])
        reply = self.send(question="show 3 ERPNext POs")
        self.api.recent.assert_called_once_with("Purchase Order", limit=3)
        self.assertEqual(reply["source"], "ERPNext")
        self.assertEqual(len(reply["rows"]), 1)
        self.assertIn("1 of the 3 requested", reply["text"])

    def test_databricks_invoice_count_reaches_query(self):
        with patch("chat.select_rows", return_value=(["po_number", "invoice_number", "supplier_name", "invoice_date"],
                                                     [["CF25/PO1", "INV-1", "Supplier", "2025-01-01"]])) as query:
            reply = self.send(question="show 3 invoices from Databricks")
        self.assertEqual(reply["source"], "Databricks")
        self.assertEqual(reply["rows"][0][1], "INV-1")
        self.assertIn("LIMIT 3", query.call_args.args[0])

    def test_unqualified_invoice_list_uses_purchasing_report_without_erpnext_read(self):
        self.api.recent = Mock(return_value=[])
        with patch("chat.select_rows", return_value=(["po_number", "invoice_number", "supplier_name", "invoice_date"],
                                                     [["CF25/PO1", "DBX-1", "Supplier", "2025-01-01"]])):
            reply = self.send(question="List invoices")
        self.assertEqual(reply["source"], "Databricks")
        self.assertIn("invoice references", reply["text"])
        self.assertEqual(reply["rows"][0][1], "DBX-1")
        self.api.recent.assert_not_called()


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
        request_id = "d7d1aab2-d379-4baa-8da6-047c5d50d26e"
        reply = self.send(question="Anything unusual on ERPNext ACC-PINV-2026-00123?",
                          request_id=request_id)
        self.assertIn("rate difference", reply["summary"])
        tool = post.call_args.kwargs["json"]["messages"][-1]
        self.assertEqual(tool["role"], "tool")
        self.assertIn("10,000", tool["content"])
        self.assertNotIn("localhost", tool["content"])
        steps = self.client.get("/chat/progress/" + request_id,
                                headers={"X-Local-Chat": "1"}).get_json()["steps"]
        self.assertTrue(any("Groq" in step for step in steps))
        self.assertTrue(any("ERPNext" in step for step in steps))
        self.write.assert_not_called()

    def test_model_routes_plain_language_list(self):
        post = self.model("list_orders", '{"limit": 3}')
        self.api.recent = Mock(return_value=[{"name": "PUR-ORD-1", "supplier": "Demo",
                                              "status": "Open", "currency": "INR", "grand_total": 10}])
        reply = self.send(question="Could you show me three ERPNext purchase orders?")
        self.assertEqual(reply["source"], "ERPNext")
        self.api.recent.assert_called_once_with("Purchase Order", limit=3)
        self.assertTrue(post.called)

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
        with patch("chat.select_rows", return_value=(["po_number", "invoice_number"], [])):
            reply = self.send(question="What invoices are visible?")
        self.assertTrue(reply["uncertain"])
        self.assertNotIn("summary", reply)
        post.assert_called_once()

    def test_investigation_without_id_and_followup(self):
        self.api.recent = Mock(return_value=[self.api.original])
        post = self.model("investigate")
        proposal = self.send(question="Find an overcharged ERPNext invoice")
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
        reply = self.send(question="Review the first ERPNext invoice")
        self.assertEqual(reply["tool"], "list_invoices → review")
        self.assertIn("10,000", reply["text"])
        self.write.assert_not_called()

    def test_existing_poc_email_is_internal_and_preview_only(self):
        from app.erpnext.fields import LABELS, key
        self.api.original.update(docstatus=0, is_return=1, bill_no="POC-CF25/PO1",
            custom_dbx_po_number="CF25/PO1", custom_dbx_supplier_name="Demo Supplier",
            custom_dbx_net_potential_recovery_jod=42, currency="JOD", grand_total=-42)
        for field in LABELS:
            self.api.original.setdefault(key(field), 1 if field not in ("po_number", "supplier_name", "buyer_name") else
                                         {"po_number": "CF25/PO1", "supplier_name": "Demo Supplier",
                                          "buyer_name": "Buyer"}[field])
        with patch.dict("os.environ", SMTP_HOST="", INTERNAL_TEST_DOMAIN="example.test",
                        SUPPLIER_TEST_EMAIL="me@example.test"), patch("chat.email.send") as send:
            reply = self.send(question="Preview supplier email for ACC-PINV-2026-00123")
            self.assertEqual(reply["preview"]["address"], "me@example.test")
            self.assertIn("JOD 42.00", reply["preview"]["body"])
            self.assertIn("Draft debit note for review", reply["preview"]["html"])
            self.assertIn("JOD 42.00", reply["preview"]["html"])
            self.assertNotIn("email_id", reply)
            for question in ("send a mail", "send email", "send a mail to supplier for this draft"):
                followup = self.send(question=question)
                self.assertEqual(followup["preview"]["address"], "me@example.test")
                self.assertIn("Nothing has been sent", followup["text"])
            with patch("chat.poc.existing", return_value="ACC-PINV-2026-00123"):
                self.assertIn("preview", self.send(question="send a mail for CF25/PO1"))
            self.assertNotIn("preview", self.send(question="send email to someone@outside.test"))
            self.api.original["docstatus"] = 1
            self.assertNotIn("preview", self.send(question="Preview supplier email for ACC-PINV-2026-00123"))
            send.assert_not_called()
            self.write.assert_not_called()

    def test_email_without_selected_draft_lists_choices(self):
        self.api.recent = Mock(return_value=[])
        reply = self.send(question="send a mail")
        self.assertIn("Choose an unposted POC draft", reply["text"])
        self.assertNotIn("preview", reply)
        self.write.assert_not_called()

    def test_outlook_test_is_approved_once_and_bound_to_preview(self):
        from app.erpnext.fields import LABELS, key
        self.api.original.update(docstatus=0, is_return=1, bill_no="POC-CF25/PO1",
            custom_dbx_po_number="CF25/PO1", custom_dbx_supplier_name="Demo Supplier",
            custom_dbx_net_potential_recovery_jod=42, currency="JOD", grand_total=-42)
        for field in LABELS:
            self.api.original.setdefault(key(field), 1 if field not in ("po_number", "supplier_name", "buyer_name") else
                                         {"po_number": "CF25/PO1", "supplier_name": "Demo Supplier",
                                          "buyer_name": "Buyer"}[field])
        with patch.dict("os.environ", SUPPLIER_MAIL_PROVIDER="outlook", INTERNAL_TEST_DOMAIN="example.test",
                        SUPPLIER_TEST_EMAIL="me@example.test"), patch("app.notifications.email.subprocess.run") as run:
            run.return_value.returncode = 0
            thread = "2e508fb3-55df-4d64-8c51-697442b1f390"
            reply = self.send(question="Preview supplier email for ACC-PINV-2026-00123", thread=thread)
            self.assertEqual(reply["mail_provider"], "Outlook")
            run.assert_not_called()
            path = f"/email-attachment/{reply['email_id']}?thread={thread}"
            self.assertEqual(self.client.get(path).status_code, 403)
            pdf = self.client.get(path, headers={"X-Local-Chat":"1"})
            self.assertEqual(pdf.status_code, 200)
            self.assertTrue(pdf.data.startswith(b"%PDF"))
            result = self.send(email_id=reply["email_id"], decision="approve",
                               address="other@example.test", thread=thread)
            self.assertEqual(result["email_result"]["status"], "accepted")
            self.assertIn("additional time", result["text"])
            self.assertIn("UTC", result["email_result"]["submitted_utc"])
            self.assertNotIn("Graph", result["text"])
            self.send(email_id=reply["email_id"], decision="approve", thread=thread)
            self.assertEqual(self.client.get(path, headers={"X-Local-Chat":"1"}).status_code, 404)
            run.assert_called_once()
            self.assertIn(b"me@example.test", run.call_args.kwargs["input"])
            self.assertNotIn(b"other@example.test", run.call_args.kwargs["input"])
            self.assertIn(b"JVBER", run.call_args.kwargs["input"])
            self.assertIn(b'"html": "<!doctype html>', run.call_args.kwargs["input"])
            import subprocess
            self.assertEqual(run.call_args.kwargs["creationflags"],
                             getattr(subprocess, "CREATE_NO_WINDOW", 0))
            self.write.assert_not_called()

    def test_edit_and_ai_improve_email_before_approved_send(self):
        from app.erpnext.fields import LABELS, key
        self.api.original.update(docstatus=0, is_return=1, bill_no="POC-CF25/PO1",
            custom_dbx_po_number="CF25/PO1", custom_dbx_supplier_name="Demo Supplier",
            custom_dbx_net_potential_recovery_jod=42, currency="JOD", grand_total=-42)
        for field in LABELS:
            self.api.original.setdefault(key(field), 1 if field not in ("po_number", "supplier_name", "buyer_name") else
                                         {"po_number": "CF25/PO1", "supplier_name": "Demo Supplier",
                                          "buyer_name": "Buyer"}[field])
        thread = "2e508fb3-55df-4d64-8c51-697442b1f390"
        with patch.dict("os.environ", SMTP_HOST="test", SMTP_FROM="from@example.test",
                        INTERNAL_TEST_DOMAIN="example.test", SUPPLIER_TEST_EMAIL="me@example.test"), \
             patch("chat.email.send") as send, patch("chat.agent.complete") as complete:
            preview = self.send(question="Prepare supplier email for ACC-PINV-2026-00123", thread=thread)
            self.assertEqual(preview["mail_provider"], "SMTP")
            self.assertEqual(preview["preview"]["address"], "me@example.test")
            self.assertIn("email_id", preview)
            invalid = self.send(email_id=preview["email_id"], decision="approve", thread=thread,
                                subject="Review", body="Please see attached")
            self.assertIn("Keep the exact PO", invalid["text"])
            self.assertEqual(invalid["email_id"], preview["email_id"])
            self.assertEqual(invalid["preview"]["body"], "Please see attached")
            send.assert_not_called()
            revised = preview["preview"]["body"].replace("Please confirm whether", "Could you please confirm whether")
            complete.return_value = {"content": revised}
            improved = self.client.post("/email-improve", json={
                "thread": thread, "email_id": preview["email_id"],
                "subject": "Please review the draft", "body": preview["preview"]["body"]},
                headers={"X-Local-Chat": "1"})
            self.assertEqual(improved.status_code, 200)
            self.assertEqual(improved.get_json()["body"], revised)
            send.assert_not_called()
            sent = self.send(email_id=preview["email_id"], decision="approve", thread=thread,
                             subject="Please review the draft", body=revised)
            self.assertEqual(sent["email_result"]["status"], "accepted")
            self.assertEqual(send.call_args.args[:4],
                             ("SUPPLIER", "me@example.test", "Please review the draft", revised))
            html = send.call_args.kwargs["html_body"]
            self.assertIn("Could you please confirm whether", html)
            self.assertIn("background-color:#163b63", html)
            self.assertIn("JOD 42.00", html)
            self.assertTrue(send.call_args.kwargs["file"][1].startswith(b"%PDF"))
            self.assertIn("already handled", self.send(email_id=preview["email_id"],
                                                         decision="approve", thread=thread)["text"])
            send.assert_called_once()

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
        self.send(question="Review ERPNext ACC-PINV-2026-00123")
        post = self.model("propose")
        result = self.send(question="Can you draft the correction for that one?")
        self.write.assert_not_called()
        self.send(id=result["id"], decision="approve")
        self.write.assert_called_once()
        post.assert_called_once()

    def test_model_cannot_write_or_supply_arguments(self):
        self.send(question="Review ERPNext ACC-PINV-2026-00123")
        for name, args in [("create_draft", "{}"), ("propose", '{"approved":true}')]:
            self.model(name, args)
            result = self.send(question="Can you draft the correction for that one?")
            self.assertIn("Invalid tool", result["text"])
            self.assertNotIn("id", result)
        self.write.assert_not_called()

    def test_resume_once(self):
        r = self.send(question="Review ERPNext ACC-PINV-2026-00123")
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
        self.cases.invoke.return_value = [{"po_number": "CF25/PO1", "supplier_name": "Steel",
                                           "net_potential_recovery_JOD": 42}]
        self.assertEqual(self.send(question="Which suppliers overbilled us?")["rows"][0][0], "Steel")
        self.write.assert_not_called()

    def test_databricks_clears_previous_selection(self):
        self.send(question="Review ERPNext ACC-PINV-2026-00123")
        self.assertEqual(self.send(question="show me the power billing")["source"], "Databricks")
        self.api.recent = Mock(return_value=[])
        r = self.send(question="Create a debit note")
        self.api.recent.assert_called_once_with("Purchase Invoice")
        self.assertNotIn("id", r)
        self.write.assert_not_called()

    def test_list_drafts(self):
        self.api.recent = Mock(return_value=[])
        self.send(question="show ERPNext draft debit notes")
        self.api.recent.assert_called_once_with("Debit Note")

    def test_no_reuse_after_new_request(self):
        r = self.send(question="Create debit note ACC-PINV-2026-00123")
        self.send(question="help")
        self.send(id=r["id"], decision="approve")
        self.write.assert_not_called()
