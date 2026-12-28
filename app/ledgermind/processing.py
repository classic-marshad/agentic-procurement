"""One explicitly authorized local POC run for linked invoice corrections."""
import logging
import os
import re
import smtplib
from decimal import Decimal
from threading import Thread
from time import monotonic
from urllib.parse import urlsplit

from app.databricks.client import get_overbilling_cases, invoice_details
from app.erpnext.client import ERPNext
from app.erpnext import standalone
from app.erpnext.debit_note import create_draft, investigate
from app.ledgermind.workflow import MAX_SCAN, amount, same_warehouse
from app.notifications import email

log = logging.getLogger("ledgermind.processing")


class ProcessError(Exception):
    def __init__(self, status, stage, message):
        self.status, self.stage = status, stage
        super().__init__(message)


class Processor:
    def __init__(self, store):
        self.store = store

    @staticmethod
    def enabled():
        host = urlsplit(os.getenv("ERPNEXT_BASE_URL", "")).hostname
        provider_ready = email.outlook_ready() or email.smtp_ready()
        return (os.getenv("LEDGERMIND_AUTO_PROCESS") == "1" and
                host in ("localhost", "127.0.0.1", "::1") and
                bool(email.recipient("SUPPLIER")) and provider_ready)

    def start(self, facts, owner, *, retry=False, background=True):
        if not self.enabled():
            raise ValueError("Local POC processing is disabled or the internal test mailbox is unavailable")
        if (not isinstance(owner, str) or len(owner) != 64 or
                not isinstance(facts, list) or not 1 <= len(facts) <= MAX_SCAN):
            raise ValueError("Select one or more cases to process")
        seen = set()
        for fact in facts:
            if (not isinstance(fact, dict) or
                    not isinstance(fact.get("id"), str) or not re.fullmatch(r"CF25[\w/-]{1,90}", fact["id"]) or
                    fact["id"] in seen or not isinstance(fact.get("updated"), str) or
                    len(fact["updated"]) > 50):
                raise ValueError("Invalid or duplicate case selection")
            amount(fact.get("net_jod"))
            seen.add(fact["id"])
        run_id = self.store.create_run(owner, facts, retry=retry)
        if background:
            Thread(target=self._run, args=(run_id, owner), daemon=True).start()
        else:
            self._run(run_id, owner)
        return {"run_id": run_id, "selected": len(facts)}

    def status(self, run_id, owner):
        run = self.store.run(run_id, owner)
        if not run:
            return None
        return {"run_id": run["id"], "state": run["state"], "cases": [
            {key: row[key] for key in ("case_id", "status", "stage", "amount", "draft_ref",
                                       "docstatus", "email_status", "error", "updated")}
            for row in run["cases"]]}

    def _run(self, run_id, owner):
        started = monotonic()
        run = self.store.run(run_id, owner)
        try:
            for item in run["cases"]:
                case_id = item["case_id"]
                try:
                    self._process_case(run_id, self.store.case(case_id))
                except ProcessError as exc:
                    self.store.stage(run_id, case_id, exc.stage, status=exc.status, detail=str(exc))
                except Exception as exc:
                    log.warning("processing_uncertain stage=unknown type=%s", type(exc).__name__)
                    self.store.stage(run_id, case_id, "unknown", status="Unconfirmed",
                                     detail="Unexpected outcome; inspect ERPNext and sent mail")
        finally:
            self.store.finish_run(run_id)
            log.info("run_finished count=%d duration_ms=%d", len(run["cases"]),
                     int((monotonic() - started) * 1000))

    @staticmethod
    def _warehouse(case):
        rows = get_overbilling_cases.invoke({"po_number": case["po"], "limit": 2})
        details = invoice_details.invoke({"document": case["po"], "limit": 3})
        if (len(rows) != 1 or len(details) != 1 or not same_warehouse(case, rows[0]) or
                details[0].get("invoice_number") != case["invoice"] or
                str(details[0].get("supplier_name") or "").strip().casefold() != case["supplier"].casefold() or
                details[0].get("article_code") != case.get("article") or
                details[0].get("grn_number") != case.get("grn") or
                amount(details[0].get("invoice_quantity")) != amount(case.get("quantity")) or
                amount(details[0].get("po_unit_value")) != amount(case.get("po_unit_rate")) or
                amount(details[0].get("derived_invoice_rate")) != amount(case.get("invoice_unit_rate")) or
                amount(details[0].get("derived_invoice_rate")) <= amount(details[0].get("po_unit_value")) or
                amount(details[0].get("verified_grn_qty")) != amount(details[0].get("invoice_quantity"))):
            raise ValueError("Databricks evidence changed or is ambiguous")

    @staticmethod
    def _verify_document(api, case, ref, *, docstatus):
        if case.get("action_kind") == "standalone":
            return standalone.verify(api, case, ref, docstatus)
        doc = api.invoice(ref)
        original = api.invoice(case["erp_invoice"])
        original_item = (original.get("items") or [{}])[0]
        items = doc.get("items") or []
        if (doc.get("name") != ref or doc.get("docstatus") != docstatus or
                doc.get("is_return") != 1 or doc.get("update_stock") not in (0, False, None) or
                doc.get("return_against") != case["erp_invoice"] or
                original.get("docstatus") != 1 or original.get("is_return") or
                doc.get("supplier") != original.get("supplier") or
                doc.get("company") != original.get("company") or
                doc.get("currency") != original.get("currency") or doc.get("currency") != "JOD" or
                not doc.get("credit_to") or doc.get("credit_to") != original.get("credit_to") or
                amount(doc.get("grand_total")) != -amount(case["net_jod"]) or
                amount(doc.get("net_total")) != -amount(case["net_jod"]) or len(items) != 1 or
                items[0].get("purchase_invoice_item") != original_item.get("name") or
                items[0].get("item_code") != original_item.get("item_code") or
                items[0].get("uom") != original_item.get("uom") or
                amount(items[0].get("conversion_factor")) != amount(original_item.get("conversion_factor")) or
                amount(original_item.get("qty")) <= 0 or
                amount(items[0].get("qty")) != -amount(original_item.get("qty")) or
                amount(items[0].get("rate")) <= 0 or
                amount(items[0].get("amount")) != -amount(case["net_jod"]) or
                not original_item.get("expense_account") or not original_item.get("cost_center") or
                items[0].get("expense_account") != original_item.get("expense_account") or
                items[0].get("cost_center") != original_item.get("cost_center")):
            raise ValueError("ERPNext debit note, source invoice, or accounting fields differ")
        adjustments = api.adjustments(case["erp_invoice"])
        if len(adjustments) != 1 or adjustments[0].get("name") != ref:
            raise ValueError("Another ERPNext debit note or adjustment exists")
        return doc

    def _process_case(self, run_id, case):
        case_id = case["id"]
        if case.get("action_kind") not in ("linked", "standalone"):
            raise ProcessError("Blocked", "validation",
                               "Standalone demo drafts have no valid source invoice and cannot be submitted")
        resume = case.get("resume_stage")
        ref = case.get("draft_ref") or ""
        try:
            api = ERPNext()
            if resume not in ("pdf", "email_request"):
                self._warehouse(case)
            if not email.recipient("SUPPLIER"):
                raise ValueError("Internal test recipient is unavailable")
            if not resume:
                if case["action_kind"] == "standalone":
                    standalone.context(api, case)
                    if standalone.references(api, case["po"]):
                        raise ValueError("Existing standalone recovery reference")
                    validated = {"po": case["po"], "currency": "JOD", "amount": amount(case["net_jod"])}
                else:
                    validated = investigate(api, case["erp_invoice"])
                if (validated["po"] != case["po"] or validated["currency"] != "JOD" or
                        validated["amount"] != amount(case["net_jod"])):
                    raise ValueError("ERPNext linked invoice no longer matches recovery evidence")
        except ValueError as exc:
            raise ProcessError("Blocked", "validation", str(exc)) from exc
        except Exception as exc:
            raise ProcessError("Failed", "validation", "Source validation is unavailable") from exc

        if not resume:
            self.store.stage(run_id, case_id, "draft_creation")
            try:
                if case["action_kind"] == "standalone":
                    ref = standalone.create(api, case)
                else:
                    result = create_draft(api, validated, approved=True)
                    ref = result.split(" | ")[0].removeprefix("Verified draft ")
                    if not ref or ref == result:
                        raise RuntimeError("Draft reference unconfirmed")
            except ValueError as exc:
                raise ProcessError("Blocked", "draft_creation", str(exc)) from exc
            except Exception as exc:
                raise ProcessError("Unconfirmed", "draft_creation",
                                   "Draft creation outcome unconfirmed; inspect ERPNext") from exc
            self.store.stage(run_id, case_id, "draft_verification", draft_ref=ref, docstatus=0)

        if resume not in ("pdf", "email_request"):
            try:
                draft = self._verify_document(api, case, ref, docstatus=0)
            except ValueError as exc:
                raise ProcessError("Failed", "draft_verification", str(exc)) from exc
            except Exception as exc:
                raise ProcessError("Unconfirmed", "draft_verification",
                                   "Draft verification unavailable; inspect ERPNext") from exc
            self.store.stage(run_id, case_id, "submission", draft_ref=ref, docstatus=0)
            try:
                api.submit_invoice(draft)
            except ValueError as exc:
                raise ProcessError("Failed", "submission", str(exc)) from exc
            except Exception as exc:
                raise ProcessError("Unconfirmed", "submission",
                                   "Submission outcome unconfirmed; inspect ERPNext") from exc
            try:
                self._verify_document(api, case, ref, docstatus=1)
            except Exception as exc:
                raise ProcessError("Unconfirmed", "submission_verification",
                                   "Submission verification unavailable; inspect ERPNext") from exc
            self.store.stage(run_id, case_id, "submission_verification", docstatus=1)
        else:
            try:
                self._verify_document(api, case, ref, docstatus=1)
            except Exception as exc:
                raise ProcessError("Unconfirmed", "submission_verification",
                                   "Submitted debit note could not be reconciled") from exc
            self.store.stage(run_id, case_id, "submission_verification", docstatus=1)

        self.store.stage(run_id, case_id, "pdf", docstatus=1)
        try:
            pdf = api.submitted_pdf(ref)
        except Exception as exc:
            raise ProcessError("Failed", "pdf", "Submitted debit note PDF unavailable; retry PDF stage") from exc

        notice = email.submitted_notice(case, ref)
        self.store.stage(run_id, case_id, "email_request", docstatus=1)
        try:
            self._verify_document(api, case, ref, docstatus=1)
            provider = email.send("SUPPLIER", notice["address"], notice["subject"],
                                  notice["body"], file=(notice["attachment"], pdf))
        except email.OutlookError as exc:
            if exc.not_sent:
                raise ProcessError("Failed", "email_request", "Mail provider rejected the request; no email was sent") from exc
            raise ProcessError("Unconfirmed", "email_request",
                               "Email outcome unconfirmed; check Sent Items before retrying") from exc
        except (smtplib.SMTPRecipientsRefused, smtplib.SMTPAuthenticationError) as exc:
            raise ProcessError("Failed", "email_request", "SMTP rejected the message before sending") from exc
        except ValueError as exc:
            raise ProcessError("Failed", "email_request", str(exc)) from exc
        except Exception as exc:
            raise ProcessError("Unconfirmed", "email_request",
                               "Email outcome unconfirmed; check Sent Items before retrying") from exc
        self.store.stage(run_id, case_id, "completion", status="Completed", docstatus=1,
                         email_status="accepted", detail=f"{provider} accepted internal test email; delivery unconfirmed")
