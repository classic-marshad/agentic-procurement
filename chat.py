"""Local single-user procurement chat. Run with python chat.py."""
import re
import secrets
import hashlib
import json
from datetime import datetime, timezone
from contextvars import ContextVar
from decimal import Decimal
from threading import Lock
from time import monotonic
from typing import TypedDict

from flask import Flask, abort, request, session, Response
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.graph import START, END, StateGraph
from langgraph.types import Command, interrupt
from waitress import serve

from app import agent, history, mapping
from app.notifications import email
from app.databricks.client import (get_overbilling_cases, supplier_summary,
                                   invoice_details, percentage_cases)
from app.databricks.analytics import select_rows
from app.erpnext.client import ERPNext
from app.erpnext import poc
from app.erpnext.debit_note import create_draft, investigate, compare_prices

app = Flask(__name__)
from app.ledgermind.api import bp as ledgermind_bp
app.register_blueprint(ledgermind_bp)
app.config.update(SECRET_KEY=secrets.token_hex(), SESSION_COOKIE_SAMESITE="Strict",
                  MAX_CONTENT_LENGTH=4096, TRUSTED_HOSTS=["127.0.0.1", "localhost"])
pending = {}
conversations = {}
lock = Lock()
progress_lock = Lock()
progress_updates = {}
active_progress = ContextVar("active_progress", default=None)


def progress(stage, key=None):
    key = key or active_progress.get()
    if not key:
        return
    with progress_lock:
        item = progress_updates.get(key)
        if item and item["stage"] != stage:
            item["stage"] = stage
            item["steps"].append(stage)
            item["steps"] = item["steps"][-5:]
            item["updated"] = monotonic()


@app.get("/chat/progress/<request_id>")
def chat_progress(request_id):
    if not session.get("sid") or request.headers.get("X-Local-Chat") != "1":
        abort(403)
    if not re.fullmatch(r"[0-9a-f-]{36}", request_id):
        abort(400)
    with progress_lock:
        item = progress_updates.get((session["sid"], request_id))
        if not item:
            return {"steps": []}
        return {"steps": list(item["steps"])}


class State(TypedDict, total=False):
    choices: list
    waiting_for_match: bool
    history: list
    references: str
    drafts: dict
    finance: str
    question: str
    previous: str
    selected: str
    requested_po: str
    case: dict
    reply: dict


def recent(kind, prompt="", limit=None):
    progress("Reading recent " + kind.lower() + " records in ERPNext")
    docs = ERPNext().recent(kind, limit=limit) if limit is not None else ERPNext().recent(kind)
    if limit is not None:
        description = (f"Showing {len(docs)} of the {limit} requested recent ERPNext {kind.lower()} "
                       f"records." if docs else f"No recent ERPNext {kind.lower()} records are visible.")
        if docs and len(docs) < limit:
            description += " This recent list has fewer matches; it is not a count of every record in ERPNext."
    else:
        description = (f"Latest {kind} records. Select a document to review it." if docs
                       else f"No visible {kind} records.")
    return {"reply": dict(source="ERPNext", text=prompt + (
        description),
        columns=[kind, "Supplier", "Status", "Currency", "Total"], selectable=True,
        rows=[[d["name"], d.get("supplier_name") or d["supplier"], d["status"], d["currency"], f"{d['grand_total']:,.2f}"]
              for d in docs])}


def warehouse_invoices(limit=20, erp_empty=False):
    if type(limit) is not int or not 1 <= limit <= 50:
        return {"reply": agent.clarification("Choose 1 to 50 invoices for one request.")}
    progress("Reading invoice references in the Databricks purchase report")
    sql = ("SELECT DISTINCT po_number, invoice_number, supplier_name, invoice_date "
           "FROM dbw_lakehouse_we_uat.platinum.vw_rpt_purchase_report "
           "WHERE invoice_number IS NOT NULL AND TRIM(invoice_number) <> '' "
           f"ORDER BY invoice_date DESC LIMIT {limit}")
    columns, rows = select_rows(sql)
    try:
        rows = exclude_linked_po_rows(rows, columns.index("po_number"))
    except Exception:
        return {"reply": agent.clarification("I could not verify the purchase order references. Please retry.")}
    prefix = "ERPNext has no visible non-return purchase invoices. " if erp_empty else ""
    return {"reply": dict(source="Databricks", selectable=True, poc=False,
                          text=prefix + f"Showing {len(rows)} Databricks invoice references from the purchase report. "
                          "These source rows are not ERPNext invoices or debit note drafts.",
                          columns=["PO", "Invoice", "Supplier", "Invoice date"], rows=rows)}


def warehouse_receipts(limit=20):
    if type(limit) is not int or not 1 <= limit <= 50:
        return {"reply": agent.clarification("Choose 1 to 50 receipts for one request.")}
    progress("Reading receipt references in the purchasing report")
    sql = ("SELECT DISTINCT po_number, grn_number, supplier_name, grn_date "
           "FROM dbw_lakehouse_we_uat.platinum.vw_rpt_purchase_report "
           "WHERE grn_number IS NOT NULL AND TRIM(grn_number) <> '' "
           f"ORDER BY grn_date DESC LIMIT {limit}")
    columns, rows = select_rows(sql)
    try:
        rows = exclude_linked_po_rows(rows, columns.index("po_number"))
    except Exception:
        return {"reply": agent.clarification("I could not verify the purchase order references. Please retry.")}
    return {"reply": dict(source="Databricks", selectable=True,
                          text=f"Showing {len(rows)} receipt references for purchase orders absent from the purchase system.",
                          columns=["PO", "Receipt", "Supplier", "Receipt date"], rows=rows)}


def invoice_list(source="", limit=None):
    if source != "ERPNext":
        return warehouse_invoices(limit or 20)
    return recent("Purchase Invoice", limit=limit)


def describe(doc):
    return (f"{doc['name']} · {doc.get('supplier_name') or doc['supplier']} · {doc.get('status', 'Submitted')}\n"
            f"{doc['currency']} {doc['grand_total']:,.2f}")


def warehouse_details(ref, limit=20):
    progress("Querying Databricks invoice evidence")
    rows = invoice_details.invoke({"document": ref, "limit": limit})
    try:
        rows = exclude_linked_po_rows(rows, "po_number")
    except Exception:
        return {"reply": agent.clarification("I could not verify the purchase order references. Please retry.")}
    return {"selected": ref if ref.startswith("CF25") else "", "reply": dict(
        source="Databricks", selectable=True,
        text=(f"AP and purchase report, up to {limit} qualifying rows. Amounts are PO totals. Never sum repeated POs. "
              "A missing derived rate means the match is ambiguous. Source currency unavailable. "
              "Verify supplier agreement before any action." if rows else
              "No qualifying CF25 match found in the AP and purchase reports."),
        columns=["PO", "Supplier", "Invoice", "GRN", "Item", "Ordered", "Received", "Invoiced",
                 "PO rate", "Derived invoice rate", "PO excess", "Adjusted JOD", "PO potential JOD",
                 ],
        rows=[[str(v) if v is not None else "Unknown" for v in row.values()] for row in rows])}


def verify_warehouse(case, doc):
    if not case["po"].upper().startswith("CF25"):
        return
    rows = invoice_details.invoke({"document": case["po"]})
    if len(rows) == 1:
        r = rows[0]
        if (r["po_number"] == case["po"] and r["supplier_name"] == case["supplier"]
                and r["article_code"] == case["item"] and r["invoice_number"] == doc.get("bill_no")
                and r["debit_note_already_raised_JOD"] == 0 and r["derived_invoice_rate"] is not None
                and Decimal(str(r["po_total_qty"])) == case["qty"]
                and Decimal(str(r["po_unit_value"])) == case["price"]
                and Decimal(str(r["derived_invoice_rate"])) == case["billed"]):
            return
    raise ValueError("Databricks and ERPNext do not confirm one matching unadjusted invoice. Draft blocked.")


