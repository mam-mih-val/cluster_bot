"""Single-owner, single-process Telegram relay."""

import asyncio
import base64
import personal
import routing
import os
import re
import secrets
import sqlite3
import time
from contextlib import asynccontextmanager, closing

import httpx
from fastapi import FastAPI, Header, HTTPException, Request
from pydantic import BaseModel, Field


def db():
    return sqlite3.connect(os.environ["QUEUE_DB"], isolation_level=None)


def initialize():
    with closing(db()) as con:
        con.executescript("""
        CREATE TABLE IF NOT EXISTS bot_plans(token TEXT PRIMARY KEY, target TEXT, expires INTEGER);
        CREATE TABLE IF NOT EXISTS bot_updates(role TEXT PRIMARY KEY, token TEXT, status TEXT, expires INTEGER);
        CREATE TABLE IF NOT EXISTS last_request(owner INTEGER PRIMARY KEY, job INTEGER);
        CREATE TABLE IF NOT EXISTS ratings(owner INTEGER, mid INTEGER, job INTEGER, expires INTEGER,
            event INTEGER, emoji TEXT, PRIMARY KEY(owner, mid));
        CREATE TABLE IF NOT EXISTS questions(owner INTEGER, agent TEXT, kind TEXT, mid INTEGER,
            expires INTEGER, active INTEGER, PRIMARY KEY(owner,agent));
        CREATE TABLE IF NOT EXISTS charge_wait(owner INTEGER PRIMARY KEY, entry INTEGER, expires INTEGER);
        CREATE TABLE IF NOT EXISTS statement_wait(owner INTEGER PRIMARY KEY, ledger TEXT, file TEXT, expires INTEGER);
        CREATE TABLE IF NOT EXISTS documents (token TEXT PRIMARY KEY);
        CREATE TABLE IF NOT EXISTS notices (token TEXT PRIMARY KEY);
        CREATE TABLE IF NOT EXISTS state (
            id INTEGER PRIMARY KEY, cursor INTEGER, seen INTEGER);
        INSERT OR IGNORE INTO state VALUES (1,0,0);
        CREATE TABLE IF NOT EXISTS jobs (
            id INTEGER PRIMARY KEY, prompt TEXT, lease TEXT,
            until_ts INTEGER DEFAULT 0, reply TEXT);
        """)

        con.execute("""INSERT OR IGNORE INTO questions
            SELECT owner,'Lorry',CAST(entry AS TEXT),NULL,expires,1 FROM charge_wait WHERE expires>?""",
                    (int(time.time()),))
        con.execute("DELETE FROM charge_wait")
        columns = {r[1] for r in con.execute("PRAGMA table_info(jobs)")}
        for name, kind in (
            ("attachment", "TEXT"),
            ("preview", "TEXT"),
            ("streaming", "INTEGER DEFAULT 0"),
            ("mid", "INTEGER"),
            ("approval", "TEXT"),
            ("charge_id", "INTEGER"),
            ("follow", "TEXT"),
            ("chat_hint", "TEXT"),
            ("queued", "INTEGER"),
            ("rateable", "INTEGER DEFAULT 0"),
        ):
            if name not in columns:
                con.execute(f"ALTER TABLE jobs ADD COLUMN {name} {kind}")


def state():
    with closing(db()) as con:
        return con.execute("SELECT cursor,seen FROM state").fetchone()


def update_command(con, prompt, callback):
    now = int(time.time())
    con.execute("DELETE FROM bot_plans WHERE expires<=?", (now,))
    con.execute("UPDATE bot_updates SET status='expired' WHERE status='queued' AND expires<=?", (now,))
    con.execute("UPDATE bot_updates SET status='unconfirmed' WHERE status='running' AND expires<=?", (now,))
    if callback:
        decision, token = prompt.split()
        plan = con.execute("DELETE FROM bot_plans WHERE token=? RETURNING target", (token,)).fetchone()
        if not plan:
            return None, None
        if decision == "/reject":
            return "Bot update rejected.", None
        roles = ("vps", "pc") if plan[0] == "both" else (plan[0],)
        if any(con.execute("SELECT 1 FROM bot_updates WHERE role=? AND status IN ('queued','running')",
                           (role,)).fetchone() for role in roles):
            return "Update already pending. Check /updatebot status.", None
        for role in roles:
            con.execute("INSERT OR REPLACE INTO bot_updates VALUES(?,?,'queued',?)",
                        (role, secrets.token_hex(16), now + 600))
        return f"Queued bot update for {plan[0]}. Check /updatebot status.", None
    args = prompt.split()[1:]
    if args == ["status"]:
        rows = con.execute("SELECT role,status FROM bot_updates ORDER BY role").fetchall()
        return "\n".join(f"{role} · {status}" for role, status in rows) or "No bot updates requested.", None
    if args not in ([], ["both"], ["vps"], ["pc"]):
        return "Use /updatebot [both|vps|pc|status]", None
    target = args[0] if args else "both"
    token = secrets.token_hex(16)
    con.execute("DELETE FROM bot_plans")
    con.execute("INSERT INTO bot_plans VALUES(?,?,?)", (token, target, now + 600))
    return (f"Update Ornith on {target} from the latest origin/work? Changed services will restart. "
            "Wait for active work to finish. Approve within 10 minutes.", token)


