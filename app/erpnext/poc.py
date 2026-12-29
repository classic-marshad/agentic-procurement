"""Standalone, unposted debit notes for the local ERPNext demo."""
import json
import os
import re
from decimal import Decimal
from urllib.parse import urlsplit
from dotenv import load_dotenv

from app.databricks.client import get_overbilling_cases
from app.erpnext.debit_note import _draft_lock, require
from app.erpnext import fields

FIELDS = tuple(fields.LABELS)
load_dotenv()
COMPANY = os.getenv("ERPNEXT_POC_COMPANY") or "Classic Technologies"
PAYABLE = "POC Creditors JOD - CTeBS"
ITEM = "M1001"
RATE = 130


def enabled():
    return os.getenv("ERPNEXT_LOCAL_POC") == "1"


def existing(api, po):
    filters = [["bill_no", "=", "POC-" + po], ["docstatus", "!=", 2]]
    rows = api.request("Purchase Invoice", params={"filters": json.dumps(filters),
                                                  "fields": '["name"]', "limit_page_length": 1})
    return rows[0]["name"] if rows else None


def links(orders):
    from app.erpnext.client import ERPNext
    if not enabled() or not orders:
        return {}
    api = ERPNext()
    if urlsplit(api.base).hostname not in ("localhost", "127.0.0.1", "::1"):
        return {}
    filters = [["bill_no", "in", ["POC-" + po for po in orders]], ["docstatus", "!=", 2]]
    try:
        rows = api.request("Purchase Invoice", params={"filters": json.dumps(filters),
                           "fields": '["name","bill_no"]', "limit_page_length": len(orders)})
        return {row["bill_no"][4:]: api.link(row["name"]) for row in rows}
    except (RuntimeError, OSError):
        return {}


def source_snapshot(po, *, report=None):
    """Read and validate the exact Databricks case without checking ERP references."""
    require(re.fullmatch(r"CF25[\w/-]{1,90}", po), "ERPNext POC needs one CF25 PO.")
    rows = get_overbilling_cases.invoke({"po_number": po, "limit": 2})
    require(len(rows) == 1 and rows[0]["po_number"] == po,
            "ERPNext POC requires one current overbilling row for the selected PO.")
    case = case_from_row(po, rows[0])
    if report is not None:
        # Optional caller-owned copy of the very same exact report row.
        report.update({**rows[0], "supplier_name": case["supplier"]})
    return case


def case_from_row(po, row):
    """Eligibility rules for one warehouse report row."""
    supplier = (row.get("supplier_name") or "").strip()
    require(supplier.casefold() not in ("", "unknown", "n/a", "none", "null", "unavailable", "-")
            and len(supplier) <= 140 and supplier.isprintable(),
            "ERPNext needs a valid Databricks supplier name. No draft created.")
    row = {**row, "supplier_name": supplier}
    values = {k: Decimal(str(row[k])) for k in FIELDS[3:]}
    amount = values["net_potential_recovery_JOD"]
    gross = values["overbilled_JOD"]
    adjusted = values["debit_note_already_raised_JOD"]
    require(all(v.is_finite() for v in values.values())
            and values["po_total_qty"] == values["invoice_quantity"] == values["grn_qty"] > 0
            and values["po_total_value"] > 0
            and Decimal(str(row["po_total_value_JOD"])) > 0
            and gross > 0 and adjusted >= 0 and amount > 0
            and abs(gross - adjusted - amount) <= Decimal("0.01"),
            "ERPNext POC blocked. Check quantities, JOD overbilling and debit note adjustments.")
    return dict(poc=True, po=po, invoice=po, currency="JOD", amount=amount,
                gross=gross, adjusted=adjusted, supplier=supplier,
                evidence={k: str(row[k]) if row[k] is not None else "Unavailable" for k in FIELDS})


def snapshot(api, po, *, report=None):
    require(enabled() and urlsplit(api.base).hostname in ("localhost", "127.0.0.1", "::1"),
            "ERPNext standalone POC is limited to the local demo.")
    case = source_snapshot(po) if report is None else source_snapshot(po, report=report)
    require(not api.has_active_source_po(po),
            "ERPNext already has this PO or an invoice referencing it. Use linked record review.")
    require(not api.invoices_for_po(po), "ERPNext already has a linked invoice. Use invoice review.")
    return case


def proposal(api, po):
    case = snapshot(api, po)
    ref = existing(api, po)
    if ref:
        return {"reply": dict(source="ERPNext", text=f"{po} already has record {ref}. Duplicate blocked.",
                              link=api.link(ref))}
    api.poc_setup(COMPANY, PAYABLE, ITEM)
    case["supplier_id"] = api.supplier_id(case["supplier"])
    return {"case": case}


