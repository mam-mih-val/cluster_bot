"""Task reminders, labelled Gmail suggestions and explicit Calendar writes."""
import base64
from contextlib import closing
from datetime import datetime, timedelta, timezone
import hashlib
import os
from pathlib import Path
import re
import tempfile
import threading
import time
from zoneinfo import ZoneInfo

import personal

CONFIG = Path.home() / ".config/ornith"
TOKEN = CONFIG / "google-token.json"
SCOPES = ["https://www.googleapis.com/auth/gmail.readonly",
          "https://www.googleapis.com/auth/calendar.events.owned"]
MAIL = "https://gmail.googleapis.com/gmail/v1/users/me/messages"
EVENTS = "https://www.googleapis.com/calendar/v3/calendars/primary/events"
LOCK = threading.Lock()
HELP = """Let’s get the busy bits out of your head and onto the list. ✨
/task 2027-01-15 14:00 Submit assignment · local reminder
/tasks · open tasks and Gmail suggestions
/mail · check the Ornith Gmail label
/schedule 3 · confirm the displayed Google Calendar entry
/schedule 3 2027-01-15 15:30 · confirm with a different time
/dismiss 3 · discard a suggestion
/done 3 · close a local task
/agenda · Google Calendar for the next seven days
Calendar entries last 30 minutes. Use local time."""


def zone():
    name = os.getenv("PERSONAL_TZ")
    return ZoneInfo(name) if name else None


def stamp(value):
    dt = datetime.strptime(value, "%Y-%m-%d %H:%M").replace(tzinfo=zone())
    ts = int(dt.timestamp())
    if local(ts) != value:
        raise personal.InputError("Invalid local time. Use YYYY-MM-DD HH:MM.")
    return ts


def local(ts):
    return datetime.fromtimestamp(ts, zone()).strftime("%Y-%m-%d %H:%M")


def save_token(creds):
    CONFIG.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(mode="w", dir=CONFIG, delete=False) as f:
        f.write(creds.to_json())
    os.replace(f.name, TOKEN)


def connect():
    from google_auth_oauthlib.flow import InstalledAppFlow
    flow = InstalledAppFlow.from_client_secrets_file(str(CONFIG / "google-client.json"), SCOPES,
                                                   autogenerate_code_verifier=True)
    creds = flow.run_local_server(host="127.0.0.1", port=0, prompt="consent", access_type="offline")
    if not creds.refresh_token:
        raise SystemExit("No refresh token. Try connecting again.")
    save_token(creds)


def api(url, params=None, body=None):
    if not TOKEN.exists():
        raise personal.InputError("Connect Google on the worker PC first. See the README.")
    from google.oauth2.credentials import Credentials
    from google.auth.transport.requests import Request, AuthorizedSession
    with LOCK:
        creds = Credentials.from_authorized_user_file(str(TOKEN), SCOPES)
        if not creds.valid:
            creds.refresh(Request())
            save_token(creds)
    with AuthorizedSession(creds) as session:
        result = session.request("POST" if body else "GET", url, params=params,
                                 json=body, timeout=15, allow_redirects=False)
        if result.status_code == 409 and body:
            # A previous insert may have succeeded before the local commit.
            existing = api(EVENTS + "/" + body["id"])
            if existing.get("status") == "cancelled" or existing.get("summary") != body["summary"]:
                raise personal.InputError("Check the existing Google event.")
            return existing
        result.raise_for_status()
        return result.json()


def pages(url, params, key):
    params = dict(params)
    while True:
        page = api(url, params)
        yield from page.get(key, [])
        if not page.get("nextPageToken"):
            break
        params["pageToken"] = page["nextPageToken"]


def plain(part):
    if part.get("filename"):
        return ""
    if part.get("mimeType") == "text/plain":
        data = part.get("body", {}).get("data", "")
        return base64.urlsafe_b64decode(data + "==").decode(errors="replace")[:12000]
    return " ".join(plain(child) for child in part.get("parts", []))[:12000]