def statement_message(con, owner, prompt, document, count):
    """Handle one owner-only upload. Keep only the file ID until the account is known."""
    now = int(time.time())
    con.execute("DELETE FROM statement_wait WHERE expires<=?", (now,))
    waiting = con.execute("SELECT ledger,file FROM statement_wait WHERE owner=?", (owner,)).fetchone()
    if not document and (prompt == "/cancel" or personal.is_book_reset(prompt)):
        con.execute("DELETE FROM statement_wait WHERE owner=?", (owner,))
        return None

    # Require uppercase currency in free text so ordinary chat cannot select a ledger.
    details = r"([A-Z]{3})\s+([A-Za-z0-9_-]{1,32})"
    undo = re.fullmatch(r"/undostatement\s+" + details, prompt)
    start = undo or re.fullmatch(r"(?i:/lorry|/statement)(?:\s+" + details + ")?", prompt)
    if not document and start:
        ledger = " ".join(start.groups()) if start[1] else None
        if undo:
            ledger = "/undostatement " + ledger
        con.execute("INSERT OR REPLACE INTO statement_wait VALUES(?,?,NULL,?)", (owner, ledger, now+600))
        if undo:
            return (f"Send the exact original file for {undo[1]} {undo[2]} without a caption "
                    "within 10 minutes. I’ll preview the removal first. /cancel to stop."), "", None
        hint = (f"I’ll use {ledger} for this file only." if ledger else
                "I’ll check for an account match and ask where to import it.")
        return ("Books open. Send one PDF or Excel (.xlsx) without a caption within 10 minutes. "
                + hint + " /cancel to stop."), "", None

    if document:
        caption = prompt
        explicit = re.fullmatch(r"/statement\s+" + details, caption, re.I | re.ASCII)
        if explicit:
            ledger = f"{explicit[1].upper()} {explicit[2]}"
        elif waiting and not caption:
            if waiting[1]:
                return "Finish the previous import first. Reply RUB checking or /cancel.", "", None
            ledger = waiting[0]
        else:
            return "Send /lorry first, then attach the file without a caption.", "", None
        file_id = document.get("file_id")
        if (not file_id or not document.get("file_name", "").lower().endswith((".xlsx", ".pdf"))
                or document.get("file_size", 0) > 5242880):
            return "Attach an .xlsx or .pdf up to 5 MiB.", "", None
        if not ledger:
            if count >= 25:
                return "Queue full. Try again shortly.", "", None
            con.execute("UPDATE statement_wait SET file=?,expires=? WHERE owner=?", (file_id, now+600, owner))
            return None, "/statement", file_id
    elif waiting and waiting[1] and not prompt.startswith("/"):
        # A pending upload should only take an actual ledger selection.
        if (routing.luv_text(prompt) is not None or routing.fast_read(prompt) or routing.address(prompt)[0]
                or not re.match(r"^(?:[Nn]ew )?[A-Z]{3}\s+", prompt)):
            return None
        # Normalize multi-word replies only while waiting for a ledger.
        choice = "new" if prompt.lower().startswith("new ") else "existing"
        words = prompt.split()[1:] if choice == "new" else prompt.split()
        ledger = words[0] + " " + "-".join(words[1:])
        if not re.fullmatch(details, ledger):
            return "Reply RUB checking for an existing account or new RUB savings. Or /cancel.", "", None
        ledger, file_id = ledger + " " + choice, waiting[1]
    else:
        return None
    if count >= 25:
        return "Queue full. Try again shortly.", "", None
    con.execute("DELETE FROM statement_wait WHERE owner=?", (owner,))
    return None, ledger if ledger.startswith("/undostatement ") else "/statement " + ledger, file_id


HELP_TOPICS = {
    "": """Ornith · Ask Luv or choose a guide
/help luv · delegation, scores and review history
/help austin · cluster, jobs and projects
/help flo · production runs and reports
/help lorry · statements and budgets
/help jane · mail, tasks and calendar
/help bot · updates, laptop and chat settings
/agents · specialist availability in split mode
/health [agent] · storage and request timing
/errors [agent] · recent issues since startup
/briefing · cluster, open tasks and forecast in split mode

/status · worker and pending requests
/cancel · clear pending requests""",
    "luv": """I coordinate Austin, Jane and Lorry. Ask in plain English or use /luv QUESTION.
I can review checks, inspect agent health and count saved memories.
/scores [name] · owner ratings and review results
/trace [request ID] · routing, checks and review decisions
/health luv · coordinator timing in split mode
React to an answer with 👍 good, ❤️ excellent, 👎 poor or 🤡 missed the point.
Send one of these emoji alone to rate the latest answer, or reply with /rate 👍 or /rate clear. Changes apply on the next request. Use /scores clear to erase local scores.""",
    "austin": """Austin’s cluster commands
/cluster · connection and Slurm version
/jobs · active jobs
/jobs ID · details for a job or array task
/jobs count · running tasks, including arrays
/jobs failed · failures
/jobs history · recent jobs
/quota · /nodes · /unhealthy

/project · list projects
/project NAME · inspect one project
/addproject NAME /path · /removeproject NAME
/scripts NAME · /gitstatus NAME
/pull NAME · /build NAME · /buildlog NAME [ornith-build.XXXXXXXX]
/submit NAME FILE.sh OUTPUT [--exclude-unhealthy]

/monitor [ID] · watch active jobs or one job
/monitor list · show watches
/monitor stop ID|all · stop watching
/help flo · production and merging""",
    "flo": """Austin’s production commands
/flo status · active or recent production
/flo PROJECT RUN auto · full run
/flo PROJECT RUN auto from SOURCE_RUN · reuse calibration
/flo PROJECT RUN auto from-fill SOURCE_RUN · reuse fill files
/flo PROJECT RUN auto only SOURCE_RUN · correlations and merge, skip PDF
/flo PROJECT RUN status · check progress
/flo PROJECT RUN stop · stop automation
/flo remerge · preview a new run from the failed run’s fill files
/flo PROJECT RUN resume · preview remaining stages after failure

Single stages
/flo PROJECT RUN fill|calibrate|correlations|merge|report
/flo PROJECT RUN resend · send an existing PDF

Custom files and scripts
/merge PROJECT OUTPUT [fill|correlations|FILE.root]
/monitor ID PROJECT OUTPUT fill|correlations|FILE.root
/report PROJECT OUTPUT SCRIPT PDF""",
    "lorry": personal.HELP,
    "jane": personal.JANE_HELP,
    "bot": """Ornith · Worker and laptop
/status · worker and pending requests
/cancel · clear pending requests
/updatebot [both|pc|vps|status]
/time · /resources · /battery · /disk
/model · installed models
/ollama · service and loaded model
/mode fast|think · general chat
/stats · last response timing
/memory · chat history and specialist memory controls
/clear · clear chat history""",
}


