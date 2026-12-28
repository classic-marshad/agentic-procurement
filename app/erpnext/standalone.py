"""Configured standalone supplier recovery returns; no source invoice required."""
import json
import os
from decimal import Decimal
from urllib.parse import quote, urlsplit


def template_configuration(api, reference):
    if (os.getenv("ERPNEXT_LOCAL_POC") != "1" or
            urlsplit(api.base).hostname not in ("localhost", "127.0.0.1", "::1")):
        raise ValueError("Recovery template mode requires local ERPNext POC configuration")
    doc = api.invoice(reference)
    rows = doc.get("items") or []
    if (doc.get("is_return") != 1 or doc.get("update_stock") or doc.get("return_against") or
            doc.get("currency") != "JOD" or doc.get("docstatus") not in (0, 1) or
            len(rows) != 1 or doc.get("taxes")):
        raise ValueError("Recovery template must be a standalone no-stock, untaxed JOD return with one item")
    row = rows[0]
    required = {"COMPANY": doc.get("company"), "PAYABLE_ACCOUNT": doc.get("credit_to"),
                "ADJUSTMENT_ACCOUNT": row.get("expense_account"), "RECOVERY_ITEM": row.get("item_code"),
                "COST_CENTER": row.get("cost_center"), "uom": row.get("uom")}
    if any(not value for value in required.values()):
        raise ValueError("Recovery template is missing company, payable, expense, item, cost center or UOM")
    rate = Decimal(str(doc.get("conversion_rate")))
    if not rate.is_finite() or rate <= 0:
        raise ValueError("ERPNext template conversion metadata is invalid")
    return {**required, "conversion_rate": str(rate), "template": reference, "TAX_POLICY": "no_tax"}


def configuration(api):
    reference = os.getenv("LEDGERMIND_POC_TEMPLATE", "").strip()
    if reference:
        return template_configuration(api, reference)
    names = {key: os.getenv("LEDGERMIND_" + key, "").strip() for key in
             ("COMPANY", "PAYABLE_ACCOUNT", "ADJUSTMENT_ACCOUNT", "RECOVERY_ITEM", "COST_CENTER", "TAX_POLICY")}
    missing = [key for key, value in names.items() if not value]
    if missing:
        raise ValueError("Missing standalone recovery configuration: " + ", ".join("LEDGERMIND_" + key for key in missing))
    def read(kind, name):
        try:
            return api.request(kind + "/" + quote(name, safe=""))
        except Exception as exc:
            raise ValueError(f"Cannot read configured {kind}; verify its exact document name and integration-user Read permission") from exc
    company = read("Company", names["COMPANY"])
    if company.get("default_currency") != "JOD":
        raise ValueError("Standalone recovery requires a configured JOD company; foreign-currency posting needs an approved FX policy")
    if names["PAYABLE_ACCOUNT"] == names["ADJUSTMENT_ACCOUNT"]:
        raise ValueError("LEDGERMIND_ADJUSTMENT_ACCOUNT must differ from LEDGERMIND_PAYABLE_ACCOUNT")
    for key, account_type in (("PAYABLE_ACCOUNT", "Payable"), ("ADJUSTMENT_ACCOUNT", None)):
        account = read("Account", names[key])
        if (account.get("company") != names["COMPANY"] or account.get("is_group") or
                account.get("disabled") or account.get("account_currency") != "JOD" or
                (account_type and account.get("account_type") != account_type) or
                (not account_type and account.get("root_type") not in ("Expense", "Income"))):
            raise ValueError("Invalid LEDGERMIND_" + key + ": must be an enabled non-group JOD account in LEDGERMIND_COMPANY with " +
                             ("account_type=Payable" if account_type else "root_type=Expense or Income"))
    item = read("Item", names["RECOVERY_ITEM"])
    center = read("Cost Center", names["COST_CENTER"])
    if item.get("disabled") or item.get("is_stock_item") or not item.get("stock_uom") or not item.get("is_purchase_item"):
        raise ValueError("Invalid LEDGERMIND_RECOVERY_ITEM: enable purchase use, disable stock tracking, and set a stock UOM")
    if item.get("taxes"):
        raise ValueError("LEDGERMIND_RECOVERY_ITEM has item tax templates; no_tax recovery requires finance review")
    if center.get("company") != names["COMPANY"] or center.get("is_group") or center.get("disabled"):
        raise ValueError("Invalid LEDGERMIND_COST_CENTER: must be an enabled non-group cost center in LEDGERMIND_COMPANY")
    if names["TAX_POLICY"] != "no_tax":
        raise ValueError("An explicit finance-approved no_tax policy is required; taxed recoveries are unsupported")
    return {**names, "uom": item["stock_uom"], "conversion_rate": "1"}


