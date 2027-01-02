"""One owner's role-scoped history and evidence references, shared across worker restarts."""
from contextlib import closing
import json
import os
import re
import sqlite3
import time

import evidence
from routing import ROLES

TTL = 1800


def connect(path):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    db = sqlite3.connect(path, timeout=5)
    os.chmod(path, 0o600)
    db.execute("""CREATE TABLE IF NOT EXISTS contexts(
        role TEXT PRIMARY KEY, message INTEGER, expires INTEGER, body TEXT)""")
    db.execute("""CREATE TABLE IF NOT EXISTS investigations(
        role TEXT PRIMARY KEY, message INTEGER, expires INTEGER, body TEXT)""")
    db.execute("""CREATE TABLE IF NOT EXISTS memory_settings(
        role TEXT PRIMARY KEY, enabled INTEGER NOT NULL, message INTEGER NOT NULL)""")
    db.execute("""CREATE TABLE IF NOT EXISTS memories(
        id INTEGER PRIMARY KEY AUTOINCREMENT, role TEXT NOT NULL, kind TEXT NOT NULL,
        body TEXT NOT NULL, created INTEGER NOT NULL, expires INTEGER)""")
    return db


def store(path, role, message, reference, *, forget=False, answer=""):
    with closing(connect(path)) as db, db:
        now = int(time.time())
        db.execute("DELETE FROM contexts WHERE expires<=?", (now,))
        db.execute("DELETE FROM investigations WHERE expires<=?", (now,))
        db.execute("DELETE FROM memories WHERE expires<=?", (now,))
        if not role:
            db.execute("DELETE FROM contexts WHERE message<=?", (message,))
            db.execute("DELETE FROM investigations WHERE message<=?", (message,))
            for name in ROLES:
                _reset(db, name, message)
            return
        if message <= _settings(db, role)[1]:
            return
        if forget:
            _reset(db, role, message)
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
            _archive(db, role, message, task, answer, now)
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


# Long-term memory is separate from the 30-minute continuation and its authority.
EPISODE_TTL = 30 * 86400
PAGE_SIZE = 5
NOTE_LIMIT = 12
HELP = ("/memory Austin on · enable 30-day investigation history\n"
        "/memory Austin prefer TEXT · save a preference\n"
        "/memory Austin correct ID TEXT · replace an entry\n"
        "/memory Austin list [PAGE] · /memory Austin search WORDS\n"
        "/memory Austin forget ID · off pauses · clear erases and disables\n"
        "Use Austin, Jane or Lorry. Notes stay until deleted.")


def _settings(db, role):
    return db.execute("SELECT enabled,message FROM memory_settings WHERE role=?", (role,)).fetchone() or (0, -1)


def _reset(db, role, message):
    if _settings(db, role)[1] >= message:
        return
    db.execute("DELETE FROM memories WHERE role=?", (role,))
    db.execute("INSERT OR REPLACE INTO memory_settings VALUES(?,0,?)", (role, message))


def _archive(db, role, message, task, answer, now):
    enabled, last = _settings(db, role)
    if (not enabled or message <= last or not answer or task.get("verdict") != "complete"
            or not evidence.verified(task)):
        return
    # Never retain tool arguments, raw observations, private reasoning or model plans.
    request = " ".join(task["request"].split())[:200]
    summary = " ".join(answer.split())[:240]
    tools = sorted({s["tool"] for s in task["sources"].values()})
    body = f"{request} · {summary} · {', '.join(tools)[:80]}"
    db.execute("INSERT INTO memories(role,kind,body,created,expires) VALUES(?,?,?,?,?)",
               (role, "investigation", body, now, now + EPISODE_TTL))
    db.execute("""DELETE FROM memories WHERE id IN (
        SELECT id FROM memories WHERE role=? AND kind='investigation'
        ORDER BY id DESC LIMIT -1 OFFSET 100)""", (role,))


def _entries(db, role, now):
    return db.execute("""SELECT id,kind,body,created FROM memories
        WHERE role=? AND (expires IS NULL OR expires>?) ORDER BY id DESC""", (role, now)).fetchall()


def _rank(rows, query):
    # Index only this role's unexpired records in RAM. No second durable copy to erase.
    terms = list(dict.fromkeys(t for t in evidence.excerpt_terms(query.replace("_", " "))
                               if (len(t) >= 3 or t.isdigit()) and t not in STOP_WORDS))[:16]
    if not terms or not rows:
        return []
    by_id = {row[0]: row for row in rows}
    with closing(sqlite3.connect(":memory:")) as index:
        try:
            index.execute("CREATE VIRTUAL TABLE docs USING fts5(body, tokenize='porter unicode61')")
        except sqlite3.OperationalError:
            def score(row):
                return len(set(evidence.excerpt_terms(row[2].replace("_", " "))).intersection(terms))
            return sorted((r for r in rows if score(r)), key=score, reverse=True)
        index.executemany("INSERT INTO docs(rowid,body) VALUES(?,?)", [(r[0], r[2]) for r in rows])
        match = " OR ".join(f'"{word}"' for word in terms)
        return [by_id[i] for i, in index.execute(
            "SELECT rowid FROM docs WHERE docs MATCH ? ORDER BY rank,rowid DESC", (match,))]


STOP_WORDS = set("the this that what when why how was are for and you did does with last about "
                 "can could please check investigate remember previous again from have my "
                 "почему как что это для уже".split())