# Translate only complete commands. Keep worker jobs compatible with older PCs.
SHORTCUTS = {
    "/start": "/help", "/queue": "/status",
    "/accountant": "/help lorry", "/secretary": "/help jane",
    "/project": "/projects", "/jobs count": "/n_jobs",
    "/jobs failed": "/failed", "/jobs history": "/history",
    "/monitor list": "/monitors", "/transfer review": "/transfers",
    "/mode fast": "/fast", "/mode think": "/think",
}


def direct_command(prompt):
    if re.fullmatch(r"/jobs [0-9]{1,18}(?:_[0-9]{1,10})?", prompt):
        return "/job " + prompt.split()[1]
    if re.fullmatch(r"/monitor stop (?:all|[0-9]{1,18}(?:_[0-9]{1,10})?)", prompt):
        return "/unmonitor " + prompt.split()[2]
    return SHORTCUTS.get(prompt, prompt)


def charge_answer(prompt, entry):
    """Only unambiguous statements can set an account-wide rule."""
    text = " ".join(prompt.casefold().replace("’", "'").split()).rstrip(".!")
    text = re.sub(r"^(?:hey[, ]+)?/?lorry[,!: ]+", "", text)
    text = re.sub(r"^(?:please )?(?:(?:mark|classify|count|treat) (?:it|that|these|them) as |"
                  r"(?:it|this|that)(?:'s| is| was) |(?:they|those|these) (?:are|were) )?(?:an? )?", "", text)
    text = re.sub(r",? please$", "", text)
    if re.fullmatch(r"(?:(?:internal|bank|money) )?transfers?(?: between (?:my|my own) accounts)?|"
                    r"i (?:transferred|moved) (?:it|money) between my accounts|"
                    r"(?:это )?перевод(?:ы)?(?: между своими счетами)?", text):
        text = "transfer"
    match = re.fullmatch(r"(public transport|[a-z]+)(?:[, ]+(bill|essential|flexible))?", text)
    if match and match[1] in personal.lorry.CHARGE_CATEGORIES | {"rent", "subscription"}:
        return f"/classify {entry} {match[1]} {match[2] or ''}".strip()


def contextual_answer(prompt, entry):
    direct = charge_answer(prompt, entry)
    if direct:
        return direct
    # Leave commands, changes of topic and other agents alone.
    if re.match(r"(?i)^(?:/lorry\s+|(?:hey[, ]+)?lorry[,!: ]+)?(?:that|this|those|these|it|"
                r"they|i paid|i sent|i send|i moved|i transferred|это|я перевел|я перевёл)\b", prompt):
        return f"/classify {entry} explain {prompt}"
    return prompt


def continue_question(agent, kind, text):
    # Only explicit, validated values can complete a command. Model questions are chat only.
    if agent == "Lorry":
        if kind.isdigit():
            return contextual_answer(text, kind)
        if kind == "/forecast" and re.fullmatch("[a-zA-Z]{3}", text):
            return "/forecast " + text.upper()
    if agent == "Jane":
        if kind == "/schedule" and re.fullmatch(r"#?[0-9]{1,18}", text):
            return "/schedule " + text.lstrip("#") + " preview"
        if re.fullmatch(r"/schedule [0-9]{1,18}", kind) and re.fullmatch(
                r"(?:\d{4}-\d\d-\d\d|today|tomorrow)(?: at)? \d\d:\d\d", text, re.I):
            return kind + " preview " + text.lower().replace(" at ", " ")
    if agent == "Austin":
        name = r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,79}"
        if kind == "/job" and re.fullmatch(r"#?[0-9]{1,18}(?:_[0-9]{1,10})?", text):
            return "/job " + text.lstrip("#")
        if kind in ("/pull", "/build", "/buildlog", "/gitstatus", "/scripts") and re.fullmatch(name, text):
            return kind + " " + text
        if kind == "/flo auto" and re.fullmatch(rf"{name} {name}", text):
            return "/flo " + text + " auto"
        if re.fullmatch(rf"/flo {name} auto", kind) and re.fullmatch(name, text):
            if text.lower() in ("yes", "no", "stop", "cancel", "approve", "reject"):
                return None
            return kind[:-5] + " " + text + " auto"
        if kind == "/flo" and re.fullmatch(rf"{name} {name}", text):
            return kind + " " + text
        if re.fullmatch(rf"/flo {name} {name}", kind) and text.lower() in (
                "status", "resume", "auto", "fill", "calibrate", "correlations", "merge", "report"):
            return kind + " " + text.lower()


