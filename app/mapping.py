"""Read-only cross-system lookups. Never infer a join from names or amounts."""
import json
import re
from decimal import Decimal

from app import agent
from app.databricks.client import get_overbilling_cases
from app.erpnext import fields

DOCUMENT = re.compile(r"\b(?:(?:ACC-PINV|PUR-ORD|MAT-PRE)-[\w-]+|CF25[\w/-]+)", re.I)
ORDINAL = re.compile(r"\b(first|second|third|fourth|fifth|last|\d+(?:st|nd|rd|th))\b|\b(?:row|number|item)\s*#?(\d+)\b", re.I)


def unknown(reason):
    return {"reply": agent.clarification(reason)}


def reference(state):
    q = state["question"]
    refs = list(dict.fromkeys(DOCUMENT.findall(q.upper())))
    if refs:
        return refs[0] if len(refs) == 1 else None
    choices = state.get("choices", [])
    if q.isdecimal() and state.get("waiting_for_match"):
        return choices[int(q)-1] if 0 < int(q) <= len(choices) else None
    positions = ORDINAL.findall(q.lower())
    if positions:
        if len(positions) > 1:
            return None
        word = next(v for v in positions[0] if v)
        names = ["first", "second", "third", "fourth", "fifth"]
        n = (names.index(word)+1 if word in names else len(choices) if word == "last"
             else int(re.match(r"\d+", word)[0]))
        return choices[n-1] if 0 < n <= len(choices) else None
    return state.get("previous") or (choices[0] if len(choices) == 1 else None)


def po_for(api, doc):
    refs = set()
    for record in [doc] + ([api.invoice(doc["return_against"])] if doc.get("return_against") else []):
        if record.get("custom_dbx_po_number"):
            refs.add(record["custom_dbx_po_number"])
        if record.get("is_return") and (record.get("bill_no") or "").startswith("POC-"):
            refs.add(record["bill_no"][4:])
        refs.update(i["purchase_order"] for i in record.get("items", []) if i.get("purchase_order"))
    if len(refs) == 1:
        po = refs.pop()
        if re.fullmatch(r"CF25[\w/-]+", po):
            return po


def linked(api, ref):
    if not ref or not DOCUMENT.fullmatch(ref):
        return unknown("Which record should I match? Choose a row or enter the full PO or invoice number.")
    if ref.startswith("CF25"):
        refs = api.request("Purchase Invoice", params={
            "filters": json.dumps([["bill_no", "=", "POC-"+ref], ["is_return", "=", 1], ["docstatus", "!=", 2]]),
            "fields": '["name"]', "limit_page_length": 2})
        names = list(dict.fromkeys([r["name"] for r in refs] + api.invoices_for_po(ref)))
        if not names:
            return unknown(f"I couldn’t verify an ERPNext invoice or POC debit note for {ref}.")
        if len(names) > 1:
            return {"reply": dict(source="ERPNext", uncertain=True, selectable=True, columns=["Invoice"],
                                  rows=[[n] for n in names], text=f"Several records reference {ref}. Choose one.")}
        doc = api.invoice(names[0])
    elif ref.startswith("ACC-PINV-"):
        doc = api.invoice(ref)
    elif ref.startswith("MAT-PRE-"):
        doc = api.source("Purchase Receipt", ref)
    else:
        doc = api.source("Purchase Order", ref)
    po = po_for(api, doc)
    if not po or (ref.startswith("CF25") and ref != po):
        return unknown(f"I can’t verify one CF25 purchase order for {ref}. Please share the exact Databricks PO.")
    cases = get_overbilling_cases.invoke({"po_number": po, "limit": 2})
    if len(cases) != 1 or cases[0]["po_number"] != po:
        return unknown(f"{doc['name']} references {po}, but the current overbilling view did not return one unique row.")
    row = cases[0]
    supplier = str(row.get("supplier_name") or "").strip().casefold()
    names = [doc.get("supplier_name") or doc.get("supplier"), doc.get("custom_dbx_supplier_name")]
    if not supplier or not names[0] or any(n.strip().casefold() != supplier for n in names if n):
        return unknown(f"{doc['name']} references {po}, but I couldn’t verify the same supplier in both systems.")
    text = (f"{doc['name']} · {doc.get('status', '')} · {doc['currency']} {doc['grand_total']:,.2f}\n"
            f"Matched {po} and {row['supplier_name']}. Current net potential recovery "
            f"JOD {row['net_potential_recovery_JOD']:,.2f}.")
    mismatch = False
    if doc.get("is_return") and (doc.get("bill_no") or "").startswith("POC-"):
        mismatch = (doc["currency"] != "JOD" or
                    -Decimal(str(doc["grand_total"])) != Decimal(str(row["net_potential_recovery_JOD"])))
        if mismatch:
            text += " The draft amount or currency differs from the current estimate. Verify before proceeding."
    reply = dict(source="ERPNext + Databricks", text=text, uncertain=mismatch,
                 columns=["Databricks field", "Current value"],
                 rows=[[label, str(row[k]) if row[k] is not None else "Unknown"] for k,label in fields.LABELS.items()])
    if doc["name"].startswith("ACC-PINV-"):
        reply["link"] = api.link(doc["name"])
    return {"selected": doc["name"], "reply": reply}