def find_invoice():
    progress("Checking recent ERPNext invoices for overcharges")
    api = ERPNext()
    existing = None
    checked = []
    for record in api.recent("Purchase Invoice"):
        name = record["name"]
        result = review_invoice(api, name, True)
        if "case" in result:
            return result
        if result.get("selected") and not existing:
            existing = result
        checked.append([name, result["reply"]["text"]])
    if existing:
        existing["reply"]["text"] += f"\nChecked {len(checked)} recent invoices. No new eligible draft."
        return existing
    return {"reply": dict(source="ERPNext", text="No eligible invoice among recent records.",
                          columns=["Invoice", "Reason"], rows=checked)}


def model_tool(state, name, args, selected):
    names = {"linked_records": "Matching records across Databricks and ERPNext",
             "supplier_summary": "Ranking suppliers in Databricks",
             "overbilling_cases": "Querying overbilling cases in Databricks",
             "unlinked_overbilling_cases": "Comparing Databricks POs with ERPNext",
             "invoice_details": "Reading invoice evidence in Databricks",
             "overbilling_percentage": "Filtering verified overbilling cases by percentage",
             "query_dataset": "Running a read-only Databricks query",
             "investigate": "Investigating the ERPNext invoice",
             "propose": "Checking debit note eligibility in ERPNext",
             "review": "Reading the selected document",
             "draft_totals": "Calculating verified session draft totals"}
    progress(names.get(name, "Running " + name.replace("_", " ") + " tool"))
    count = requested_count(state["question"])
    limit = count or args.get("limit")
    source = requested_source(state["question"])
    if source not in ("ERPNext", "both"):
        if name == "list_orders":
            return unlinked_overbilling_cases(limit or 20)
        if name == "list_invoices":
            return warehouse_invoices(limit or 20)
        if name == "list_receipts":
            return warehouse_receipts(limit or 20)
        if name == "list_debit_notes":
            return {"reply": agent.clarification(
                "To list debit note documents, ask for purchase-system records explicitly. "
                "I can show potential adjustments from purchasing data without that access.")}
        if name in ("linked_records", "review", "investigate", "invoice_details"):
            ref = args.get("document") or mapping.reference(state) or selected
            if ref and ref.upper().startswith("CF25"):
                return warehouse_details(ref)
            if name == "investigate" and not ref:
                return warehouse_details("")
            return {"reply": agent.clarification(
                "That document is in the purchase system. Ask for the purchase-system record explicitly, "
                "or give me a CF25 purchase order to check in the purchasing report.")}
    if name == "unlinked_overbilling_cases":
        return unlinked_overbilling_cases(limit or 3)
    if name == "prepare_supplier_email":
        return supplier_email(state)
    if name == "query_dataset":
        try:
            columns, rows = select_rows(args["sql"])
        except ValueError as exc:
            return {"reply": dict(source="Databricks", **agent.clarification(str(exc)))}
        except Exception as exc:
            return {"reply": dict(source="Databricks", **agent.clarification(
                f"Databricks could not run this SELECT ({type(exc).__name__}). Rephrase the question or check the SQL warehouse connection."))}
        po_index = next((i for i, column in enumerate(columns) if column.lower() == "po_number"), None)
        try:
            if po_index is not None:
                rows = exclude_linked_po_rows(rows, po_index)
        except Exception:
            return {"reply": agent.clarification(
                "I could not verify which purchase orders are absent from the purchase system. Please retry.")}
        po_column = po_index == 0
        po_rows = [r[0] for r in rows if po_column and re.fullmatch(r"CF25[\w/-]+", str(r[0]))]
        return {"selected": po_rows[0] if len(po_rows) == 1 and len(rows) == 1 else "",
                "reply": dict(source="Databricks", selectable=po_column,
                              poc=bool(po_rows) and len(po_rows) == len(rows) and poc.enabled(),
                              drafts={},
                              text=(f"Read-only query returned {len(rows)} rows (maximum 50). "
                                    "These are source records, not verified debit note eligibility.\n"
                                    f"SQL: {args['sql']}"),
                              columns=columns, rows=rows)}
    if name == "overbilling_percentage":
        candidates = percentage_cases(args["min_percent"], args["max_percent"],
                                      args["include_max"], "po", 50)
        try:
            candidates = exclude_linked_po_rows(candidates, "po_number")
        except Exception:
            return {"reply": agent.clarification(
                "I could not verify which purchase orders are absent from the purchase system. Please retry.")}
        group = args["group_by"]
        if group == "supplier":
            grouped = {}
            for row in candidates:
                supplier = row["supplier_name"]
                item = grouped.setdefault(supplier, {"supplier_name": supplier, "orders": 0,
                                                     "recovery_JOD": Decimal(0)})
                item["orders"] += 1
                item["recovery_JOD"] += Decimal(str(row["net_potential_recovery_JOD"]))
            rows = sorted(grouped.values(), key=lambda r: r["recovery_JOD"], reverse=True)[:limit or 5]
        else:
            rows = candidates[:limit or 5]
        columns = (["PO number", "Supplier", "Overbilling % of PO JOD", "Potential recovery (JOD)",
                    "PO value (JOD)", "Invoice value (JOD)", "AP value (JOD)", "Paid value (JOD)"] if group == "po" else
                   ["Supplier", "Qualifying POs", "Potential recovery (JOD)"])
        keys = (["po_number", "supplier_name", "overbilling_pct", "net_potential_recovery_JOD",
                 "po_total_value_JOD", "invoice_value_JOD", "AP_Value_JOD", "paid_value_JOD"] if group == "po" else
                ["supplier_name", "orders", "recovery_JOD"])
        values = [[str(row.get(key, "")) for key in keys] for row in rows]
        lower, upper = args["min_percent"], args["max_percent"]
        upper_label = "at most" if args["include_max"] else "less than"
        text = (f"Found {len(rows)} qualifying CF25 {'POs' if group == 'po' else 'suppliers'} "
                f"with PO overbilling from {lower}% to {upper_label} {upper}%. "
                "Calculated as (paid JOD + AP JOD) / PO JOD × 100. "
                "Supplier totals include only POs in this percentage range that were absent from the purchase system. "
                "Results are based on the first 50 matching purchase records. "
                "Potential recovery is unposted and subject to review.")
        return {"selected": rows[0]["po_number"] if group == "po" and len(rows) == 1 else "",
                "reply": dict(source="Databricks", text=text, columns=columns, rows=values,
                              selectable=group == "po", poc=group == "po" and poc.enabled())}
    if name == "review_poc_draft":
        ref = args.get("document") or mapping.reference(state) or selected
        if not ref or not ref.startswith("CF25"):
            return mapping.unknown("Which CF25 purchase order should I review for a POC draft?")
        return poc.proposal(ERPNext(), ref)
    if name == "linked_records":
        ref = mapping.reference(state) or selected
        if not ref and not state.get("choices"):
            ref = args.get("document")
        return mapping.linked(ERPNext(), ref)
    kinds = {"list_invoices": "Purchase Invoice", "list_orders": "Purchase Order",
             "list_receipts": "Purchase Receipt", "list_debit_notes": "Debit Note"}
    if name in kinds:
        if name == "list_invoices":
            return invoice_list(source, limit)
        return recent(kinds[name], limit=limit)
    if name == "draft_totals":
        totals = {}
        drafts = state["drafts"]
        for currency, amount in drafts.values():
            totals[currency] = totals.get(currency, 0) + amount
        return {"reply": dict(source="ERPNext", text=f"{len(drafts)} verified drafts created in this session.",
                              columns=["Currency", "Potential recovery"],
                              rows=[[k, f"{v:,.2f}"] for k, v in totals.items()])}
    if name == "supplier_summary":
        return lookup("SUPPLIER", [], False, {**args, **({"limit": count} if count else {})})
    refs = re.findall(r"\b(?:(?:ACC-PINV|PUR-ORD|MAT-PRE)-[\w-]+|CF25[\w/-]+)",
                      state["question"].upper())
    ref = args.get("document") or (refs[0] if len(refs) == 1 else "")
    if name == "overbilling_cases":
        filters = {k: v for k, v in args.items() if k not in ("document", "page")}
        if args.get("page"):
            page_size = count or args.get("limit") or 20
            filters["offset_rows"] = (args["page"] - 1) * page_size
            filters["limit"] = page_size + 1
        if count:
            filters["limit"] = count + int(bool(args.get("page")))
        return lookup("CASES", [ref] if ref else [], False, filters)
    if name == "invoice_details":
        if ref.startswith("ACC-PINV-"):
            return mapping.linked(ERPNext(), ref)
        return warehouse_details(ref, limit=limit or 20)
    if len(refs) > 1 and not args.get("document"):
        return {"reply": {"text": "Please review one document at a time."}}
    if name == "investigate" and not ref and not selected:
        return find_invoice()
    ref = (ref or selected).upper()
    if not ref:
        return recent("Purchase Invoice", "Select an invoice first. ")
    if ref.startswith("CF25") and name != "propose":
        return warehouse_details(ref)
    if ref.startswith("ACC-PINV-"):
        return review_invoice(ERPNext(), ref, name in ("investigate", "propose"))
    if ref.startswith(("PUR-ORD-", "CF25")) and name in ("investigate", "propose"):
        return resolve_po({"requested_po": ref})
    if ref.startswith(("PUR-ORD-", "MAT-PRE-")):
        return rules({"question": "Review " + ref})
    return warehouse_details(ref)