def follow_up(con, owner, msg, prompt, hints):
    now = int(time.time())
    con.execute("DELETE FROM questions WHERE expires<=?", (now,))
    if prompt in ("/cancel", "/clear"):
        con.execute("UPDATE jobs SET charge_id=NULL,follow=NULL,chat_hint=NULL")
        con.execute("DELETE FROM questions WHERE owner=?", (owner,))
        con.execute("DELETE FROM charge_wait WHERE owner=?", (owner,))
        return prompt
    agent, text = routing.address(prompt)
    original = msg.get("reply_to_message")
    pending = None
    if original:
        sender = original.get("from", {})
        bot_id = os.environ.get("BOT_TOKEN", "").split(":")[0]
        if sender.get("is_bot") and str(sender.get("id")) == bot_id:
            pending = con.execute("SELECT agent,kind FROM questions WHERE owner=? AND mid=?",
                                  (owner, original.get("message_id"))).fetchone()
            question = re.search(r"(?m)^Reply /classify ([0-9]+) CATEGORY (?:TYPE )?", original.get("text", ""))
            if not pending and question:
                pending = ("Lorry", question[1])
    elif agent:
        pending = con.execute("SELECT agent,kind FROM questions WHERE owner=? AND agent=?",
                              (owner, agent)).fetchone()
    else:
        pending = con.execute("SELECT agent,kind FROM questions WHERE owner=? AND active=1", (owner,)).fetchone()
    if (routing.luv_text(prompt) is not None or prompt.partition(" ")[0] in ("/scores", "/trace", "/rate")
            or prompt in ("/memory", "/status") or prompt.startswith("/memory ")):
        return prompt
    con.execute("UPDATE questions SET active=0 WHERE owner=?", (owner,))
    if personal.is_book_reset(prompt) or prompt.split(" ", 1)[0] in {
            "/classify", "/category", "/transfer", "/statement", "/clearaccount"}:
        con.execute("DELETE FROM questions WHERE owner=? AND agent='Lorry'", (owner,))
        return prompt
    if prompt.startswith("/schedule "):
        con.execute("DELETE FROM questions WHERE owner=? AND agent='Jane'", (owner,))
    if (not pending or (agent and pending[0] != agent) or msg.get("document")
            or not text or text.startswith("/") or (not agent and re.search(
                r"(?i)\b(?:austin|jane|lorry)\b", text))):
        return prompt
    if pending[1] != "chat" and (routing.fast_read(prompt) or routing.team_answer(prompt)):
        return prompt
    if pending[1] == "chat":
        # Keep the actual text intact. A clear new request wins at the worker.
        hints["chat"] = pending[0]
        con.execute("DELETE FROM questions WHERE owner=? AND agent=?", (owner, pending[0]))
        return prompt
    result = continue_question(*pending, text)
    if result and result != text:
        con.execute("DELETE FROM questions WHERE owner=? AND agent=? AND kind=?", (owner, *pending))
        return result
    return prompt


def reaction(con, owner, event, change):
    """Accept a private owner's current reaction only for a published answer."""
    chat = change.get("chat", {})
    if (chat.get("type") != "private" or chat.get("id") != owner
            or change.get("user", {}).get("id") != owner or type(change.get("message_id")) is not int
            or not isinstance(change.get("new_reaction"), list)):
        return
    votes = [r.get("emoji", "").replace("\ufe0f", "") for r in change["new_reaction"]
             if r.get("type") == "emoji"]
    vote = next((v for v in reversed(votes) if v in routing.RATINGS), "")
    con.execute("""UPDATE ratings SET event=?,emoji=? WHERE owner=? AND mid=? AND expires>?
                   AND (event IS NULL OR event<?)""",
                (event, vote, owner, change["message_id"], time.time(), event))


def rating_message(con, owner, event, msg, prompt):
    """A reply always targets that exact message, even if it is no longer rateable."""
    parts = prompt.split()
    vote = prompt.replace("\ufe0f", "")
    single = vote in routing.RATINGS
    if not single and parts[:1] != ["/rate"]:
        return None
    usage = "Reply to a recent answer with /rate 👍, ❤️, 👎, 🤡 or clear."
    if not single:
        if len(parts) != 2 or (vote := parts[1].replace("\ufe0f", "")) not in (*routing.RATINGS, "clear"):
            return usage
    now = time.time()
    if single and "reply_to_message" not in msg:
        row = con.execute("""SELECT mid FROM ratings WHERE owner=? AND expires>? AND job<?
                             ORDER BY expires DESC, rowid DESC LIMIT 1""", (owner, now, event)).fetchone()
        if not row:
            return "No recent answer to rate."
        mid, = row
    else:
        mid = (msg.get("reply_to_message") or {}).get("message_id")
        if type(mid) is not int:
            return usage
    row = con.execute("""UPDATE ratings SET event=?,emoji=? WHERE owner=? AND mid=? AND expires>?
                         AND job<? AND (event IS NULL OR event<?) RETURNING job""",
                      (event, "" if vote == "clear" else vote, owner, mid, now, event, event)).fetchone()
    if not row:
        return usage
    return f"Feedback {'cleared' if vote == 'clear' else 'saved'} for request #{row[0]}."


