"""Exercise real specialist processes with isolated data and local stub inference."""
from contextlib import closing
import asyncio
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import AsyncMock, patch

from fastapi.testclient import TestClient
import agents
from monitor import RequestMetrics
import personal
import relay


class Split(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.root = self.home / ".local/share/ornith"
        self.enterContext(patch.object(personal, "DB", self.root / "personal.db"))
        self.enterContext(patch.dict(os.environ, QUEUE_DB=str(self.home / "queue.db"), WORKER_TOKEN="test"))
        self.enterContext(patch.object(agents, "RUN", self.home / "ornith"))
        relay.initialize()
        with closing(personal.database()) as con, con:
            con.execute("INSERT INTO tasks(id,title,state) VALUES(7,'Dentist','open')")
            con.execute("""INSERT INTO entries(id,day,description,currency,account,cents,category)
                           VALUES(42,'2026-01-03','Sunflower','RUB','main',-10000,'other')""")
        self.client = TestClient(relay.app, headers={"authorization": "Bearer test"})

    def send(self, uid, text):
        relay.ingest({"update_id": uid, "message": {"from": {"id": 7}, "chat": {"id": 7, "type": "private"},
                                                   "text": text}}, 7)

    def test_migration(self):
        agents.migrate(self.root)
        for role, table, other, entry in [("Jane","tasks","entries",7), ("Lorry","entries","tasks",42)]:
            path = self.root / "agents" / (role.lower() + ".db")
            with patch.multiple(personal, DB=path, DATABASE_ROLE=role), closing(personal.database()) as db, db:
                self.assertEqual(db.execute(f"SELECT id FROM {table}").fetchone()[0], entry)
                self.assertFalse(db.execute("SELECT name FROM sqlite_master WHERE name=?", (other,)).fetchall())
                db.execute(f"DELETE FROM {table}")
        agents.migrate(self.root)
        with closing(sqlite3.connect(self.root / "agents/jane.db")) as db:
            self.assertFalse(db.execute("SELECT * FROM tasks").fetchall())
        with closing(personal.database()) as db:
            self.assertEqual(db.execute("SELECT id FROM tasks").fetchone()[0], 7)

    def test_legacy_mail_retry(self):
        with closing(personal.database()) as db, db:
            db.execute("CREATE TABLE mail_retry(source TEXT PRIMARY KEY, after_ts INTEGER)")
            db.execute("INSERT INTO mail_retry VALUES('old-message', 123)")
        agents.migrate(self.root)
        for name in ("personal.db", "agents/jane.db"):
            with closing(sqlite3.connect(self.root / name)) as db:
                self.assertEqual(db.execute("SELECT * FROM mail_retry").fetchall(), [("old-message", 123)])
        with closing(sqlite3.connect(self.root / "agents/lorry.db")) as db:
            self.assertFalse(db.execute("SELECT name FROM sqlite_master WHERE name='mail_retry'").fetchall())

    def test_unknown_schema_stops_migration(self):
        with closing(personal.database()) as db:
            db.execute("CREATE TABLE unexpected(x)")
        with self.assertRaisesRegex(RuntimeError, "unexpected"):
            agents.migrate(self.root)
        self.assertFalse((self.root / "agents").exists())

    def test_order_and_lease(self):
        for uid, text in enumerate(["/classify", "/tasks", "/accounts", "/jobs"], 1):
            self.send(uid, text)
        job = self.client.post("/poll").json()
        args = {"busy": ["Lorry"], "leases": {"1": "wrong"}}
        self.assertEqual(self.client.post("/poll-next", json=args).json(), {})
        args["leases"]["1"] = job["lease"]
        second = self.client.post("/poll-next", json=args).json()
        self.assertEqual(second["prompt"], "/tasks")
        args["leases"]["2"] = second["lease"]
        args["busy"].append("Jane")
        self.assertEqual(self.client.post("/poll-next", json=args).json(), {})

    def test_health_alias_and_inflight_request(self):
        metrics = RequestMetrics()
        with metrics.trace("Austin", 41):
            pass
        with metrics.trace("Austin", 42), metrics.inference("answer"):
            state = dict(metrics.snapshot(), storage="readable", busy=True)
            with patch.object(agents, "request", return_value=state), patch.object(agents.worker, "relay") as send:
                agents.run({"prompt": "/austin health", "id": 43, "lease": "test"}, {})
                report = send.call_args.args[1]["reply"]
                for phrase in ("Austin · busy", "Current #42", "answer", "Last #41"):
                    self.assertIn(phrase, report)
        self.assertFalse(metrics.snapshot()["active"])
        self.assertEqual(relay.parallel_target("/austin health"), "Ornith")
        self.assertEqual(agents.routing.diagnostics_request("/Jane errors"), ("/errors", "Jane"))
        self.assertIsNone(agents.routing.diagnostics_request("/austin health extra"))

    def test_health_rollup(self):
        metrics = RequestMetrics()
        with metrics.trace("Ornith", 1, 4):
            with metrics.inference(), metrics.specialist():
                pass
        with metrics.trace("Ornith", 2, 2):
            pass
        state = metrics.snapshot()
        self.assertEqual(state["samples"], 2)
        self.assertEqual(state["averages"]["calls"], 0.5)
        self.assertEqual(state["averages"]["queue_s"], 3)
        self.assertIn("specialist_ms", state["averages"])

    def test_diagnostic_privacy_and_bound(self):
        diagnostics = RequestMetrics()
        for i in range(7):
            with self.assertRaises(ValueError), diagnostics.trace("Jane", i):
                raise ValueError("sensitive email content")
        state = diagnostics.snapshot()
        self.assertEqual([e["id"] for e in state["errors"]], [6, 5, 4, 3, 2])
        self.assertNotIn("sensitive", json.dumps(state))
        self.assertEqual(state["count"], 7)
        self.assertEqual(agents.detail("Jane", False), "Jane · unavailable")

    def test_real_processes(self):
        agents.migrate(self.root)
        started, resume = threading.Event(), threading.Event()
        checking, finish_check = threading.Event(), threading.Event()
        client = self.client
        turns = []
        class Bridge(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                body = self.rfile.read(int(self.headers["content-length"]))
                if self.path == "/api/chat":
                    started.set()
                    resume.wait(20)
                    answer = {"results": [dict(id=0, provider="sunflower", category="housing", confident=True)]}
                    payload = json.loads(body)
                    properties = payload.get("format", {}).get("properties", {})
                    if "goals" in properties or "choice" in properties:
                        data = json.loads(payload["messages"][1]["content"])
                        turns.append(data)
                        role = data["specialist"]
                        source = ("tasks" if role == "Jane" else "accounts" if data["context"].get("consultation")
                                  else "rent_history" if data["question"] == "Lorry, did I pay it last month?" else "category_summary")
                        answer = dict(goals=["Check tasks" if role == "Jane" else "Check spending"],
                                      scope=dict(intent="lookup", steps=[dict(source=source, after="none",
                                                                              all_pages=False)], months=[]))
                        if "choice" in properties:
                            answer = dict(choice=source)
                            if "by_account" in properties:
                                answer["by_account"] = False
                    if "access" in properties:
                        answer = dict(access="tasks")
                    if "category" in properties:
                        answer = dict(category="housing")
                    if "page" in properties:
                        answer = {}
                    if "finding" in properties:
                        answer = dict(finding="Checked.", uncertainty="", citations=["R1"])
                    if "ruling" in properties:
                        data = json.loads(payload["messages"][1]["content"])
                        answer = dict(ruling="approve", score=90, citations=data["required"], reason="Checked.")
                    if "assignments" in properties:
                        answer = dict(assignments=[
                            dict(source="mail_calendar_tasks", objective="Check tasks", after="none"),
                            dict(source="financial_records", objective="Check spending", after="none")])
                    if "verdict" in properties:
                        if checking.is_set():
                            finish_check.wait(15)
                        answer = dict(verdict="complete", coverage={"G1": ["R1"]}, reason="Source checked.")
                    if "source" in properties and "enum" in properties["source"]:
                        text = json.loads(payload["messages"][1]["content"])["request"]
                        answer = dict(source="divide" if text == "Jane and Lorry, check my tasks and my spending." else "financial_records")
                    if "decision" in properties:
                        data = json.loads(payload["messages"][1]["content"])
                        turns.append(data)
                        repeat = not data["context"]["rechecked"]
                        answer = dict(shared_period="none", decision="recheck" if repeat else "combine",
                                      follow_up="Jane:timing" if repeat else "none",
                                      citations={"Jane": ["R1"], "Lorry": ["R1"]},
                                      summary="" if repeat else "Both sources checked.")
                    if "tool" in properties:
                        data = json.loads(payload["messages"][1]["content"])
                        turns.append(data)
                        if data["context"].get("consultation"):
                            if data["observations"]:
                                answer = dict(tool="finish", summary="Checked my source.")
                            else:
                                answer = dict(tool="tasks" if "tasks" in data["tools"] else "accounts", summary="")
                        elif "record_rent" in data["tools"]:
                            answer = dict(tool="record_rent", summary="")
                        elif data["observations"]:
                            answer = dict(tool="finish", summary="No matching debit in the imported months.")
                        else:
                            answer = dict(tool="rent_history", summary="", scope=dict(intent="lookup", months=[],
                                          steps=[dict(source="rent_history", after="none", all_pages=False)]))
                    content = json.dumps(answer)
                    if payload.get("stream") and not payload.get("format"):
                        data = json.loads(payload["messages"][1]["content"])
                        turns.append(data)
                        content = ("Housing 100.00 RUB." if "category_detail" in str(data["observations"]) else
                                   "No matching debit in the imported months." if "rent_history" in str(data["observations"])
                                   else "Checked my source.")
                    raw = json.dumps({"message": {"content": content}, "done": True}).encode()
                else:
                    result = client.post(self.path, json=json.loads(body))
                    raw = result.content
                self.send_response(200)
                self.end_headers()
                self.wfile.write(raw)

        bridge = self.enterContext(ThreadingHTTPServer(("127.0.0.1", 0), Bridge))
        threading.Thread(target=bridge.serve_forever, daemon=True).start()
        self.addCleanup(bridge.shutdown)
        url = "http://127.0.0.1:" + str(bridge.server_port)
        env = dict(os.environ, HOME=str(self.home), XDG_RUNTIME_DIR=str(self.home), CLUSTER_HOST="",
                   RELAY_URL=url, OLLAMA_URL=url, MODEL="local", NO_PROXY="127.0.0.1")
        def finish(proc):
            proc.terminate()
            proc.wait(timeout=8)
        def start(role):
            proc = subprocess.Popen([sys.executable, "agents.py", role], env=env)
            self.addCleanup(finish, proc)
            return proc
        specialists = [start(role) for role in ("Jane", "Austin", "Lorry")]
        coordinator = start("Luv")
        self.addCleanup(resume.set)
        self.addCleanup(finish_check.set)
        def reply(uid):
            for _ in range(100):
                with closing(relay.db()) as db:
                    text = db.execute("SELECT reply FROM jobs WHERE id=?", (uid,)).fetchone()[0]
                if text:
                    return text
                time.sleep(.1)
            self.fail(f"Missing result {uid}")

        self.send(1, "/agents")
        self.assertEqual(reply(1).count("ready"), 3)
        self.send(2, "/classify")
        self.assertTrue(started.wait(8))
        self.send(3, "/health lorry")
        self.assertIn("Lorry · busy", reply(3))
        self.assertIn("Database · readable", reply(3))
        self.send(4, "/tasks")
        self.assertIn("Dentist", reply(4))
        self.assertTrue(agents.request("Lorry")["busy"])
        resume.set()
        self.assertIn("1 purchases classified", reply(2))
        self.send(5, "Lorry, what are my housing costs?")
        named = reply(5)
        self.assertTrue(named.startswith("Luv · "))
        self.assertIn("100.00", named)
        stale = dict(id=5, lease="expired", reply="Stale report")
        self.assertEqual(agents.request_publication(stale), {"accepted": False})
        self.send(6, "/briefing")
        summary = reply(6)
        for text in ("Jane ·", "Dentist", "Lorry ·", "Austin ·"):
            self.assertIn(text, summary)

        self.send(7, "/health")
        health = reply(7)
        self.assertIn("Last #5", health)
        self.assertIn("Luv · ready", health)
        self.assertIn("Jane · ready", health)
        self.assertNotIn("Sunflower", health)
        self.assertNotIn("Dentist", health)
        self.send(8, "/errors Jane")
        self.assertIn("No recorded request issues", reply(8))
        self.send(9, "/health bogus")
        self.assertIn("malformed", reply(9))
        self.send(10, "/plan 34000 RUB housing monthly")
        self.assertIn("Saved 34,000.00 RUB for housing", reply(10))
        self.send(11, "Lorry, did I pay it last month?")
        self.assertIn("No matching debit", reply(11))
        self.assertNotIn("/plan", str(turns[-1]["context"]["recent_exchanges"]))
        self.assertIn("rent_history", turns[-1]["observations"])
        self.assertNotIn("Dentist", str(turns))
        self.send(12, "Jane and Lorry, check my tasks and my spending.")
        self.assertIn("Both sources checked.", reply(12))
        self.assertEqual(set(turns[-1]["observations"]), {"Jane", "Lorry"})
        self.assertNotIn("Dentist", str(turns[-1]))
        self.assertEqual(turns[-1]["context"]["rechecked"], "Jane:timing")
        self.assertEqual(turns[-2]["context"]["follow_up"], "timing")
        self.assertNotIn("Lorry", turns[-2]["observations"])
        finish(coordinator)
        self.assertTrue(all(p.poll() is None for p in specialists))
        self.assertEqual(agents.request_review({}, False), "")
        start("Luv")
        self.send(13, "/health luv")
        self.assertIn("Luv · ready", reply(13))
        self.send(14, "/trace 12")
        self.assertIn("recheck Jane:timing", reply(14))
        checking.set()
        self.send(15, "Luv, what are my housing costs?")
        telegram = AsyncMock(return_value={"message_id": 500})
        with closing(relay.db()) as db:
            for _ in range(90):
                row = db.execute("SELECT id,reply,preview,mid FROM jobs WHERE id=15").fetchone()
                if row[2] and "findings cover" in row[2]:
                    break
                time.sleep(.1)
            self.assertEqual(row[2], "Luv asked Lorry to investigate.\n"
                             "Lorry is checking whether the findings cover your question.")
            asyncio.run(relay.publish(telegram, 7, *row))
            finish_check.set()
            final = reply(15)
            self.assertTrue(final.startswith("Luv · "))
            self.assertIn("100.00", final)
            row = db.execute("SELECT id,reply,preview,mid FROM jobs WHERE id=15").fetchone()
            asyncio.run(relay.publish(telegram, 7, *row))
        self.assertEqual([c.args[0] for c in telegram.await_args_list], ["sendMessage", "editMessageText"])
        self.assertEqual(telegram.await_args.kwargs["message_id"], 500)
        self.assertEqual(telegram.await_args.kwargs["text"], final)
        self.send(16, "/scores Lorry")
        self.assertIn("model 90/100", reply(16))
        self.send(17, "/trace 5")
        self.assertIn("financial records → Lorry", reply(17))
        for turn in turns:
            if turn["context"].get("consultation"):
                self.assertNotIn("propose_target", turn.get("proposals", {}))
        with closing(sqlite3.connect(self.root / "agents/lorry.db")) as db:
            self.assertEqual(db.execute("SELECT category,cents,recurring FROM spending_plans").fetchall(),
                             [("housing", 3400000, 1)])
