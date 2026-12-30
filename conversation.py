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
    return db


def store(path, role, message, reference):
    with closing(connect(path)) as db, db:
        db.execute("DELETE FROM contexts WHERE expires<=?", (time.time(),))
        if not role:
            db.execute("DELETE FROM contexts")
            return
        db.execute("""INSERT INTO contexts VALUES(?,?,?,?) ON CONFLICT(role)
                   DO UPDATE SET message=excluded.message,expires=excluded.expires,body=excluded.body
                   WHERE excluded.message>contexts.message""",
                   (role, message, int(time.time()) + TTL, json.dumps(reference)))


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