def email_intent(q):
    return bool(re.search(r"\b(?:E-?MAILS?|MAILS?|NOTIFY)\b", q) and (
        re.search(r"\b(?:SEND|PREVIEW|COMPOSE|WRITE|NOTIFY|SHARE|ATTACH|SHOW)\b", q)
        or re.match(r"^(?:PLEASE )?(?:E-?MAIL|MAIL)\b", q)))


COUNT_WORDS = {name: number for number, name in enumerate((
    "ZERO", "ONE", "TWO", "THREE", "FOUR", "FIVE", "SIX", "SEVEN", "EIGHT", "NINE",
    "TEN", "ELEVEN", "TWELVE", "THIRTEEN", "FOURTEEN", "FIFTEEN", "SIXTEEN",
    "SEVENTEEN", "EIGHTEEN", "NINETEEN", "TWENTY"))}
LIST_ENTITY = r"(?:POS?|PURCHASE ORDERS?|INVOICES?|RECEIPTS?|DEBIT NOTES?|SUPPLIERS?|CASES?)"


def requested_count(question):
    q = question.upper()
    words = "|".join(COUNT_WORDS)
    match = re.search(rf"\b(\d{{1,3}}|{words})\s+(?:(?:ERP\s?NEXT|DATABRICKS|TOP|OVERBILLED|OVERBILLING)\s+)*{LIST_ENTITY}\b", q)
    if not match:
        return None
    value = match[1]
    return int(value) if value.isdecimal() else COUNT_WORDS[value]


def requested_source(question):
    q = question.upper()
    erp = bool(re.search(r"\b(?:ERP\s?NEXT|ERP)\b", q))
    warehouse = bool(re.search(r"\b(?:DATABRICKS|WAREHOUSE)\b", q))
    return "both" if erp and warehouse else "ERPNext" if erp else "Databricks" if warehouse else ""


def wants_unlinked_erpnext(question):
    if not re.search(r"\b(?:POs?|PURCHASE ORDERS?|CASES?)\b", question, re.I):
        return False
    absent_from_erp = re.search(r"\b(?:NOT\s+(?:IN|ON)|ABSENT\s+FROM|MISSING\s+FROM|WITHOUT\s+(?:A\s+)?(?:MATCH\s+IN)?)\s+ERP\s?NEXT\b", question, re.I)
    if absent_from_erp:
        return True
    if (re.search(r"\bERP\s?NEXT\s+(?:POs?|PURCHASE ORDERS?)\b|\b(?:POs?|PURCHASE ORDERS?)\s+IN\s+ERP\s?NEXT\b", question, re.I)
            and not re.search(r"\bDATABRICKS\b", question, re.I)):
        return False
    missing_debit = (re.search(r"\b(?:NO|WITHOUT|MISSING|NOT\s+HAVING)\s+(?:A\s+|AN\s+)?(?:EXISTING\s+)?(?:DRAFT\s+)?(?:DEBIT\s+NOTES?|POC)(?:\s+DRAFTS?)?\b", question, re.I)
                     or re.search(r"\b(?:DEBIT\s+NOTES?|POC)(?:\s+DRAFTS?)?\s+(?:NOT\s+|NEVER\s+)?(?:CREATED|RAISED|ISSUED|MADE)\b", question, re.I)
                     or re.search(r"\b(?:NOT\s+|NEVER\s+)(?:CREATED|RAISED|ISSUED|MADE)\s+(?:A\s+)?(?:DEBIT\s+NOTES?|POC)(?:\s+DRAFTS?)?\b", question, re.I))
    return bool(missing_debit and re.search(r"\b(?:WANT|SHOW|LIST|FIND|GET|GIVE|WHICH|ANY|NEED|DISPLAY)\b", question, re.I))


def _active_erpnext_reference(api, po):
    """Exact, non-cancelled references. Errors propagate so absence is never guessed."""
    checks = (
        ("Purchase Order", [["name", "=", po], ["docstatus", "!=", 2]]),
        ("Purchase Invoice", [["bill_no", "=", "POC-" + po], ["docstatus", "!=", 2]]),
        ("Purchase Invoice", [["custom_dbx_po_number", "=", po], ["docstatus", "!=", 2]]),
        ("Purchase Invoice", [["Purchase Invoice Item", "purchase_order", "=", po],
                              ["docstatus", "!=", 2]]),
    )
    for kind, filters in checks:
        rows = api.request(kind, params={"filters": json.dumps(filters),
                                         "fields": '["name"]', "limit_page_length": 1})
        if rows:
            return True
    return False


def exclude_linked_po_rows(rows, po_index):
    """Use only exact document-name lookups; do not read ERP document contents."""
    if not rows:
        return rows
    api = ERPNext()
    status = {}
    result = []
    for row in rows:
        po = row[po_index]
        if not isinstance(po, str) or not re.fullmatch(r"CF25[\w/-]{1,90}", po):
            continue
        if po not in status:
            status[po] = _active_erpnext_reference(api, po)
        if not status[po]:
            result.append(row)
    return result


