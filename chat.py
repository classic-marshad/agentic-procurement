"""Local single-user procurement chat. Run with python chat.py."""
import re
import secrets
from threading import Lock
from time import monotonic
from typing import TypedDict

from flask import Flask, abort, request, session
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.graph import START, END, StateGraph
from langgraph.types import Command, interrupt
from waitress import serve

from app.databricks.client import get_overbilling_cases, supplier_summary
from app.erpnext.client import ERPNext
from app.erpnext.debit_note import create_draft, investigate

app = Flask(__name__)
app.config.update(SECRET_KEY=secrets.token_hex(), SESSION_COOKIE_SAMESITE="Strict",
                  MAX_CONTENT_LENGTH=4096, TRUSTED_HOSTS=["127.0.0.1", "localhost"])
pending = {}
lock = Lock()


class State(TypedDict, total=False):
    question: str
    previous: str
    selected: str
    requested_po: str
    case: dict
    reply: dict


def recent(kind, prompt=""):
    docs = ERPNext().recent(kind)
    return {"reply": dict(source="ERPNext", text=prompt + (
        f"Latest {kind} records. Select a document to review it." if docs else f"No visible {kind} records."),
        columns=[kind, "Supplier", "Status", "Currency", "Total"], selectable=True,
        rows=[[d["name"], d["supplier"], d["status"], d["currency"], f"{d['grand_total']:,.2f}"]
              for d in docs])}


def describe(doc):
    return (f"{doc['name']} · {doc['supplier']} · {doc.get('status', 'Submitted')}\n"
            f"{doc['currency']} {doc['grand_total']:,.2f}")


def route(state):
    q = state["question"].upper()
    invoices = re.findall(r"\bACC-PINV-[\w-]+", q)
    sources = re.findall(r"\b(?:PUR-ORD|MAT-PRE)-[\w-]+", q)
    orders = re.findall(r"\bCF25[\w/-]*", q)
    debit = re.search(r"\bDEBIT[\s-]*NOTES?\b", q)
    create = debit and re.search(r"\b(CREATE|MAKE|RAISE|GENERATE|PREPARE|ISSUE|PROPOSE)\b|^DRAFT (?:A |THE )?DEBIT", q)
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
    po = state["requested_po"]
    api = ERPNext()
    names = api.invoices_for_po(po)
    if not names:
        return {"reply": dict(source="ERPNext", text=f"No submitted purchase invoice links to {po}. "
                              "A debit note needs a posted invoice. If this is a Databricks PO, "
                              "verify its ERPNext reference. No draft created.")}
    if len(names) > 1:
        return {"reply": dict(source="ERPNext", text=f"{po} has multiple submitted invoices. "
                              "Choose one to review before requesting a draft.",
                              selectable=True, columns=["Invoice"], rows=[[n] for n in names])}
    return review_invoice(api, names[0], True, po)


def review_invoice(api, name, create, po=None):
    doc = api.invoice(name)
    if po and (doc["name"] != name or doc["docstatus"] != 1 or doc["is_return"]
               or not any(i.get("purchase_order") == po for i in doc["items"])):
        return {"reply": {"text": f"Cannot verify {name} against {po}. No draft created."}}
    adjustments = api.adjustments(name)
    if adjustments:
        rows = []
        for ref in adjustments:
            d = api.invoice(ref["name"])
            rows.append([d["name"], "Draft" if d["docstatus"] == 0 else "Submitted",
                         d["currency"], f"{d['grand_total']:,.2f}"])
        return {"selected": name, "reply": dict(source="ERPNext", text=(f"{po} → " if po else "") + describe(doc) + "\nThis invoice already has a debit note. "
                              "A second draft is blocked.", columns=["Debit note", "State", "Currency", "Amount"],
                              rows=rows, link=api.link(rows[0][0]))}
    if doc["is_return"]:
        return {"reply": dict(source="ERPNext", text=f"{name} · Debit note against "
                              f"{doc['return_against']} · {doc['currency']} {doc['grand_total']:,.2f}",
                              link=api.link(name))}
    try:
        case = investigate(api, name)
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

