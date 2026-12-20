import unittest
from unittest.mock import patch

from app.databricks import client


class DatabricksCacheTests(unittest.TestCase):
    def test_repeated_top_cases_reuse_only_recent_nonempty_read(self):
        client._top_cases.clear()
        with patch.object(client, "query", return_value=[{"po_number": "CF25/PO1"}]) as query:
            first = client.get_overbilling_cases.invoke({"limit": 21})
            first[0]["po_number"] = "changed"
            second = client.get_overbilling_cases.invoke({"limit": 21})
            self.assertEqual(second[0]["po_number"], "CF25/PO1")
            self.assertEqual(query.call_count, 1)
            client.get_overbilling_cases.invoke({"po_number": "CF25/PO1", "limit": 2})
            self.assertEqual(query.call_count, 2)
        client._top_cases.clear()


if __name__ == "__main__":
    unittest.main()