def unlinked_overbilling_cases(limit=3, *, po_number=None, supplier="", skip=0):
    if type(limit) is not int or not 1 <= limit <= 50 or type(skip) is not int or not 0 <= skip <= 1000:
        return {"reply": agent.clarification("Choose 1 to 50 purchase orders for one request.")}
    progress("Comparing exact Databricks PO numbers with active ERPNext records")
    api = ERPNext()
    found, scanned, checked, matched, seen = [], 0, 0, 0, set()
    more_candidates = False
    try:
        while len(found) < limit and scanned < 150:
            batch = get_overbilling_cases.invoke({"limit": min(25, 150 - scanned),
                                                   "offset_rows": scanned,
                                                   "po_number": po_number, "supplier": supplier})
            if not batch:
                break
            scanned += len(batch)
            more_candidates = len(batch) == 25
            for row in batch:
                po = row.get("po_number", "")
                if not re.fullmatch(r"CF25[\w/-]{1,90}", po) or po in seen:
                    continue
                seen.add(po)
                checked += 1
                if not _active_erpnext_reference(api, po):
                    if matched >= skip:
                        found.append(row)
                        if len(found) == limit:
                            break
                    matched += 1
            if len(batch) < 25:
                break
            if po_number:
                break
    except Exception as exc:
        return {"reply": dict(source="Databricks + ERPNext",
                              text=f"Could not verify ERPNext references ({type(exc).__name__}). No unlinked POs are claimed; retry when both systems are available.")}
    next_page = (skip // 20 + 2 if not po_number and limit == 20 and len(found) == 20
                 and more_candidates and scanned < 150 else None)
    return {"selected": po_number if po_number and found else "",
            "reply": dict(source="Databricks + ERPNext", selectable=True,
                          poc=bool(found) and poc.enabled(), drafts={}, next_page=next_page,
                          text=(f"Showing {len(found)} of {limit} requested qualifying Databricks CF25 POs "
                                f"with no exact active ERPNext PO, linked invoice or POC draft "
                                f"among {checked} candidates checked. Review each PO before creating "
                                "a draft; email needs separate approval. No draft or email was created."),
                          columns=["po_number", "supplier_name", "buyer_name", "po_total_qty",
                                   "po_total_value_JOD", "invoice_value_JOD", "AP_Value_JOD",
                                   "paid_value_JOD", "overbilled_JOD",
                                   "debit_note_already_raised_JOD", "net_potential_recovery_JOD",
                                   "balance_payable_JOD"],
                          rows=[[str(r.get(k, "")) for k in (
                              "po_number", "supplier_name", "buyer_name", "po_total_qty",
                              "po_total_value_JOD", "invoice_value_JOD", "AP_Value_JOD",
                              "paid_value_JOD", "overbilled_JOD",
                              "debit_note_already_raised_JOD", "net_potential_recovery_JOD",
                              "balance_payable_JOD")] for r in found])}


def list_request(question):
    q = question.upper()
    if not (re.search(r"\b(?:GIVE|SHOW|LIST|GET|FIND|DISPLAY|PROVIDE|NEED|WANT)\b", q)
            and re.search(rf"\b{LIST_ENTITY}\b", q)):
        return None
    if (re.search(r"\b(?:FIND|INVESTIGATE)\b", q) and re.search(r"\bINVOICES?\b", q)
            and re.search(r"OVERCHARG|OVERBILL|UNUSUAL|MISMATCH", q)):
        return None  # Investigate the invoice, rather than list recent invoices.
    if re.search(r"\b(?:FOR|WHERE|WITH|BETWEEN|AFTER|BEFORE)\b", q):
        return None  # Let the model interpret filters rather than silently dropping them.
    count = requested_count(q)
    if count is not None and not 1 <= count <= 50:
        return {"reply": {"text": "Choose a number from 1 to 50 records for one request."}}
    source = requested_source(q)
    if source == "both":
        return {"reply": agent.clarification("Which source should I list first: Databricks or ERPNext?")}
    if re.search(r"\b(?:POS?|PURCHASE ORDERS?|CASES?)\b", q):
        if source == "ERPNext":
            return recent("Purchase Order", limit=count)
        return lookup("CASES", [], False, {"limit": count} if count else
                      {"offset_rows": 0, "limit": 21})
    if re.search(r"\bINVOICES?\b", q):
        return invoice_list(source, count)
    if re.search(r"\bDEBIT NOTES?\b", q):
        if source != "ERPNext":
            return {"reply": agent.clarification("To list debit note documents, ask for purchase-system records explicitly.")}
        return recent("Debit Note", limit=count)
    if re.search(r"\bRECEIPTS?\b", q):
        return recent("Purchase Receipt", limit=count) if source == "ERPNext" else warehouse_receipts(count or 20)
    if re.search(r"\bSUPPLIERS?\b", q):
        if source == "ERPNext":
            return {"reply": agent.clarification("I don't have an ERPNext supplier-list tool in this chat. I can show Databricks supplier recovery or review an exact ERPNext supplier on a document.")}
        return lookup("SUPPLIER", [], False, {"limit": count or 20})
    return None


def supplier_email(state):
    progress("Checking the debit note and email eligibility in ERPNext")
    question = state["question"]
    if re.search(r"\bFINANCE\b", question, re.I) and not re.search(r"\b(?:SUPPLIER|VENDOR)\b", question, re.I):
        return mapping.unknown("This action prepares the supplier test email. Finance notification is handled separately when an eligible draft is approved.")
    requested_addresses = re.findall(r"[\w.+-]+@[\w.-]+\.[A-Za-z]{2,}", question)
    if requested_addresses and any(address.casefold() != email.recipient("SUPPLIER").casefold()
                                   for address in requested_addresses):
        return mapping.unknown("I can only prepare this email for the configured internal test address.")
    ref = mapping.reference(state)
    if not ref:
        return recent("Debit Note", "Choose an unposted POC draft to prepare the internal test email. ")
    api = ERPNext()
    if ref.startswith("CF25"):
        name = poc.existing(api, ref)
        if not name:
            return {"selected": ref, "reply": dict(source="ERPNext", prepare=ref,
                text=f"No POC debit note draft exists for {ref}. Review and approve a draft first, then request the email.")}
        ref = name
    if not ref.startswith("ACC-PINV-"):
        return mapping.unknown("Choose a POC debit note draft or provide its ACC-PINV number.")
    doc = api.invoice(ref)
    try:
        progress("Preparing the supplier email and PDF preview")
        preview = email.poc_preview(doc)
        from app.notifications import attachment
        attachment.render(doc)
    except ValueError:
        return {"selected": ref, "reply": dict(source="ERPNext", link=api.link(ref),
            text="This record is not a verified unposted POC debit note. I cannot prepare a supplier test email for it.")}
    return {"selected": ref, "reply": dict(source="ERPNext", link=api.link(ref),
        text="Review and edit the email below. You can ask AI to improve the wording, then approve sending to the internal test mailbox. Nothing has been sent yet.",
        preview=preview, draft_ref=ref)}


