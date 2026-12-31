"""One owner's short-lived task and evidence references, shared across worker restarts."""
from contextlib import closing
import json
import os
import sqlite3
import time

TTL = 1800


def connect(path):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    db = sqlite3.connect(path, timeout=5)
    os.chmod(path, 0o600)
    db.execute("""CREATE TABLE IF NOT EXISTS contexts(
        role TEXT PRIMARY KEY, message INTEGER, expires INTEGER, body TEXT)""")
    db.execute("""CREATE TABLE IF NOT EXISTS investigations(
        role TEXT PRIMARY KEY, message INTEGER, expires INTEGER, body TEXT)""")
    return db


def store(path, role, message, reference, *, forget=False):
    with closing(connect(path)) as db, db:
        now = int(time.time())
        db.execute("DELETE FROM contexts WHERE expires<=?", (now,))
        db.execute("DELETE FROM investigations WHERE expires<=?", (now,))
        if not role:
            db.execute("DELETE FROM contexts")
            db.execute("DELETE FROM investigations")
            return
        reference = dict(reference)
        task = reference.pop("investigation", None)
        if task and not forget:
            reference["active_investigation"] = True
        changed = db.execute("""INSERT INTO contexts VALUES(?,?,?,?) ON CONFLICT(role)
                   DO UPDATE SET message=excluded.message,expires=excluded.expires,body=excluded.body
                   WHERE excluded.message>contexts.message""",
                   (role, message, now + TTL, json.dumps(reference))).rowcount
        if changed and forget:
            db.execute("DELETE FROM investigations WHERE role=?", (role,))
        elif changed and task:
            db.execute("INSERT OR REPLACE INTO investigations VALUES(?,?,?,?)",
                       (role, message, now + TTL, json.dumps(task)))


def investigation(path, role):
    if not role or not path.is_file():
        return {}
    with closing(connect(path)) as db:
        row = db.execute("SELECT body FROM investigations WHERE role=? AND expires>?",
                         (role, time.time())).fetchone()
    return json.loads(row[0]) if row else {}


def load(path, role=None):
    if not path.is_file():
        return {}
    with closing(connect(path)) as db:
        row = db.execute("""SELECT role,body FROM contexts WHERE expires>? AND (? IS NULL OR role=?)
                         ORDER BY message DESC LIMIT 1""", (time.time(), role, role)).fetchone()
    if not row:
        return {}
    # The router needs only a role. Never pass another specialist's history to a model.
    return dict(json.loads(row[1]), specialist=row[0])
