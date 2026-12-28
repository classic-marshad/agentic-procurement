"""Synthetic workflow and privacy checks; no live ERPNext writes or mail."""
import os
import unittest
import uuid
from decimal import Decimal
from unittest.mock import patch

from app import agent
from app.ledgermind.assistant import answer
from app.ledgermind.store import Store
from app.ledgermind.workflow import LedgerMind, procurement_intelligence
from app.databricks.queries import OVERBILLING_SQL, DETAIL_SQL


def case(po, status="Ready", net="12.500"):
    return dict(id=po, po=po, supplier="Synthetic Supplier", invoice="INV-SYN",
                po_value_jod="100", invoice_value_jod="112.5", gross_jod=net,
                adjusted_jod="0", net_jod=net, currency="JOD", status=status,
                reason="", action_kind="poc")


class LedgerMindTests(unittest.TestCase):
    def setUp(self):
        self.path = os.path.join("instance", f"test_ledgermind_{uuid.uuid4().hex}.sqlite3")
        self.workflow = LedgerMind(Store(self.path))
        self.owner = "a" * 64
        self.workflow.store.upsert_case(case("CF25-SYN-1"))

    def tearDown(self):
        os.unlink(self.path)

    def test_financial_validation_rejects_inconsistent_amount(self):
        row = dict(po_number="CF25-SYN-2", supplier_name="Synthetic Supplier",
                   po_total_value=100, invoice_value=112,
                   po_total_value_JOD=100, invoice_value_JOD=112,
                   overbilled_JOD=12, debit_note_already_raised_JOD=2,
                   net_potential_recovery_JOD=12)
        with self.assertRaisesRegex(ValueError, "Inconsistent"):
            procurement_intelligence({"row": row})

    def test_discovery_uses_purchase_report_for_grn_verification(self):
        self.assertIn("AND ROUND(invoice_value, 2) > ROUND(po_total_value, 2)", OVERBILLING_SQL)
        self.assertIn("AND ROUND(invoice_value_JOD, 2) > ROUND(po_total_value_JOD, 2)", OVERBILLING_SQL)
        self.assertIn("AND po_total_qty = invoice_quantity", OVERBILLING_SQL)
        self.assertNotIn("AND po_total_qty = grn_qty", OVERBILLING_SQL)
        self.assertIn("sum(received) AS received", DETAIL_SQL)
        self.assertIn("upper(trim(c.supplier_name))", DETAIL_SQL)
        self.assertNotIn("p.line_count = 1", DETAIL_SQL)

    def test_store_persists_case_and_outcome(self):
        self.workflow.store.update_case("CF25-SYN-1", "Draft created", ref="DN-SYN-1")
        self.workflow.store.outcome("approval", "CF25-SYN-1", "draft", "created", "DN-SYN-1")
        reopened = Store(self.path)
        self.assertEqual(reopened.case("CF25-SYN-1")["draft_ref"], "DN-SYN-1")
        self.assertEqual(reopened.outcomes("approval")[0]["status"], "created")
        self.assertEqual([event["status"] for event in reopened.case_history("CF25-SYN-1")],
                         ["Ready", "Draft created"])

    def test_proposal_excludes_blocked_and_binds_amount(self):
        self.workflow.store.upsert_case(case("CF25-SYN-2", "Blocked"))
        proposal = self.workflow.propose(["CF25-SYN-1", "CF25-SYN-2"], "draft", self.owner)
        self.assertEqual(proposal["selected"], 2)
        self.assertEqual(len(proposal["excluded"]), 1)
        self.assertEqual(proposal["total_jod"], "12.500")

    def test_approval_executes_once_without_live_write(self):
        proposal = self.workflow.propose(["CF25-SYN-1"], "draft", self.owner)
        with patch.object(self.workflow, "_draft") as draft:
            result = self.workflow.execute(proposal["approval_id"], "draft", self.owner)
            draft.assert_called_once()
        self.assertEqual(result["outcomes"], [])
        with self.assertRaisesRegex(ValueError, "already used"):
            self.workflow.execute(proposal["approval_id"], "draft", self.owner)

    def test_approval_cannot_be_used_by_another_session(self):
        proposal = self.workflow.propose(["CF25-SYN-1"], "draft", self.owner)
        with patch.object(self.workflow, "_draft") as draft:
            with self.assertRaisesRegex(ValueError, "expired or already used"):
                self.workflow.execute(proposal["approval_id"], "draft", "b" * 64)
            draft.assert_not_called()
        self.assertEqual(self.workflow.store.approval(proposal["approval_id"])["state"], "pending")

    def test_changed_case_is_excluded_before_write(self):
        proposal = self.workflow.propose(["CF25-SYN-1"], "draft", self.owner)
        self.workflow.store.update_case("CF25-SYN-1", "Blocked", "Source changed")
        with patch.object(self.workflow, "_draft") as draft:
            result = self.workflow.execute(proposal["approval_id"], "draft", self.owner)
            draft.assert_not_called()
        self.assertEqual(result["outcomes"][0]["status"], "excluded")

    def test_expired_approval_is_rejected(self):
        proposal = self.workflow.propose(["CF25-SYN-1"], "draft", self.owner)
        with self.workflow.store.connect() as db:
            db.execute("UPDATE approvals SET expires='2000-01-01' WHERE id=?", (proposal["approval_id"],))
        with self.assertRaisesRegex(ValueError, "expired"):
            self.workflow.execute(proposal["approval_id"], "draft", self.owner)

    def test_partial_failure_and_unconfirmed_outcome(self):
        self.workflow.store.upsert_case(case("CF25-SYN-2"))
        proposal = self.workflow.propose(["CF25-SYN-1", "CF25-SYN-2"], "draft", self.owner)
        def draft(record, token):
            if record["id"].endswith("1"):
                raise ValueError("Known validation failure")
            raise RuntimeError("Draft unconfirmed; inspect ERPNext")
        with patch.object(self.workflow, "_draft", side_effect=draft):
            result = self.workflow.execute(proposal["approval_id"], "draft", self.owner)
        self.assertEqual([r["status"] for r in result["outcomes"]], ["failed", "unconfirmed"])
        self.assertEqual(self.workflow.store.case("CF25-SYN-2")["status"], "Unconfirmed")

    def test_reconciliation_connection_failure_blocks_case(self):
        from app.ledgermind.workflow import reconciliation
        with patch("app.ledgermind.workflow.invoice_details") as details:
            details.invoke.side_effect = OSError("offline")
            result = reconciliation({"case": case("CF25-SYN-1")})["case"]
        self.assertEqual(result["status"], "Blocked")
        self.assertIn("unavailable", result["reason"])

    def test_reconciliation_explains_ambiguous_purchase_rows(self):
        from app.ledgermind.workflow import reconciliation
        with patch("app.ledgermind.workflow.invoice_details") as details:
            details.invoke.return_value = [{"invoice_number": "A"}, {"invoice_number": "B"}]
            result = reconciliation({"case": case("CF25-SYN-1")})["case"]
        self.assertEqual(result["status"], "Candidate")
        self.assertIn("multiple rows", result["reason"])

    def test_po_aggregate_failure_reason_blocks_without_erp_write(self):
        from app.ledgermind.workflow import reconciliation
        with patch("app.ledgermind.workflow.invoice_details") as details, \
             patch("app.ledgermind.workflow.ERPNext") as erp:
            details.invoke.return_value = [{"reconciliation_valid": False,
                "reconciliation_reason": "Duplicate or conflicting purchase-report grain"}]
            result = reconciliation({"case": case("CF25-SYN-1")})["case"]
        self.assertEqual(result["status"], "Blocked")
        self.assertEqual(result["reason"], "Duplicate or conflicting purchase-report grain")
        erp.assert_not_called()

    def test_assistant_uses_only_persisted_facts(self):
        rows = self.workflow.cases()
        self.assertIn("JOD 12.500", answer("total recovery", rows))
        self.assertIn("JOD 12.500", answer("Which is the largest case?", rows))
        self.assertIn("CF25-SYN-1", answer("Show top PO cases", rows))
        self.assertIn("cannot answer", answer("Will the supplier agree?", rows))

    def test_external_model_transport_denies_data(self):
        with self.assertRaisesRegex(agent.ModelError, "disabled"):
            agent.groq_post(json={"messages": [{"content": "confidential supplier"}]})

    def test_approval_token_is_single_use(self):
        proposal = self.workflow.propose(["CF25-SYN-1"], "draft", self.owner)
        token = proposal["approval_id"]
        self.assertTrue(self.workflow.store.consume(token, "draft"))
        self.assertFalse(self.workflow.store.consume(token, "draft"))

    def test_duplicate_draft_status_is_not_eligible_again(self):
        self.workflow.store.update_case("CF25-SYN-1", "Draft created", ref="DN-SYN-1")
        with self.assertRaisesRegex(ValueError, "No eligible"):
            self.workflow.propose(["CF25-SYN-1"], "draft", self.owner)

    def test_changed_email_preview_never_sends(self):
        self.workflow.store.update_case("CF25-SYN-1", "Draft created", ref="DN-SYN-1")
        record = self.workflow.store.case("CF25-SYN-1")
        with patch.object(self.workflow, "email_preview", return_value={"subject":"changed"}), \
             patch("app.ledgermind.workflow.email.send") as send:
            with self.assertRaisesRegex(ValueError, "changed"):
                self.workflow._email(record, "approval", {"subject":"approved"})
            send.assert_not_called()

    def test_scan_discovers_ready_case_without_write(self):
        row = dict(po_number="CF25-SYN-2", supplier_name="Synthetic Supplier",
                   po_total_value=100, invoice_value=112.5,
                   po_total_value_JOD=100, invoice_value_JOD=112.5,
                   overbilled_JOD=12.5, debit_note_already_raised_JOD=0,
                   net_potential_recovery_JOD=12.5)
        detail = dict(invoice_number="INV-SYN", supplier_name="Synthetic Supplier",
                      article_code="ITEM-SYN", grn_number="GRN-SYN", invoice_quantity=100,
                      verified_grn_qty=100,
                      po_unit_value=1, derived_invoice_rate=1.125)
        with patch("app.ledgermind.workflow.get_overbilling_cases") as candidates, \
             patch("app.ledgermind.workflow.invoice_details") as details, \
             patch("app.ledgermind.workflow.ERPNext") as erp, \
             patch("app.erpnext.standalone.context", return_value={}), \
             patch("app.erpnext.standalone.references", return_value=[]):
            candidates.invoke.return_value = [row]
            details.invoke.return_value = [detail]
            erp.return_value.invoices_for_po.return_value = []
            with self.assertLogs("ledgermind", level="INFO") as logged:
                result = self.workflow.scan(background=False)
            erp.return_value.request.assert_not_called()
        self.assertNotIn("Synthetic Supplier", " ".join(logged.output))
        self.assertNotIn("CF25-SYN-2", " ".join(logged.output))
        self.assertEqual(result["scanned"], 1)
        self.assertEqual(self.workflow.store.case("CF25-SYN-2")["status"], "Ready")
        self.assertEqual(self.workflow.store.case("CF25-SYN-1")["status"], "Blocked")
        self.assertFalse(result["scan_limited"])

    def test_draft_revalidation_blocks_changed_amount(self):
        record = self.workflow.store.case("CF25-SYN-1")
        with patch("app.ledgermind.workflow.ERPNext"), \
             patch("app.ledgermind.workflow.poc.proposal", return_value={"case": {
                 "amount": Decimal("99"), "supplier": "Synthetic Supplier"}}), \
             patch("app.ledgermind.workflow.poc.create") as create:
            with self.assertRaisesRegex(ValueError, "changed"):
                self.workflow._draft(record, "approval")
            create.assert_not_called()


