"""Synthetic processing tests. Every ERPNext write and email is mocked."""
import os
import unittest
import uuid
from unittest.mock import Mock, patch

from app.ledgermind.processing import Processor
from app.ledgermind.store import Store
from app.ledgermind.assistant import answer, local_intent
from app.notifications.email import OutlookError


def ready(po):
    return dict(id=po, po=po, supplier="Synthetic Supplier", invoice="INV-SYN",
                erp_invoice="ERP-INV-SYN", po_value_jod="100", invoice_value_jod="112.5",
                gross_jod="12.5", adjusted_jod="0", net_jod="12.5", currency="JOD",
                status="Ready", reason="", action_kind="linked", po_unit_rate="1",
                invoice_unit_rate="1.125")


class ProcessingTests(unittest.TestCase):
    def setUp(self):
        self.path = os.path.join("instance", f"test_processing_{uuid.uuid4().hex}.sqlite3")
        self.store = Store(self.path)
        self.processor = Processor(self.store)
        self.po = "CF25-SYN-1"
        self.store.upsert_case(ready(self.po))
        self.owner = "a" * 64
        self.env = patch.dict(os.environ, {
            "LEDGERMIND_AUTO_PROCESS": "1", "ERPNEXT_BASE_URL": "http://localhost:8080",
            "INTERNAL_TEST_DOMAIN": "example.test", "SUPPLIER_TEST_EMAIL": "finance@example.test",
            "SUPPLIER_MAIL_PROVIDER": "outlook"})
        self.env.start()
        self.addCleanup(self.env.stop)
        self.source = dict(name="ERP-INV-SYN", docstatus=1, is_return=0,
                           supplier="SUP-SYN", company="Demo Co", currency="JOD",
                           credit_to="Payable JOD", items=[dict(name="LINE-SYN",
                           item_code="ITEM-SYN", uom="Nos", conversion_factor="1", qty="100",
                           expense_account="Expense JOD", cost_center="Main")])
        self.draft = dict(name="DN-SYN", doctype="Purchase Invoice", docstatus=0,
                          is_return=1, update_stock=0, return_against="ERP-INV-SYN",
                          supplier="SUP-SYN", company="Demo Co", currency="JOD",
                          credit_to="Payable JOD", grand_total="-12.5", net_total="-12.5",
                          items=[dict(purchase_invoice_item="LINE-SYN",
                                      item_code="ITEM-SYN", uom="Nos", conversion_factor="1",
                                      qty="-100", rate="0.125", amount="-12.5",
                                      expense_account="Expense JOD", cost_center="Main")])
        self.api = Mock()
        self.api.invoice.side_effect = lambda name: self.source if name == "ERP-INV-SYN" else self.draft
        self.api.adjustments.return_value = [dict(name="DN-SYN", docstatus=0)]
        self.api.submit_invoice.side_effect = lambda doc: self.draft.update(docstatus=1)
        self.api.submitted_pdf.return_value = b"%PDF-synthetic"
        self.patches = [
            patch("app.ledgermind.processing.ERPNext", return_value=self.api),
            patch.object(Processor, "_warehouse"),
            patch("app.ledgermind.processing.investigate", return_value={
                "po": self.po, "currency": "JOD", "amount": 12.5}),
            patch("app.ledgermind.processing.create_draft",
                  return_value="Verified draft DN-SYN | http://localhost:8080/draft"),
            patch("app.ledgermind.processing.email.send", return_value="Outlook"),
        ]
        self.mocked = [item.start() for item in self.patches]
        for item in self.patches:
            self.addCleanup(item.stop)

    def tearDown(self):
        os.unlink(self.path)

    def facts(self, po=None):
        case = self.store.case(po or self.po)
        return [dict(id=case["id"], net_jod=case["net_jod"], updated=case["updated"])]

    def test_individual_full_run_submits_then_sends(self):
        result = self.processor.start(self.facts(), self.owner, background=False)
        run = self.processor.status(result["run_id"], self.owner)
        self.assertIsNone(self.processor.status(result["run_id"], "b" * 64))
        self.assertEqual(run["state"], "Finished")
        self.assertEqual(run["cases"][0]["status"], "Completed")
        self.assertEqual(run["cases"][0]["docstatus"], 1)
        self.assertEqual(run["cases"][0]["email_status"], "accepted")
        self.mocked[-1].assert_called_once()
        self.assertEqual(self.mocked[-1].call_args.args[1], "finance@example.test")
        self.assertEqual(self.mocked[-1].call_args.kwargs["file"][1], b"%PDF-synthetic")
        self.assertEqual(self.store.case(self.po)["status"], "Completed")

    def test_standalone_full_run_does_not_require_original_erp_invoice(self):
        case = ready(self.po)
        case["action_kind"] = "standalone"
        case.pop("erp_invoice")
        self.store.upsert_case(case)
        with patch("app.ledgermind.processing.standalone.context", return_value={}), \
             patch("app.ledgermind.processing.standalone.references", return_value=[]), \
             patch("app.ledgermind.processing.standalone.create", return_value="DN-SYN") as create, \
             patch("app.ledgermind.processing.standalone.verify", return_value=self.draft) as verify:
            result = self.processor.start(self.facts(), self.owner, background=False)
        self.assertEqual(self.processor.status(result["run_id"], self.owner)["cases"][0]["status"], "Completed")
        create.assert_called_once()
        self.assertEqual(verify.call_count, 3)
        self.mocked[2].assert_not_called()
        self.mocked[3].assert_not_called()
        self.mocked[-1].assert_called_once()

    def test_multiple_cases_continue_after_one_blocked(self):
        other = "CF25-SYN-2"
        self.store.upsert_case(ready(other))
        facts = self.facts() + self.facts(other)
        def investigate_case(api, invoice):
            if self.store.case(self.po)["status"] == "Processing":
                raise ValueError("Source validation failed")
            return {"po": other, "currency": "JOD", "amount": 12.5}
        self.mocked[2].side_effect = investigate_case
        result = self.processor.start(facts, self.owner, background=False)
        statuses = [item["status"] for item in self.processor.status(result["run_id"], self.owner)["cases"]]
        self.assertEqual(statuses, ["Blocked", "Completed"])
        self.mocked[-1].assert_called_once()

    def test_submission_rejection_preserves_draft_and_no_email(self):
        self.api.submit_invoice.side_effect = ValueError("ERPNext rejected submission")
        result = self.processor.start(self.facts(), self.owner, background=False)
        item = self.processor.status(result["run_id"], self.owner)["cases"][0]
        self.assertEqual((item["status"], item["stage"], item["draft_ref"]),
                         ("Failed", "submission", "DN-SYN"))
        self.mocked[-1].assert_not_called()

    def test_account_mismatch_blocks_submission_and_email(self):
        self.draft["items"][0]["expense_account"] = "Wrong expense"
        self.processor.start(self.facts(), self.owner, background=False)
        case = self.store.case(self.po)
        self.assertEqual((case["status"], case["stage"]), ("Failed", "draft_verification"))
        self.api.submit_invoice.assert_not_called()
        self.mocked[-1].assert_not_called()

    def test_submission_unknown_is_not_retried(self):
        self.api.submit_invoice.side_effect = OSError("timeout")
        self.processor.start(self.facts(), self.owner, background=False)
        self.assertEqual(self.store.case(self.po)["status"], "Unconfirmed")
        with self.assertRaisesRegex(ValueError, "changed"):
            self.processor.start(self.facts(), self.owner, retry=True, background=False)
        self.api.submit_invoice.assert_called_once()
        self.mocked[-1].assert_not_called()

    def test_submission_response_without_submitted_readback_stops(self):
        self.api.submit_invoice.side_effect = lambda doc: None
        self.processor.start(self.facts(), self.owner, background=False)
        self.assertEqual(self.store.case(self.po)["status"], "Unconfirmed")
        self.mocked[-1].assert_not_called()

    def test_known_rejected_submission_retries_existing_draft(self):
        self.api.submit_invoice.side_effect = ValueError("ERPNext rejected submission")
        self.processor.start(self.facts(), self.owner, background=False)
        self.assertEqual(self.store.case(self.po)["stage"], "submission")
        self.api.submit_invoice.side_effect = lambda doc: self.draft.update(docstatus=1)
        result = self.processor.start(self.facts(), self.owner, retry=True, background=False)
        self.assertEqual(self.processor.status(result["run_id"], self.owner)["cases"][0]["status"], "Completed")
        self.mocked[3].assert_called_once()

    def test_pdf_failure_preserves_submitted_note_and_safe_retry(self):
        self.api.submitted_pdf.side_effect = RuntimeError("print unavailable")
        self.processor.start(self.facts(), self.owner, background=False)
        case = self.store.case(self.po)
        self.assertEqual((case["status"], case["stage"], case["docstatus"]),
                         ("Failed", "pdf", 1))
        self.mocked[-1].assert_not_called()
        self.api.submitted_pdf.side_effect = None
        self.api.submitted_pdf.return_value = b"%PDF-synthetic"
        result = self.processor.start(self.facts(), self.owner, retry=True, background=False)
        self.assertEqual(self.processor.status(result["run_id"], self.owner)["cases"][0]["status"], "Completed")
        self.api.submit_invoice.assert_called_once()

    def test_email_error_is_unconfirmed_and_not_resent(self):
        self.mocked[-1].side_effect = TimeoutError("mail timeout")
        self.processor.start(self.facts(), self.owner, background=False)
        self.assertEqual(self.store.case(self.po)["status"], "Unconfirmed")
        self.mocked[-1].assert_called_once()
        with self.assertRaisesRegex(ValueError, "changed"):
            self.processor.start(self.facts(), self.owner, retry=True, background=False)

    def test_definitive_email_rejection_retries_email_only(self):
        self.mocked[-1].side_effect = OutlookError("Provider rejected", not_sent=True)
        self.processor.start(self.facts(), self.owner, background=False)
        case = self.store.case(self.po)
        self.assertEqual((case["status"], case["stage"], case["docstatus"]),
                         ("Failed", "email_request", 1))
        self.mocked[-1].side_effect = None
        self.mocked[-1].return_value = "Outlook"
        result = self.processor.start(self.facts(), self.owner, retry=True, background=False)
        self.assertEqual(self.processor.status(result["run_id"], self.owner)["cases"][0]["status"], "Completed")
        self.api.submit_invoice.assert_called_once()
        self.mocked[3].assert_called_once()
        self.assertEqual(self.mocked[-1].call_count, 2)

    def test_duplicate_and_stale_selection_are_rejected(self):
        facts = self.facts()
        with self.assertRaisesRegex(ValueError, "duplicate"):
            self.processor.start(facts + facts, self.owner, background=False)
        facts[0]["net_jod"] = "13.000"
        with self.assertRaisesRegex(ValueError, "changed"):
            self.processor.start(facts, self.owner, background=False)
        self.mocked[3].assert_not_called()

    def test_disabled_flag_blocks_every_write(self):
        with patch.dict(os.environ, {"LEDGERMIND_AUTO_PROCESS": "0"}):
            with self.assertRaisesRegex(ValueError, "disabled"):
                self.processor.start(self.facts(), self.owner, background=False)
        self.mocked[3].assert_not_called()
        self.mocked[-1].assert_not_called()

    def test_standalone_poc_cannot_be_submitted(self):
        case = self.store.case(self.po)
        case["action_kind"] = "poc"
        self.store.upsert_case(case)
        self.processor.start(self.facts(), self.owner, background=False)
        self.assertEqual(self.store.case(self.po)["status"], "Blocked")
        self.mocked[3].assert_not_called()

    def test_restart_marks_inflight_case_unconfirmed(self):
        run_id = self.store.create_run(self.owner, self.facts())
        reopened = Store(self.path)
        self.assertEqual(reopened.case(self.po)["status"], "Unconfirmed")
        self.assertEqual(reopened.run(run_id, self.owner)["state"], "Interrupted")

    def test_concurrent_start_rejected_atomically(self):
        self.store.create_run(self.owner, self.facts())
        with self.assertRaisesRegex(ValueError, "changed|already processing"):
            self.processor.start(self.facts(), self.owner, background=False)
        self.mocked[3].assert_not_called()


