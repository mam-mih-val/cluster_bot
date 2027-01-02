"""Exercise the owner-facing path through the actual queue, publication and feedback."""
import asyncio
from contextlib import closing
from datetime import date, timedelta
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import AsyncMock, Mock, patch

from fastapi.testclient import TestClient

import activity
import agents
import relay
import worker
from test_delegation import intent, judge, ruling, scripted
from test_teamwork import decision, result, QUESTION, ROLES


class Luv(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, QUEUE_DB=str(self.root / "queue.db"), WORKER_TOKEN="probe"))
        self.enterContext(patch.multiple(worker, FILE=self.root / "history.json", LIMIT=5, HOST="",
                                         AGENT_PERFORMANCE=True, AGENT_SUPERVISION=True, AGENT_DELEGATION=True))
        self.client = TestClient(relay.app, headers={"authorization": "Bearer probe"})
        relay.initialize()
        self.model = self.enterContext(patch.object(worker, "personal_model"))
        self.read = self.enterContext(patch.object(worker, "cluster_read", return_value="private queue data"))
        self.enterContext(patch.object(worker, "relay", side_effect=lambda path, data: self.client.post(path, json=data).json()))
        self.chat = {"id": 7, "type": "private"}

    def send(self, uid, text, **extra):
        relay.ingest({"update_id": uid, "message": {"from": {"id": 7}, "chat": self.chat, "text": text, **extra}}, 7)

    def ask(self, uid, text, **extra):
        self.send(uid, text, **extra)
        job = self.client.post("/poll").json()
        self.assertEqual(job["id"], uid)
        worker.process(job)
        with closing(relay.db()) as db:
            return db.execute("SELECT reply FROM jobs WHERE id=?", (uid,)).fetchone()[0]

    def react(self, uid, mid, emoji, owner=7):
        reactions = [{"type": "emoji", "emoji": emoji}] if emoji else []
        relay.ingest(dict(update_id=uid, message_reaction=dict(chat=self.chat, user={"id": owner},
                     message_id=mid, new_reaction=reactions)), 7)

    def test_owner_transcript_through_routing_ledger_feedback_and_trace(self):
        self.enterContext(patch.object(worker.personal, "DB", self.root / "ledger.db"))
        previous = date.today().replace(day=1) - timedelta(days=1)
        older = previous.replace(day=1) - timedelta(days=1)
        with closing(worker.personal.database()) as ledger, ledger:
            ledger.executemany("""INSERT INTO entries(day,currency,account,description,cents,category)
                                  VALUES(?,'RUB','main','Private station',?,'gas')""",
                               [(older.isoformat(), -5000), (previous.isoformat(), -1200),
                                (date.today().isoformat(), -99900)])
        question = "What were my spendings on gas in the previous months?"
        self.model.side_effect = ['{"source":"financial_records"}', intent("aggregate", month_scope="previous_months", filters=["category"]),
                                  json.dumps(dict(category="gas", period_quote="previous months")),
                                  judge(), "Here are your monthly totals.", ruling()]
        with patch.object(worker, "generate", side_effect=AssertionError("Unexpected general chat")):
            answer = self.ask(1, question)
        calls = self.model.call_args_list
        self.assertEqual([c.kwargs["stage"] for c in calls],
                         ["route", "intent", "bind", "verify", "answer", "final"])
        self.assertEqual(calls[0].args[1]["request"], question)
        self.assertEqual(list(calls[0].args[2]["properties"]), ["source"])
        self.assertIn("financial_records", calls[0].args[2]["properties"]["source"]["enum"])
        self.assertEqual(calls[1].args[1]["question"], question)
        self.assertEqual(previous.isoformat(), calls[2].args[1]["fixed_arguments"]["end"])
        self.assertIn("You are Luv", calls[-2].args[0])
        self.assertNotIn("You are Lorry", calls[-2].args[0])
        self.assertNotIn("As lead specialist", calls[-2].args[0])
        self.assertEqual(answer, "Luv · " + calls[-1].args[1]["draft"])
        self.assertIn(f"{older:%Y-%m} · 50.00 RUB", answer)
        self.assertIn(f"{previous:%Y-%m} · 12.00 RUB", answer)
        self.assertNotIn("999.00 RUB", answer)
        asyncio.run(relay.publish(AsyncMock(return_value={"message_id": 100}), 7, 1, answer, "", None))
        self.model.side_effect = ['{"source":"feedback"}']
        self.ask(2, "🤡")
        trace = self.ask(3, "/trace")
        self.assertIn("Request #1", trace)
        self.assertIn("financial records → Lorry", trace)
        self.assertIn("Lorry · aggregate", trace)
        self.assertEqual(trace.count("🤡"), 2)
        self.assertNotIn("gas", trace)
        self.assertEqual(self.model.call_count, 7)

    def test_named_requests_are_decided_by_luv(self):
        self.enterContext(patch.object(worker.personal, "DB", self.root / "ledger.db"))
        text = "Lorry, which accounts are on file?"
        self.model.side_effect = scripted("accounts", role="Lorry", answer="Checked the accounts.")
        with patch.object(worker.personal, "account_list", return_value="Account list"):
            self.assertEqual(self.ask(1, text), "Luv · Checked the accounts.")
        route, goal = self.model.call_args_list[:2]
        self.assertEqual(route.kwargs["stage"], "route")
        self.assertEqual(route.args[1]["request"], text)
        self.assertNotIn("addressed", route.args[1])
        self.assertEqual(goal.args[1]["specialist"], "Lorry")
        self.assertIn("financial records → Lorry", self.ask(2, "/trace"))
        self.model.side_effect = ['{"source":"health:Lorry"}', '{"source":"clarify"}']
        self.assertIn("Single worker", self.ask(3, "How is Lorry doing?"))
        self.assertIn("Which records", self.ask(4, "Jane, can you check that thing?"))
        self.assertIn("clarification", self.ask(5, "/trace"))

    def test_unavailable_or_malformed_route_never_becomes_chat(self):
        self.model.side_effect = ["", '{"agent":"Lorry","target":"Lorry"}',
                                  '{"source":"financial_records","command":"/lorry reset"}',
                                  '{"source":"team"}', '{"source":"unknown"}']
        with patch.object(worker, "generate", side_effect=AssertionError), \
             patch.object(worker, "agent_request", side_effect=AssertionError):
            for i in range(5):
                prompt = "Lorry, my last purchases?" if i == 4 else "What were my spendings on gas in the previous months?"
                self.assertIn("No records checked", self.ask(2*i+1, prompt))
                trace = self.ask(2*i+2, "/trace")
                self.assertIn("routing invalid" if i else "routing unavailable", trace)
                self.assertNotIn("direct", trace)
                self.assertNotIn("gas", trace)

    def test_conversation_is_an_explicit_choice_and_has_no_legacy_tools(self):
        self.model.side_effect = ['{"source":"conversation_only"}'] * 2
        with patch.object(worker, "generate", return_value=("An estimate.", {"calls": []})) as chat:
            self.assertEqual(self.ask(1, "What does a budget mean?"), "Luv · An estimate.")
        payload = chat.call_args.args[0]
        self.assertNotIn("tools", payload)
        self.assertIn("You are Luv", payload["messages"][0]["content"])
        self.assertIn("conversation only", self.ask(2, "/trace"))

    def test_name_alone_does_not_start_a_statement_upload(self):
        self.model.side_effect = ['{"source":"capabilities:Lorry"}']
        self.assertIn("Import Excel", self.ask(1, "Lorry"))
        self.assertEqual(self.model.call_args.args[1]["request"], "Lorry")
        with closing(relay.db()) as db:
            self.assertIsNone(db.execute("SELECT 1 FROM statement_wait").fetchone())

    def test_finance_questions_use_one_evidence_goal_and_no_proposal_tools(self):
        self.enterContext(patch.object(worker.personal, "DB", self.root / "ledger.db"))
        today = date.today()
        last = today.replace(day=1) - timedelta(days=1)
        older = last.replace(day=1) - timedelta(days=1)
        with closing(worker.personal.database()) as db, db:
            db.executemany("""INSERT INTO entries(day,currency,account,description,cents,category)
                              VALUES(?,?,?,'Private',?,?)""", [
                (older.isoformat(), "RUB", "main", -1234, "gas"),
                (last.isoformat(), "RUB", "second", -4000, "gas"),
                (last.isoformat(), "RUB", "main", -1500, "gas"),
                (today.isoformat(), "RUB", "main", -500, "gas"),
                (today.isoformat(), "RUB", "main", 5000, "gas"),
                (today.isoformat(), "RUB", "main", -10000, "transfer"),
                (today.isoformat(), "RUB", "main", -2500, "groceries"),
                (today.isoformat(), "USD", "main", -250, "gas")])

        def checked(uid, question, source, fields, answer, **scope):
            self.model.reset_mock()
            bindings = [json.dumps(fields)] if fields else []
            self.model.side_effect = ['{"source":"financial_records"}', intent(source, **scope), *bindings,
                                      judge(), answer, ruling()]
            reply = self.ask(uid, question)
            calls = self.model.call_args_list
            self.assertEqual([c.kwargs["stage"] for c in calls],
                             ["route", "intent", *(["bind"] if fields else []), "verify", "answer", "final"])
            self.assertFalse(calls[1].kwargs["think"])
            schema = calls[1].args[2]
            self.assertEqual(list(schema["properties"]), ["group_by", "month_scope", "by_account", "filters", "choice", "months"])
            self.assertNotIn("propose_target", str(calls[1]))
            self.assertNotIn("propose_category", str(calls[1]))
            if fields:
                self.assertEqual(calls[2].args[1]["assignment"], source)
            self.assertEqual(calls[-3].args[1]["goals"], {"G1": question})
            self.assertEqual(reply, "Luv · " + calls[-1].args[1]["draft"])
            return reply, calls[-3].args[1]["observations"]["R1"]

        _, budget = checked(1, "Top of the morning! How’re my finances?", "budget", {}, "Current finances checked.")
        self.assertIn("RUB · Combined budget · 2 accounts", budget)
        self.assertIn("Spent 30.00", budget)
        self.assertIn("USD · Combined budget · 1 account", budget)
        self.assertIn("Spent 2.50", budget)
        series, _ = checked(2, "Please check my gas expenses in the previous months", "aggregate",
                            dict(group_by="month", category="gas", end=last.isoformat(), period_quote="previous months"),
                            "Monthly totals.",
                            month_scope="previous_months", filters=["category"])
        self.assertIn(f"{older:%Y-%m} · 12.34 RUB", series)
        self.assertIn(f"{last:%Y-%m} · 55.00 RUB", series)
        self.assertNotIn(f"{today:%Y-%m}", series)
        reply, total = checked(3, "Check my spendings on gas across all of the rub accounts.",
                               "spending", dict(category="gas", currency="RUB"), "Gas totaled 72.34 RUB.",
                               filters=["currency", "category"])
        self.assertIn("72.34 RUB", reply)
        self.assertEqual(total["rows"], [dict(amount="72.34", currency="RUB", account=None, purchases=4)])
        self.assertNotIn("USD", total)

    def test_laptop_check_is_scoped_to_device_readings(self):
        self.model.side_effect = ['{"source":"laptop_checks"}']
        calls = [{"function": {"name": "slurm_jobs", "arguments": {}}}]
        with patch.multiple(worker, NATIVE=True, HOST="example"), \
             patch.object(worker, "generate", return_value=("", {"calls": calls})) as chat:
            self.assertIn("No tools ran", self.ask(1, "What is the time and battery level?"))
        self.assertEqual({item["function"]["name"] for item in chat.call_args.args[0]["tools"]}, set(worker.TOOLS))
        self.read.assert_not_called()

    def test_publication_replacement_removal_and_planning(self):
        self.model.side_effect = scripted("jobs", answer="Checked the queue.")
        self.assertEqual(self.ask(1, "/luv Anything waiting on the cluster?"), "Luv · Checked the queue.")
        calls = self.model.call_args_list
        self.assertEqual(calls[0].kwargs["stage"], "route")
        self.assertEqual(calls[-1].args[1]["execution"]["checks"][0]["tool"], "jobs")
        self.assertIn("Luv", calls[-1].args[0])
        call = AsyncMock(return_value={"message_id": 100})
        asyncio.run(relay.publish(call, 7, 1, "Checked.", "", None))
        self.react(2, 100, "👎", owner=4)
        self.react(3, 101, "👎")
        self.assertIn("unrated", self.ask(4, "/scores Austin"))
        self.react(5, 100, "🤡")
        self.react(5, 100, "👍")
        self.assertEqual(self.ask(6, "/scores").count("0/100 (1 rated)"), 2)
        self.ask(7, "Luv, check the queue again")
        goal = next(c.args[1] for c in reversed(calls) if c.kwargs["stage"] == "intent")
        self.assertEqual(goal["performance"]["owner_score"], 0)
        self.assertNotIn("performance", calls[-1].args[1])
        self.react(8, 100, "❤️")
        self.assertIn("100/100 (1 rated)", self.ask(9, "/scores luv"))
        worker.performance().sync([[1, 5, "🤡"]])
        self.assertIn("100/100 (1 rated)", worker.performance().scores("Austin"))
        self.react(10, 100, "")
        self.assertIn("unrated", self.ask(11, "/scores Austin"))
        self.send(12, "/rate 👍", reply_to_message={"message_id": 100})
        self.assertIn("80/100", self.ask(13, "/scores luv"))
        trace = self.ask(14, "/trace 1")
        self.assertIn("jobs → approve", trace)
        self.assertNotIn("private queue", trace)
        self.assertNotIn(b"private queue", worker.performance().path.read_bytes())
        self.ask(15, "/scores clear")
        with closing(relay.db()) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM ratings").fetchone()[0], 0)
        self.assertIn("No matching", self.ask(16, "/trace"))

    def test_feedback_on_edited_message_keeps_active_question(self):
        self.send(1, "Question")
        job = self.client.post("/poll").json()
        self.client.post("/result", json=dict(**job, reply="More?", follow="Jane chat", rateable=True))
        self.react(2, 300, "👎")
        call = AsyncMock()
        asyncio.run(relay.publish(call, 7, 1, "More?", "", 300))
        self.assertEqual(call.call_args.args[0], "editMessageText")
        self.react(3, 300, "👍")
        self.send(4, "tomorrow")
        next_job = self.client.post("/poll").json()
        self.assertEqual(next_job["chat_hint"], "Jane")
        self.assertEqual(next_job["feedback"], [[1, 3, "👍"]])

    def test_emoji_reply_never_falls_back_to_a_different_message(self):
        self.send(1, "No meetings?")
        job = self.client.post("/poll").json()
        self.client.post("/result", json=dict(**job, reply="When?", follow="Jane chat", rateable=True))
        asyncio.run(relay.publish(AsyncMock(return_value={"message_id": 300}), 7, 1, "When?", "", None))
        self.model.side_effect = ['{"source":"feedback"}'] * 3
        self.ask(2, "🤡", reply_to_message={"message_id": 301})
        self.ask(3, "❤️", reply_to_message={"message_id": 300})
        self.ask(4, "👎", reply_to_message={"message_id": 302})
        self.send(5, "tomorrow")
        next_job = self.client.post("/poll").json()
        self.assertEqual(next_job["chat_hint"], "Jane")
        self.assertEqual(next_job["feedback"], [[1, 3, "❤"]])

    def test_one_revision_and_no_unapproved_draft(self):
        self.model.side_effect = ['{"source":"cluster_projects"}', intent("jobs"), "{}", judge(),
                                  "Rejected draft", ruling(score=25), "Better answer", ruling(score=90)]
        previews = []
        status = activity.Status(1)

        def observe(*args):
            status.record(*args)
            previews.append(status.text())

        with patch.object(activity, "reporting", return_value=activity.capture(observe)):
            reply = self.ask(1, "Hey Luv, check my queue")
        self.assertIn("Luv is reviewing your request.", previews[0])
        self.assertIn("Austin is checking the cluster queue.", str(previews))
        self.assertIn("Austin is revising", str(previews))
        self.assertIn("Luv is checking Austin’s answer", previews[-1])
        self.assertNotIn("Rejected draft", str(previews))
        self.assertNotIn("private queue data", str(previews))
        self.assertEqual(reply, "Luv · Better answer")
        self.assertEqual(self.read.call_count, 1)
        self.assertIn("revise → approve", self.ask(2, "/trace"))
        self.assertIn("model 90/100", self.ask(3, "/scores"))
        self.model.side_effect = ['{"source":"cluster_projects"}', intent("jobs"), "{}", judge(),
                                  "Rejected draft", ruling(score=True)]
        self.assertNotIn("Rejected draft", self.ask(4, "Luv, check my queue"))
        self.assertIn("incomplete", self.ask(5, "/trace"))

    def test_management_and_nested_commands(self):
        self.model.side_effect = ['{"source":"health:Jane"}',
                                  '{"source":"memory:Jane"}', '{"source":"clarify"}', '{"source":"clarify"}']
        health = Mock(return_value="Jane ready")
        self.send(1, "Luv, how is Jane doing?")
        worker.process(self.client.post("/poll").json(), health=health)
        health.assert_called_once_with("/health", "Jane")
        self.assertIn("Jane · memory", self.ask(2, "What has Jane saved?"))
        with patch.object(worker.production, "execute_action", side_effect=AssertionError), \
             patch.object(worker.personal, "reset_books", side_effect=AssertionError):
            self.assertIn("Which records", self.ask(3, "Luv, build project demo"))
            self.assertIn("Which records", self.ask(4, "Luv, /lorry reset"))
            for uid, text in enumerate(("/luv /clear", "/luv /approve bad"), 5):
                self.send(uid, text)
                with closing(relay.db()) as db:
                    self.assertIn("malformed", db.execute("SELECT reply FROM jobs WHERE id=?", (uid,)).fetchone()[0])
        self.assertEqual(self.model.call_count, 4)
        self.model.side_effect = ['{"source":"time"}']
        with patch.object(worker, "read_tool", return_value="12:34") as tool:
            self.assertEqual(self.ask(7, "Luv, what time is it?"), "Luv · 12:34")
            tool.assert_called_once_with("get_current_time")
        self.read.assert_not_called()

    def test_targeted_team_retry_and_attribution(self):
        follow = dict(json.loads(ruling(*ROLES, result="investigate")), follow_up="Jane:timing")
        self.model.side_effect = [decision(), json.dumps(follow), decision(summary="Resolved."), ruling(*ROLES)]
        read = Mock(side_effect=result)
        reviews = {}
        self.assertEqual(worker.collaborate(ROLES, QUESTION, 1, read, reviews=reviews), "Resolved.")
        self.assertEqual(read.call_count, 3)
        read.assert_called_with("Jane", QUESTION, 1, focus="timing", scope=ROLES)
        book = worker.performance()
        book.save(1, reviews)
        book.sync([[1, 2, "👎"]])
        self.assertIn("owner 20/100", book.scores("Luv"))
        for role in ROLES:
            self.assertIn("owner unrated", book.scores(role))
        self.assertIn("Jane:timing", book.trace())
        # A management lookup plus one specialist is still a joint answer.
        book.save(2, {role: reviews[role] for role in ("Luv", "Lorry")}, route="divide")
        book.sync([[2, 3, "👍"]])
        self.assertIn("owner unrated", book.scores("Lorry"))

    def test_missing_reviewer_and_rejected_lease(self):
        with patch.object(agents, "RUN", self.root):
            self.assertEqual(agents.request_review({}, False), "")
        self.model.side_effect = scripted("jobs")
        with patch.object(worker, "relay", return_value={"accepted": False}):
            worker.process({"id": 1, "prompt": "Luv, check the queue", "lease": "expired"})
        self.assertFalse(worker.performance().path.exists())