def ingest(update, owner):
    uid = update["update_id"]
    msg = update.get("message", {})
    callback = update.get("callback_query", {})
    if callback:
        msg = callback.get("message", {}).copy()
        msg["from"] = callback.get("from", {})
        value = callback.get("data", "")
        msg["text"] = (
            value if re.fullmatch(r"/(approve|reject) [a-f0-9]{32}", value) else ""
        )
    chat = msg.get("chat", {})
    document = msg.get("document") if not callback else None
    prompt = msg.get("text", "").strip()
    if document:
        prompt = msg.get("caption", "").strip()
    elif prompt == "\\classify":
        prompt = "/classify"
    elif re.match(r"^\\lorry\b", prompt, re.I):
        prompt = "/lorry" + prompt[6:]
    if not document and not callback:
        if (match := routing.SLASH.match(prompt)) and prompt.lower() != "/lorry reset":
            # Preserve the separator so a nested slash command stays nested.
            prompt = "/" + match[1].lower() + prompt[match.end(1):]
        prompt = direct_command(prompt)
    attachment = None
    hints = {}
    with closing(db()) as con:
        con.execute("BEGIN IMMEDIATE")
        if uid < con.execute("SELECT cursor FROM state").fetchone()[0]:
            return
        if "message_reaction" in update:
            reaction(con, owner, uid, update["message_reaction"])
        elif (
            chat.get("type") == "private"
            and chat.get("id") == owner
            and msg.get("from", {}).get("id") == owner
            and (prompt or document)
        ):
            answer = None if callback or document else rating_message(con, owner, uid, msg, prompt)
            if answer is None:
                con.execute("INSERT OR REPLACE INTO last_request VALUES(?,?)", (owner, uid))
            count = con.execute(
                "SELECT count(*) FROM jobs WHERE reply IS NULL"
            ).fetchone()[0]
            approval = None
            if not callback and answer is None:
                prompt = follow_up(con, owner, msg, prompt, hints)
            upload = None if callback or answer else statement_message(con, owner, prompt, document, count)
            if answer:
                prompt = ""
            elif upload:
                answer, prompt, attachment = upload
            elif callback or prompt.split()[0] == "/updatebot":
                answer, approval = update_command(con, prompt, callback)

            elif prompt.split()[0] == "/help":
                topic = prompt.replace("\t", " ").partition(" ")[2].strip().lower()
                answer = HELP_TOPICS.get(topic, "Unknown help topic.\n" + HELP_TOPICS[""])
            elif prompt.split()[0] in ("/health", "/errors"):
                if not routing.diagnostics_request(prompt):
                    answer = "Use /health or /errors with an optional name (Luv, Austin, Jane or Lorry)."
                elif count >= 25:
                    answer = "Queue full. Try later."
            elif prompt == "/status":
                online = time.time() - state()[1] < 75
                answer = f"Worker {'online' if online else 'offline'} · {count} pending"
            elif prompt == "/cancel":
                con.execute(
                    "UPDATE jobs SET reply='Cancelled',prompt='',preview=NULL,lease=NULL WHERE reply IS NULL AND mid IS NOT NULL"
                )
                con.execute("DELETE FROM jobs WHERE reply IS NULL")
                answer = (
                    "Pending requests cleared. Running inference may finish locally."
                )
            elif prompt == "/job" or prompt.startswith("/job "):
                if prompt != "/job" and not re.fullmatch(r"/job [0-9]{1,18}(?:_[0-9]{1,10})?", prompt):
                    answer = "Use /job 12345 or /job 12345_7."
                elif count >= 25:
                    answer = "Queue full. Try later."
            elif prompt.startswith("/memory "):
                if count >= 25:
                    answer = "Queue full. Try later."
            elif routing.SLASH.match(prompt) or prompt.split()[0] in personal.COMMANDS or prompt.split()[0] in {
                "/scores",
                "/trace",
                "/luv",
                "/projects",
                "/addproject",
                "/removeproject",
                "/scripts",
                "/project",
                "/gitstatus",
                "/pull",
                "/build",
                "/buildlog",
                "/submit",
                "/unhealthy",
                "/flo",
                "/report",
                "/merge",
                "/monitor",
                "/monitors",
                "/unmonitor",
            }:
                if count >= 25 and not callback:
                    answer = "Queue full. Try later."
            elif prompt.startswith("/") and prompt not in {
                "/agents",
                "/briefing",
                "/cluster",
                "/jobs",
                "/n_jobs",
                "/failed",
                "/history",
                "/quota",
                "/nodes",
                "/model",
                "/time",
                "/resources",
                "/battery",
                "/disk",
                "/ollama",
                "/stats",
                "/fast",
                "/think",
                "/memory",
                "/clear",
            }:
                answer = "Unknown command. Try /help."
            elif count >= 25:
                answer = "Queue full. Try later or use /cancel."
            if answer:
                answer = routing.owner_reply(answer)
            con.execute(
                "INSERT OR IGNORE INTO jobs(id,prompt,reply,approval,attachment,chat_hint,queued) VALUES(?,?,?,?,?,?,?)",
                (uid, prompt if answer is None else "", answer, approval, attachment, hints.get("chat"), int(time.time())),
            )
        con.execute("UPDATE state SET cursor=?", (uid + 1,))
        con.commit()


def next_delivery(con):
    # Give slow requests one editable acknowledgement. Never overwrite real
    # output or include the user's private prompt in a progress message.
    return con.execute("""SELECT id,reply,COALESCE(preview, CASE WHEN lease IS NULL
        THEN 'Queued · waiting for the worker' ELSE 'Luv is reviewing your request.' END),mid
        FROM jobs WHERE reply IS NOT NULL OR preview IS NOT NULL
        OR (mid IS NULL AND queued<=?)
        ORDER BY reply IS NULL,preview IS NULL,id LIMIT 1""", (time.time() - 5,)).fetchone()


async def telegram():
    owner = int(os.environ["OWNER_ID"])
    base = "https://api.telegram.org/bot" + os.environ["BOT_TOKEN"] + "/"
    async with httpx.AsyncClient(base_url=base, timeout=20, trust_env=False) as client:

        async def call(method, **body):
            r = await client.post(method, json=body)
            r.raise_for_status()
            return r.json()["result"]

        async def receive():
            while True:
                try:
                    updates = await call(
                        "getUpdates",
                        offset=state()[0],
                        timeout=12,
                        allowed_updates=["message", "callback_query", "message_reaction"],
                    )
                    for update in updates:
                        ingest(update, owner)
                        if "callback_query" in update:
                            await call(
                                "answerCallbackQuery",
                                callback_query_id=update["callback_query"]["id"],
                            )
                except (httpx.HTTPError, sqlite3.Error, ValueError, KeyError) as exc:
                    await retry(exc)

        async def retry(exc):
            status = getattr(getattr(exc, "response", None), "status_code", None)
            print("Telegram retry", type(exc).__name__, status or "", flush=True)
            delay = 5
            if status == 429:
                delay = exc.response.json().get("parameters", {}).get("retry_after", 5)
            await asyncio.sleep(delay)

        async def deliver():
            typing_due = 0
            while True:
                try:
                    with closing(db()) as con:
                        row = next_delivery(con)
                        active = con.execute(
                            """SELECT 1 FROM jobs WHERE lease IS NOT NULL
                            AND until_ts>? AND mid IS NULL""",
                            (time.time(),),
                        ).fetchone()
                    if row:
                        await publish(call, owner, *row)
                        await asyncio.sleep(1.1)
                    elif active and time.monotonic() >= typing_due:
                        typing_due = time.monotonic() + 4
                        await call("sendChatAction", chat_id=owner, action="typing")
                    else:
                        await asyncio.sleep(0.2)
                except (httpx.HTTPError, sqlite3.Error, ValueError, KeyError) as exc:
                    await retry(exc)

        async with asyncio.TaskGroup() as group:
            group.create_task(receive())
            await deliver()


