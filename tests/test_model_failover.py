import unittest
from unittest.mock import Mock, patch

from app import agent


def response(status, message=None, retry=None):
    headers = {} if retry is None else {"retry-after": str(retry)}
    result = Mock(status_code=status, headers=headers)
    result.json.return_value = {"choices": [{"message": message or {"content": "ok"}}]}
    return result


class GroqFailoverTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict("os.environ", GROQ_API_KEY="secret-for-test"))
        self.enterContext(patch.object(agent, "MODEL", "openai/gpt-oss-120b"))
        self.enterContext(patch.object(agent, "FALLBACK_MODEL", "openai/gpt-oss-20b"))

    def test_long_rate_limit_uses_fallback_for_same_request(self):
        with patch("app.agent.groq_post", side_effect=[response(429, retry=60), response(200)]) as post, \
             patch("app.agent.sleep") as sleep:
            message = agent.complete([{"role": "user", "content": "hello"}])
        self.assertEqual(message["content"], "ok")
        self.assertEqual(message["_model"], "openai/gpt-oss-20b")
        self.assertEqual([call.kwargs["json"]["model"] for call in post.call_args_list],
                         ["openai/gpt-oss-120b", "openai/gpt-oss-20b"])
        sleep.assert_not_called()

    def test_invalid_primary_message_uses_fallback_model_once(self):
        invalid = response(200)
        invalid.json.return_value = {"choices": []}
        with patch("app.agent.groq_post", side_effect=[invalid, response(200, {"content": "Ready"})]) as post:
            message = agent.complete([{"role": "user", "content": "Show cases"}])
        self.assertEqual(message["content"], "Ready")
        self.assertEqual(message["_model"], "openai/gpt-oss-20b")
        self.assertEqual([call.kwargs["json"]["model"] for call in post.call_args_list],
                         ["openai/gpt-oss-120b", "openai/gpt-oss-20b"])

    def test_invalid_both_models_stops_after_two_requests(self):
        invalid = response(200)
        invalid.json.return_value = {"choices": []}
        with patch("app.agent.groq_post", side_effect=[invalid, invalid]) as post:
            with self.assertRaisesRegex(agent.ModelError, "AI response could not be read"):
                agent.complete([{"role": "user", "content": "Show cases"}])
        self.assertEqual(post.call_count, 2)

    def test_short_retry_after_retries_once_on_primary(self):
        with patch("app.agent.groq_post", side_effect=[response(429, retry=1), response(200)]) as post, \
             patch("app.agent.sleep") as sleep:
            message = agent.complete([{"role": "user", "content": "hello"}])
        self.assertEqual(message["_model"], "openai/gpt-oss-120b")
        self.assertEqual(post.call_count, 2)
        sleep.assert_called_once_with(1.0)

    def test_both_limited_reports_earliest_known_retry(self):
        with patch("app.agent.groq_post", side_effect=[response(429, retry=12), response(429, retry=5)]) as post, \
             patch("app.agent.time", return_value=100), patch("app.agent.sleep") as sleep:
            with self.assertRaisesRegex(agent.ModelError, r"Both Groq models.*Retry after 5 seconds"):
                agent.complete([{"role": "user", "content": "hello"}])
        self.assertEqual(post.call_count, 2)
        sleep.assert_not_called()

    def test_both_limited_without_retry_header_reports_unknown_wait(self):
        with patch("app.agent.groq_post", side_effect=[response(429), response(429)]) as post:
            with self.assertRaisesRegex(agent.ModelError, r"Both Groq models.*retry later"):
                agent.complete([{"role": "user", "content": "hello"}])
        self.assertEqual(post.call_count, 2)

    def test_model_retry_after_completed_tool_does_not_replay_tool(self):
        call = {"id": "one", "type": "function",
                "function": {"name": "propose", "arguments": '{"document":"ACC-PINV-1"}'}}
        first = response(200, {"content": None, "tool_calls": [call]})
        final = response(200, {"content": "Draft created and ready for review."})
        state = {"question": "prepare debit note for ACC-PINV-1", "history": [],
                 "previous": "", "choices": []}
        execute = Mock(return_value={"reply": {"source": "ERPNext", "text": "Draft created",
                                               "columns": ["Draft"], "rows": [["ACC-PINV-1"]]}})
        with patch("app.agent.groq_post", side_effect=[first, response(429, retry=30), final]) as post:
            result = agent.respond(state, execute)
        execute.assert_called_once_with("propose", {"document": "ACC-PINV-1"}, "")
        self.assertEqual(post.call_count, 3)
        self.assertEqual(result["reply"]["summary"], "Draft created and ready for review.")

    def test_fallback_stays_selected_after_tool_call(self):
        call = {"id": "one", "type": "function",
                "function": {"name": "list_invoices", "arguments": "{}"}}
        state = {"question": "List invoices", "history": [], "previous": "", "choices": []}
        execute = Mock(return_value={"reply": {"source": "ERPNext", "text": "One invoice",
                                               "columns": ["Invoice"], "rows": [["INV-1"]]}})
        responses = [response(429, retry=30),
                     response(200, {"content": None, "tool_calls": [call]}),
                     response(200, {"content": "One invoice is visible."})]
        with patch("app.agent.groq_post", side_effect=responses) as post:
            agent.respond(state, execute)
        self.assertEqual([c.kwargs["json"]["model"] for c in post.call_args_list],
                         ["openai/gpt-oss-120b", "openai/gpt-oss-20b", "openai/gpt-oss-20b"])
        execute.assert_called_once()

    def test_both_limited_after_tool_stops_without_replaying_action(self):
        call = {"id": "one", "type": "function",
                "function": {"name": "propose", "arguments": '{"document":"ACC-PINV-1"}'}}
        state = {"question": "prepare debit note for ACC-PINV-1", "history": [],
                 "previous": "", "choices": []}
        execute = Mock(return_value={"reply": {"source": "ERPNext", "text": "Draft created",
                                               "columns": ["Draft"], "rows": [["ACC-PINV-1"]]}})
        responses = [response(200, {"content": None, "tool_calls": [call]}),
                     response(429, retry=12), response(429, retry=5)]
        with patch("app.agent.groq_post", side_effect=responses), patch("app.agent.time", return_value=100):
            result = agent.respond(state, execute)
        execute.assert_called_once()
        self.assertIn("Retry after 5 seconds", result["reply"]["warning"])

    def test_logs_model_and_rate_headers_without_request_data(self):
        limited = response(429, retry=60)
        limited.headers["x-ratelimit-remaining-tokens"] = "0"
        with patch("app.agent.groq_post", side_effect=[limited, response(200)]), \
             self.assertLogs(agent.logger, level="INFO") as logs:
            agent.complete([{"role": "user", "content": "JOD 99 confidential"}])
        combined = " ".join(logs.output)
        self.assertIn("openai/gpt-oss-120b", combined)
        self.assertIn("x-ratelimit-remaining-tokens", combined)
        self.assertNotIn("secret-for-test", combined)
        self.assertNotIn("JOD 99", combined)


if __name__ == "__main__":
    unittest.main()
