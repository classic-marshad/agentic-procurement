import json
import unittest
from unittest.mock import Mock, patch

from app.erpnext.client import ERPNext


class ERPNextErrorTests(unittest.TestCase):
    def test_validation_message_is_visible_without_traceback(self):
        with patch.dict("os.environ", ERPNEXT_BASE_URL="http://localhost:8080",
                        ERPNEXT_API_KEY="test", ERPNEXT_API_SECRET="secret"):
            api = ERPNext()
        failed = Mock(status_code=417)
        failed.json.return_value = {
            "_server_messages": json.dumps([{"message": "<b>Account</b> is not valid for this company"}]),
            "exc": "private traceback",
        }
        api.session.request = Mock(return_value=failed)
        with self.assertRaisesRegex(RuntimeError,
                                    r"ERPNext POST failed \(HTTP 417\): Account is not valid for this company") as error:
            api.request("Purchase Invoice", json={"doctype": "Purchase Invoice"})
        self.assertNotIn("private traceback", str(error.exception))
        self.assertNotIn("secret", str(error.exception))


if __name__ == "__main__":
    unittest.main()