def relevant_history(role, query, rows):
    """Avoid cross-job and cross-period hints even if generic words rank highly."""
    def anchors(text):
        # Compare identifiers independent of the words used to describe them.
        if role == "Austin":
            return {term for term in evidence.excerpt_terms(text)
                    if all(part.isdecimal() for part in term.split("_", 1))}
        words = "".join(c if c.isalnum() or c == "-" else " " for c in text).split()
        return {word[:7] for word in words if len(word) >= 7 and word[:4].isdecimal()
                and word[4] == "-" and word[5:7].isdecimal() and 1 <= int(word[5:7]) <= 12
                and (len(word) == 7 or word[7] == "-")}

    requested = anchors(query)
    seen = set()
    candidates = []
    # Entries arrive newest first. Deduplicate before ranking so a stale
    # answer cannot win just because it repeats more of the query.
    for row in rows:
        if row[1] != "preference":
            targets = anchors(row[2])
            if requested and targets and requested.isdisjoint(targets):
                continue
            if row[1] == "investigation":
                # Only the latest matching investigation for a repeated request.
                request = row[2].partition(" · ")[0].casefold()
                if request in seen:
                    continue
                seen.add(request)
        candidates.append(row)
    return _rank(candidates, query)


def recall(path, role, query):
    if role not in ROLES or not path.is_file():
        return {}
    with closing(connect(path)) as db:
        if not _settings(db, role)[0]:
            return {}
        rows = _entries(db, role, time.time())
    notes = [r for r in rows if r[1] == "preference"]
    ranked = relevant_history(role, query, rows)
    preferred = [r for r in ranked if r[1] != "investigation"]
    result = {}
    if preferred or notes:
        result["owner_notes"] = [r[2] for r in (preferred + [r for r in notes if r not in preferred])[:4]]
    episodes = [r for r in ranked if r[1] == "investigation"][:2]
    if episodes:
        result["past_investigations"] = [
            dict(date=time.strftime("%Y-%m-%d", time.gmtime(r[3])), excerpt=r[2]) for r in episodes]
    return result


def manage(path, prompt, message, history, *, apply=False):
    """Preview a literal owner command, then apply it only on accepted delivery."""
    parts = prompt.split(maxsplit=3)
    if len(parts) < 2 or parts[1].title() not in ROLES:
        return HELP
    role = parts[1].title()
    action = parts[2].lower() if len(parts) > 2 else "list"
    arg = parts[3].strip() if len(parts) > 3 else ""
    if action not in {"on", "off", "clear", "list", "search", "forget", "correct", "prefer"}:
        return HELP
    if action in {"on", "off", "clear"} and arg:
        return HELP
    if not history and action not in {"clear", "forget", "off"}:
        return "History disabled. Set HISTORY_MESSAGES above 1 to use persistent memory."
    now = int(time.time())
    with closing(connect(path)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("DELETE FROM memories WHERE expires<=?", (now,))
        enabled, last = _settings(db, role)
        rows = _entries(db, role, now)
        if action in {"list", "search"}:
            if apply:
                return
            if action == "search":
                if not arg:
                    return HELP
                rows = _rank(rows, arg)
                page = 1
            elif not arg or re.fullmatch("[1-9][0-9]?", arg):
                page = int(arg or 1)
            else:
                return HELP
            start = (page - 1) * PAGE_SIZE
            lines = [f"{role} memory · {'on' if enabled else 'off'} · {len(rows)} entries"]
            for uid, kind, body, created in rows[start:start + PAGE_SIZE]:
                day = time.strftime("%Y-%m-%d", time.gmtime(created))
                lines.append(f"#{uid} · {kind} · {day}\n{body}")
            if len(rows) > start + PAGE_SIZE:
                lines.append(f"/memory {role} list {page+1}" if action == "list" else "Showing top five matches.")
            return "\n".join(lines)
        if message <= last:
            return "Older memory command ignored."
        entry = None
        if action in {"correct", "forget"}:
            match = re.fullmatch(r"#?([1-9][0-9]{0,17})(?: +(.+))?", arg)
            if not match or bool(match[2]) != (action == "correct"):
                return HELP
            uid, arg = int(match[1]), match[2]
            entry = next((r for r in rows if r[0] == uid), None)
            if not entry:
                return f"No such {role} entry."
        if action in {"prefer", "correct"}:
            if not enabled:
                return f"First enable /memory {role} on."
            if not arg or not arg.isprintable() or len(arg) > 180:
                return "Use one line of 1–180 characters."
            if ((entry is None or entry[1] == "investigation")
                    and sum(r[1] != "investigation" for r in rows) >= NOTE_LIMIT):
                return f"Limit of {NOTE_LIMIT} notes reached. Forget a note first."
        if apply:
            if action == "clear":
                _reset(db, role, message)
            else:
                if action == "prefer":
                    db.execute("INSERT INTO memories(role,kind,body,created) VALUES(?,?,?,?)",
                               (role, "preference", arg, now))
                elif action == "correct":
                    db.execute("""UPDATE memories SET kind=?,body=?,created=?,expires=NULL
                                  WHERE role=? AND id=?""",
                               ("preference" if entry[1] == "preference" else "correction", arg, now, role, uid))
                elif action == "forget":
                    db.execute("DELETE FROM memories WHERE role=? AND id=?", (role, uid))
                if action in {"on", "off"}:
                    enabled = int(action == "on")
                db.execute("INSERT OR REPLACE INTO memory_settings VALUES(?,?,?)", (role, enabled, message))
        return f"{role} memory · " + {
            "on": "enabled. Completed investigations are saved for 30 days.",
            "off": "paused. Saved entries remain.", "clear": "cleared and disabled.",
            "prefer": "preference saved.", "correct": "entry replaced with your correction.",
            "forget": "entry deleted."}[action]