class LedgerMindApiTests(unittest.TestCase):
    def test_main_dashboard_and_session_bound_action(self):
        from chat import app
        client = app.test_client()
        page = client.get("/")
        self.assertEqual(page.status_code, 200)
        page.close()
        csrf = client.get("/ledger/session").json["csrf"]
        self.assertEqual(client.get("/ledger/cases").status_code, 200)
        self.assertEqual(client.post("/ledger/execute/draft/token", json={}).status_code, 403)
        with patch("app.ledgermind.api.service.execute", return_value={"outcomes":[],"cases":[]}) as execute:
            self.assertEqual(client.post("/ledger/execute/draft/token", json={},
                                         headers={"X-Ledger-CSRF": csrf}).status_code, 200)
            self.assertEqual(len(execute.call_args.args[2]), 64)

    def test_cross_origin_mutation_is_rejected(self):
        from chat import app
        client = app.test_client()
        csrf = client.get("/ledger/session").json["csrf"]
        response = client.post("/ledger/scan", json={}, headers={"X-Ledger-CSRF":csrf,
                               "Origin":"https://example.invalid"})
        self.assertEqual(response.status_code, 403)

    def test_case_routes_accept_slash_in_po_number(self):
        from chat import app
        with patch("app.ledgermind.api.service.store.case", return_value={"id":"CF25/PO1"}), \
             patch("app.ledgermind.api.service.store.case_history", return_value=[]) as history:
            client = app.test_client()
            client.get("/ledger/session")
            self.assertEqual(client.get("/ledger/history/CF25/PO1").status_code, 200)
            history.assert_called_once_with("CF25/PO1")


if __name__ == "__main__":
    unittest.main()
