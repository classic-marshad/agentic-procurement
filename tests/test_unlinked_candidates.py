import json
import unittest
from unittest.mock import Mock, patch

from chat import model_tool, route, unlinked_overbilling_cases, warehouse_details
from app import agent


def row(po):
    from app.erpnext import poc
    return dict(zip(poc.FIELDS, [po, "Supplier", "Buyer", 1, 100, 1, 120,
                                 1, 20, 20, 20, 0, 20]))


class UnlinkedCandidateTests(unittest.TestCase):
    def test_clear_po_lists_continue_when_model_response_is_invalid(self):
        questions = (("show me 20 cases of overbilling scenario", 20),
                     ("I mean I need 10 POs", 10))
        with patch("chat.agent.enabled", return_value=True), \
             patch("chat.agent.respond", side_effect=agent.ModelError("The AI response could not be read. Please retry.")), \
             patch("chat.unlinked_overbilling_cases", return_value={"reply": {"rows": []}}) as candidates:
            for question, count in questions:
                with self.subTest(question=question):
                    route({"question": question})
                    self.assertEqual(candidates.call_args.args[0], count)
        self.assertEqual(candidates.call_count, 2)

    def test_rate_limit_does_not_trigger_unrequested_fallback_lookup(self):
        with patch("chat.agent.enabled", return_value=True), \
             patch("chat.agent.respond", side_effect=agent.ModelError("Both Groq models are rate limited.")), \
             patch("chat.unlinked_overbilling_cases") as candidates:
            with self.assertRaises(agent.ModelError):
                route({"question": "show me 20 cases of overbilling scenario"})
        candidates.assert_not_called()

    def test_default_po_details_never_read_full_erp_document(self):
        api = Mock()
        api.request.return_value = []
        detail = {"po_number": "CF25/PO1", "derived_invoice_rate": 1}
        with patch("chat.invoice_details") as invoice, patch("chat.ERPNext", return_value=api):
            invoice.invoke.return_value = [detail]
            result = warehouse_details("CF25/PO1")
        self.assertEqual(len(result["reply"]["rows"]), 1)
        api.invoice.assert_not_called()
        api.source.assert_not_called()
        self.assertTrue(all(call.kwargs["params"]["fields"] == '["name"]'
                            for call in api.request.call_args_list))

    def test_page_skips_prior_unlinked_results(self):
        api = Mock()
        api.request.return_value = []
        with patch("chat.ERPNext", return_value=api), patch("chat.get_overbilling_cases") as cases:
            cases.invoke.return_value = [row(f"CF25/PO{i}") for i in range(25)]
            result = unlinked_overbilling_cases(3, skip=20)
        self.assertEqual([item[0] for item in result["reply"]["rows"]],
                         ["CF25/PO20", "CF25/PO21", "CF25/PO22"])
        self.assertEqual(result["reply"]["columns"], [
            "po_number", "supplier_name", "buyer_name", "po_total_qty",
            "po_total_value_JOD", "invoice_value_JOD", "AP_Value_JOD",
            "paid_value_JOD", "overbilled_JOD", "debit_note_already_raised_JOD",
            "net_potential_recovery_JOD", "balance_payable_JOD"])
        self.assertTrue(all(len(item) == 12 for item in result["reply"]["rows"]))

    def test_model_cannot_read_erp_orders_for_unqualified_po_question(self):
        with patch("chat.unlinked_overbilling_cases", return_value={"reply": {"rows": []}}) as candidates, \
             patch("chat.ERPNext") as erp:
            model_tool({"question": "Could you find three purchase orders with potential recovery?"},
                       "list_orders", {"limit": 3}, "")
        candidates.assert_called_once_with(3)
        erp.assert_not_called()

    def test_default_query_returns_only_po_absent_from_erp(self):
        api = Mock()
        def request(kind, **kwargs):
            self.assertEqual(kwargs["params"]["fields"], '["name"]')
            filters = json.loads(kwargs["params"]["filters"])
            return [{"name": "existing"}] if any("CF25/PO1" in str(f) for f in filters) else []
        api.request.side_effect = request
        with patch("chat.select_rows", return_value=(["po_number", "supplier_name"],
             [["CF25/PO1", "A"], ["CF25/PO2", "B"]])), patch("chat.ERPNext", return_value=api):
            result = model_tool({"question": "Which purchase orders should we review?"},
                                "query_dataset", {"sql": "SELECT po_number, supplier_name FROM dbw_lakehouse_we_uat.platinum.vw_rpt_ap"}, "")
        self.assertEqual(result["reply"]["rows"], [["CF25/PO2", "B"]])
        self.assertEqual(result["selected"], "CF25/PO2")

    def test_model_selected_comparison_preserves_requested_limit(self):
        questions = (
            "I want to see debit note not created PO",
            "Show POs with no debit note draft",
            "Find 4 purchase orders without a debit note",
            "Which Databricks POs have no debit note in ERPNext?",
            "Show POs not in ERPNext",
        )
        with patch("chat.unlinked_overbilling_cases", return_value={"reply": {"source": "Databricks + ERPNext", "rows": []}}) as lookup:
            for question in questions:
                with self.subTest(question=question):
                    model_tool({"question": question}, "unlinked_overbilling_cases", {}, "")
                    self.assertEqual(lookup.call_args.args[0], 4 if "4 purchase" in question else 3)

    def test_enabled_route_defers_natural_language_to_model(self):
        with patch("chat.agent.enabled", return_value=True), \
             patch("chat.agent.respond", return_value={"reply": {"text": "ok"}}) as respond, \
             patch("chat.unlinked_overbilling_cases") as lookup:
            route({"question": "Which warehouse orders lack an accounting draft?"})
        respond.assert_called_once()
        lookup.assert_not_called()

    def test_skips_exact_po_invoice_and_existing_poc_and_paginates(self):
        batches = [[row(f"CF25/PO{i}") for i in range(25)], [row("CF25/PO25"), row("CF25/PO26")]]
        api = Mock()
        blocked = {"CF25/PO0", "CF25/PO1", "CF25/PO2"}

        def request(kind, **kwargs):
            filters = json.loads(kwargs["params"]["filters"])
            po = next((entry[-1] for entry in filters if entry[-2] == "=" and isinstance(entry[-1], str)
                       and entry[-1].startswith("CF25/")), None)
            if po is None:
                po = next((entry[-1][4:] for entry in filters if entry[-2] == "=" and isinstance(entry[-1], str)
                           and entry[-1].startswith("POC-CF25/")), None)
            return [{"name": "match"}] if po in blocked else []

        api.request.side_effect = request
        with patch("chat.ERPNext", return_value=api), patch("chat.get_overbilling_cases") as cases, patch("chat.poc.enabled", return_value=True):
            cases.invoke.side_effect = batches
            result = unlinked_overbilling_cases(3)
        self.assertEqual([r[0] for r in result["reply"]["rows"]],
                         ["CF25/PO3", "CF25/PO4", "CF25/PO5"])
        self.assertTrue(result["reply"]["poc"])
        self.assertNotIn("case", result)
        self.assertEqual(cases.invoke.call_count, 1)
        self.assertFalse(any(call.kwargs.get("json") for call in api.request.call_args_list))

    def test_erpnext_error_fails_closed(self):
        api = Mock()
        api.request.side_effect = RuntimeError("offline")
        with patch("chat.ERPNext", return_value=api), patch("chat.get_overbilling_cases") as cases:
            cases.invoke.return_value = [row("CF25/PO1")]
            result = unlinked_overbilling_cases(1)
        self.assertNotIn("rows", result["reply"])
        self.assertIn("Could not verify", result["reply"]["text"])


if __name__ == "__main__":
    unittest.main()