async def publish(call, owner, uid, reply, preview, mid):
    args = {
        "chat_id": owner,
        "text": reply or preview + " ▍",
        "link_preview_options": {"is_disabled": True},
    }
    if reply:
        with closing(db()) as con:
            row = con.execute("SELECT approval FROM jobs WHERE id=?", (uid,)).fetchone()
        if row and row[0]:
            args["reply_markup"] = {
                "inline_keyboard": [
                    [
                        {
                            "text": label,
                            "callback_data": "/" + label.lower() + " " + row[0],
                        }
                        for label in ("Approve", "Reject")
                    ]
                ]
            }
    if mid:
        try:
            await call("editMessageText", message_id=mid, **args)
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code != 400:
                raise
            if "message is not modified" not in exc.response.text:
                with closing(db()) as con:
                    con.execute("UPDATE jobs SET mid=NULL WHERE id=?", (uid,))
                return
    else:
        sent = await call("sendMessage", **args)
        mid = sent["message_id"]
    with closing(db()) as con:
        if reply:
            # An intervening request disables implicit continuation, but the
            # owner can still use Telegram Reply or address the agent.
            con.execute("BEGIN IMMEDIATE")
            row = con.execute("""SELECT charge_id,follow,id=COALESCE(
                                 (SELECT job FROM last_request WHERE owner=?),(SELECT cursor-1 FROM state)),rateable
                                FROM jobs WHERE id=?""", (owner, uid)).fetchone()
            if row and row[3]:
                con.execute("INSERT OR IGNORE INTO ratings(owner,mid,job,expires) VALUES(?,?,?,?)",
                            (owner, mid, uid, int(time.time()) + 30 * 86400))
                con.execute("""DELETE FROM ratings WHERE rowid IN
                               (SELECT rowid FROM ratings ORDER BY job DESC LIMIT -1 OFFSET 500)""")
            if row and (row[0] or row[1]):
                agent, kind = ("Lorry", str(row[0])) if row[0] else row[1].split(" ", 1)
                if row[2]:
                    con.execute("UPDATE questions SET active=0 WHERE owner=?", (owner,))
                # A late response must not displace a newer active charge prompt.
                con.execute("""INSERT INTO questions VALUES(?,?,?,?,?,?)
                            ON CONFLICT(owner,agent) DO UPDATE SET kind=excluded.kind,
                            mid=excluded.mid, expires=excluded.expires, active=excluded.active
                            WHERE excluded.active OR NOT questions.active""",
                            (owner, agent, kind, mid, int(time.time()) + 1800, row[2]))
            con.execute("DELETE FROM jobs WHERE id=?", (uid,))
            con.commit()
        else:
            updated = con.execute(
                """UPDATE jobs SET mid=?,
                preview=CASE WHEN preview=? THEN NULL ELSE preview END WHERE id=?""",
                (mid, preview, uid),
            ).rowcount
            if not updated:
                await call(
                    "editMessageText", chat_id=owner, message_id=mid, text="Cancelled"
                )


@asynccontextmanager
async def lifespan(app):
    assert int(os.environ["OWNER_ID"]) > 0 and os.environ["BOT_TOKEN"]
    if len(os.environ["WORKER_TOKEN"]) < 32:
        raise ValueError("Set a long random WORKER_TOKEN")
    initialize()
    task = asyncio.create_task(telegram())
    try:
        yield
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


app = FastAPI(lifespan=lifespan, openapi_url=None)


def authorize(value):
    if not secrets.compare_digest(
        value.encode(), ("Bearer " + os.environ["WORKER_TOKEN"]).encode()
    ):
        raise HTTPException(401)


@app.post("/poll")
async def poll(authorization: str = Header("")):
    return claim(authorization, False)


@app.post("/poll-read")
async def poll_read(authorization: str = Header("")):
    return claim(authorization, True)


class Running(BaseModel):
    leases: dict[int, str]
    busy: list[str]


@app.post("/poll-next")
async def poll_next(item: Running, authorization: str = Header("")):
    return claim(authorization, False, item)


def parallel_target(prompt):
    """Only bypass leased work for an independent, explicitly targeted request."""
    cmd = prompt.split()[0] if prompt else ""
    if cmd == "/agents" or routing.diagnostics_request(prompt):
        return "Ornith"
    if cmd in personal.COMMANDS:
        return "Lorry" if cmd in personal.FINANCE else "Jane"
    if cmd in {"/jobs", "/job", "/n_jobs", "/quota", "/failed", "/nodes", "/projects", "/flo", "/history"}:
        return "Austin"
    agent, text = routing.address(prompt)
    if agent:
        return agent
    read = routing.read(None, routing.phrase(text))
    return read[0] if read else None