def lookup(q, orders, debit):
    if debit:
        return recent("Debit Note")
    if "INVOICE" in q and not re.search("OVERBILL|OVERCHARG", q):
        return recent("Purchase Invoice")
    if "RECEIPT" in q or "GRN" in q:
        return recent("Purchase Receipt")
    if not orders and ("PURCHASE ORDER" in q or "ERPNEXT" in q and "PO" in q):
        return recent("Purchase Order")
    if orders or re.search(r"\b(POs?|ORDERS?|CASES?)\b", q, re.I):
        cases = get_overbilling_cases.invoke({"po_number": orders[0] if orders else None, "limit": 20})
        return {"selected": orders[0] if orders and cases else "",
                "reply": dict(source="Databricks", selectable=True, text="Up to 20 CF25 cases ranked by potential recovery."
                              if cases else "No matching CF25 cases.",
                              columns=["PO", "Supplier", "Excess", "Potential JOD"],
                              rows=[[r["po_number"], r["supplier_name"], f"{r['overbilling_pct']}%",
                                     f"{r['net_potential_recovery_JOD']:,.2f}"] for r in cases])}
    if re.search(r"SUPPLIER|VENDOR|(?:OVER|POWER)[ -]*BILL|OVERCHARG|RECOVER", q):
        data = supplier_summary.invoke({})
        return {"reply": dict(source="Databricks",
                              text=f"{len(data)} supplier groups with potential overbilling. "
                              "CF25 orders only · matched quantities · over 1% above PO value.",
                              columns=["Supplier", "POs", "Potential JOD"],
                              rows=[[r["supplier_name"], r["orders"], f"{r['recovery']:,.2f}"] for r in data])}
    return {"reply": {"text": "Try “show overbilling”, “list invoices”, “show debit notes” or "
                      "“create a debit note for ACC-PINV-2026-00001”. Only drafts can be created."}}


def approval(state):
    c = state["case"]
    choice = interrupt(dict(source="ERPNext", text=(
        f"{c['supplier']} · {c['invoice']} · {c['item']}\n{c['po']} / {c['receipt']}\n"
        f"{c['qty']} {c['uom']} × ({c['billed']} invoiced − {c['price']} agreed) = "
        f"{c['currency']} {c['amount']:,.2f} potential recovery.\n"
        "Confirm the PO price, supplier agreement and no prior adjustment. "
        "Approval creates one unposted draft with no stock movement. "
        "Choose Approve or Reject within 10 minutes.")))
    if choice != "approve":
        return {"reply": {"text": "Rejected. No draft created."}}
    result = create_draft(ERPNext(), c, approved=True)
    text, _, link = result.partition(" | ")
    return {"reply": dict(source="ERPNext", text=f"{text} for {c['invoice']} · "
                          f"{c['currency']} {c['amount']:,.2f} potential recovery. No stock update.", link=link)}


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


@app.get("/")
def index():
    session.setdefault("sid", secrets.token_hex())
    return app.send_static_file("index.html")


@app.post("/chat")
def chat():
    if not session.get("sid") or not request.is_json or request.headers.get("X-Local-Chat") != "1":
        abort(403)
    body = request.get_json()
    if not isinstance(body, dict):
        abort(400)
    if "decision" in body:
        if body["decision"] not in ("approve", "reject") or not isinstance(body.get("id"), str):
            abort(400)
    elif not isinstance(body.get("question"), str) or not body["question"].strip():
        abort(400)
    sid = session["sid"]
    with lock:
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
            data = {"question": body["question"].strip(), "previous": session.pop("selected", "")}
    try:
        result = graph.invoke(data, {"configurable": {"thread_id": token}})
        if result.get("__interrupt__"):
            with lock:
                pending[sid] = graph, token, monotonic() + 600
            return {**result["__interrupt__"][0].value, "id": token}
        if result.get("selected"):
            session["selected"] = result["selected"]
        return result["reply"]
    except (RuntimeError, ValueError) as exc:
        if ("decision" in body or "ACC-PINV-" in body.get("question","").upper()
                or str(exc).startswith(("ERPNext", "Too many linked"))):
            return {"text": str(exc)}
        return {"text": "Databricks query failed. Check the warehouse and PAT."}
    except Exception as exc:
        return {"text": f"Request failed ({type(exc).__name__}). Check the document ID and connection. "
                "Verify ERPNext before retrying a draft."}


if __name__ == "__main__":
    serve(app, host="127.0.0.1", port=8941)