def route(state):
    progress("Choosing the next procurement step")
    if re.fullmatch(r"Prepare supplier email for ACC-PINV-[\w-]+", state["question"], re.I):
        return supplier_email(state)
    poc_review = re.fullmatch(r"Review POC draft(?: for)? (CF25[\w/-]{1,90})", state["question"], re.I)
    if poc_review:
        progress("Checking the selected POC draft in Databricks and ERPNext")
        return poc.proposal(ERPNext(), poc_review[1].upper())
    if agent.enabled():
        try:
            return agent.respond(state, lambda name, args, doc: model_tool(state, name, args, doc),
                                 on_progress=progress)
        except agent.ModelError as exc:
            if "External model transport is disabled" in str(exc):
                progress("Using local deterministic rules")
                return rules(state)
            if (str(exc).startswith(("Could not get a valid Groq response", "The AI response could not be read"))
                    and not re.search(r"\b(?:ERP\s?NEXT|ERP)\b", state["question"], re.I)):
                fallback = list_request(state["question"])
                if fallback is not None:
                    progress("Continuing with the verified purchasing records")
                    return fallback
            raise
    q = state["question"].upper()
    if wants_unlinked_erpnext(state["question"]):
        return unlinked_overbilling_cases(requested_count(state["question"]) or 10)
    if email_intent(q):
        return supplier_email(state)
    direct = {"LIST INVOICES": "Purchase Invoice", "SHOW INVOICES": "Purchase Invoice",
              "SHOW RECEIPTS": "Purchase Receipt",
              "LIST DEBIT NOTES": "Debit Note"}
    if q in direct:
        return list_request(q)
    if q == "FIND SINGLE-INVOICE DATABRICKS MATCHES":
        return warehouse_details("")
    ref = mapping.reference(state)
    related = re.search(r"\b(CORRESPONDING|RELATED|OTHER (?:SYSTEM|DATA|SOURCE)|LINKED RECORDS?|CROSS[- ]?CHECK|MATCHING DATA)\b", q)
    target = re.search(r"\b(DATABRICKS|ERP ?NEXT|ERP)\b", q)
    explicit = mapping.DOCUMENT.findall(q)
    follow = re.search(r"\b(THIS|THAT|ITS|THESE|THOSE|IT|SAME|THEM)\b", q)
    cross = target and (explicit or follow or mapping.ORDINAL.search(q)) and (
        not ref or (target[1] == "DATABRICKS") != ref.startswith("CF25"))
    continuation = state.get("waiting_for_match") and (explicit or mapping.ORDINAL.search(q) or q.isdecimal())
    related = related and (explicit or state.get("choices") or state.get("previous") or target)
    warehouse_field = re.search(r"\b(BUYER|GRN|RECEIVED QUANTITY|PO VALUE|INVOICE QUANTITY|OVERBILLED VALUE|OVERBILLING PERCENTAGE)\b", q)
    wants_fields = warehouse_field and (state.get("choices") or ref) and (
        follow or explicit or mapping.ORDINAL.search(q) or re.search(r"\b(THE|WHO|WHAT)\b", q))
    if continuation or related or cross or wants_fields or (follow and ref and ref.startswith("ACC-PINV-") and re.search(r"\b(PO|OVERBILLING)\b", q)):
        if not ref:
            return {"reply": dict(waiting_for_match=True, **agent.clarification(
                "Which record should I match? Enter the document ID or choose a row, for example “the second one”."))}
        if wants_fields and ref.startswith("CF25") and not (related or cross or continuation):
            return lookup("CASES", [ref], False)
        if requested_source(q) not in ("ERPNext", "both"):
            return warehouse_details(ref) if ref.startswith("CF25") else {
                "reply": agent.clarification("Ask for the purchase-system record explicitly to check that document.")}
        return mapping.linked(ERPNext(), ref)
    if not explicit and mapping.ORDINAL.search(q) and state.get("choices"):
        if not ref:
            return mapping.unknown("I can’t identify that row. Please enter the document ID.")
        state = {**state, "previous": ref}
    if re.fullmatch(r"REVIEW (?:ACC-PINV|PUR-ORD|MAT-PRE)-[\w-]+", q):
        return rules(state)
    if re.fullmatch(r"REVIEW CF25[\w/-]+", q):
        return warehouse_details(ref)
    if state.get("choices") and not ref and follow and not explicit and re.search(
            r"\b(ITS|THIS|THAT|IT|SAME)\b", q):
        return mapping.unknown("Which record do you mean? Choose a row or give me its number.")
    page = re.fullmatch(r"SHOW TOP PO CASES(?: PAGE ([1-9]\d{0,4}))?", q)
    if page:
        number = int(page[1] or 1)
        return lookup("CASES", [], False, {"offset_rows": (number - 1) * 20, "limit": 21})
    if q == "SHOW DEBIT NOTES":
        return {"reply": agent.clarification("Ask for purchase-system debit notes explicitly to list documents.")}
    demo = re.fullmatch(r"REVIEW POC DRAFT (CF25[\w/-]+)", q)
    if demo and poc.enabled():
        return poc.proposal(ERPNext(), demo[1])
    if re.search(r"\b(?:CREATE|MAKE|RAISE|GENERATE|PREPARE|ISSUE|PROPOSE|DRAFT)\b", q) and re.search(r"\bDEBIT[\s-]*NOTE\b", q):
        return rules(state)
    if not explicit and not related and not cross:
        listed = list_request(q)
        if listed is not None:
            return listed
    result = rules(state)
    if result.get("reply", {}).get("text", "").startswith("Try "):
        result["reply"] = agent.clarification("General answers need a configured Groq key. I can still look up invoices and overbilling cases.")
    return result


def rules(state):
    q = state["question"].upper()
    invoices = re.findall(r"\bACC-PINV-[\w-]+", q)
    sources = re.findall(r"\b(?:PUR-ORD|MAT-PRE)-[\w-]+", q)
    orders = re.findall(r"\bCF25[\w/-]*", q)
    debit = re.search(r"\bDEBIT[\s-]*NOTES?\b", q)
    create = debit and re.search(r"\b(CREATE|MAKE|RAISE|GENERATE|PREPARE|ISSUE|PROPOSE)\b|^DRAFT (?:A |THE )?DEBIT", q)
    if requested_source(q) not in ("ERPNext", "both") and (invoices or sources) and not create:
        return {"reply": agent.clarification(
            "Ask for the purchase-system document explicitly, or give me a CF25 purchase order to check in purchasing data.")}
    if len(invoices) + len(orders) + len(sources) > 1:
        return {"reply": {"text": "Please review one document at a time."}}
    if create and not (invoices or sources or orders):
        if state.get("previous") and re.fullmatch(
            r"(?:PLEASE )?(?:CREATE|MAKE|RAISE|GENERATE|PREPARE|ISSUE|DRAFT|PROPOSE) "
            r"(?:(?:A|THE) )?(?:DRAFT )?DEBIT[ -]?NOTE(?: FOR (?:IT|THIS|THAT|THIS INVOICE|THE SAME INVOICE|THIS PO|THE SAME PO))?[.!?]*", q
        ):
            previous = state["previous"]
            if previous.startswith(("PUR-ORD-", "CF25")):
                return {"requested_po": previous}
            invoices = [previous]
        else:
            return recent("Purchase Invoice", "Choose the matching ERPNext invoice first. "
                          "A PO alone cannot authorize a debit note. ")
    if create and (orders or sources):
        if sources and sources[0].startswith("MAT-PRE-"):
            return {"reply": {"text": "Specify the linked purchase order or invoice for this receipt."}}
        return {"requested_po": (orders or sources)[0]}
    if sources:
        name = sources[0]
        kind = "Purchase Order" if name.startswith("PUR-ORD") else "Purchase Receipt"
        doc = ERPNext().source(kind, name)
        actions = {"prepare": name} if kind == "Purchase Order" else {}
        return {"selected": actions.get("prepare", ""), "reply": dict(source="ERPNext", text=describe(doc), **actions,
                              columns=["Item", "Quantity", "Rate", "Amount"],
                              rows=[[i["item_code"], i["qty"], i["rate"], i["amount"]] for i in doc["items"]])}
    if invoices:
        return review_invoice(ERPNext(), invoices[0], create)
    return lookup(q, orders, debit)


def resolve_po(state):
    progress("Finding the purchase order in ERPNext")
    po = state["requested_po"]
    api = ERPNext()
    names = api.invoices_for_po(po)
    if not names:
        if po.startswith("CF25") and poc.enabled():
            return poc.proposal(api, po)
        return {"reply": dict(source="ERPNext", text=f"No submitted purchase invoice links to {po}. "
                              "A debit note needs a posted invoice. If this is a Databricks PO, "
                              "verify its ERPNext reference. No draft created.")}
    if len(names) > 1:
        return {"reply": dict(source="ERPNext", text=f"{po} has multiple submitted invoices. "
                              "Choose one to review before requesting a draft.",
                              selectable=True, columns=["Invoice"], rows=[[n] for n in names])}
    return review_invoice(api, names[0], True, po)


