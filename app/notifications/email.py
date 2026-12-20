"""Opt-in demo notifications. Recipients are never taken from chat or ERPNext."""
import os
import json
import base64
import subprocess
from pathlib import Path
import smtplib
import ssl
from decimal import Decimal
from email.message import EmailMessage
from email.headerregistry import Address
from email.errors import HeaderParseError
from app.notifications import attachment


def smtp_ready():
    return bool(os.getenv("SMTP_HOST") and os.getenv("SMTP_FROM"))


class OutlookError(Exception):
    pass


def outlook_ready():
    return os.getenv("SUPPLIER_MAIL_PROVIDER", "").lower() == "outlook"


def send_outlook(address, subject, body, *, file=None):
    script = Path(__file__).with_name("send_outlook.ps1")
    payload = json.dumps(dict(address=address, subject=subject, body=body,
        attachment=dict(name=file[0], content=base64.b64encode(file[1]).decode("ascii")) if file else None)).encode("utf-8")
    result = subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-File", str(script)],
                            input=payload, capture_output=True, timeout=240,
                            creationflags=getattr(subprocess, "CREATE_NEW_CONSOLE", 0))
    if result.returncode in (1, 10):
        raise OutlookError("Microsoft sign-in or setup failed. Check Mail.Send consent. Nothing was sent.")
    if result.returncode == 11:
        raise OutlookError("Sign in with the same account as the test recipient. Nothing was sent.")
    if result.returncode == 12:
        raise OutlookError("Microsoft rejected the email request. Check your mailbox and permissions.")
    if result.returncode:
        raise OutlookError("Delivery unconfirmed. Check Sent Items before retrying.")
    return "Microsoft Graph"


def recipient(role):
    domain = os.getenv("INTERNAL_TEST_DOMAIN", "").strip().lower()
    address = os.getenv(role + "_TEST_EMAIL", "").strip()
    if not domain or not address or (role == "FINANCE" and not smtp_ready()):
        return ""
    try:
        parsed = Address(addr_spec=address)
        if parsed.domain.lower() == domain and parsed.addr_spec == address:
            return address
    except (ValueError, HeaderParseError):
        pass
    return ""


def poc_preview(doc):
    """Compose only from an unposted, verified standalone debit note."""
    po = doc.get("custom_dbx_po_number")
    supplier = doc.get("custom_dbx_supplier_name")
    if not (po and supplier and doc.get("docstatus") == 0 and doc.get("is_return") == 1
            and not doc.get("return_against") and doc.get("bill_no") == "POC-" + po
            and doc.get("currency") == "JOD" and not doc.get("update_stock")
            and (doc.get("supplier_name") or doc.get("supplier") or "").strip().casefold() == supplier.strip().casefold()
            and doc.get("custom_dbx_net_potential_recovery_jod") is not None):
        raise ValueError("ERPNext needs a verified standalone POC draft for this preview.")
    amount = Decimal(str(doc["custom_dbx_net_potential_recovery_jod"]))
    if amount <= 0 or amount != -Decimal(str(doc["grand_total"])):
        raise ValueError("ERPNext draft and potential recovery amounts differ. Email blocked.")
    return dict(address=recipient("SUPPLIER"),
                attachment=attachment.filename(doc),
                subject=f"[Internal test] Price review for {po} · {doc['name']}",
                body=(f"Dear {supplier} team,\n\n"
                      f"Our review of purchase order {po} identified a potential overcharge of JOD {amount:,.2f}. "
                      f"We have prepared draft debit note {doc['name']} for your review.\n\n"
                      "Please acknowledge receipt and confirm whether you agree with the adjustment. "
                      "If your records differ, please share the relevant invoice and pricing details.\n\n"
                      "Kind regards,\nProcurement Team\n\n"
                      "Internal simulation only. The draft has not been posted."))


def send(role, address, subject, body, *, file=None):
    if not address or address != recipient(role):
        raise ValueError("Internal test recipient unavailable")
    if role == "SUPPLIER" and outlook_ready():
        return send_outlook(address, subject, body, file=file)
    msg = EmailMessage()
    msg["From"] = os.environ["SMTP_FROM"]
    msg["To"] = address
    msg["Subject"] = subject
    msg.set_content(body)
    if file:
        msg.add_attachment(file[1], maintype="application", subtype="pdf", filename=file[0])
    with smtplib.SMTP(os.environ["SMTP_HOST"], int(os.getenv("SMTP_PORT") or 587), timeout=15) as smtp:
        smtp.starttls(context=ssl.create_default_context())
        if os.getenv("SMTP_USER"):
            smtp.login(os.environ["SMTP_USER"], os.environ["SMTP_PASSWORD"])
        smtp.send_message(msg)
    return "SMTP"


def notify(case, result, link, finance):
    subject = f"Demo price correction for {case['invoice']}"
    details = (f"{case['supplier']} · Invoice {case['invoice']} · {result}\n"
               f"PO {case['po']} price {case['price']}, invoiced {case['billed']} "
               f"for {case['qty']} units. Potential recovery {case['currency']} {case['amount']:,.2f}.")
    status = "Finance email disabled."
    if finance:
        try:
            send("FINANCE", finance, subject, details + "\n" + link)
            status = "Finance test email accepted by SMTP."
        except Exception:
            status = "Finance email unconfirmed. Check delivery separately. Do not recreate the draft."
    preview = dict(address=recipient("SUPPLIER"), subject=subject,
                   body=details + "\nPlease acknowledge this price correction.")
    return status, preview