class ProcessingApiTests(unittest.TestCase):
    def test_session_and_csrf_gate_processing(self):
        from chat import app
        client = app.test_client()
        session = client.get("/ledger/session").get_json()
        with patch("app.ledgermind.api.processor.start", return_value={"run_id": "synthetic"}) as start:
            self.assertEqual(client.post("/ledger/runs", json={"cases": []}).status_code, 403)
            self.assertEqual(client.post("/ledger/runs", json={"cases": []},
                            headers={"X-Ledger-CSRF": "wrong"}).status_code, 403)
            response = client.post("/ledger/runs", json={"cases": []},
                                   headers={"X-Ledger-CSRF": session["csrf"]})
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.get_json()["run_id"], "synthetic")
            start.assert_called_once()

    def test_run_status_is_bound_to_browser_session(self):
        from chat import app
        client = app.test_client()
        client.get("/ledger/session")
        with patch("app.ledgermind.api.processor.status", return_value=None):
            self.assertEqual(client.get("/ledger/runs/unknown").status_code, 404)


class AssistantPrivacyTests(unittest.TestCase):
    def test_external_model_url_is_denied_before_transport(self):
        with patch.dict(os.environ, {"LEDGERMIND_LOCAL_LLM_URL": "https://api.groq.com/api/generate",
                                  "LEDGERMIND_LOCAL_LLM_MODEL": "anything"}), \
             patch("app.ledgermind.assistant.requests.Session") as session:
            self.assertIsNone(local_intent("confidential supplier question"))
            session.assert_not_called()

    def test_local_model_classifies_intent_without_case_data(self):
        row = ready("CF25-SYN-1")
        response = Mock()
        response.json.return_value = {"response": '{"intent":"largest_case"}'}
        with patch.dict(os.environ, {"LEDGERMIND_LOCAL_LLM_URL": "http://127.0.0.1:11434/api/generate",
                                  "LEDGERMIND_LOCAL_LLM_MODEL": "local-synthetic"}), \
             patch("app.ledgermind.assistant.requests.Session") as session:
            session.return_value.post.return_value = response
            result = answer("Which item leads the queue?", [row])
            self.assertIn("CF25-SYN-1", result)
            payload = session.return_value.post.call_args.kwargs["json"]
            self.assertNotIn("Synthetic Supplier", payload["prompt"])
            self.assertNotIn("12.5", payload["prompt"])

    def test_grounded_operational_answers(self):
        row = ready("CF25-SYN-1")
        row.update(status="Completed", docstatus=1, email_status="accepted")
        latest = {"state": "Finished", "cases": [{"status": "Completed"}]}
        self.assertIn("1 debit notes", answer("How many debit notes have been submitted?", [row]))
        self.assertIn("Completed: 1", answer("What happened during the latest processing run?", [row], latest))
        self.assertIn("Synthetic Supplier", answer("Which supplier has the highest overbilling?", [row]))