def claim(authorization, concurrent, running=None):
    authorize(authorization)
    now = int(time.time())
    with closing(db()) as con, con:
        con.execute("BEGIN IMMEDIATE")
        con.execute("UPDATE state SET seen=?", (now,))
        con.execute("DELETE FROM statement_wait WHERE expires<=?", (now,))
        con.execute("DELETE FROM ratings WHERE expires<=?", (now,))
        con.execute("DELETE FROM questions WHERE expires<=?", (now,))
        rows = con.execute(
            """SELECT id,prompt,until_ts,chat_hint,queued FROM jobs
               WHERE reply IS NULL ORDER BY id LIMIT 4"""
        ).fetchall()
        if running:
            # Skip only live leases owned by this coordinator. Preserve FIFO otherwise.
            if not running.busy or len(running.leases) > 3:
                return {}
            while rows and rows[0][2] > now:
                if rows[0][1].startswith(("/memory ", "/clear")):
                    return {}
                key = rows.pop(0)[0]
                if not con.execute("SELECT 1 FROM jobs WHERE id=? AND lease=?",
                                   (key, running.leases.get(key))).fetchone():
                    return {}
            if not rows or not (target := parallel_target(rows[0][1])) or target in running.busy:
                return {}
        if concurrent:
            # Never skip a queued write or a continuation. Only overlap the
            # immediately following independent read with a leased request.
            if (len(rows) < 2 or rows[0][2] <= now or not routing.fast_read(rows[1][1])
                    or rows[0][1].startswith(("/approve ", "/reject ", "/clear", "/memory "))):
                return {}
        if not rows:
            return {}
        uid, prompt, until, hint, queued = rows[int(concurrent)]
        if until > now:
            return {}
        lease = secrets.token_hex(16)
        con.execute("""UPDATE jobs SET lease=?,until_ts=?,streaming=0,
            preview=CASE WHEN mid IS NOT NULL THEN 'Luv is reviewing your request.' END WHERE id=?""", (lease, now + 600, uid))
        job = {"id": uid, "prompt": prompt, "lease": lease}
        if queued is not None:
            job["queue_seconds"] = max(0, now - queued)
        # A bounded, replayable snapshot also delivers removals after an offline period.
        votes = con.execute("SELECT job,event,emoji FROM ratings WHERE event IS NOT NULL").fetchall()
        if votes:
            job["feedback"] = votes
        if hint and not concurrent:
            job["chat_hint"] = hint
        return job


class Result(BaseModel):
    rateable: bool = False
    id: int
    lease: str
    follow: str | None = Field(default=None, pattern=r"^(Austin|Lorry|Jane) .+$", max_length=200)
    charge_id: int | None = Field(default=None, gt=0, le=2**63-1)
    approval: str | None = Field(default=None, pattern=r"^[a-f0-9]{32}$")
    reply: str = Field(min_length=1, max_length=4000)


