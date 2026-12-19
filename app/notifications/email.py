"""Opt-in demo notifications. Recipients are never taken from chat or ERPNext."""
import os
import smtplib
import ssl
from email.message import EmailMessage
from email.headerregistry import Address
from email.errors import HeaderParseError


def recipient(role):
    domain = os.getenv("INTERNAL_TEST_DOMAIN", "").strip().lower()
    address = os.getenv(role + "_TEST_EMAIL", "").strip()
    if not domain or not address or not os.getenv("SMTP_HOST") or not os.getenv("SMTP_FROM"):
        return ""
    try:
        parsed = Address(addr_spec=address)
        if parsed.domain.lower() == domain and parsed.addr_spec == address:
            return address
    except (ValueError, HeaderParseError):
        pass
    return ""


def send(role, address, subject, body):
    if not address or address != recipient(role):
        raise ValueError("Internal test recipient unavailable")
    msg = EmailMessage()
    msg["From"] = os.environ["SMTP_FROM"]
    msg["To"] = address
    msg["Subject"] = subject
    msg.set_content(body)
    with smtplib.SMTP(os.environ["SMTP_HOST"], int(os.getenv("SMTP_PORT") or 587), timeout=15) as smtp:
        smtp.starttls(context=ssl.create_default_context())
        if os.getenv("SMTP_USER"):
            smtp.login(os.environ["SMTP_USER"], os.environ["SMTP_PASSWORD"])
        smtp.send_message(msg)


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
