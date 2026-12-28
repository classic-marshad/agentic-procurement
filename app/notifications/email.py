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
from html import escape
from app.notifications import attachment


def smtp_ready():
    return bool(os.getenv("SMTP_HOST") and os.getenv("SMTP_FROM"))


class OutlookError(Exception):
    def __init__(self, message, *, not_sent=False):
        super().__init__(message)
        self.not_sent = not_sent


def outlook_ready():
    return os.getenv("SUPPLIER_MAIL_PROVIDER", "").lower() == "outlook"


def send_outlook(address, subject, body, *, file=None, html_body=None):
    script = Path(__file__).with_name("send_outlook.ps1")
    payload = json.dumps(dict(address=address, subject=subject, body=body, html=html_body,
        attachment=dict(name=file[0], content=base64.b64encode(file[1]).decode("ascii")) if file else None)).encode("utf-8")
    result = subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-File", str(script)],
                            input=payload, capture_output=True, timeout=240,
                            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    if result.returncode in (1, 10):
        raise OutlookError("Microsoft sign-in or setup failed. Check Mail.Send consent. Nothing was sent.", not_sent=True)
    if result.returncode == 11:
        raise OutlookError("Sign in with the same account as the test recipient. Nothing was sent.", not_sent=True)
    if result.returncode == 12:
        raise OutlookError("Microsoft rejected the email request. Check your mailbox and permissions.", not_sent=True)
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


def submitted_notice(case, debit_note_ref):
    """Deterministic internal-test notice for a verified submitted debit note."""
    address = recipient("SUPPLIER")
    if not address:
        raise ValueError("Authorized internal test recipient is not configured")
    amount = Decimal(str(case["net_jod"]))
    if not amount.is_finite() or amount <= 0 or case.get("action_kind") not in ("linked", "standalone"):
        raise ValueError("Verified linked recovery amount is required")
    po, invoice = case["po"], case.get("erp_invoice") or case.get("invoice") or "Databricks PO recovery"
    body = (f"Internal recovery test notice for {case['supplier']}\n\n"
            f"Purchase order: {po}\nOriginal invoice: {invoice}\n"
            f"Submitted ERPNext debit note: {debit_note_ref}\n"
            f"Verified adjustment: JOD {amount:,.3f}\n"
            f"PO unit rate: {case.get('po_unit_rate') or 'See source documents'}\n"
            f"Invoice unit rate: {case.get('invoice_unit_rate') or 'See source documents'}\n\n"
            "The attached PDF is the submitted ERPNext debit note. This test message "
            "was redirected to the authorized internal mailbox; no supplier was contacted. "
            "Submission records an accounting adjustment, not cash recovery.\n\n"
            "LedgerMind Finance")
    return {"address": address,
            "subject": f"[Internal test] Submitted debit note {debit_note_ref} for {po}",
            "body": body, "attachment": f"submitted-debit-note-{debit_note_ref}.pdf"}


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
    preview = dict(address=recipient("SUPPLIER"),
                attachment=attachment.filename(doc),
                subject=f"[Internal test] Draft debit note review · {po} · {doc['name']}",
                body=(f"Dear {supplier} team,\n\n"
                      f"Our review of purchase order {po} indicates potential AP overbilling of JOD {amount:,.2f}. "
                      f"We have attached draft debit note {doc['name']} for your review. The draft remains unposted.\n\n"
                      "Please confirm whether you agree with the proposed adjustment. If your records differ, "
                      "please share the relevant invoice and agreed pricing details so we can review them together.\n\n"
                      "Kind regards,\nProcurement Team\n\n"
                      "Internal test preview only. No supplier has been contacted."),
                html="")
    preview["html"] = poc_email_html(po, supplier, doc["name"], amount, preview["body"])
    return preview


def edited_message(doc, subject, body):
    """Validate editable copy while keeping recipient and attachment server-owned."""
    if not isinstance(subject, str) or not isinstance(body, str):
        raise ValueError("Enter an email subject and message.")
    subject, body = subject.strip(), body.strip().replace("\r\n", "\n")
    body = body.translate(str.maketrans({
        "\u2010": "-", "\u2011": "-", "\u2012": "-", "\u2013": "-", "\u2014": "-", "\u2212": "-",
        "\u00a0": " ", "\u202f": " ",
    }))
    if not 1 <= len(subject) <= 180 or "\n" in subject or "\r" in subject:
        raise ValueError("Subject must be one line of at most 180 characters.")
    if not 1 <= len(body) <= 3000 or any(ord(ch) < 32 and ch not in "\n\t" for ch in body):
        raise ValueError("Message must be at most 3,000 characters of plain text.")
    if doc is None:
        return subject, body
    po = str(doc["custom_dbx_po_number"])
    draft = str(doc["name"])
    amount = f"JOD {Decimal(str(doc['custom_dbx_net_potential_recovery_jod'])):,.2f}"
    if not all(value in body for value in (po, draft, amount)):
        raise ValueError(f"Keep the exact PO {po}, draft {draft}, and potential recovery {amount} in the message.")
    return subject, body