def references(api, po):
    return api.request("Purchase Invoice", params={
        "filters": json.dumps([["bill_no", "=", "LM-RECOVERY-" + po], ["docstatus", "!=", 2]]),
        "fields": '["name","docstatus"]', "limit_page_length": 2})


def context(api, case):
    config = configuration(api)
    supplier = api.supplier_id(case["supplier"])
    if not supplier:
        if config.get("template"):
            return {**config, "supplier": None}
        raise ValueError("Create and configure the exact Databricks supplier in ERPNext before processing")
    doc = api.request("Supplier/" + quote(supplier, safe=""))
    if doc.get("default_currency") not in (None, "", "JOD"):
        raise ValueError("ERPNext supplier default currency conflicts with JOD recovery; finance must configure it")
    return {**config, "supplier": supplier}


def verify(api, case, ref, status):
    config = context(api, case)
    doc = api.invoice(ref)
    rows = doc.get("items") or []
    expected = -Decimal(case["net_jod"])
    if (doc.get("docstatus") != status or doc.get("is_return") != 1 or doc.get("return_against") or
            doc.get("update_stock") or doc.get("supplier") != config["supplier"] or
            doc.get("company") != config["COMPANY"] or doc.get("currency") != "JOD" or
            Decimal(str(doc.get("conversion_rate"))) != Decimal(str(config.get("conversion_rate", "1"))) or
            doc.get("credit_to") != config["PAYABLE_ACCOUNT"] or doc.get("taxes") or
            doc.get("bill_no") != "LM-RECOVERY-" + case["po"] or
            Decimal(str(doc.get("grand_total"))) != expected or
            Decimal(str(doc.get("net_total"))) != expected or len(rows) != 1 or
            rows[0].get("item_code") != config["RECOVERY_ITEM"] or
            rows[0].get("expense_account") != config["ADJUSTMENT_ACCOUNT"] or
            rows[0].get("cost_center") != config["COST_CENTER"] or
            Decimal(str(rows[0].get("qty"))) != -1 or
            Decimal(str(rows[0].get("amount"))) != expected):
        raise ValueError("Standalone debit note differs from configured accounting or Databricks recovery")
    existing = references(api, case["po"])
    if len(existing) != 1 or existing[0]["name"] != ref:
        raise ValueError("Duplicate or ambiguous standalone recovery reference")
    return doc


def create(api, case):
    try:
        recovery = Decimal(str(case.get("net_jod")))
    except Exception as exc:
        raise ValueError("Missing or invalid Databricks net_potential_recovery_JOD") from exc
    if not recovery.is_finite() or recovery <= 0:
        raise ValueError("Databricks net_potential_recovery_JOD must be finite and positive")
    config = context(api, case)
    if references(api, case["po"]):
        raise ValueError("Standalone recovery debit note already exists; reconcile before retrying")
    if not config["supplier"]:
        config["supplier"] = api.create_supplier(case["supplier"])
    evidence = {key: case.get(key) for key in ("po", "supplier", "invoice", "article", "grn", "quantity",
                "po_value_jod", "invoice_value_jod", "gross_jod", "adjusted_jod", "net_jod")}
    evidence["source"] = case.get("databricks_evidence", {})
    payload = dict(doctype="Purchase Invoice", docstatus=0, is_return=1, update_stock=0,
                   company=config["COMPANY"], supplier=config["supplier"], currency="JOD",
                   conversion_rate=config.get("conversion_rate", 1), credit_to=config["PAYABLE_ACCOUNT"], party_account_currency="JOD",
                   bill_no="LM-RECOVERY-" + case["po"], taxes_and_charges="", taxes=[],
                   remarks="LedgerMind Databricks recovery evidence: " + json.dumps(evidence, sort_keys=True),
                   items=[dict(item_code=config["RECOVERY_ITEM"], qty=-1, rate=case["net_jod"],
                               uom=config["uom"], conversion_factor=1,
                               expense_account=config["ADJUSTMENT_ACCOUNT"], cost_center=config["COST_CENTER"])])
    try:
        return api.request("Purchase Invoice", json=payload)["name"]
    except Exception as exc:
        raise RuntimeError("Standalone draft creation unconfirmed; reconcile LM-RECOVERY reference before retrying") from exc