def preview(c):
    supplier_action = (f"Use ERPNext supplier {c['supplier_id']}." if c.get("supplier_id") else
                       f"Approval also creates {c['supplier']} as a company supplier in local ERPNext.")
    return (f"Local POC · {c['po']} · {c['supplier']}\n"
            f"Overbilled JOD {c['gross']:,.2f} less prior adjustments JOD {c['adjusted']:,.2f}. "
            f"Net potential recovery JOD {c['amount']:,.2f}.\n"
            f"{supplier_action} Approve one standalone debit note draft for {COMPANY} "
            f"using demo item {ITEM}. Illustrative conversion {RATE} INR/JOD. "
            "No linked ERPNext PO or invoice, posting, stock movement or email. Do not submit.")


def review_details(c):
    """Structured, verified approval facts for the chat UI."""
    return dict(kind="poc_draft", po=c["po"], supplier=c["supplier"],
                overbilled=f"JOD {c['gross']:,.2f}",
                prior_adjustments=f"JOD {c['adjusted']:,.2f}",
                recovery=f"JOD {c['amount']:,.2f}",
                supplier_action=(f"Use existing ERPNext supplier {c['supplier_id']}" if c.get("supplier_id")
                                 else f"Create supplier {c['supplier']} in local ERPNext"),
                company=COMPANY, demo_item=ITEM, conversion_rate=f"{RATE} INR/JOD")


def create(api, case, *, approved=False):
    require(approved is True, "Explicit approval required")
    po = case["po"]
    with _draft_lock:
        fresh = snapshot(api, po)
        fresh["supplier_id"] = api.supplier_id(fresh["supplier"])
        require(fresh == case, "Databricks case or ERPNext supplier changed. Review again.")
        require(not existing(api, po), "ERPNext POC draft already exists. Duplicate blocked.")
        api.poc_setup(COMPANY, PAYABLE, ITEM)
        supplier_id = case["supplier_id"] or api.create_supplier(case["supplier"])
        payload = dict(doctype="Purchase Invoice", company=COMPANY, supplier=supplier_id,
                       bill_no="POC-" + po, docstatus=0, is_return=1, update_stock=0,
                       currency="JOD", credit_to=PAYABLE, party_account_currency="JOD",
                       conversion_rate=RATE, taxes_and_charges="", taxes=[],
                       remarks=f"DEMO ONLY - DO NOT SUBMIT. AP overbilling adjustment for {po}. "
                               f"Source supplier {case['supplier']}. Illustrative conversion {RATE} INR/JOD.",
                       **fields.values(case["evidence"]),
                       items=[dict(item_code=ITEM, item_name=f"AP overbilling adjustment for {po}",
                                   qty=-1, rate=str(case["amount"]),
                                   description=f"POC AP overbilling adjustment for {po} - no goods returned")])
        name = None
        try:
            name = api.request("Purchase Invoice", json=payload)["name"]
            d = api.invoice(name)
            require(d["name"] == name and d["docstatus"] == 0 and d["is_return"] == 1
                    and not d.get("return_against") and d["update_stock"] == 0
                    and d["supplier"] == supplier_id and d["company"] == COMPANY
                    and d["supplier_name"].strip().casefold() == case["supplier"].casefold()
                    and d["currency"] == "JOD" and d["conversion_rate"] == RATE
                    and d["credit_to"] == PAYABLE and d["party_account_currency"] == "JOD"
                    and d["bill_no"] == payload["bill_no"] and fields.matches(d, case["evidence"])
                    and d["grand_total"] == d["net_total"] == -case["amount"]
                    and len(d["items"]) == 1 and d["items"][0]["item_code"] == ITEM
                    and not d["items"][0].get("purchase_order"), "Unexpected POC draft")
        except Exception as exc:
            ref = api.link(name) if name else payload["bill_no"]
            reason = str(exc) if isinstance(exc, (ValueError, RuntimeError)) else type(exc).__name__
            raise RuntimeError(f"ERPNext POC draft unconfirmed. Check {ref} before retrying. {reason}") from exc
        return dict(source="ERPNext", link=api.link(name), draft_ref=name, email_offer=True,
                    draft_created=dict(reference=name, po=po, supplier=case["supplier"],
                                       amount=f"JOD {case['amount']:,.2f}", status="Unposted"),
                    text=f"Verified standalone POC draft {name} for {po} · {case['supplier']}. "
                         f"JOD {case['amount']:,.2f} potential recovery. Unposted, no stock movement or email.")