class RevalidationTests(unittest.TestCase):
    def test_changed_purchase_report_article_blocks_processing(self):
        case = ready("CF25-SYN-1")
        case.update(article="ITEM-SYN", grn="GRN-SYN", quantity="100")
        warehouse = dict(po_number=case["po"], supplier_name=case["supplier"],
                         po_total_value=100, invoice_value=112.5,
                         po_total_value_JOD=100, invoice_value_JOD=112.5,
                         overbilled_JOD=12.5, debit_note_already_raised_JOD=0,
                         net_potential_recovery_JOD=12.5)
        detail = dict(invoice_number="INV-SYN", supplier_name="Synthetic Supplier",
                      article_code="ITEM-SYN", grn_number="GRN-SYN", invoice_quantity=100,
                      verified_grn_qty=100, po_unit_value=1, derived_invoice_rate=1.125)
        with patch("app.ledgermind.processing.get_overbilling_cases") as candidates, \
             patch("app.ledgermind.processing.invoice_details") as details:
            candidates.invoke.return_value = [warehouse]
            details.invoke.return_value = [detail]
            Processor._warehouse(case)
            details.invoke.return_value = [{**detail, "article_code": "OTHER-ITEM"}]
            with self.assertRaisesRegex(ValueError, "changed or is ambiguous"):
                Processor._warehouse(case)