def review_invoice(api, name, create, po=None):
    progress("Verifying invoice, receipt and prior adjustments in ERPNext")
    doc = api.invoice(name)
    if po and (doc["name"] != name or doc["docstatus"] != 1 or doc["is_return"]
               or not any(i.get("purchase_order") == po for i in doc["items"])):
        return {"reply": {"text": f"Cannot verify {name} against {po}. No draft created."}}
    adjustments = [] if doc["is_return"] else api.adjustments(name)
    if adjustments:
        explanation = ""
        try:
            c = compare_prices(api, name)
            explanation = (f"\n{c['po']} / {c['receipt']} · {c['item']}\n"
                           f"Ordered, received and invoiced {c['qty']} {c['uom']}. "
                           f"Invoice rate {c['billed']} minus PO rate {c['price']} = "
                           f"{c['billed'] - c['price']} per unit. Original difference "
                           f"{c['currency']} {c['amount']:,.2f} before tax. ")
        except (KeyError, ValueError):
            explanation = "\nOriginal price difference could not be verified. "
        rows = []
        for ref in adjustments:
            d = api.invoice(ref["name"])
            rows.append([d["name"], "Draft" if d["docstatus"] == 0 else "Submitted",
                         d["currency"], f"{d['grand_total']:,.2f}"])
        return {"selected": name, "reply": dict(source="ERPNext", text=(f"{po} → " if po else "") + describe(doc) + "\nThis invoice already has a debit note. "
                              "A second draft is blocked." + explanation, columns=["Debit note", "State", "Currency", "Amount"],
                              rows=rows, link=api.link(rows[0][0]))}
    if doc["is_return"]:
        if not doc.get("return_against") and (doc.get("bill_no") or "").startswith("POC-"):
            reply = dict(source="ERPNext", link=api.link(name), text=describe(doc) + "\n" + doc["remarks"])
            if doc.get("docstatus") == 0:
                reply["draft_ref"] = name
            return {"selected": name, "reply": reply}
        return {"selected": name, "reply": dict(source="ERPNext", text=f"{name} · Debit note against "
                              f"{doc['return_against']} · {doc['currency']} {doc['grand_total']:,.2f}",
                              link=api.link(name))}
    try:
        case = investigate(api, name)
        verify_warehouse(case, doc)
    except (KeyError, ValueError) as exc:
        reason = str(exc) if isinstance(exc, ValueError) else "Missing linked PO or receipt details."
        return {"reply": dict(source="ERPNext", text=describe(doc) + "\nDraft unavailable. " + reason,
                              link=api.link(name))}
    if po and case["po"] != po:
        return {"reply": {"text": "Invoice links changed. Review the PO again."}}
    if create:
        return {"case": case}
    return {"selected": name, "reply": dict(source="ERPNext", link=api.link(name), prepare=name,
        text=describe(doc) + f"\n{case['po']} / {case['receipt']} · {case['item']}\n"
        f"{case['qty']} units at {case['billed']} vs PO price {case['price']}. "
        f"Potential recovery: {case['currency']} {case['amount']:,.2f}. "
        "Say “create a debit note” to review a proposal.")}

def lookup(q, orders, debit, filters=None):
    if debit:
        return recent("Debit Note") if requested_source(q) in ("ERPNext", "both") else {
            "reply": agent.clarification("Ask for purchase-system debit notes explicitly to list documents.")}
    if "INVOICE" in q and not re.search("OVERBILL|OVERCHARG", q):
        return invoice_list(requested_source(q))
    if "RECEIPT" in q or "GRN" in q:
        return recent("Purchase Receipt") if requested_source(q) in ("ERPNext", "both") else warehouse_receipts()
    if not orders and requested_source(q) in ("ERPNext", "both") and ("PURCHASE ORDER" in q or "PO" in q):
        return recent("Purchase Order")
    if orders or re.search(r"\b(POs?|ORDERS?|CASES?)\b", q, re.I):
        options = filters or {}
        page = "offset_rows" in options
        raw_limit = options.get("limit", 20)
        if type(raw_limit) is not int or not 1 <= raw_limit <= 51:
            return {"reply": agent.clarification("Choose 1 to 50 purchase orders for one request.")}
        requested = raw_limit - int(page)
        return unlinked_overbilling_cases(min(requested, 50), po_number=orders[0] if orders else None,
                                          supplier=options.get("supplier", ""),
                                          skip=options.get("offset_rows", 0))
    if re.search(r"SUPPLIER|VENDOR|(?:OVER|POWER)[ -]*BILL|OVERCHARG|RECOVER", q):
        progress("Ranking supplier overbilling in purchasing records")
        options = filters or {}
        cases = get_overbilling_cases.invoke({"limit": 50, "supplier": options.get("supplier", "")})
        try:
            cases = exclude_linked_po_rows(cases, "po_number")
        except Exception:
            return {"reply": agent.clarification(
                "I could not verify which purchase orders are absent from the purchase system. Please retry.")}
        grouped = {}
        for row in cases:
            supplier = row["supplier_name"]
            item = grouped.setdefault(supplier, {"supplier_name": supplier, "orders": 0,
                                                 "recovery": Decimal(0)})
            item["orders"] += 1
            item["recovery"] += Decimal(str(row["net_potential_recovery_JOD"]))
        data = sorted(grouped.values(), key=lambda r: r["recovery"], reverse=True)[:options.get("limit", 20)]
        return {"reply": dict(source="Databricks",
                              text=f"Showing {len(data)} ranked supplier groups with potential overbilling. "
                              "CF25 orders absent from the purchase system among the first 50 candidates; "
                              "matched quantities and positive net JOD recovery.",
                              columns=["Supplier", "POs", "Potential JOD"],
                              rows=[[r["supplier_name"], r["orders"], f"{r['recovery']:,.2f}"] for r in data])}
    return {"reply": {"text": "Try “show overbilling”, “list invoices”, “show debit notes” or "
                      "“create a debit note for ACC-PINV-2026-00001”. Only drafts can be created."}}


def approval(state):
    c = state["case"]
    if c.get("poc"):
        progress("Preparing the POC debit note for your approval")
        choice = interrupt(dict(source="ERPNext · POC", text=poc.preview(c),
                                review=poc.review_details(c)))
        if choice != "approve":
            return {"reply": {"text": "Rejected. No draft created."}}
        progress("Creating the approved draft in ERPNext")
        return {"reply": poc.create(ERPNext(), c, approved=True)}
    finance = state.get("finance", "")
    choice = interrupt(dict(source="ERPNext", text=(
        f"{c['supplier']} · {c['invoice']} · {c['item']}\n{c['po']} / {c['receipt']}\n"
        f"{c['qty']} {c['uom']} × ({c['billed']} invoiced − {c['price']} agreed) = "
        f"{c['currency']} {c['amount']:,.2f} potential recovery.\n"
        "Confirm the PO price, supplier agreement and no prior adjustment. "
        "Approval creates one unposted draft with no stock movement. "
        "Choose Approve or Reject within 10 minutes."
        + (f" Approval also emails the verified draft to Finance test recipient {finance}." if finance else ""))))
    if choice != "approve":
        return {"reply": {"text": "Rejected. No draft created."}}
    api = ERPNext()
    progress("Rechecking records before creating the approved draft")
    if c["po"].upper().startswith("CF25"):
        verify_warehouse(c, api.invoice(c["invoice"]))
    progress("Creating the approved draft in ERPNext")
    result = create_draft(api, c, approved=True)
    text, _, link = result.partition(" | ")
    status, preview = email.notify(c, text, link, "")
    return {"reply": dict(source="ERPNext", text=f"{text} for {c['invoice']} · "
                          f"{c['currency']} {c['amount']:,.2f} potential recovery. No stock update. {status}",
                          link=link, preview=preview)}