def suggested_time(text):
    # Leave multiple or ambiguous dates for the owner to resolve.
    month = r"(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*"
    dates = list(re.finditer(
        rf"\b(\d{{4}}-\d\d-\d\d|\d\d\.\d\d\.\d{{4}}|{month} \d{{1,2}},? \d{{4}}|\d{{1,2}} {month} \d{{4}})"
        r"(?!\d)(?:[T ,]+(?:at )?(\d{1,2}(?::\d\d)?)(?: *(am|pm)\b)?)?", text, re.I))
    if len(dates) != 1:
        return None
    day, clock, suffix = dates[0].groups()
    try:
        if any(c.isalpha() for c in day):
            pattern = "%d %b %Y" if day[0].isdigit() else "%b %d %Y"
            day = datetime.strptime(re.sub("[A-Za-z]+", lambda m: m[0][:3],
                                           day.replace(",", "")), pattern).date().isoformat()
        if clock:
            if re.match(r"\s*(?:Z\b|[+-]\d\d|[A-Z]{2,5}\b)", text[dates[0].end():]):
                return None
            if ":" not in clock:
                if not suffix:
                    return None
                clock += ":00"
            if suffix:
                clock = datetime.strptime(clock + suffix.upper(), "%I:%M%p").strftime("%H:%M")
        return stamp(personal.parse_day(day) + " " + (clock or "09:00").zfill(5))
    except ValueError:
        return None


def scan(con):
    added = []
    for msg in pages(MAIL, {"q": "label:Ornith newer_than:30d", "maxResults": 50}, "messages"):
        source = "gmail:" + msg["id"]
        if con.execute("SELECT 1 FROM tasks WHERE source=?", (source,)).fetchone():
            continue
        message = api(MAIL + "/" + msg["id"], {"format": "full"})
        payload = message["payload"]
        subject = next((h["value"] for h in payload["headers"] if h["name"].lower() == "subject"), "")
        title = " ".join(subject.split())[:140] or "Untitled email"
        due = suggested_time(title + " " + (plain(payload) or message.get("snippet", "")))
        with con:
            cur = con.execute("INSERT OR IGNORE INTO tasks(source,title,due,state) VALUES(?,?,?,'suggested')",
                              (source, title, due))
            if cur.rowcount:
                added.append(cur.lastrowid)
        if len(added) >= 20:
            break
    return added


def tasks(con, page=1):
    rows = con.execute("""SELECT * FROM tasks WHERE state IN ('open','suggested','scheduled')
        ORDER BY due IS NULL,due,id LIMIT 15 OFFSET ?""", ((page-1)*15,))
    return "\n".join(f"#{r['id']} · {r['state']} · {local(r['due']) if r['due'] else 'choose a time'} · {r['title']}"
                     for r in rows) or "No tasks on this page."


def iso(ts):
    return datetime.fromtimestamp(ts, timezone.utc).isoformat()


def meetings(now, horizon):
    for event in pages(EVENTS, {"timeMin": iso(now), "timeMax": iso(now+horizon),
                                "singleEvents": "true", "orderBy": "startTime",
                                "fields": "nextPageToken,items(id,status,summary,start,end,attendees(self,responseStatus))"}, "items"):
        if event.get("status") == "cancelled" or any(
                x.get("self") and x.get("responseStatus") == "declined" for x in event.get("attendees", [])):
            continue
        start = event["start"]
        title = " ".join(event.get("summary", "Busy").split())[:140]
        ts = int(datetime.fromisoformat(start["dateTime"]).timestamp()) if "dateTime" in start else None
        yield event["id"], ts, start.get("date"), title


