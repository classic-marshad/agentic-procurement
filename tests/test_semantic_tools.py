import json
import unittest
from unittest.mock import Mock, patch

from app import agent
from chat import model_tool


class SemanticToolTests(unittest.TestCase):
    def test_groq_tool_use_failure_uses_semantic_intent(self):
        failed = Mock(status_code=400)
        failed.json.return_value = {"error": {"code": "tool_use_failed", "failed_generation": "Hello!"}}
        success = Mock(status_code=200)
        success.json.return_value = {"choices": [{"message": {"content": '{"tool":"answer_directly","arguments":{}}'}}]}
        with patch.dict("os.environ", GROQ_API_KEY="test"), \
             patch("app.agent.groq_post", side_effect=[failed, success]) as post:
            answer = agent.complete([{"role": "user", "content": "hlo"}],
                                    tools=agent.SCHEMAS, tool_choice="required")
        self.assertEqual(answer["content"], "Hello!")
        self.assertEqual(post.call_count, 2)
        self.assertEqual(post.call_args.kwargs["json"]["response_format"], {"type": "json_object"})

    def test_short_email_request_falls_back_to_preview_tool(self):
        failed = Mock(status_code=400)
        failed.json.return_value = {"error": {"code": "tool_use_failed", "failed_generation": "I cannot send."}}
        classified = Mock(status_code=200)
        classified.json.return_value = {"choices": [{"message": {"content":
            '{"tool":"prepare_supplier_email","arguments":{"selected_document":""}}'}}]}
        with patch.dict("os.environ", GROQ_API_KEY="test"), \
             patch("app.agent.groq_post", side_effect=[failed, classified]):
            message = agent.complete([{"role": "user", "content": "Send Email"}],
                                     tools=agent.SCHEMAS, tool_choice="required")
        self.assertEqual(message["tool_calls"][0]["function"]["name"], "prepare_supplier_email")
        self.assertEqual(message["tool_calls"][0]["function"]["arguments"], "{}")

    def test_percentage_tool_validates_model_arguments(self):
        good = {"min_percent": 0, "max_percent": 3,
                "include_max": False, "group_by": "po", "limit": 3}
        call = {"id": "one", "function": {"name": "overbilling_percentage",
                                         "arguments": json.dumps(good)}}
        self.assertEqual(agent.arguments(call, "3 POs below 3%"),
                         ("overbilling_percentage", good))
        for bad in ({**good, "group_by": "table"}, {**good, "include_max": "false"},
                    {**good, "min_percent": "0"}):
            with self.subTest(bad=bad):
                call["function"]["arguments"] = json.dumps(bad)
                with self.assertRaises(agent.ModelError):
                    agent.arguments(call, "3 POs below 3%")

    def test_po_percentage_result_shows_verified_rows(self):
        rows = [{"po_number": "CF25/PO1", "supplier_name": "Supplier",
                 "overbilling_pct": 2.5, "net_potential_recovery_JOD": 25,
                 "po_total_value": 1000, "invoice_value": 1025}]
        args = {"min_percent": 0, "max_percent": 3,
                "include_max": False, "group_by": "po", "limit": 3}
        with patch("chat.percentage_cases", return_value=rows) as query, \
             patch("chat.exclude_linked_po_rows", return_value=rows):
            result = model_tool({"question": "show 3 POs with less than 3% overbilling case"},
                                "overbilling_percentage", args, "")
        query.assert_called_once_with(0, 3, False, "po", 50)
        self.assertEqual(result["reply"]["rows"][0][0], "CF25/PO1")
        self.assertIn("less than 3%", result["reply"]["text"])

    def test_supplier_percentage_filters_before_grouping(self):
        from app.databricks.client import percentage_cases
        with patch("app.databricks.client.query", return_value=[]) as query:
            percentage_cases(10, 15, True, "supplier", 5)
        sql, params = query.call_args.args
        self.assertIn("WHERE overbilling_pct >= :min_percent", sql)
        self.assertLess(sql.index("WHERE overbilling_pct >= :min_percent"),
                        sql.index("GROUP BY supplier_name"))
        self.assertEqual(params["max_percent"], 15)
        self.assertEqual(params["include_max"], 1)


if __name__ == "__main__":
    unittest.main()
