import unittest
from unittest.mock import Mock, patch

from chat import app
from app.erpnext import poc
from app.erpnext.client import ERPNext
from app.databricks.queries import OVERBILLING_SQL


class PocTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict("os.environ", ERPNEXT_LOCAL_POC="1", GROQ_API_KEY="test"))
        self.enterContext(patch("chat.agent.enabled", return_value=False))
        self.model = self.enterContext(patch("chat.agent.complete", side_effect=AssertionError))
        self.client = app.test_client()
        self.client.get("/").close()
        self.api = Mock(base="http://localhost:8080")
        self.api.invoices_for_po.return_value = []
        self.api.has_active_source_po.return_value = False
        self.api.supplier_id.return_value = "SUP-001"
        self.api.link.return_value = "http://localhost:8080/app/purchase-invoice/DN1"
        self.enterContext(patch("chat.ERPNext", return_value=self.api))
        self.po = "CF25/PO1"
        self.row = dict(zip(poc.FIELDS, [self.po, "Example", "Buyer", 100, 1000, 100, 1100,
                                         100, 100, 10, 50, 12, 38]))
        self.row["po_total_value_JOD"] = 1000
        self.row["invoice_value_JOD"] = 1100
        self.query = self.enterContext(patch.object(poc.get_overbilling_cases.__class__, "invoke",
                                                   return_value=[self.row]))
        self.api.request.return_value = []

    def send(self, **data):
        return self.client.post("/chat", json=data, headers={"X-Local-Chat": "1"}).get_json()

    def review(self):
        return self.send(question="Review POC draft " + self.po)

    def test_requested_po_count_uses_databricks(self):
        rows = [dict(self.row, po_number=f"CF25/PO{number}") for number in range(1, 4)]
        self.query.return_value = rows
        with patch("chat.poc.links", return_value={}):
            result = self.send(question="give me 3 po")
        self.assertEqual(result["source"], "Databricks + ERPNext")
        self.assertEqual(len(result["rows"]), 3)
        self.assertEqual(self.query.call_args.args[0]["limit"], 25)
        self.assertEqual(result["rows"][2][0], "CF25/PO3")
        self.model.assert_not_called()

    def test_source_invoice_below_po_is_not_eligible(self):
        self.row["invoice_value"] = 900
        self.row["overbilled_value"] = -100
        self.row["overbilling_pct"] = 5
        result = self.review()
        self.assertNotIn("id", result)
        self.assertIn("COALESCE(paid_value_JOD, 0) + COALESCE(AP_Value_JOD, 0)", OVERBILLING_SQL)
        self.assertIn("WHERE overbilled_JOD - dn_JOD > 0", OVERBILLING_SQL)
        self.assertIn("ROUND(invoice_value, 2) > ROUND(po_total_value, 2)", OVERBILLING_SQL)
        self.assertIn("ROUND(invoice_value_JOD, 2) > ROUND(po_total_value_JOD, 2)", OVERBILLING_SQL)

    def test_ap_zero_grn_uses_verified_purchase_report_receipt(self):
        self.row["grn_qty"] = 0
        detail = {"po_number": self.po, "supplier_name": "Example", "invoice_number": "INV-SYN",
                  "grn_number": "GRN-SYN", "article_code": "ITEM-SYN", "derived_invoice_rate": 11,
                  "verified_grn_qty": 100}
        with patch("app.erpnext.poc.invoice_details") as details:
            details.invoke.return_value = [detail]
            reviewed = poc.snapshot(self.api, self.po)
        self.assertEqual(reviewed["evidence"]["grn_qty"], "100")

    def test_draft_review_blocks_an_existing_exact_erpnext_po(self):
        self.api.has_active_source_po.return_value = True
        result = self.review()
        self.assertNotIn("id", result)
        self.assertIn("already has this PO", result["text"])
        self.api.request.assert_not_called()

    def test_list_and_approve(self):
        with patch("chat.poc.links", return_value={}):
            result = self.send(question="Show top PO cases")
        self.assertEqual(len(result["rows"][0]), len(result["columns"]))
        self.assertIn("net_potential_recovery_JOD", result["columns"])
        result = self.review()
        self.assertIn("38.00", result["text"])
        self.assertEqual(result["review"]["recovery"], "JOD 38.00")
        self.assertEqual(result["review"]["po"], self.po)
        self.api.request.side_effect = [[], {"name": "DN1"}]
        self.api.invoice.return_value = dict(**poc.fields.values({k:str(v) for k,v in self.row.items()}),
            name="DN1", bill_no="POC-"+self.po, credit_to=poc.PAYABLE, party_account_currency="JOD",
            currency="JOD", conversion_rate=130, company=poc.COMPANY, supplier="SUP-001", supplier_name="Example",
            grand_total=-38, net_total=-38, items=[dict(item_code=poc.ITEM)],
            is_return=1, update_stock=0, docstatus=0)
        reply = self.send(id=result["id"], decision="approve")
        self.assertIn("Verified", reply["text"])
        self.assertTrue(reply["email_offer"])
        self.assertNotIn("preview", reply)
        self.assertIn("prepare an editable email draft", reply["text"])
        payload = self.api.request.call_args.kwargs["json"]
        self.assertEqual(payload["supplier"], "SUP-001")
        self.assertEqual(payload["credit_to"], poc.PAYABLE)
        self.api.create_supplier.assert_not_called()
        self.assertNotIn("return_against", payload)
        for field in poc.FIELDS:
            self.assertEqual(payload[poc.fields.key(field)], str(self.row[field]))
        self.assertEqual(payload["items"][0]["rate"], "38")
        self.assertEqual((payload["docstatus"], payload["update_stock"]), (0, 0))
        self.assertIn("expired", self.send(id=result["id"], decision="approve")["text"])
        self.model.assert_not_called()

    def test_create_phrase_opens_poc_approval_without_model(self):
        result = self.send(question="Create a debit note for " + self.po)
        self.assertIn("id", result)
        self.assertIn(self.po, result["text"])
        self.model.assert_not_called()
        self.api.create_supplier.assert_not_called()

    def test_poc_review_button_works_with_groq_enabled_without_model_tool_call(self):
        with patch("chat.agent.enabled", return_value=True):
            result = self.review()
        self.assertIn("id", result)
        self.assertEqual(result["review"]["po"], self.po)
        self.model.assert_not_called()

    def test_new_supplier_only_after_approval(self):
        self.api.supplier_id.return_value = None
        self.api.create_supplier.return_value = "SUP-001"
        proposal = self.review()
        self.assertIn("creates Example", proposal["text"])
        self.send(id=proposal["id"], decision="reject")
        self.api.create_supplier.assert_not_called()
        proposal = self.review()
        self.api.supplier_id.return_value = "SUP-NEW"
        result = self.send(id=proposal["id"], decision="approve")
        self.assertIn("changed", result["text"])
        self.api.create_supplier.assert_not_called()

    def test_missing_name_blocks_draft(self):
        self.row["supplier_name"] = "  "
        self.assertNotIn("id", self.review())
        self.api.create_supplier.assert_not_called()

    def test_create_and_verify_new_supplier(self):
        self.api.supplier_id.return_value = None
        self.api.create_supplier.return_value = "SUP-002"
        proposal = self.review()
        self.api.create_supplier.assert_not_called()
        self.api.request.side_effect = [[], {"name": "DN2"}]
        self.api.invoice.return_value = dict(**poc.fields.values(self.row), name="DN2",
            bill_no="POC-"+self.po, currency="JOD", conversion_rate=130, company=poc.COMPANY,
            credit_to=poc.PAYABLE, party_account_currency="JOD",
            supplier="SUP-002", supplier_name="Example", grand_total=-38, net_total=-38,
            items=[dict(item_code=poc.ITEM)], is_return=1, update_stock=0, docstatus=0)
        result = self.send(id=proposal["id"], decision="approve")
        self.assertIn("Verified", result["text"])
        self.api.create_supplier.assert_called_once_with("Example")
        self.assertEqual(self.api.request.call_args.kwargs["json"]["supplier"], "SUP-002")

    def test_supplier_lookup_disallows_inactive_or_duplicate_matches(self):
        row = dict(name="S1", supplier_name="Example", disabled=0)
        for rows in [[dict(row, disabled=1)], [row, dict(row, name="S2")]]:
            self.api.request.return_value = rows
            with self.assertRaises(ValueError):
                ERPNext.supplier_id(self.api, "Example")

    def test_existing_and_changed(self):
        proposal = self.review()
        self.row["buyer_name"] = "Changed"
        self.assertIn("changed", self.send(id=proposal["id"], decision="approve")["text"])
        self.api.request.return_value = [{"name": "DN1"}]
        self.assertIn("Duplicate blocked", self.review()["text"])
        self.assertFalse(any("json" in c.kwargs for c in self.api.request.call_args_list))

    def test_no_remote_or_ambiguous_draft(self):
        self.api.base = "https://erp.example.org"
        self.assertNotIn("id", self.review())
        self.api.base = "http://localhost:8080"
        self.query.return_value = [self.row, self.row]
        self.assertNotIn("id", self.review())
        self.api.request.assert_not_called()
