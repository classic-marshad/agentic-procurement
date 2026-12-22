import json
import unittest
from unittest.mock import Mock, patch

from chat import model_tool, route, unlinked_overbilling_cases


def row(po):
    from app.erpnext import poc
    return dict(zip(poc.FIELDS, [po, "Supplier", "Buyer", 1, 100, 1, 120,
                                 1, 20, 20, 20, 0, 20]))


class UnlinkedCandidateTests(unittest.TestCase):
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
