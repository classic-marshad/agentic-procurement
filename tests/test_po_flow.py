"""Exercise the chat, LangGraph interrupts and ERPNext REST client without live writes."""
import json
import unittest
from unittest.mock import patch
from urllib.parse import unquote, urlsplit

from requests import Response

from app.erpnext.sample import Sample
from chat import app

PO = "PUR-ORD-2026-00123"
INV = "ACC-PINV-2026-00456"
DN = "ACC-PINV-2026-00789"
ASK = f"Create a debit note for PO {PO}"
HEADERS = {"X-Local-Chat": "1"}


class PurchaseOrderFlow(unittest.TestCase):
    def setUp(self):
        self.client = app.test_client()
        self.client.get("/").close()
        s = Sample()
        s.po.update(name=PO, grand_total=100000)
        s.po["items"][0]["amount"] = 100000
        s.receipt["items"][0]["purchase_order"] = PO
        s.original.update(name=INV)
        s.original["items"][0]["purchase_order"] = PO
        self.docs = {PO: s.po, "GR-1": s.receipt, INV: s.original}
        self.matches = [INV]
        self.posts = []
        self.enterContext(patch.dict("os.environ", GROQ_API_KEY="", SMTP_HOST="", ERPNEXT_BASE_URL="http://localhost:8080",
                                     ERPNEXT_API_KEY="test", ERPNEXT_API_SECRET="test"))
        self.enterContext(patch("requests.Session.request", side_effect=self.transport))

    def transport(self, method, url, **kwargs):
        path = unquote(urlsplit(url).path)
        if method == "POST":
            self.posts.append(kwargs["json"])
            self.assertEqual(path, "/api/resource/Purchase Invoice")
            data = dict(self.posts[-1], name=DN, grand_total=-10000, net_total=-10000)
            self.docs[DN] = data
        elif path == "/api/resource/Purchase Invoice":
            filters = json.loads(kwargs["params"]["filters"])
            if len(filters[0]) == 4:
                self.assertIn(["Purchase Invoice Item", "purchase_order", "=", PO], filters)
                self.assertIn(["docstatus", "=", 1], filters)
                self.assertIn(["is_return", "=", 0], filters)
                data = [{"name": n} for n in self.matches]
            else:
                self.assertIn(["return_against", "=", INV], filters)
                data = [{"name": DN}] if DN in self.docs else []
        else:
            data = self.docs[path.split("/")[-1]]
        r = Response()
        r.status_code = 200
        r._content = json.dumps({"data": data}).encode()
        return r

    def send(self, question):
        return self.client.post("/chat", json={"question": question}, headers=HEADERS).get_json()

    def decide(self, proposal, choice, client=None):
        return (client or self.client).post("/chat", headers=HEADERS,
            json={"id": proposal["id"], "decision": choice}).get_json()

    def test_reject_then_approve_then_repeat(self):
        proposal = self.send(ASK)
        self.assertIn(INV, proposal["text"])
        self.assertIn("10,000", proposal["text"])
        self.assertIn("Rejected", self.decide(proposal, "reject")["text"])
        self.decide(proposal, "approve")
        self.assertFalse(self.posts)
        self.assertEqual(self.send("Review ERPNext " + PO)["prepare"], PO)
        proposal = self.send("Create a debit note for this PO")
        self.assertFalse(self.posts)
        result = self.decide(proposal, "approve")
        self.assertIn(DN, result["link"])
        self.assertIn("10,000", result["text"])
        payload = self.posts[0]
        self.assertEqual(payload["return_against"], INV)
        self.assertEqual((payload["docstatus"], payload["update_stock"], payload["is_return"]), (0, 0, 1))
        self.assertEqual((payload["items"][0]["qty"], payload["items"][0]["rate"]), ("-1000", "10"))
        self.decide(proposal, "approve")
        self.assertIn("blocked", self.send(ASK)["text"])
        self.assertEqual(len(self.posts), 1)

    def test_ambiguous_and_missing(self):
        self.matches = []
        self.assertIn("No submitted", self.send(ASK)["text"])
        self.matches = [INV, "ACC-PINV-2026-00999"]
        self.assertEqual(len(self.send(ASK)["rows"]), 2)
        self.assertFalse(self.posts)

    def test_wrong_link(self):
        self.docs[INV]["items"][0]["purchase_order"] = "OTHER"
        self.assertIn("Cannot verify", self.send(ASK)["text"])
        self.assertFalse(self.posts)

    def test_invoice_changed(self):
        p = self.send(ASK)
        self.docs[INV]["modified"] = "later"
        self.assertIn("changed", self.decide(p, "approve")["text"])
        self.assertFalse(self.posts)

    def test_other_user_and_expiry(self):
        p = self.send(ASK)
        other = app.test_client()
        other.get("/").close()
        self.assertIn("expired", self.decide(p, "approve", other)["text"])
        with patch("chat.monotonic", return_value=float("inf")):
            self.assertIn("expired", self.decide(p, "approve")["text"])
        self.assertFalse(self.posts)

    def test_adjustment_during_review(self):
        p = self.send(ASK)
        self.docs[DN] = {}
        self.assertIn("Existing", self.decide(p, "approve")["text"])
        self.assertFalse(self.posts)