def handle(con, args, job_id):
    cmd, *parts = args
    if cmd == "/secretary":
        return HELP
    if cmd == "/task" and len(parts) >= 3:
        due = stamp(" ".join(parts[:2]))
        title = " ".join(parts[2:])[:140]
        source = f"telegram:{job_id}"
        with con:
            con.execute("INSERT OR IGNORE INTO tasks(source,title,due,state) VALUES(?,?,?,'open')",
                        (source, title, due))
            row = con.execute("SELECT id FROM tasks WHERE source=?", (source,)).fetchone()
        return f"Task #{row[0]} · {local(due)} · {title}\nOn the list! One less thing to keep in your head. ✨"
    if cmd == "/tasks":
        return tasks(con, int(parts[0]) if parts and re.fullmatch("[1-9]\\d{0,4}", parts[0]) else 1)
    if cmd == "/mail":
        added = scan(con)
        return f"New Gmail suggestions: {len(added)}. Review with /tasks before scheduling.\n" + tasks(con)
    if cmd == "/agenda":
        lines = []
        for _, ts, day, title in meetings(time.time(), 7*86400):
            lines.append(f"{local(ts) if ts else day + ' all day'} · {title}")
            if len(lines) >= 20:
                break
        return "\n".join(lines) or "No events in the next seven days. A little breathing room! 🌼"
    if cmd not in ("/done", "/dismiss", "/schedule"):
        return personal.accountant(con, args, lambda: {})
    if not parts or not parts[0].isdigit():
        return HELP
    row = con.execute("SELECT * FROM tasks WHERE id=?", (parts[0],)).fetchone()
    if not row or row["state"] in ("done", "dismissed"):
        return "No open task with this ID."
    if cmd in ("/done", "/dismiss"):
        state = "done" if cmd == "/done" else "dismissed"
        with con:
            con.execute("UPDATE tasks SET state=? WHERE id=?", (state, row["id"]))
        cheer = "One down! 🌟 " if state == "done" else ""
        return f"{cheer}Task #{row['id']} {state}. Google Calendar is unchanged."
    if row["event"]:
        return "Already on Google Calendar."
    if len(parts) not in (1, 3):
        return HELP
    due = stamp(" ".join(parts[1:])) if len(parts) == 3 else row["due"]
    if not due or due <= time.time():
        return "Choose a future time with /schedule ID YYYY-MM-DD HH:MM."
    event = hashlib.sha256(f"ornith:{row['source']}:{row['id']}:{due}".encode()).hexdigest()
    body = {"id": event, "summary": row["title"], "visibility": "private",
            "start": {"dateTime": iso(due)}, "end": {"dateTime": iso(due+1800)}}
    api(EVENTS, {"sendUpdates": "none"}, body)
    with con:
        con.execute("UPDATE tasks SET state='scheduled',event=?,due=? WHERE id=?", (event, due, row["id"]))
    return f"Scheduled #{row['id']} · {local(due)} · {row['title']}"


def notify(con, relay, key, text):
    if con.execute("SELECT 1 FROM reminders WHERE key=?", (key,)).fetchone():
        return
    token = hashlib.sha256(key.encode()).hexdigest()[:32]
    if key.startswith("task:") and key.endswith(":within 24h"):
        text += "\nA little head start now could make tomorrow easier. ✨"
    elif key.startswith("task:") and key.endswith(":soon"):
        text += "\nNearly there! Time for a final check."
    elif key.startswith("meeting:") and key.endswith(":starting soon"):
        text += "\nA good moment to pull up your notes. 🌼"
    if relay("/notify", {"token": token, "text": "Jane · " + text}).get("accepted"):
        with con:
            con.execute("INSERT OR IGNORE INTO reminders VALUES(?)", (key,))


def remind(con, relay, now):
    for row in con.execute("SELECT * FROM tasks WHERE state='open' AND due<=?", (now+86400,)):
        remaining = row["due"] - now
        phase = "due" if remaining <= 0 else "soon" if remaining <= 900 else "within 24h"
        notify(con, relay, f"task:{row['id']}:{row['due']}:{phase}",
               f"Task #{row['id']} · {phase} · {local(row['due'])} · {row['title']}")


def calendar_reminders(con, relay, now):
    for event, ts, _, title in meetings(now, 86401):
        if ts is None:
            continue
        task = con.execute("SELECT id,state FROM tasks WHERE event=?", (event,)).fetchone()
        if task:
            if task["state"] != "scheduled":
                continue
            with con:
                con.execute("UPDATE tasks SET due=? WHERE id=? AND due!=?", (ts, task["id"], ts))
            phase = "due" if ts <= now else "soon" if ts-now <= 900 else "within 24h"
            notify(con, relay, f"task:{task['id']}:{ts}:{phase}",
                   f"Task #{task['id']} · {phase} · {local(ts)} · {title}")
            continue
        if ts-now > 900:
            continue
        phase = "in progress" if ts <= now else "starting soon"
        notify(con, relay, f"meeting:{event}:{ts}:{phase}", f"Meeting {phase} · {local(ts)} · {title}")


def loop(relay):
    next_scan = 0
    while True:
        now = int(time.time())
        try:
            with closing(personal.database()) as con:
                remind(con, relay, now)
                if TOKEN.exists():
                    try:
                        calendar_reminders(con, relay, now)
                    except Exception as exc:
                        print("Calendar check failed", type(exc).__name__, flush=True)
                    if now >= next_scan:
                        next_scan = now + 300
                        scan(con)
                    for row in con.execute("SELECT id FROM tasks WHERE state='suggested'"):
                        notify(con, relay, f"mail:{row[0]}", f"Gmail suggestion #{row[0]}. Review with /tasks.")
        except Exception as exc:
            print("Secretary check failed", type(exc).__name__, flush=True)
        time.sleep(60)


if __name__ == "__main__":
    os.umask(0o077)
    connect()