@app.post("/result")
async def result(item: Result, authorization: str = Header("")):
    authorize(authorization)
    with closing(db()) as con, con:
        con.execute("BEGIN IMMEDIATE")
        pending = con.execute("SELECT prompt FROM jobs WHERE id=? AND lease=? AND reply IS NULL",
                              (item.id, item.lease)).fetchone()
        if pending == ("/scores clear",):
            con.execute("DELETE FROM ratings WHERE job<=?", (item.id,))
            con.execute("UPDATE jobs SET rateable=0 WHERE id<=?", (item.id,))
        if pending == ("/memory",):
            lines = []
            for agent, kind, expires, active in con.execute(
                    "SELECT agent,kind,expires,active FROM questions WHERE expires>? ORDER BY agent", (time.time(),)):
                topic = "classify #" + kind if kind.isdigit() else kind
                minutes = max(1, int((expires - time.time() + 59) // 60))
                lines.append(f"{agent} · {topic} · {minutes} min" + (" · next reply" if active else ""))
            item.reply = (item.reply + "\nPending questions · " + ("\n".join(lines) or "none"))[:4000]
        changed = con.execute(
            """UPDATE jobs SET reply=?,approval=?,charge_id=?,follow=?,rateable=?,prompt='',attachment=NULL,chat_hint=NULL,lease=NULL
            WHERE id=? AND lease=? AND reply IS NULL""",
            (item.reply, item.approval, item.charge_id, item.follow, item.rateable, item.id, item.lease),
        ).rowcount
        print(f"Result id={item.id} accepted={bool(changed)}", flush=True)
        return {"accepted": bool(changed)}


@app.post("/heartbeat")
async def heartbeat(authorization: str = Header("")):
    authorize(authorization)
    with closing(db()) as con:
        con.execute("UPDATE state SET seen=?", (int(time.time()),))
    return {}


class Preview(Result):
    activity: bool = False


@app.post("/progress")
async def progress(item: Preview, authorization: str = Header("")):
    authorize(authorization)
    with closing(db()) as con:
        changed = con.execute(
            # Once chat text or a batch count arrives, a delayed stage must never replace it.
            """UPDATE jobs SET preview=?,until_ts=?,streaming=?
            WHERE id=? AND lease=? AND reply IS NULL AND (streaming=0 OR ?=0)""",
            (item.reply, int(time.time()) + 600, not item.activity, item.id, item.lease, item.activity),
        ).rowcount
        return {"accepted": bool(changed)}


class Notice(BaseModel):
    approval: str | None = Field(default=None, pattern=r"^[a-f0-9]{32}$")
    token: str = Field(pattern=r"^[a-f0-9]{32}$")
    text: str = Field(min_length=1, max_length=3900)


@app.post("/notify")
async def notify(item: Notice, authorization: str = Header("")):
    authorize(authorization)
    with closing(db()) as con, con:
        con.execute("BEGIN IMMEDIATE")
        saved = con.execute(
            "INSERT OR IGNORE INTO notices(token) VALUES(?)", (item.token,)
        )
        if saved.rowcount:
            con.execute(
                "INSERT INTO jobs(id,prompt,reply,approval) VALUES(?,'',?,?)",
                (-saved.lastrowid, item.text, item.approval),
            )
    return {"accepted": True}


@app.get("/health")
async def health():
    state()
    return {"ok": True}


document_lock = asyncio.Lock()


@app.post("/document/{token}/{filename}")
async def document(token: str, filename: str, request: Request, job_id: int | None = None,
                   authorization: str = Header("")):
    authorize(authorization)
    log = re.fullmatch(r"ornith-(?:build|submit)\.[A-Za-z0-9]{8}\.log", filename)
    export = filename == "lorry.xlsx" or re.fullmatch(r"lorry-[0-9]{4}-(?:0[1-9]|1[0-2])\.csv", filename)
    if not (re.fullmatch("[a-f0-9]{32}", token)
            and (log or (export and job_id is not None) or re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,86}\.pdf", filename))):
        raise HTTPException(400, "Invalid document metadata")
    limit = (4 if log else 20) * 1024 * 1024
    data = bytearray()
    async for chunk in request.stream():
        if len(data) + len(chunk) > limit:
            raise HTTPException(413, "Document too large")
        data.extend(chunk)
    if export:
        if filename.endswith(".csv"):
            if not data.startswith((",".join(personal.CSV_HEADER) + "\r\n").encode("utf-8-sig")):
                raise HTTPException(400, "Invalid ledger CSV")
            mime = "text/csv"
        else:
            if not data.startswith(b"PK\x03\x04") or b"xl/workbook.xml" not in data:
                raise HTTPException(400, "Invalid ledger workbook")
            mime = personal.XLSX_MIME
        caption = routing.owner_reply(filename)
    elif log:
        try:
            if not data.decode("utf-8").strip() or b"\0" in data:
                raise ValueError
        except ValueError:
            raise HTTPException(400, "Invalid text log") from None
        mime = "text/plain"
        caption = routing.owner_reply("Slurm submission log" if filename.startswith("ornith-submit.")
                                      else "CMake build log")
    else:
        if not data.startswith(b"%PDF-") or b"%%EOF" not in data[-1024:]:
            raise HTTPException(400, "Invalid PDF")
        mime = "application/pdf"
        caption = routing.owner_reply("Your monthly spending breakdown." if filename.startswith("lorry-")
                                      else "Your report is ready.")
    async with document_lock:
        with closing(db()) as con:
            if export:
                row = con.execute("""SELECT prompt,lease FROM jobs WHERE id=? AND lease IS NOT NULL
                                  AND until_ts>? AND reply IS NULL""", (job_id, time.time())).fetchone()
                if (not row or personal.export_name(row[0]) != filename
                        or not secrets.compare_digest(personal.export_token(row[1]), token)):
                    raise HTTPException(403, "No matching active export request")
                token = f"lorry-export-{job_id}"
            if con.execute("SELECT 1 FROM documents WHERE token=?", (token,)).fetchone():
                return {"accepted": True}
            url = "https://api.telegram.org/bot" + os.environ["BOT_TOKEN"] + "/sendDocument"
            try:
                async with httpx.AsyncClient(timeout=100) as client:
                    response = await client.post(
                        url, data={"chat_id": os.environ["OWNER_ID"], "caption": caption},
                        files={"document": (filename, bytes(data), mime)},
                    )
                if not response.is_success or not response.json().get("ok"):
                    raise HTTPException(502, "Telegram rejected document")
            except (httpx.HTTPError, ValueError):
                raise HTTPException(502, "Telegram upload failed") from None
            con.execute("INSERT INTO documents VALUES(?)", (token,))
    return {"accepted": True}


@app.post("/bot-update/{role}/claim")
async def claim_update(role: str, authorization: str = Header("")):
    authorize(authorization)
    now = int(time.time())
    with closing(db()) as con:
        row = con.execute("""UPDATE bot_updates SET status='running', expires=?
            WHERE role=? AND status='queued' AND expires>? RETURNING token""",
            (now + 1200, role, now)).fetchone()
        return {"token": row[0]} if row else {}


class UpdateResult(BaseModel):
    token: str = Field(pattern=r"^[a-f0-9]{32}$")
    revision: str = Field(pattern=r"^(failed|[a-f0-9]{40,64})$")


@app.post("/bot-update/{role}/finish")
async def finish_update(role: str, item: UpdateResult, authorization: str = Header("")):
    authorize(authorization)
    status = "failed" if item.revision == "failed" else "installed " + item.revision[:12]
    with closing(db()) as con:
        con.execute("BEGIN IMMEDIATE")
        changed = con.execute("""UPDATE bot_updates SET status=?
            WHERE role=? AND token=? AND status='running'""", (status, role, item.token))
        if changed.rowcount:
            notice = con.execute("INSERT INTO notices VALUES(?)", (item.token,))
            con.execute("INSERT INTO jobs(id,prompt,reply) VALUES(?,'',?)",
                        (-notice.lastrowid, f"Ornith update · {role} · {status}"))
        con.commit()
    return {"accepted": True}


class StatementRequest(BaseModel):
    id: int
    lease: str


@app.post("/statement")
async def statement(item: StatementRequest, authorization: str = Header("")):
    authorize(authorization)
    with closing(db()) as con:
        row = con.execute("""SELECT attachment FROM jobs WHERE id=? AND lease=?
            AND until_ts>? AND reply IS NULL""", (item.id, item.lease, time.time())).fetchone()
    if not row or not row[0]:
        raise HTTPException(404)
    token = os.environ["BOT_TOKEN"]
    try:
        async with httpx.AsyncClient(timeout=10, trust_env=False) as client:
            response = await client.post(f"https://api.telegram.org/bot{token}/getFile",
                                         json={"file_id": row[0]})
            path = response.json()["result"]["file_path"]
            if not re.fullmatch(r"documents/[a-zA-Z0-9_.-]+\.(?:xlsx|pdf)", path, re.I):
                raise HTTPException(400)
            data = bytearray()
            async with client.stream("GET", f"https://api.telegram.org/file/bot{token}/{path}") as stream:
                stream.raise_for_status()
                async for chunk in stream.aiter_bytes():
                    data.extend(chunk)
                    if len(data) > 5242880:
                        raise HTTPException(413)
    except (httpx.HTTPError, KeyError, TypeError, ValueError):
        raise HTTPException(502, "Statement unavailable") from None
    return {"content": base64.b64encode(data).decode()}
