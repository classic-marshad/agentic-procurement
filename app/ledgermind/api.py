"""Local single-user dashboard API with session-bound, reviewed approvals."""
import json
import secrets
from functools import wraps
from pathlib import Path

from flask import Blueprint, abort, request, session, send_from_directory

from app.ledgermind.workflow import LedgerMind
from app.ledgermind.processing import Processor

bp = Blueprint("ledgermind", __name__, url_prefix="/ledger")
service = LedgerMind()
processor = Processor(service.store)
ASSETS = Path(__file__).resolve().parents[2] / "static" / "ledger"


def _local():
    return request.remote_addr in ("127.0.0.1", "::1")


def local_session(fn):
    @wraps(fn)
    def wrapper(*args, **kwargs):
        if not _local() or not session.get("ledger_sid"):
            abort(403)
        if request.method != "GET":
            if request.headers.get("X-Ledger-CSRF") != session.get("ledger_csrf"):
                abort(403)
            origin = request.headers.get("Origin")
            if origin and origin.rstrip("/") != request.host_url.rstrip("/"):
                abort(403)
        return fn(*args, **kwargs)
    return wrapper


@bp.get("")
@bp.get("/")
def index():
    if not _local():
        abort(403)
    session.setdefault("ledger_sid", secrets.token_hex(32))
    response = send_from_directory(ASSETS, "index.html")
    response.headers["Cache-Control"] = "no-store"
    response.headers["Content-Security-Policy"] = "default-src 'self'; style-src 'self' 'unsafe-inline'; script-src 'self' 'unsafe-inline'; object-src 'none'; connect-src 'self'; base-uri 'none'"
    return response


@bp.get("/session")
def session_status():
    if not _local():
        abort(403)
    session.setdefault("ledger_sid", secrets.token_hex(32))
    session.setdefault("ledger_csrf", secrets.token_urlsafe(24))
    return {"csrf": session["ledger_csrf"], "processing_enabled": processor.enabled()}


@bp.get("/cases")
@local_session
def cases():
    return {"cases": service.cases(), "in_progress": service.in_progress(),
            "processing_enabled": processor.enabled()}


@bp.post("/runs")
@local_session
def start_run():
    body = request.get_json(silent=True)
    if not isinstance(body, dict):
        abort(400)
    try:
        return processor.start(body.get("cases"), session["ledger_sid"],
                               retry=body.get("retry") is True)
    except (ValueError, TypeError) as exc:
        return {"error": str(exc)}, 409


@bp.get("/runs/<run_id>")
@local_session
def run_status(run_id):
    if len(run_id) > 100:
        abort(404)
    result = processor.status(run_id, session["ledger_sid"])
    if result is None:
        abort(404)
    return result


@bp.post("/scan")
@local_session
def scan():
    try:
        return service.scan()
    except Exception:
        return {"error": "Source scan failed. Check Databricks and ERPNext connectivity; existing cases were retained."}, 502


@bp.post("/proposals")
@local_session
def proposal():
    body = request.get_json(silent=True) or {}
    if not isinstance(body, dict):
        abort(400)
    try:
        return service.propose(body.get("ids"), body.get("kind"), session["ledger_sid"])
    except (ValueError, TypeError) as exc:
        return {"error": str(exc)}, 400


@bp.post("/execute/<kind>/<token>")
@local_session
def execute(kind, token):
    if kind not in ("draft", "email") or len(token) > 100:
        abort(400)
    try:
        return service.execute(token, kind, session["ledger_sid"])
    except ValueError as exc:
        return {"error": str(exc)}, 409


@bp.get("/outcomes/<token>")
@local_session
def outcomes(token):
    approval = service.store.approval(token)
    bound = json.loads(approval["payload"]) if approval else None
    if not isinstance(bound, dict) or bound.get("owner") != session["ledger_sid"]:
        abort(404)
    return {"state": approval["state"], "outcomes": service.store.outcomes(token)}


@bp.get("/history/<path:case_id>")
@local_session
def case_history(case_id):
    if not service.store.case(case_id):
        abort(404)
    return {"events": service.store.case_history(case_id)}


@bp.get("/email-preview/<path:case_id>")
@local_session
def email_preview(case_id):
    try:
        return service.email_preview(case_id)
    except (RuntimeError, ValueError) as exc:
        return {"error": str(exc)}, 400
    except Exception:
        return {"error": "ERPNext email preview unavailable"}, 502


@bp.get("/attachment/<path:case_id>")
@local_session
def pdf(case_id):
    from flask import Response
    from app.erpnext.client import ERPNext
    from app.notifications import attachment
    case = service.store.case(case_id)
    if not case or not case.get("draft_ref"):
        abort(404)
    api = ERPNext()
    if case.get("docstatus") == 1 and case["status"] in ("Completed", "Failed", "Unconfirmed"):
        processor._verify_document(api, case, case["draft_ref"], docstatus=1)
        data = api.submitted_pdf(case["draft_ref"])
    elif case["status"] == "Draft created":
        doc = api.invoice(case["draft_ref"])
        service.email_preview(case_id)
        data = attachment.render(doc) if case["action_kind"] == "poc" else attachment.render_linked(doc, case)
    else:
        abort(404)
    result = Response(data, mimetype="application/pdf")
    result.headers["Content-Disposition"] = 'inline; filename="debit-note.pdf"'
    result.headers["Cache-Control"] = "no-store"
    return result


@bp.post("/assistant")
@local_session
def assistant():
    from app.ledgermind.assistant import answer
    body = request.get_json(silent=True) or {}
    question = body.get("question") if isinstance(body, dict) else None
    if not isinstance(question, str) or not 1 <= len(question.strip()) <= 300:
        abort(400)
    return {"answer": answer(question, service.cases(),
                             service.store.latest_run(session["ledger_sid"]))}
