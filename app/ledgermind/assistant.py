"""Grounded finance answers with optional loopback-only LLM intent routing."""
import json
import os
import re
from decimal import Decimal
from urllib.parse import urlsplit

import requests

VERIFIED = ("Ready", "Processing", "Completed", "Draft created", "Emailed")
INTENTS = {
    "recovery_total": "What is the total net potential recovery?",
    "largest_case": "Which is the largest recovery case?",
    "highest_supplier": "Which supplier has the highest overbilling?",
    "blocked": "Why are cases blocked?",
    "submitted": "How many debit notes have been submitted?",
    "failed_email": "Which emails failed?",
    "run_summary": "What happened during the latest processing run?",
    "case_status": "What are the case statuses?",
}


def local_intent(question):
    """Only the question goes to a configured local model; case data never does."""
    url = os.getenv("LEDGERMIND_LOCAL_LLM_URL", "").strip()
    model = os.getenv("LEDGERMIND_LOCAL_LLM_MODEL", "").strip()
    parsed = urlsplit(url)
    if (not model or parsed.scheme != "http" or
            parsed.hostname not in ("127.0.0.1", "localhost", "::1") or
            parsed.path != "/api/generate" or parsed.query or parsed.fragment):
        return None
    prompt = ("Classify this dashboard question. Return only JSON with one intent from: " +
              ", ".join(INTENTS) + ", unsupported. Do not answer or calculate.\nQuestion: " +
              question[:300])
    try:
        session = requests.Session()
        session.trust_env = False
        response = session.post(url, json={"model": model, "prompt": prompt,
                                           "format": "json", "stream": False,
                                           "options": {"temperature": 0}}, timeout=8,
                                allow_redirects=False)
        response.raise_for_status()
        intent = json.loads(response.json()["response"]).get("intent")
        return intent if intent in INTENTS else None
    except (requests.RequestException, ValueError, KeyError, TypeError):
        return None


def answer(question, cases, latest_run=None, *, classify=True):
    q = question.casefold().strip()
    verified = [c for c in cases if c["status"] in VERIFIED or
                (c["status"] in ("Failed", "Unconfirmed") and c.get("docstatus") == 1)]
    matching = [c for c in cases if any(v and str(v).casefold() in q for v in
                (c.get("po"), c.get("invoice"), c.get("draft_ref"), c.get("supplier")))]
    if matching:
        if re.search(r"why|reason|exception|blocked", q):
            c = matching[0]
            return c.get("reason") or f"{c['po']} has no recorded exception. Status: {c['status']}."
        if re.search(r"total|sum|recover", q) and len(matching) > 1:
            group = [c for c in matching if c in verified]
            total = sum((Decimal(c["net_jod"]) for c in group), Decimal(0))
            return f"{len(group)} verified matching cases have net potential recovery JOD {total:,.3f}. This is not cash recovered."
        c = matching[0]
        rates = (f" PO unit rate {c.get('po_unit_rate')}, invoice unit rate {c.get('invoice_unit_rate')}."
                 if c.get("po_unit_rate") and c.get("invoice_unit_rate") else "")
        return (f"{c['supplier']} · PO {c['po']} · invoice {c.get('invoice') or 'unverified'} · "
                f"status {c['status']} · net potential recovery JOD {Decimal(c['net_jod']):,.3f} · "
                f"debit note {c.get('draft_ref') or 'none'}.{rates}")
    if re.search(r"supplier", q) and re.search(r"highest|largest|most|top", q):
        totals = {}
        for c in verified:
            totals[c["supplier"]] = totals.get(c["supplier"], Decimal(0)) + Decimal(c["net_jod"])
        if not totals:
            return "No supplier has a verified recovery amount in the current scan."
        supplier = max(totals, key=totals.get)
        return f"{supplier} has the highest net potential recovery in this scan: JOD {totals[supplier]:,.3f}."
    if re.search(r"largest|biggest|highest", q) and re.search(r"case|recover|overbill|amount", q):
        if not verified:
            return "There are no verified recovery cases in the current scan."
        top = max(verified, key=lambda c: Decimal(c["net_jod"]))
        return (f"The largest verified case is PO {top['po']} for {top['supplier']}: "
                f"net potential recovery JOD {Decimal(top['net_jod']):,.3f}. This is not cash recovered.")
    if re.search(r"\b(top|list|show)\b", q) and re.search(r"\b(po|purchase order)\b", q):
        ranked = sorted(verified, key=lambda c: Decimal(c["net_jod"]), reverse=True)[:5]
        if not ranked:
            return "There are no verified recovery cases in the current scan."
        return "Top verified PO cases: " + "; ".join(
            f"{c['po']} ({c['status']}, JOD {Decimal(c['net_jod']):,.3f})" for c in ranked)
    if re.search(r"latest|recent|last", q) and re.search(r"run|process", q):
        if not latest_run:
            return "No processing run is recorded for this session."
        counts = {}
        for item in latest_run["cases"]:
            counts[item["status"]] = counts.get(item["status"], 0) + 1
        return (f"Latest run: {latest_run['state']}. " +
                "; ".join(f"{status}: {count}" for status, count in sorted(counts.items())) + ".")
    if re.search(r"submitted|posted", q) and re.search(r"debit|note|adjustment", q):
        count = sum(c.get("docstatus") == 1 for c in cases)
        return f"{count} debit notes are verified submitted in the current scan. This is not cash recovered."
    if re.search(r"email|mail", q) and re.search(r"fail|unsent|unconfirmed", q):
        troubled = [c for c in cases if c.get("stage") == "email_request" and c["status"] in ("Failed", "Unconfirmed")]
        return f"{len(troubled)} email requests need attention. " + "; ".join(
            f"{c['po']}: {c['status']}" for c in troubled[:5])
    if re.search(r"blocked|exception|fail", q):
        blocked = [c for c in cases if c["status"] in ("Blocked", "Failed", "Unconfirmed")]
        return (f"{len(blocked)} cases need attention. " + "; ".join(
            f"{c['po']}: {c.get('reason') or c['status']}" for c in blocked[:5]))
    if re.search(r"total|recover|amount|value", q):
        total = sum((Decimal(c["net_jod"]) for c in verified), Decimal(0))
        return f"Net potential recovery across {len(verified)} verified cases: JOD {total:,.3f}. This is not cash recovered."
    if re.search(r"email|sent|draft|approval|status|pending|process", q):
        names = ("Ready", "Processing", "Completed", "Failed", "Blocked", "Unconfirmed")
        return "; ".join(f"{name}: {sum(c['status'] == name for c in cases)}" for name in names)
    if re.search(r"^(?:list|show|which|what|how many).*(?:suppliers?|purchase orders?|invoices?)", q):
        names = sorted({c["supplier"] for c in cases if c.get("supplier")})
        return (f"{len(names)} suppliers in the current scan. " + ", ".join(names[:10]) +
                ("; ask for a specific supplier or identifier to see case details." if len(names) > 10 else "."))
    if classify:
        intent = local_intent(question)
        if intent:
            return answer(INTENTS[intent], cases, latest_run, classify=False)
    return "I cannot answer that reliably from the currently investigated cases. Try a supplier, PO, invoice, status, or recovery total."