def build():
    graph = StateGraph(State)
    graph.add_node("route", route)
    graph.add_node("resolve_po", resolve_po)
    graph.add_node("approval", approval)
    graph.add_edge(START, "route")
    def next_step(s):
        return "approval" if s.get("case") else END

    graph.add_conditional_edges("route", lambda s: "resolve_po" if s.get("requested_po") else next_step(s))
    graph.add_conditional_edges("resolve_po", next_step)
    graph.add_edge("approval", END)
    return graph.compile(checkpointer=InMemorySaver())


@app.get("/mode")
def mode():
    return {"mode": "Local rules - external models disabled for privacy",
            "transcription": False, "quota": agent.quota}


@app.post("/transcribe")
def transcribe():
    if not session.get("sid") or request.headers.get("X-Local-Chat") != "1":
        abort(403)
    if not agent.enabled():
        return {"error": "Voice transcription needs a Groq API key."}, 503
    formats = {"audio/webm": "webm", "audio/mp4": "m4a", "audio/ogg": "ogg"}
    if request.mimetype not in formats:
        abort(415)
    request.max_content_length = 16 * 1024 * 1024
    audio = request.get_data(cache=False)
    if not audio:
        abort(400)
    try:
        return {"text": agent.transcribe(audio, request.mimetype, formats[request.mimetype])}
    except agent.ModelError as exc:
        return {"error": str(exc)}, 502


@app.get("/")
def index():
    session.setdefault("sid", secrets.token_hex())
    session.setdefault("ledger_sid", secrets.token_hex(32))
    response = app.send_static_file("ledger/index.html")
    if not request.cookies.get("chat_owner"):
        response.set_cookie("chat_owner", secrets.token_hex(), httponly=True,
                            samesite="Strict", max_age=31536000)
    response.headers["Cache-Control"] = "no-store"
    response.headers["Content-Security-Policy"] = (
        "default-src 'self'; style-src 'self' 'unsafe-inline'; "
        "script-src 'self' 'unsafe-inline'; object-src 'none'; connect-src 'self'; base-uri 'none'")
    return response


@app.get("/legacy-chat")
def legacy_chat():
    session.setdefault("sid", secrets.token_hex())
    response = app.send_static_file("index.html")
    if not request.cookies.get("chat_owner"):
        response.set_cookie("chat_owner", secrets.token_hex(), httponly=True,
                            samesite="Strict", max_age=31536000)
    response.headers["Cache-Control"] = "no-store"
    return response


def archive_owner():
    token = request.cookies.get("chat_owner", "")
    if not session.get("sid") or not re.fullmatch("[0-9a-f]{64}", token) or request.headers.get("X-Local-Chat") != "1":
        abort(403)
    return hashlib.sha256(token.encode()).hexdigest()


@app.get("/history")
def history_index():
    return {"chats": history.chats(archive_owner())}


@app.get("/email-attachment/<token>")
def email_attachment(token):
    if request.headers.get("X-Local-Chat") != "1":
        abort(403)
    thread = request.args.get("thread", "")
    if not re.fullmatch("[0-9a-f-]{36}", thread):
        abort(400)
    archive_owner()
    sid = (session["sid"], thread)
    with lock:
        memory = conversations.get(sid, {})
        if memory.get("email_id") != token or memory.get("until", 0) <= monotonic():
            abort(404)
        draft_ref = memory.get("email_draft")
        preview = memory["preview"]
    if not draft_ref:
        abort(404)
    from app.notifications import attachment
    doc = ERPNext().invoice(draft_ref)
    if email.poc_preview(doc) != preview:
        abort(409)
    pdf = attachment.render(doc)
    return Response(pdf, mimetype="application/pdf",
                    headers={"Content-Disposition": f'inline; filename="{attachment.filename(doc)}"',
                             "Cache-Control": "no-store"})


@app.post("/email-improve")
def improve_email():
    if not request.is_json or request.headers.get("X-Local-Chat") != "1":
        abort(403)
    archive_owner()
    body = request.get_json()
    if not isinstance(body, dict) or not isinstance(body.get("thread"), str) or not re.fullmatch(
            r"[0-9a-f-]{36}", body["thread"]):
        abort(400)
    sid = (session["sid"], body["thread"])
    with lock:
        memory = conversations.get(sid, {})
        if not body.get("email_id") or memory.get("email_id") != body["email_id"] or memory.get("until", 0) <= monotonic():
            return {"error": "Email review expired. Prepare the email again."}, 409
        draft_ref, preview = memory["email_draft"], memory["preview"]
    try:
        if not draft_ref:
            return {"error": "AI improvement is available for a verified POC debit note draft."}, 400
        doc = ERPNext().invoice(draft_ref)
        if email.poc_preview(doc) != preview:
            return {"error": "Draft details changed. Prepare the email again."}, 409
        _, current = email.edited_message(doc, body.get("subject"), body.get("body"))
        amount = f"JOD {Decimal(str(doc['custom_dbx_net_potential_recovery_jod'])):,.2f}"
        response = agent.complete([
            {"role": "system", "content": (
                "Improve the professional tone and clarity of this supplier review email. Return only the revised plain-text body. "
                f"Keep these exact strings: {doc['custom_dbx_po_number']}, {doc['name']}, {amount}. "
                "Use ordinary ASCII hyphens in IDs and ordinary spaces in the amount. "
                "Preserve the factual claims, unposted status, and internal test notice. "
                "Use short paragraphs and a courteous, neutral request for confirmation. "
                "Do not add new facts, commitments, approvals, or recipients. Do not imply the adjustment is agreed or posted. "
                "Do not include a subject line or Markdown.")},
            {"role": "user", "content": current},
        ])
        improved = response.get("content")
        _, improved = email.edited_message(doc, body["subject"], improved)
        return {"body": improved}
    except (agent.ModelError, ValueError) as exc:
        return {"error": str(exc)}, 400
    except Exception:
        return {"error": "Could not improve this email now. Your edits are unchanged."}, 502


@app.route("/history/<thread>", methods=["GET", "DELETE"])
def history_thread(thread):
    owner = archive_owner()
    sid = (session["sid"], thread)
    with lock:
        pending.pop(sid, None)
        conversations.pop(sid, None)
        if request.method == "DELETE":
            history.delete(owner, thread)
            return {"deleted": True}
    return {"turns": history.read(owner, thread)}


def remember(memory, question, reply, selected):
    memory["selected"] = selected
    memory["waiting_for_match"] = reply.get("waiting_for_match", False)
    if "rows" in reply:
        memory["choices"] = list(dict.fromkeys(
            str(row[0]) for row in reply["rows"] if row and re.fullmatch(
                r"(?:(?:ACC-PINV|PUR-ORD|MAT-PRE)-[\w-]+|CF25[\w/-]+)", str(row[0]))))
    elif selected:
        memory["choices"] = []
    memory["turns"].append([
        {"role": "user", "content": question},
        {"role": "assistant", "content": agent.facts(reply)[:1800] + " " + reply.get("summary", "")[:500]},
    ])
    memory["turns"] = memory["turns"][-8:]


