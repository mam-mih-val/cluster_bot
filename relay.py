"""Single-owner, single-process Telegram relay."""
import asyncio
import os
import secrets
import sqlite3
import time
from contextlib import asynccontextmanager
from contextlib import closing

import httpx
from fastapi import FastAPI, Header, HTTPException
from pydantic import BaseModel, Field


def db():
    return sqlite3.connect(os.environ["QUEUE_DB"], isolation_level=None)


def initialize():
    with closing(db()) as con:
        con.executescript("""
        CREATE TABLE IF NOT EXISTS state (
            id INTEGER PRIMARY KEY, cursor INTEGER, seen INTEGER);
        INSERT OR IGNORE INTO state VALUES (1,0,0);
        CREATE TABLE IF NOT EXISTS jobs (
            id INTEGER PRIMARY KEY, prompt TEXT, lease TEXT,
            until_ts INTEGER DEFAULT 0, reply TEXT);
        """)


def state():
    with closing(db()) as con:
        return con.execute("SELECT cursor,seen FROM state").fetchone()


def ingest(update, owner):
    uid = update["update_id"]
    msg = update.get("message", {})
    chat = msg.get("chat", {})
    prompt = msg.get("text", "").strip()
    with closing(db()) as con:
        if uid < state()[0]:
            return
        if (chat.get("type") == "private" and chat.get("id") == owner
                and msg.get("from", {}).get("id") == owner and prompt):
            count = con.execute("SELECT count(*) FROM jobs WHERE reply IS NULL").fetchone()[0]
            answer = None
            if prompt in ("/start", "/help"):
                answer = "Chat only. Each message stands alone. /status /queue /cancel (clears pending chat)"
            elif prompt in ("/status", "/queue"):
                online = time.time() - state()[1] < 75
                answer = f"Worker {'online' if online else 'offline'} · {count} pending"
            elif prompt == "/cancel":
                con.execute("DELETE FROM jobs WHERE reply IS NULL")
                answer = "Pending requests cleared. Running inference may finish locally."
            elif prompt.startswith("/"):
                answer = "Unknown command. Try /help."
            elif count >= 25:
                answer = "Queue full. Try later or use /cancel."
            con.execute("INSERT OR IGNORE INTO jobs(id,prompt,reply) VALUES(?,?,?)",
                        (uid, prompt if answer is None else "", answer))
        con.execute("UPDATE state SET cursor=?", (uid+1,))


async def telegram():
    owner = int(os.environ["OWNER_ID"])
    base = "https://api.telegram.org/bot" + os.environ["BOT_TOKEN"] + "/"
    async with httpx.AsyncClient(base_url=base, timeout=20, trust_env=False) as client:
        async def call(method, **body):
            r = await client.post(method, json=body)
            r.raise_for_status()
            return r.json()["result"]

        while True:
            try:
                with closing(db()) as con:
                    row = con.execute("SELECT id,reply FROM jobs WHERE reply IS NOT NULL ORDER BY id LIMIT 1").fetchone()
                if row:
                    await call("sendMessage", chat_id=owner, text=row[1],
                               link_preview_options={"is_disabled": True})
                    with closing(db()) as con:
                        con.execute("DELETE FROM jobs WHERE id=?", (row[0],))
                    continue
                for update in await call("getUpdates", offset=state()[0], timeout=3,
                                         allowed_updates=["message"]):
                    ingest(update, owner)
            except Exception as exc:
                # Telegram URLs contain the token. Never log the exception text.
                print("Telegram retry", type(exc).__name__, flush=True)
                await asyncio.sleep(5)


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
    if not secrets.compare_digest(value.encode(), ("Bearer " + os.environ["WORKER_TOKEN"]).encode()):
        raise HTTPException(401)


@app.post("/poll")
async def poll(authorization: str = Header("")):
    authorize(authorization)
    now = int(time.time())
    with closing(db()) as con:
        con.execute("UPDATE state SET seen=?", (now,))
        row = con.execute("SELECT id,prompt,until_ts FROM jobs WHERE reply IS NULL ORDER BY id LIMIT 1").fetchone()
        if not row or row[2] > now:
            return {}
        lease = secrets.token_hex(16)
        con.execute("UPDATE jobs SET lease=?,until_ts=? WHERE id=?", (lease, now+600, row[0]))
        return {"id": row[0], "prompt": row[1], "lease": lease}


class Result(BaseModel):
    id: int
    lease: str
    reply: str = Field(min_length=1, max_length=4000)


@app.post("/result")
async def result(item: Result, authorization: str = Header("")):
    authorize(authorization)
    with closing(db()) as con:
        changed = con.execute("""UPDATE jobs SET reply=?,prompt='',lease=NULL
            WHERE id=? AND lease=? AND reply IS NULL""",
            (item.reply, item.id, item.lease)).rowcount
        return {"accepted": bool(changed)}


@app.post("/heartbeat")
async def heartbeat(authorization: str = Header("")):
    authorize(authorization)
    with closing(db()) as con:
        con.execute("UPDATE state SET seen=?", (int(time.time()),))
    return {}
