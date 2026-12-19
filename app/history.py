"""Local chat archive. Approval capabilities never enter the archive."""
import json
import sqlite3
from contextlib import closing, contextmanager
from pathlib import Path

from flask import current_app


@contextmanager
def database():
    directory = Path(current_app.instance_path)
    directory.mkdir(exist_ok=True)
    path = current_app.config.get("HISTORY_PATH", directory / "history.sqlite3")
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("""CREATE TABLE IF NOT EXISTS turns (
            id INTEGER PRIMARY KEY, owner TEXT, thread TEXT, question TEXT,
            reply TEXT, selected TEXT, created TEXT DEFAULT CURRENT_TIMESTAMP)""")
        db.execute("CREATE INDEX IF NOT EXISTS conversation ON turns(owner,thread,id)")
        yield db


def save(owner, thread, question, reply, selected):
    clean = {k: v for k, v in reply.items() if k not in ("id", "email_id", "preview")}
    if "id" in reply:
        clean["text"] = "Past proposal · request a fresh review to take action.\n" + clean["text"].split("Confirm the PO")[0].split("Approve one")[0]
    with database() as db:
        db.execute("INSERT INTO turns(owner,thread,question,reply,selected) VALUES(?,?,?,?,?)",
                   (owner, thread, question, json.dumps(clean, default=str), selected))


def chats(owner):
    with database() as db:
        return [dict(id=thread, title=title, updated=date) for thread, title, date in db.execute(
            """SELECT t.thread,substr(t.question,1,80),latest FROM turns t JOIN
            (SELECT min(id) first,max(id) last,max(created) latest FROM turns
             WHERE owner=? GROUP BY thread) ON t.id=first ORDER BY last DESC""", (owner,))]


def read(owner, thread, recent=False):
    with database() as db:
        rows = db.execute("""SELECT question,reply,selected,created FROM turns
            WHERE owner=? AND thread=? ORDER BY id DESC LIMIT ?""",
                          (owner, thread, 8 if recent else -1)).fetchall()
    return [dict(question=q, reply=json.loads(r), selected=s, created=date)
            for q,r,s,date in reversed(rows)]


def delete(owner, thread):
    with database() as db:
        db.execute("DELETE FROM turns WHERE owner=? AND thread=?", (owner, thread))