@app.post("/chat")
def chat():
    if not session.get("sid") or not request.is_json or request.headers.get("X-Local-Chat") != "1":
        abort(403)
    body = request.get_json()
    if not isinstance(body, dict):
        abort(400)
    thread = body.get("thread", "")
    if not isinstance(thread, str) or (thread and not re.fullmatch("[0-9a-f-]{36}", thread)):
        abort(400)
    owner = archive_owner() if thread else None
    sid = (session["sid"], thread) if thread else session["sid"]
    request_id = body.get("request_id")
    if request_id is not None:
        if not isinstance(request_id, str) or not re.fullmatch(r"[0-9a-f-]{36}", request_id):
            abort(400)
        progress_key = (session["sid"], request_id)
        with progress_lock:
            for key in list(progress_updates):
                if (key[0] == session["sid"] and key != progress_key
                        or progress_updates[key]["updated"] < monotonic() - 600):
                    del progress_updates[key]
            progress_updates[progress_key] = {"stage": "Connecting to the local agent",
                                               "steps": ["Connecting to the local agent"],
                                               "updated": monotonic()}
    else:
        progress_key = None
    if "email_id" in body:
        if not isinstance(body["email_id"], str) or body.get("decision") not in ("approve", "reject"):
            abort(400)
        with lock:
            memory = conversations.get(sid, {})
            if not body["email_id"] or memory.get("email_id") != body["email_id"] or memory["until"] <= monotonic():
                return {"text": "Email approval expired or already handled."}
            preview = memory["preview"]
            draft_ref = memory.get("email_draft")
        if body["decision"] == "reject":
            with lock:
                memory.pop("email_id", None)
                memory.pop("preview", None)
                memory.pop("email_draft", None)
            return {"text": "Email discarded. The draft is unchanged."}
        token_consumed = False
        try:
            progress("Verifying the approved email against the ERPNext draft", progress_key)
            doc = ERPNext().invoice(draft_ref) if draft_ref else None
            if doc and email.poc_preview(doc) != preview:
                return {"text": "Draft details changed. Review the email again. Nothing was sent."}
            subject, message = email.edited_message(
                doc, body.get("subject", preview["subject"]), body.get("body", preview["body"]))
            with lock:
                if memory.get("email_id") != body["email_id"] or memory.get("until", 0) <= monotonic():
                    return {"text": "Email approval expired or already handled."}
                memory.pop("email_id", None)
                memory.pop("preview", None)
                memory.pop("email_draft", None)
                token_consumed = True
            file = None
            if doc:
                progress("Generating the debit note PDF attachment", progress_key)
                from app.notifications import attachment
                file = (attachment.filename(doc), attachment.render(doc))
            progress("Sending the approved email through the configured provider", progress_key)
            html_body = (email.poc_email_html(
                doc["custom_dbx_po_number"], doc["custom_dbx_supplier_name"], doc["name"],
                Decimal(str(doc["custom_dbx_net_potential_recovery_jod"])), message)
                if doc else preview.get("html") if message == preview["body"] and subject == preview["subject"] else None)
            email.send("SUPPLIER", preview["address"], subject, message,
                       file=file, html_body=html_body)
            submitted_utc = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
            return {"source": "Email", "text": "Microsoft accepted the internal test email request. "
                    "Inbox delivery can take additional time; check the configured mailbox before retrying.",
                    "email_result": {"status": "accepted", "recipient": preview["address"],
                                     "subject": subject, "draft_ref": draft_ref,
                                     "attachment": file[0] if file else "",
                                     "submitted_utc": submitted_utc}}
        except email.OutlookError as exc:
            return {"text": str(exc)}
        except ValueError as exc:
            if not token_consumed:
                editable = dict(preview)
                if isinstance(body.get("subject"), str):
                    editable["subject"] = body["subject"][:180]
                if isinstance(body.get("body"), str):
                    editable["body"] = body["body"][:3000]
                return {"source": "Email", "text": f"Email not sent. {exc}",
                        "preview": editable, "email_id": body["email_id"],
                        "draft_ref": draft_ref,
                        "mail_provider": "Outlook" if email.outlook_ready() else "SMTP"}
            return {"text": f"Email not sent. {exc} Review the draft before trying again."}
        except Exception:
            return {"text": "Email delivery unconfirmed. Check the test mailbox. The draft is unchanged."}
    if "decision" in body:
        if body["decision"] not in ("approve", "reject") or not isinstance(body.get("id"), str):
            abort(400)
    elif not isinstance(body.get("question"), str) or not body["question"].strip():
        abort(400)
    with lock:
        for key, old in list(conversations.items()):
            if old["expiry"] <= monotonic():
                conversations.pop(key)
        if sid not in conversations:
            memory = {"turns": [], "drafts": {}, "selected": "", "choices": []}
            if thread:
                for t in history.read(owner, thread, recent=True):
                    remember(memory, t["question"], t["reply"], t["selected"])
            conversations[sid] = memory
        memory = conversations[sid]
        memory["expiry"] = monotonic() + 3600
        if body.get("reset") is True and "decision" not in body:
            progress("Starting a new chat", progress_key)
            pending.pop(sid, None)
            conversations.pop(sid, None)
            return {"text": "Chat cleared."}
        for key, (_, _, expiry) in list(pending.items()):
            if expiry <= monotonic():
                del pending[key]
        if "decision" in body:
            if sid not in pending or pending[sid][1] != body.get("id"):
                return {"text": "Review expired or already handled. Look up the invoice again."}
            graph, token, _ = pending.pop(sid)
            data = Command(resume=body["decision"])
        else:
            pending.pop(sid, None)
            graph, token = build(), secrets.token_hex()
            data = {"question": body["question"].strip(), "previous": memory["selected"],
                    "waiting_for_match": memory.get("waiting_for_match", False),
                    "choices": memory["choices"],
                    "history": [m for turn in memory["turns"] for m in turn],
                    "drafts": dict(memory["drafts"]), "finance": email.recipient("FINANCE")}
    progress_token = active_progress.set(progress_key)
    try:
        result = graph.invoke(data, {"configurable": {"thread_id": token}})
        if not result.get("__interrupt__"):
            reply = result["reply"]
            if reply.get("email_offer"):
                reply["text"] += " Would you like me to prepare an editable email draft for the supplier review?"
        with lock:
            if result.get("__interrupt__"):
                pending[sid] = graph, token, monotonic() + 600
                reply = {**result["__interrupt__"][0].value, "id": token}
            else:
                reply = result["reply"]
            case = result.get("case")
            memory["selected"] = reply.get("draft_ref") or (case["invoice"] if case else result.get("selected", ""))
            if case and body.get("decision") == "approve" and reply.get("link"):
                memory["drafts"][case["invoice"]] = (case["currency"], case["amount"])
            memory.pop("email_id", None)
            if reply.get("preview", {}).get("address") and (email.smtp_ready() or email.outlook_ready()):
                reply["mail_provider"] = "Outlook" if email.outlook_ready() else "SMTP"
                reply["email_id"] = secrets.token_hex()
                memory.update(email_id=reply["email_id"], preview=reply["preview"],
                              email_draft=reply.get("draft_ref"), until=monotonic()+600)
            question = body.get("question") or body["decision"]
            remember(memory, question, reply, memory["selected"])
            if thread:
                try:
                    history.save(owner, thread, question, reply, memory["selected"])
                except Exception:
                    reply["warning"] = "This exchange could not be saved locally."
            return reply
    except agent.ModelError as exc:
        return {"source": "Groq", "text": str(exc), "error": True}
    except (RuntimeError, ValueError) as exc:
        if str(exc) == "ERPNext GET failed (HTTP 404)" and "decision" not in body:
            return dict(source="ERPNext", **agent.clarification(
                "I couldn’t find that record in ERPNext. Could you check the document number?"))
        if ("decision" in body or "ACC-PINV-" in body.get("question","").upper()
                or str(exc).startswith(("ERPNext", "Too many linked"))):
            return {"text": str(exc)}
        return {"text": "Databricks query failed. Check the warehouse and PAT."}
    except Exception as exc:
        return {"text": f"Request failed ({type(exc).__name__}). Check the document ID and connection. "
                "Verify ERPNext before retrying a draft."}
    finally:
        active_progress.reset(progress_token)


if __name__ == "__main__":
    serve(app, host="127.0.0.1", port=8941)
