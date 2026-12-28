"""Synthetic standalone accounting checks; no network, posting or email."""
import os
import unittest
from unittest.mock import Mock, patch
from app.erpnext import standalone


class StandaloneTests(unittest.TestCase):
    def test_local_template_keeps_jod_line_amount_unconverted(self):
        api = Mock(base="http://localhost:8080")
        api.invoice.return_value = dict(is_return=1, update_stock=0, currency="JOD", docstatus=0,
            company="POC", credit_to="Payable", conversion_rate=130,
            items=[dict(item_code="SERVICE", expense_account="Expense", cost_center="Main", uom="Unit")])
        api.supplier_id.return_value = "SUP-SYN"
        api.request.side_effect = lambda path, **kwargs: ({"name": "DN-SYN"} if "json" in kwargs else {})
        with patch.dict(os.environ, {"ERPNEXT_LOCAL_POC": "1", "LEDGERMIND_POC_TEMPLATE": "DN-TEMPLATE"}), \
             patch.object(standalone, "references", return_value=[]):
            standalone.create(api, {"po": "CF25-SYN", "supplier": "Synthetic Supplier", "net_jod": "12.500"})
        payload = api.request.call_args.kwargs["json"]
        self.assertEqual(payload["currency"], "JOD")
        self.assertEqual(payload["items"][0]["rate"], "12.500")
        self.assertEqual(payload["items"][0]["qty"], -1)
        self.assertEqual(payload["conversion_rate"], "130")
    def test_missing_configuration_has_no_demo_fallback(self):
        with patch.dict(os.environ, {}, clear=True):
            with self.assertRaisesRegex(ValueError, "COMPANY"):
                standalone.configuration(Mock())

    def test_non_jod_company_requires_fx_policy(self):
        values = {"LEDGERMIND_" + name: "configured" for name in
                  ("COMPANY", "PAYABLE_ACCOUNT", "ADJUSTMENT_ACCOUNT", "RECOVERY_ITEM", "COST_CENTER", "TAX_POLICY")}
        api = Mock()
        api.request.return_value = {"default_currency": "INR"}
        with patch.dict(os.environ, values):
            with self.assertRaisesRegex(ValueError, "FX policy"):
                standalone.configuration(api)

    def test_create_preserves_jod_recovery_without_source_invoice(self):
        api = Mock()
        api.request.return_value = {"name": "DN-SYN"}
        config = dict(COMPANY="Synthetic JOD", supplier="SUP-SYN", PAYABLE_ACCOUNT="Payable",
                      ADJUSTMENT_ACCOUNT="Adjustment", RECOVERY_ITEM="RECOVERY", COST_CENTER="Main", uom="Nos")
        case = {"po": "CF25-SYN", "supplier": "Synthetic Supplier", "net_jod": "12.500"}
        with patch.object(standalone, "context", return_value=config), \
             patch.object(standalone, "references", return_value=[]):
            self.assertEqual(standalone.create(api, case), "DN-SYN")
        payload = api.request.call_args.kwargs["json"]
        self.assertNotIn("return_against", payload)
        self.assertEqual(payload["items"][0]["rate"], "12.500")
        self.assertEqual(payload["conversion_rate"], 1)
        self.assertEqual(payload["docstatus"], 0)
        self.assertEqual(payload["update_stock"], 0)
        api.invoices_for_po.assert_not_called()

    def test_duplicate_reference_prevents_creation(self):
        api = Mock()
        with patch.object(standalone, "context", return_value={}), \
             patch.object(standalone, "references", return_value=[{"name": "existing"}]):
            with self.assertRaisesRegex(ValueError, "already exists"):
                standalone.create(api, {"po": "CF25-SYN", "net_jod": "1.000"})
        api.request.assert_not_called()

    def test_configuration_reads_real_records_and_uses_item_uom(self):
        names = dict(COMPANY="JOD Co", PAYABLE_ACCOUNT="Payable", ADJUSTMENT_ACCOUNT="Recovery",
                     RECOVERY_ITEM="SERVICE", COST_CENTER="Main", TAX_POLICY="no_tax")
        docs = {"Company/JOD%20Co": {"default_currency": "JOD"},
                "Account/Payable": {"company": "JOD Co", "account_currency": "JOD", "account_type": "Payable"},
                "Account/Recovery": {"company": "JOD Co", "account_currency": "JOD", "root_type": "Expense"},
                "Item/SERVICE": {"stock_uom": "Unit", "is_purchase_item": 1},
                "Cost Center/Main": {"company": "JOD Co"}}
        api = Mock()
        api.request.side_effect = lambda path: docs[path]
        with patch.dict(os.environ, {"LEDGERMIND_" + key: value for key, value in names.items()}):
            self.assertEqual(standalone.configuration(api)["uom"], "Unit")
            docs["Account/Recovery"]["account_currency"] = "INR"
            with self.assertRaisesRegex(ValueError, "LEDGERMIND_ADJUSTMENT_ACCOUNT"):
                standalone.configuration(api)

    def test_invalid_amount_rejected_before_any_read_or_write(self):
        for amount in ("NaN", "0", "-1", None):
            api = Mock()
            with self.assertRaises(ValueError):
                standalone.create(api, {"net_jod": amount})
            api.request.assert_not_called()
