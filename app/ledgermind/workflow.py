"""Deterministic specialist investigation graph and approval-controlled actions."""
import hashlib
import hmac
import json
import logging
import re
import secrets
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from threading import Lock, Thread
from time import monotonic
from typing import TypedDict

from langgraph.graph import END, START, StateGraph

from app.databricks.client import get_overbilling_cases, invoice_details
from app.erpnext.client import ERPNext
from app.erpnext import poc
from app.erpnext.debit_note import investigate, create_draft
from app.notifications import attachment, email
from app.ledgermind.store import Store

log = logging.getLogger("ledgermind")
if not log.handlers:
    handler = logging.StreamHandler()
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    log.addHandler(handler)
log.setLevel(logging.INFO)
log.propagate = False
_action_lock = Lock()
MAX_SCAN = 20


def amount(value):
    try:
        number = Decimal(str(value))
    except (InvalidOperation, TypeError):
        raise ValueError("Missing financial amount") from None
    if not number.is_finite():
        raise ValueError("Invalid financial amount")
    return number


def digest(data):
    return hashlib.sha256(json.dumps(data, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def same_warehouse(case, row):
    if str(row.get("supplier_name") or "").strip() != case["supplier"]:
        return False
    if (amount(row.get("invoice_value")) <= amount(row.get("po_total_value")) or
            amount(row.get("invoice_value_JOD")) <= amount(row.get("po_total_value_JOD"))):
        return False
    return all(amount(row.get(field)) == amount(case[key]) for field, key in (
        ("po_total_value_JOD", "po_value_jod"),
        ("invoice_value_JOD", "invoice_value_jod"),
        ("overbilled_JOD", "gross_jod"),
        ("debit_note_already_raised_JOD", "adjusted_jod"),
        ("net_potential_recovery_JOD", "net_jod")))


class Investigation(TypedDict, total=False):
    row: dict
    case: dict


def procurement_intelligence(state: Investigation):
    row = state["row"]
    po = str(row.get("po_number") or "").strip()
    supplier = str(row.get("supplier_name") or "").strip()
    if not re.fullmatch(r"CF25[\w/-]{1,90}", po) or not supplier or len(supplier) > 140 or not supplier.isprintable():
        raise ValueError("Missing or invalid PO or supplier")
    gross = amount(row.get("overbilled_JOD"))
    adjusted = amount(row.get("debit_note_already_raised_JOD"))
    net = amount(row.get("net_potential_recovery_JOD"))
    if gross <= 0 or adjusted < 0 or net <= 0 or abs(gross - adjusted - net) > Decimal("0.01"):
        raise ValueError("Inconsistent JOD recovery calculation")
    if (amount(row.get("po_total_value")) <= 0 or
            amount(row.get("invoice_value")) <= amount(row.get("po_total_value")) or
            amount(row.get("invoice_value_JOD")) <= amount(row.get("po_total_value_JOD"))):
        raise ValueError("Invoice value must exceed PO value in source and JOD amounts")
    return {"case": dict(id=po, po=po, supplier=supplier,
                         po_value_jod=str(amount(row.get("po_total_value_JOD"))),
                         invoice_value_jod=str(amount(row.get("invoice_value_JOD"))),
                         gross_jod=str(gross), adjusted_jod=str(adjusted),
                         net_jod=str(net), currency="JOD", invoice="",
                         status="Investigating", reason="", action_kind="",
                         databricks_evidence={key: str(value) if value is not None else None
                                              for key, value in row.items()})}


def reconciliation(state: Investigation):
    case = state["case"].copy()
    po = case["po"]
    try:
        details = invoice_details.invoke({"document": po, "limit": 3})
        if not details:
            raise ValueError("Purchase report has no matching invoice line for this PO")
        if len(details) != 1:
            raise ValueError("Purchase report has multiple rows for this PO; invoice matching is ambiguous")
        if details[0].get("reconciliation_reason"):
            raise ValueError(details[0]["reconciliation_reason"])
        if not details[0].get("derived_invoice_rate"):
            raise ValueError("Invoice unit rate cannot be derived from the matched PO, supplier and quantities")
        if any(not details[0].get(field) for field in
               ("invoice_number", "grn_number", "article_code", "invoice_quantity",
                "verified_grn_qty", "po_unit_value")):
            raise ValueError("Purchase report invoice, GRN, article or quantity is missing")
        detail = details[0]
        case.setdefault("databricks_evidence", {}).update({key: str(value) if value is not None else None
                                           for key, value in detail.items()})
        if any(amount(detail[field]) <= 0 for field in
               ("invoice_quantity", "verified_grn_qty", "po_unit_value", "derived_invoice_rate")):
            raise ValueError("Purchase report quantity or rate is invalid")
        if amount(detail["verified_grn_qty"]).quantize(Decimal("0.000001")) != amount(detail["invoice_quantity"]).quantize(Decimal("0.000001")):
            raise ValueError("Purchase report received and invoiced quantities differ")
        if str(detail.get("supplier_name") or "").strip().casefold() != case["supplier"].casefold():
            raise ValueError("Supplier differs between warehouse reports")
        case["invoice"] = str(detail["invoice_number"])
        if not case["invoice"].isprintable() or len(case["invoice"]) > 140:
            raise ValueError("Invalid invoice reference in purchase report")
        case["article"] = str(detail.get("article_code") or "")
        case["grn"] = str(detail.get("grn_number") or "")
        case["quantity"] = str(detail.get("invoice_quantity") or "")
        case["verified_grn_qty"] = str(detail["verified_grn_qty"])
        case["po_unit_rate"] = str(detail.get("po_unit_value") or "")
        case["invoice_unit_rate"] = str(detail.get("derived_invoice_rate") or "")
        from app.erpnext import standalone
        api = ERPNext()
        standalone.context(api, case)
        if standalone.references(api, po):
            raise ValueError("Existing standalone recovery reference; reconcile ERPNext before processing")
        case.update(action_kind="standalone", source_currency="JOD", status="Ready")
        return {"case": case}
    except Exception as exc:
        reason = str(exc)[:240] if isinstance(exc, (ValueError, RuntimeError)) else "Reconciliation unavailable; check source systems"
        case["status"] = "Candidate" if isinstance(exc, ValueError) and reason.startswith((
            "Purchase report has multiple rows", "Purchase report has no matching invoice line",
            "Invoice unit rate cannot be derived", "No linked ERPNext invoice")) else "Blocked"
        case["reason"] = reason
    return {"case": case}


def recovery_advisor(state: Investigation):
    case = state["case"].copy()
    if case["status"] == "Ready" and amount(case["net_jod"]) <= 0:
        case.update(status="Blocked", reason="No positive net potential recovery", action_kind="")
    return {"case": case}


def timed(name, fn):
    def run(state):
        started = monotonic()
        try:
            result = fn(state)
            log.info("agent_complete agent=%s duration_ms=%d status=%s", name,
                     int((monotonic()-started)*1000), result.get("case", {}).get("status", "ok"))
            return result
        except Exception as exc:
            log.warning("agent_failed agent=%s duration_ms=%d type=%s", name,
                        int((monotonic()-started)*1000), type(exc).__name__)
            raise
    return run


def graph():
    flow = StateGraph(Investigation)
    flow.add_node("procurement_intelligence", timed("procurement_intelligence", procurement_intelligence))
    flow.add_node("reconciliation", timed("reconciliation", reconciliation))
    flow.add_node("recovery_advisor", timed("recovery_advisor", recovery_advisor))
    flow.add_edge(START, "procurement_intelligence")
    flow.add_edge("procurement_intelligence", "reconciliation")
    flow.add_edge("reconciliation", "recovery_advisor")
    flow.add_edge("recovery_advisor", END)
    return flow.compile()


class LedgerMind:
    def __init__(self, store=None):
        self.store = store or Store()
        self.flow = graph()
        self._scan_lock = Lock()
        self._scan_running = False

    def scan(self, *, background=True):
        started = monotonic()
        with self._scan_lock:
            if self._scan_running:
                return {"cases": self.store.cases(), "scanned": 0, "scan_limited": False,
                        "exceptions": 0, "in_progress": True}
            self._scan_running = True
        try:
            fetched = get_overbilling_cases.invoke({"limit": MAX_SCAN + 1})
            rows = fetched[:MAX_SCAN]
            seen = {str(row.get("po_number") or "") for row in rows}
            duplicates = Counter(str(row.get("po_number") or "") for row in rows)
            exceptions = 0
            work = []
            for row in rows:
                po = str(row.get("po_number") or "")
                try:
                    case = procurement_intelligence({"row": row})["case"]
                    if duplicates[po] > 1:
                        case.update(status="Blocked", reason="Multiple warehouse rows share this PO")
                    else:
                        work.append(row)
                except Exception as exc:
                    exceptions += 1
                    log.warning("investigation_failed type=%s", type(exc).__name__)
                    if not po:
                        continue
                    case = dict(id=po, po=po, supplier=str(row.get("supplier_name") or ""),
                        po_value_jod="0", invoice_value_jod="0", gross_jod="0", adjusted_jod="0",
                        net_jod="0", currency="JOD", invoice="", action_kind="", status="Blocked",
                        reason="Source financial evidence is invalid or incomplete")
                self.store.upsert_case(case)
            self.store.mark_missing(seen)
            if background:
                Thread(target=self._investigate_rows, args=(work,), daemon=True).start()
            else:
                self._investigate_rows(work)
            log.info("scan_discovered count=%d exceptions=%d duration_ms=%d", len(rows), exceptions,
                     int((monotonic()-started)*1000))
            return {"cases": self.store.cases(), "scanned": len(rows),
                    "scan_limited": len(fetched) > MAX_SCAN, "exceptions": exceptions,
                    "in_progress": background and bool(work)}
        except Exception:
            with self._scan_lock:
                self._scan_running = False
            raise

    def _investigate_rows(self, rows):
        try:
            with ThreadPoolExecutor(max_workers=4) as pool:
                futures = {pool.submit(self.flow.invoke, {"row": row}): str(row.get("po_number") or "")
                           for row in rows}
                for future in as_completed(futures):
                    try:
                        self.store.upsert_case(future.result()["case"])
                    except Exception as exc:
                        log.warning("investigation_failed type=%s", type(exc).__name__)
                        self.store.update_case(futures[future], "Blocked", "Investigation unavailable; check source systems")
        finally:
            with self._scan_lock:
                self._scan_running = False

    def cases(self):
        return self.store.cases()

    def in_progress(self):
        with self._scan_lock:
            return self._scan_running

    def propose(self, ids, kind, owner):
        if not isinstance(owner, str) or len(owner) != 64:
            raise ValueError("Local review session is required")
        if kind not in ("draft", "email") or not isinstance(ids, list) or not ids or len(ids) > MAX_SCAN:
            raise ValueError("Select cases for one action")
        ids = list(dict.fromkeys(ids))
        selected, eligible, excluded = [], [], []
        for case_id in ids:
            case = self.store.case(case_id)
            if not case:
                excluded.append({"id": case_id, "reason": "Case is no longer in the scan"})
                continue
            selected.append(case)
            valid = case["status"] == ("Ready" if kind == "draft" else "Draft created")
            if valid and (kind != "email" or bool(case["draft_ref"])):
                eligible.append(case)
            else:
                excluded.append({"id": case_id, "reason": case["reason"] or f"Current status: {case['status']}"})
        if not eligible:
            raise ValueError("No eligible cases in the selection")
        previews = []
        if kind == "email":
            sendable = []
            for c in eligible:
                try:
                    previews.append(self.email_preview(c["id"]))
                    sendable.append(c)
                except Exception as exc:
                    excluded.append({"id": c["id"], "reason": (str(exc) if isinstance(exc, (ValueError, RuntimeError))
                                                                     else "ERPNext email preview unavailable")})
            eligible = sendable
        if not eligible:
            raise ValueError("No eligible cases in the selection")
        facts = [{"id": c["id"], "net_jod": c["net_jod"], "status": c["status"],
                  "draft_ref": c["draft_ref"], "updated": c["updated"],
                  "preview": next((p for p in previews if p["case_id"] == c["id"]), None)} for c in eligible]
        token = secrets.token_urlsafe(32)
        expiry = (datetime.now(timezone.utc) + timedelta(minutes=10)).isoformat()
        bound = {"owner": owner, "facts": facts}
        self.store.add_approval(token, kind, bound, digest(bound), expiry)
        return {"approval_id": token, "expires": expiry, "kind": kind,
                "selected": len(selected), "eligible": eligible, "excluded": excluded, "previews": previews,
                "total_jod": str(sum((amount(c["net_jod"]) for c in eligible), Decimal(0)))}

    def execute(self, token, kind, owner):
        started = monotonic()
        with _action_lock:
            approval = self.store.approval(token)
            bound = json.loads(approval["payload"]) if approval else None
            if (not approval or approval["kind"] != kind or not isinstance(bound, dict)
                    or bound.get("owner") != owner or not self.store.consume(token, kind)):
                raise ValueError("Approval expired or already used. Review again")
            facts = bound["facts"]
            if digest(bound) != approval["fingerprint"]:
                self.store.finish(token)
                raise ValueError("Approval facts were modified; review again")
            try:
                for fact in facts:
                    case = self.store.case(fact["id"])
                    current = {key: case[key] for key in ("id", "net_jod", "status", "draft_ref", "updated")} if case else None
                    if current:
                        current["preview"] = fact.get("preview")
                    if not current or digest([current]) != digest([fact]):
                        self.store.outcome(token, fact["id"], kind, "excluded", "Case changed after review")
                        continue
                    try:
                        if kind == "draft":
                            self._draft(case, token)
                        else:
                            self._email(case, token, fact["preview"])
                    except (ValueError, RuntimeError) as exc:
                        status = "unconfirmed" if "unconfirmed" in str(exc).lower() else "failed"
                        self.store.update_case(case["id"], "Unconfirmed" if status == "unconfirmed" else case["status"], str(exc)[:240])
                        self.store.outcome(token, case["id"], kind, status, str(exc))
                    except Exception as exc:
                        self.store.update_case(case["id"], "Unconfirmed", "Operation outcome unconfirmed; check source system")
                        self.store.outcome(token, case["id"], kind, "unconfirmed", type(exc).__name__)
            finally:
                self.store.finish(token)
            results = self.store.outcomes(token)
            log.info("workflow_complete kind=%s cases=%d duration_ms=%d", kind, len(results),
                     int((monotonic()-started)*1000))
            return {"outcomes": results, "cases": self.store.cases()}

    def _draft(self, case, token):
        api = ERPNext()
        if case["action_kind"] == "poc":
            fresh = poc.proposal(api, case["po"])
            validated = fresh.get("case")
            if (not validated or validated["amount"] != amount(case["net_jod"]) or
                    validated["gross"] != amount(case["gross_jod"]) or
                    validated["adjusted"] != amount(case["adjusted_jod"])):
                raise ValueError("Source evidence changed; review again")
            rows = get_overbilling_cases.invoke({"po_number": case["po"], "limit": 2})
            if len(rows) != 1 or not same_warehouse(case, rows[0]):
                raise ValueError("Source evidence changed; review again")
            result = poc.create(api, validated, approved=True)
            ref = result["draft_ref"]
        elif case["action_kind"] == "linked":
            rows = get_overbilling_cases.invoke({"po_number": case["po"], "limit": 2})
            details = invoice_details.invoke({"document": case["po"], "limit": 3})
            if (len(rows) != 1 or len(details) != 1 or
                    str(details[0].get("invoice_number")) != case["invoice"] or
                    not same_warehouse(case, rows[0])):
                raise ValueError("Warehouse evidence changed; review again")
            validated = investigate(api, case["erp_invoice"])
            if validated["amount"] != amount(case["net_jod"]) or validated["po"] != case["po"]:
                raise ValueError("ERPNext evidence changed; review again")
            result = create_draft(api, validated, approved=True)
            ref = result.split(" | ")[0].removeprefix("Verified draft ")
        else:
            raise ValueError("No verified draft route")
        self.store.update_case(case["id"], "Draft created", ref=ref)
        self.store.outcome(token, case["id"], "draft", "created", ref)
        try:
            self.email_preview(case["id"])
            fresh_case = self.store.case(case["id"])
            document = api.invoice(ref)
            if fresh_case["action_kind"] == "poc":
                attachment.render(document)
            else:
                attachment.render_linked(document, fresh_case)
            self.store.update_case(case["id"], "Draft created", ref=ref, email_status="ready")
        except Exception as exc:
            log.warning("email_preview_unavailable type=%s", type(exc).__name__)
            self.store.update_case(case["id"], "Draft created", ref=ref, email_status="preview unavailable")

    def email_preview(self, case_id):
        case = self.store.case(case_id)
        if not case or case["status"] != "Draft created":
            raise ValueError("Email preview requires a verified debit note draft")
        rows = get_overbilling_cases.invoke({"po_number": case["po"], "limit": 2})
        if len(rows) != 1 or not same_warehouse(case, rows[0]):
            raise ValueError("Warehouse evidence changed; email preview blocked")
        doc = ERPNext().invoice(case["draft_ref"])
        if case["action_kind"] == "poc":
            preview = email.poc_preview(doc)
        elif case["action_kind"] == "linked":
            if (doc.get("docstatus") != 0 or doc.get("is_return") != 1 or doc.get("update_stock") or
                    doc.get("return_against") != case["erp_invoice"] or doc.get("currency") != "JOD" or
                    amount(doc.get("grand_total")) != -amount(case["net_jod"])):
                raise ValueError("ERPNext linked draft changed; email blocked")
            preview = dict(address=email.recipient("SUPPLIER"),
                subject=f"[Internal test] Draft debit note review · {case['po']} · {doc['name']}",
                body=(f"Please review unposted debit note draft {doc['name']} for purchase order {case['po']} "
                      f"and invoice {case['erp_invoice']}. Net potential recovery: JOD {amount(case['net_jod']):,.3f}. "
                      "This is an internal test message. No supplier has been contacted."),
                attachment=f"debit-note-{doc['name']}.pdf")
        else:
            raise ValueError("No verified email route")
        if not preview["address"]:
            raise ValueError("Authorized internal test recipient is not configured")
        return {"case_id": case_id, "draft_ref": case["draft_ref"],
                "address": preview["address"], "subject": preview["subject"],
                "body": preview["body"], "attachment": preview["attachment"]}

    def _email(self, case, token, approved_preview):
        preview = self.email_preview(case["id"])
        if preview != approved_preview:
            raise ValueError("Email recipient or content changed; review again")
        rows = get_overbilling_cases.invoke({"po_number": case["po"], "limit": 2})
        if len(rows) != 1 or not same_warehouse(case, rows[0]):
            raise ValueError("Warehouse evidence changed; review email again")
        doc = ERPNext().invoice(case["draft_ref"])
        if case["action_kind"] == "poc":
            if amount(doc["custom_dbx_net_potential_recovery_jod"]) != amount(case["net_jod"]):
                raise ValueError("ERPNext draft amount changed; review again")
            file = (attachment.filename(doc), attachment.render(doc))
        else:
            source = ERPNext().invoice(case["erp_invoice"])
            if doc.get("supplier") != source.get("supplier") or source.get("docstatus") != 1:
                raise ValueError("Linked supplier or source invoice changed; email blocked")
            file = (preview["attachment"], attachment.render_linked(doc, case))
        try:
            email.send("SUPPLIER", preview["address"], preview["subject"], preview["body"], file=file)
        except Exception as exc:
            raise RuntimeError("Email delivery unconfirmed; check Sent Items before any retry") from exc
        self.store.update_case(case["id"], "Emailed", email_status="accepted")
        self.store.outcome(token, case["id"], "email", "accepted", "Provider accepted internal test email")