def poc_email_html(po, supplier, draft, amount, body=None):
    """Render approved plain text in an Outlook-friendly, escaped HTML layout."""
    if body is None:
        body = (f"Dear {supplier} team,\n\n"
                f"Please review the attached unposted draft debit note {draft} for purchase order {po}. "
                f"The potential AP overbilling adjustment is JOD {amount:,.2f}.\n\n"
                "Please confirm whether you agree with the proposed adjustment.\n\n"
                "Kind regards,\nProcurement Team\n\n"
                "Internal test only. No supplier has been contacted.")
    paragraphs = [part.strip() for part in body.replace("\r\n", "\n").split("\n\n") if part.strip()]
    footer = "Internal test only. No supplier has been contacted."
    if paragraphs and paragraphs[-1].lower().startswith("internal test only"):
        footer = paragraphs.pop()
    signoff = ""
    if paragraphs and paragraphs[-1].lower().startswith(("kind regards", "best regards", "warm regards", "sincerely")):
        signoff = paragraphs.pop()
    content = "".join(
        '<p style="margin:0 0 16px;color:#243247;font-family:Arial,Helvetica,sans-serif;'
        'font-size:15px;line-height:1.65;">'
        + escape(part, quote=True).replace("\n", "<br>") + "</p>"
        for part in paragraphs
    )
    po, draft = (escape(str(value), quote=True) for value in (po, draft))
    recovery = escape(f"JOD {amount:,.2f}", quote=True)
    footer = escape(footer, quote=True)
    signoff = escape(signoff, quote=True).replace("\n", "<br>")
    signoff_block = (f'<tr><td style="padding:0 30px 24px;color:#243247;font-family:Arial,Helvetica,sans-serif;'
                     f'font-size:15px;line-height:1.65;">{signoff}</td></tr>') if signoff else ""
    return f"""<!doctype html><html><head><meta charset="utf-8"></head>
<body style="margin:0;padding:0;background-color:#f3f6fb;color:#243247;font-family:Arial,Helvetica,sans-serif;">
<table role="presentation" cellpadding="0" cellspacing="0" border="0" width="100%" style="background-color:#f3f6fb;">
<tr><td align="center" style="padding:28px 12px;">
<table role="presentation" cellpadding="0" cellspacing="0" border="0" width="600" style="width:100%;max-width:600px;background-color:#ffffff;border:1px solid #dfe6ef;">
<tr><td style="padding:22px 30px;background-color:#163b63;color:#ffffff;font-family:Arial,Helvetica,sans-serif;">
<div style="font-size:12px;letter-spacing:1.5px;font-weight:700;color:#b7e8e4;">PROCUREMENT TEAM</div>
<div style="padding-top:8px;font-size:23px;line-height:1.3;font-weight:700;">Draft debit note for review</div>
</td></tr>
<tr><td style="padding:26px 30px 8px;font-family:Arial,Helvetica,sans-serif;">
<div style="margin:0 0 20px;padding:12px 15px;background-color:#eef7f6;border-left:4px solid #138a85;color:#205752;font-size:13px;line-height:1.5;">
This is an unposted draft for review. No adjustment has been agreed or posted.
</div>
{content}
</td></tr>
<tr><td style="padding:0 30px 26px;">
<table role="presentation" cellpadding="0" cellspacing="0" border="0" width="100%" style="background-color:#f6f8fc;border:1px solid #dfe6ef;font-family:Arial,Helvetica,sans-serif;">
<tr><td colspan="2" style="padding:13px 16px;border-bottom:1px solid #dfe6ef;color:#163b63;font-size:13px;font-weight:700;">REFERENCE DETAILS</td></tr>
<tr><td style="padding:10px 16px;color:#56667d;font-size:13px;">Purchase order</td><td align="right" style="padding:10px 16px;color:#243247;font-size:13px;font-weight:700;">{po}</td></tr>
<tr><td style="padding:10px 16px;color:#56667d;font-size:13px;">Draft debit note</td><td align="right" style="padding:10px 16px;color:#243247;font-size:13px;font-weight:700;">{draft}</td></tr>
<tr><td style="padding:11px 16px;border-top:1px solid #dfe6ef;color:#56667d;font-size:13px;">Potential adjustment</td><td align="right" style="padding:11px 16px;border-top:1px solid #dfe6ef;color:#117a76;font-size:16px;font-weight:700;">{recovery}</td></tr>
</table>
</td></tr>
{signoff_block}
<tr><td style="padding:15px 30px;background-color:#eaf0f7;border-top:1px solid #dfe6ef;color:#5b6c81;font-family:Arial,Helvetica,sans-serif;font-size:12px;line-height:1.6;">{footer}</td></tr>
</table>
</td></tr></table></body></html>"""


def send(role, address, subject, body, *, file=None, html_body=None):
    if not address or address != recipient(role):
        raise ValueError("Internal test recipient unavailable")
    if role == "SUPPLIER" and outlook_ready():
        return send_outlook(address, subject, body, file=file, html_body=html_body)
    msg = EmailMessage()
    msg["From"] = os.environ["SMTP_FROM"]
    msg["To"] = address
    msg["Subject"] = subject
    msg.set_content(body)
    if html_body:
        msg.add_alternative(html_body, subtype="html")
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
