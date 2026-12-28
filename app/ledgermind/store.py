"""Local workflow journal. Source financial records remain in Databricks and ERPNext."""
import json
import os
import sqlite3
import secrets
from contextlib import contextmanager
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path


def now():
    return datetime.now(timezone.utc).isoformat()


class Store:
    def __init__(self, path=None):
        self.path = str(path or os.getenv("LEDGERMIND_DB") or Path("instance/ledgermind.sqlite3"))
        Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        with self.connect() as db:
            db.executescript("""
            CREATE TABLE IF NOT EXISTS cases (
              id TEXT PRIMARY KEY, data TEXT NOT NULL, status TEXT NOT NULL,
              reason TEXT NOT NULL DEFAULT '', draft_ref TEXT NOT NULL DEFAULT '',
              email_status TEXT NOT NULL DEFAULT '', updated TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS approvals (
              id TEXT PRIMARY KEY, kind TEXT NOT NULL, payload TEXT NOT NULL,
              fingerprint TEXT NOT NULL, expires TEXT NOT NULL, state TEXT NOT NULL,
              created TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS outcomes (
              id INTEGER PRIMARY KEY, approval_id TEXT NOT NULL, case_id TEXT NOT NULL,
              kind TEXT NOT NULL, status TEXT NOT NULL, detail TEXT NOT NULL,
              created TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS case_events (
              id INTEGER PRIMARY KEY, case_id TEXT NOT NULL, status TEXT NOT NULL,
              detail TEXT NOT NULL, created TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS runs (
              id TEXT PRIMARY KEY, owner TEXT NOT NULL, state TEXT NOT NULL,
              created TEXT NOT NULL, updated TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS run_cases (
              run_id TEXT NOT NULL, case_id TEXT NOT NULL, status TEXT NOT NULL,
              stage TEXT NOT NULL, amount TEXT NOT NULL, draft_ref TEXT NOT NULL DEFAULT '',
              docstatus INTEGER, email_status TEXT NOT NULL DEFAULT '',
              error TEXT NOT NULL DEFAULT '', created TEXT NOT NULL, updated TEXT NOT NULL,
              PRIMARY KEY(run_id,case_id));
            CREATE INDEX IF NOT EXISTS run_cases_active ON run_cases(case_id,status);
            """)
        self.recover_interrupted()

    @contextmanager
    def connect(self):
        db = sqlite3.connect(self.path, timeout=15)
        db.row_factory = sqlite3.Row
        try:
            with db:
                yield db
        finally:
            db.close()

    def upsert_case(self, case):
        case = {**case, "in_scan": True}
        with self.connect() as db:
            old = db.execute("SELECT data,status,reason,draft_ref,email_status FROM cases WHERE id=?", (case["id"],)).fetchone()
            status = old["status"] if old and old["status"] in (
                "Draft created", "Emailed", "Processing", "Completed", "Failed", "Unconfirmed") else case["status"]
            ref = old["draft_ref"] if old else ""
            mail = old["email_status"] if old else ""
            reason = old["reason"] if old and status == old["status"] else case.get("reason", "")
            if old and status in ("Draft created", "Emailed"):
                previous = json.loads(old["data"])
                if any(previous.get(k) != case.get(k) for k in
                       ("supplier", "po_value_jod", "invoice_value_jod", "gross_jod",
                        "adjusted_jod", "net_jod", "invoice", "article", "action_kind")):
                    status, reason = "Blocked", "Source evidence changed after draft creation; review ERPNext manually"
            if old and status in ("Processing", "Completed", "Failed", "Unconfirmed"):
                previous = json.loads(old["data"])
                for key in ("run_id", "stage", "docstatus", "resume_stage"):
                    if key in previous:
                        case[key] = previous[key]
                if any(previous.get(k) != case.get(k) for k in
                       ("supplier", "po_value_jod", "invoice_value_jod", "gross_jod",
                        "adjusted_jod", "net_jod", "invoice", "article", "action_kind")):
                    status, reason = "Blocked", "Source evidence changed; reconcile the ERPNext document manually"
            db.execute("""INSERT INTO cases VALUES (?,?,?,?,?,?,?)
              ON CONFLICT(id) DO UPDATE SET data=excluded.data,status=excluded.status,
              reason=excluded.reason,draft_ref=excluded.draft_ref,
              email_status=excluded.email_status,updated=excluded.updated""",
              (case["id"], json.dumps(case), status, reason, ref, mail, now()))
            if not old or old["status"] != status or old["reason"] != reason:
                db.execute("INSERT INTO case_events (case_id,status,detail,created) VALUES (?,?,?,?)",
                           (case["id"], status, reason[:300], now()))

    def cases(self):
        with self.connect() as db:
            return [case for row in db.execute("SELECT * FROM cases ORDER BY updated DESC")
                    if (case := self._case(row)).get("in_scan", True) or
                    case["status"] in ("Processing", "Completed", "Failed", "Unconfirmed")]

    def case(self, case_id):
        with self.connect() as db:
            row = db.execute("SELECT * FROM cases WHERE id=?", (case_id,)).fetchone()
            return self._case(row) if row else None

    @staticmethod
    def _case(row):
        data = json.loads(row["data"])
        data.update(status=row["status"], reason=row["reason"], draft_ref=row["draft_ref"],
                    email_status=row["email_status"], updated=row["updated"])
        return data

    def update_case(self, case_id, status, detail="", ref="", email_status=None):
        with self.connect() as db:
            db.execute("""UPDATE cases SET status=?,reason=?,draft_ref=CASE WHEN ?='' THEN draft_ref ELSE ? END,
              email_status=COALESCE(?,email_status),updated=? WHERE id=?""",
              (status, detail, ref, ref, email_status, now(), case_id))
            db.execute("INSERT INTO case_events (case_id,status,detail,created) VALUES (?,?,?,?)",
                       (case_id, status, detail[:300], now()))

    def case_history(self, case_id):
        with self.connect() as db:
            return [dict(row) for row in db.execute(
                "SELECT status,detail,created FROM case_events WHERE case_id=? ORDER BY id", (case_id,))]

    def mark_missing(self, seen):
        """Retire cases outside the latest successful displayed candidate scan."""
        with self.connect() as db:
            rows = db.execute("SELECT id,status,data FROM cases").fetchall()
            for row in rows:
                if row["id"] not in seen:
                    data = json.loads(row["data"])
                    data["in_scan"] = False
                    db.execute("UPDATE cases SET data=? WHERE id=?", (json.dumps(data), row["id"]))
                if row["id"] not in seen and row["status"] not in (
                        "Blocked", "Unconfirmed", "Processing", "Completed", "Failed"):
                    reason = "Not present in the latest top-case scan; review source systems"
                    db.execute("UPDATE cases SET status='Blocked',reason=?,updated=? WHERE id=?",
                               (reason, now(), row["id"]))
                    db.execute("INSERT INTO case_events (case_id,status,detail,created) VALUES (?,?,?,?)",
                               (row["id"], "Blocked", reason, now()))

    def recover_interrupted(self):
        """Never resume an uncertain external write after a server restart."""
        with self.connect() as db:
            active = db.execute("SELECT run_id,case_id FROM run_cases WHERE status='Processing'").fetchall()
            for row in active:
                reason = "Processing was interrupted; reconcile ERPNext and sent mail before retrying"
                db.execute("UPDATE run_cases SET status='Unconfirmed',error=?,updated=? WHERE run_id=? AND case_id=?",
                           (reason, now(), row["run_id"], row["case_id"]))
                db.execute("UPDATE cases SET status='Unconfirmed',reason=?,updated=? WHERE id=?",
                           (reason, now(), row["case_id"]))
                db.execute("INSERT INTO case_events(case_id,status,detail,created) VALUES (?,?,?,?)",
                           (row["case_id"], "Unconfirmed", reason, now()))
            if active:
                db.execute("UPDATE runs SET state='Interrupted',updated=? WHERE state='Processing'", (now(),))

    def create_run(self, owner, facts, *, retry=False):
        """Atomically bind the user's one Process action to exact visible cases and amounts."""
        run_id = secrets.token_urlsafe(24)
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            for fact in facts:
                row = db.execute("SELECT * FROM cases WHERE id=?", (fact["id"],)).fetchone()
                case = self._case(row) if row else None
                allowed = (case and (case["status"] == "Ready" if not retry else
                           case["status"] == "Failed" and case.get("stage") in
                           ("draft_verification", "submission", "pdf", "email_request") and
                           bool(case["draft_ref"]) and case.get("email_status") != "accepted"))
                if (not case or (not case.get("in_scan", True) and
                                 not (retry and case.get("stage") in ("pdf", "email_request") and
                                      case.get("docstatus") == 1)) or
                        not allowed or
                        Decimal(case["net_jod"]) != Decimal(str(fact["net_jod"])) or
                        case["updated"] != fact["updated"]):
                    raise ValueError("Selected case changed; refresh before processing")
                if db.execute("SELECT 1 FROM run_cases WHERE case_id=? AND status='Processing' LIMIT 1",
                              (fact["id"],)).fetchone():
                    raise ValueError("Selected case is already processing")
            stamp = now()
            db.execute("INSERT INTO runs VALUES (?,?,?,?,?)", (run_id, owner, "Processing", stamp, stamp))
            for fact in facts:
                db.execute("INSERT INTO run_cases VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                           (run_id, fact["id"], "Processing", "validation", str(fact["net_jod"]),
                            "", None, "", "", stamp, stamp))
                row = db.execute("SELECT data FROM cases WHERE id=?", (fact["id"],)).fetchone()
                data = json.loads(row["data"])
                if retry:
                    data["resume_stage"] = data.get("stage")
                data.update(run_id=run_id, stage="validation")
                db.execute("UPDATE cases SET data=?,status='Processing',reason='',updated=? WHERE id=?",
                           (json.dumps(data), stamp, fact["id"]))
                db.execute("INSERT INTO case_events(case_id,status,detail,created) VALUES (?,?,?,?)",
                           (fact["id"], "Processing", "validation", stamp))
        return run_id

    def run(self, run_id, owner):
        with self.connect() as db:
            run = db.execute("SELECT * FROM runs WHERE id=? AND owner=?", (run_id, owner)).fetchone()
            if not run:
                return None
            items = [dict(row) for row in db.execute(
                "SELECT * FROM run_cases WHERE run_id=? ORDER BY rowid", (run_id,))]
            return {**dict(run), "cases": items}

    def latest_run(self, owner):
        with self.connect() as db:
            row = db.execute("SELECT id FROM runs WHERE owner=? ORDER BY created DESC LIMIT 1",
                             (owner,)).fetchone()
        return self.run(row["id"], owner) if row else None

    def stage(self, run_id, case_id, stage, *, status=None, detail="", draft_ref=None,
              docstatus=None, email_status=None):
        stamp = now()
        with self.connect() as db:
            row = db.execute("SELECT data,status FROM cases WHERE id=?", (case_id,)).fetchone()
            if not row:
                raise ValueError("Case disappeared during processing")
            data = json.loads(row["data"])
            data.update(run_id=run_id, stage=stage)
            if docstatus is not None:
                data["docstatus"] = docstatus
            next_status = status or row["status"]
            db.execute("""UPDATE run_cases SET status=?,stage=?,error=?,
                         draft_ref=COALESCE(?,draft_ref),docstatus=COALESCE(?,docstatus),
                         email_status=COALESCE(?,email_status),updated=? WHERE run_id=? AND case_id=?""",
                       (next_status, stage, detail[:240], draft_ref, docstatus, email_status,
                        stamp, run_id, case_id))
            db.execute("""UPDATE cases SET data=?,status=?,reason=?,
                         draft_ref=COALESCE(?,draft_ref),email_status=COALESCE(?,email_status),
                         updated=? WHERE id=?""",
                       (json.dumps(data), next_status, detail[:240], draft_ref, email_status,
                        stamp, case_id))
            db.execute("INSERT INTO case_events(case_id,status,detail,created) VALUES (?,?,?,?)",
                       (case_id, next_status, f"{stage}: {detail}"[:300], stamp))

    def finish_run(self, run_id):
        with self.connect() as db:
            pending = db.execute("SELECT 1 FROM run_cases WHERE run_id=? AND status='Processing' LIMIT 1",
                                 (run_id,)).fetchone()
            if not pending:
                db.execute("UPDATE runs SET state='Finished',updated=? WHERE id=?", (now(), run_id))

    def approval(self, token):
        with self.connect() as db:
            row = db.execute("SELECT * FROM approvals WHERE id=?", (token,)).fetchone()
            return dict(row) if row else None

    def add_approval(self, token, kind, payload, fingerprint, expires):
        with self.connect() as db:
            db.execute("INSERT INTO approvals VALUES (?,?,?,?,?,?,?)",
                       (token, kind, json.dumps(payload), fingerprint, expires, "pending", now()))

    def consume(self, token, kind):
        with self.connect() as db:
            result = db.execute("""UPDATE approvals SET state='executing' WHERE id=? AND kind=?
              AND state='pending' AND expires>?""", (token, kind, now()))
            return result.rowcount == 1

    def finish(self, token):
        with self.connect() as db:
            db.execute("UPDATE approvals SET state='completed' WHERE id=?", (token,))

    def outcome(self, token, case_id, kind, status, detail=""):
        with self.connect() as db:
            db.execute("INSERT INTO outcomes (approval_id,case_id,kind,status,detail,created) VALUES (?,?,?,?,?,?)",
                       (token, case_id, kind, status, detail[:300], now()))

    def outcomes(self, token):
        with self.connect() as db:
            return [dict(r) for r in db.execute("SELECT case_id,kind,status,detail,created FROM outcomes WHERE approval_id=? ORDER BY id", (token,))]
