"""Single-owner, single-process Telegram relay."""

import asyncio
import base64
import personal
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

        columns = {r[1] for r in con.execute("PRAGMA table_info(jobs)")}
        for name, kind in (
            ("attachment", "TEXT"),
            ("preview", "TEXT"),
            ("mid", "INTEGER"),
            ("approval", "TEXT"),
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
    start = undo or re.fullmatch(r"(?i:(?:hey[, ]+)?/?lorry|/statement)[,!]?(?:\s+" + details + ")?", prompt)
    if not document and start:
        ledger = " ".join(start.groups()) if start[1] else None
        if undo:
            ledger = "/undostatement " + ledger
        con.execute("INSERT OR REPLACE INTO statement_wait VALUES(?,?,NULL,?)", (owner, ledger, now+600))
        if undo:
            return (f"Lorry · Send the exact original file for {undo[1]} {undo[2]} without a caption "
                    "within 10 minutes. I’ll preview the removal first. /cancel to stop."), "", None
        hint = (f"I’ll use {ledger} for this file only." if ledger else
                "I’ll check for an account match and ask where to import it.")
        return ("Lorry · Books open. Send one PDF or Excel (.xlsx) without a caption within 10 minutes. "
                + hint + " /cancel to stop."), "", None

    if document:
        caption = prompt
        explicit = re.fullmatch(r"/statement\s+" + details, caption, re.I | re.ASCII)
        if explicit:
            ledger = f"{explicit[1].upper()} {explicit[2]}"
        elif waiting and not caption:
            if waiting[1]:
                return "Lorry · Finish the previous import first. Reply RUB checking or /cancel.", "", None
            ledger = waiting[0]
        else:
            return "Lorry · Send Lorry first, then attach the file without a caption.", "", None
        file_id = document.get("file_id")
        if (not file_id or not document.get("file_name", "").lower().endswith((".xlsx", ".pdf"))
                or document.get("file_size", 0) > 5242880):
            return "Lorry · Attach an .xlsx or .pdf up to 5 MiB.", "", None
        if not ledger:
            if count >= 25:
                return "Lorry · Queue full. Try again shortly.", "", None
            con.execute("UPDATE statement_wait SET file=?,expires=? WHERE owner=?", (file_id, now+600, owner))
            return None, "/statement", file_id
    elif waiting and waiting[1] and not prompt.startswith("/"):
        # Normalize multi-word replies only while waiting for a ledger.
        choice = "new" if prompt.lower().startswith("new ") else "existing"
        words = prompt.split()[1:] if choice == "new" else prompt.split()
        ledger = words[0] + " " + "-".join(words[1:])
        if not re.fullmatch(details, ledger):
            return "Lorry · Reply RUB checking for an existing account or new RUB savings. Or /cancel.", "", None
        ledger, file_id = ledger + " " + choice, waiting[1]
    else:
        return None
    if count >= 25:
        return "Lorry · Queue full. Try again shortly.", "", None
    con.execute("DELETE FROM statement_wait WHERE owner=?", (owner,))
    return None, ledger if ledger.startswith("/undostatement ") else "/statement " + ledger, file_id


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
    elif re.match(r"^\\lorry\b", prompt, re.I):
        prompt = "/lorry" + prompt[6:]
    elif not callback and msg.get("reply_to_message"):
        # Only a direct reply to this bot's recurring-charge question can use the short form.
        original = msg["reply_to_message"]
        sender = original.get("from", {})
        bot_id = os.environ.get("BOT_TOKEN", "").split(":")[0]
        question = re.search(r"(?m)^Reply /classify (\d+) CATEGORY TYPE ", original.get("text", ""))
        answer = re.fullmatch(r"(?:(?:it|that)(?:['’]s| is) )?([a-z]+)(?: (bill|essential|flexible))?[.!]?",
                              prompt.casefold())
        if (sender.get("is_bot") and str(sender.get("id")) == bot_id and question and answer
                and answer[1] in set(personal.RULES) | {"rent", "subscription", "other", "transfer"}):
            prompt = f"/classify {question[1]} {answer[1]} {answer[2] or ''}".strip()
    attachment = None
    with closing(db()) as con:
        con.execute("BEGIN IMMEDIATE")
        if uid < con.execute("SELECT cursor FROM state").fetchone()[0]:
            return
        if (
            chat.get("type") == "private"
            and chat.get("id") == owner
            and msg.get("from", {}).get("id") == owner
            and (prompt or document)
        ):
            count = con.execute(
                "SELECT count(*) FROM jobs WHERE reply IS NULL"
            ).fetchone()[0]
            answer = approval = None
            upload = None if callback else statement_message(con, owner, prompt, document, count)
            if upload:
                answer, prompt, attachment = upload
            elif callback or prompt.split()[0] == "/updatebot":
                answer, approval = update_command(con, prompt, callback)

            elif prompt in ("/start", "/help"):
                answer = "Ornith · /austin cluster · /lorry accountant · /jane secretary · /accountant /secretary · /projects /addproject NAME /path /removeproject NAME /project NAME /scripts NAME · /gitstatus NAME /pull NAME /build NAME /buildlog NAME [ornith-build.XXXXXXXX] /unhealthy /submit NAME FILE.sh OUTPUT [--exclude-unhealthy] · /updatebot [both|pc|vps|status] · /status /queue /cancel · Laptop commands: /model /stats /fast /think /memory /clear · Live readings: /time /resources /battery /disk /ollama · Cluster: /flo PROJECT RUN auto [from|from-fill|only SOURCE_RUN] · /flo PROJECT RUN status|stop · /flo PROJECT RUN fill|calibrate|correlations|merge|report · /report PROJECT OUTPUT SCRIPT PDF · /merge PROJECT OUTPUT [fill|correlations|FILE.root] /monitor [ID [PROJECT OUTPUT fill|correlations|FILE.root]] /monitors /unmonitor ID|all /cluster /jobs /n_jobs /job ID /failed /history /quota /nodes"
            elif prompt in ("/status", "/queue"):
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
                if not re.fullmatch(r"/job [0-9]{1,18}(?:_[0-9]{1,10})?", prompt):
                    answer = "Use /job 12345 or /job 12345_7."
                elif count >= 25:
                    answer = "Queue full. Try later."
            elif callback or prompt.split()[0] in personal.COMMANDS or prompt.split()[0] in {
                "/austin", "/lorry", "/jane",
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
            con.execute(
                "INSERT OR IGNORE INTO jobs(id,prompt,reply,approval,attachment) VALUES(?,?,?,?,?)",
                (uid, prompt if answer is None else "", answer, approval, attachment),
            )
        con.execute("UPDATE state SET cursor=?", (uid + 1,))
        con.commit()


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
                        allowed_updates=["message", "callback_query"],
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
                        row = con.execute("""SELECT id,reply,preview,mid FROM jobs
                            WHERE reply IS NOT NULL OR preview IS NOT NULL
                            ORDER BY reply IS NULL,id LIMIT 1""").fetchone()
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
            con.execute("DELETE FROM jobs WHERE id=?", (uid,))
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
    authorize(authorization)
    now = int(time.time())
    with closing(db()) as con:
        con.execute("UPDATE state SET seen=?", (now,))
        con.execute("DELETE FROM statement_wait WHERE expires<=?", (now,))
        row = con.execute(
            "SELECT id,prompt,until_ts FROM jobs WHERE reply IS NULL ORDER BY id LIMIT 1"
        ).fetchone()
        if not row or row[2] > now:
            return {}
        lease = secrets.token_hex(16)
        con.execute(
            "UPDATE jobs SET lease=?,until_ts=? WHERE id=?", (lease, now + 600, row[0])
        )
        return {"id": row[0], "prompt": row[1], "lease": lease}


class Result(BaseModel):
    id: int
    lease: str
    approval: str | None = Field(default=None, pattern=r"^[a-f0-9]{32}$")
    reply: str = Field(min_length=1, max_length=4000)


@app.post("/result")
async def result(item: Result, authorization: str = Header("")):
    authorize(authorization)
    with closing(db()) as con:
        changed = con.execute(
            """UPDATE jobs SET reply=?,approval=?,prompt='',attachment=NULL,lease=NULL
            WHERE id=? AND lease=? AND reply IS NULL""",
            (item.reply, item.approval, item.id, item.lease),
        ).rowcount
        return {"accepted": bool(changed)}


@app.post("/heartbeat")
async def heartbeat(authorization: str = Header("")):
    authorize(authorization)
    with closing(db()) as con:
        con.execute("UPDATE state SET seen=?", (int(time.time()),))
    return {}


@app.post("/progress")
async def progress(item: Result, authorization: str = Header("")):
    authorize(authorization)
    with closing(db()) as con:
        changed = con.execute(
            """UPDATE jobs SET preview=?,until_ts=?
            WHERE id=? AND lease=? AND reply IS NULL""",
            (item.reply, int(time.time()) + 600, item.id, item.lease),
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
async def document(token: str, filename: str, request: Request,
                   authorization: str = Header("")):
    authorize(authorization)
    log = re.fullmatch(r"ornith-(?:build|submit)\.[A-Za-z0-9]{8}\.log", filename)
    if not (re.fullmatch("[a-f0-9]{32}", token)
            and (log or re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,86}\.pdf", filename))):
        raise HTTPException(400, "Invalid document metadata")
    limit = (4 if log else 20) * 1024 * 1024
    data = bytearray()
    async for chunk in request.stream():
        if len(data) + len(chunk) > limit:
            raise HTTPException(413, "Document too large")
        data.extend(chunk)
    if log:
        try:
            if not data.decode("utf-8").strip() or b"\0" in data:
                raise ValueError
        except ValueError:
            raise HTTPException(400, "Invalid text log") from None
        mime = "text/plain"
        caption = ("Austin · Slurm submission log" if filename.startswith("ornith-submit.")
                   else "Austin · CMake build log")
    else:
        if not data.startswith(b"%PDF-") or b"%%EOF" not in data[-1024:]:
            raise HTTPException(400, "Invalid PDF")
        mime = "application/pdf"
        caption = ("Lorry · Your monthly spending breakdown." if filename.startswith("lorry-")
                   else "Austin · Report ready. That’s the paperwork sorted.")
    async with document_lock:
        with closing(db()) as con:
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
