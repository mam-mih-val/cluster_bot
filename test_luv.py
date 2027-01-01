"""Exercise the owner-facing path through the actual queue, publication and feedback."""
import asyncio
from contextlib import closing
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
from test_delegation import finding, judge, lead, ruling, scripted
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

    def ask(self, uid, text):
        self.send(uid, text)
        job = self.client.post("/poll").json()
        self.assertEqual(job["id"], uid)
        worker.process(job)
        with closing(relay.db()) as db:
            return db.execute("SELECT reply FROM jobs WHERE id=?", (uid,)).fetchone()[0]

    def react(self, uid, mid, emoji, owner=7):
        reactions = [{"type": "emoji", "emoji": emoji}] if emoji else []
        relay.ingest(dict(update_id=uid, message_reaction=dict(chat=self.chat, user={"id": owner},
                     message_id=mid, new_reaction=reactions)), 7)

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
        goal = next(c.args[1] for c in reversed(calls) if c.kwargs["stage"] == "goal")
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

    def test_one_revision_and_no_unapproved_draft(self):
        self.model.side_effect = ['{"agent":"Austin"}', lead("jobs"), "{}", finding(), judge(),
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
        self.model.side_effect = ['{"agent":"Austin"}', lead("jobs"), "{}", finding(), judge(),
                                  "Rejected draft", ruling(score=True)]
        self.assertNotIn("Rejected draft", self.ask(4, "Luv, check my queue"))
        self.assertIn("incomplete", self.ask(5, "/trace"))

    def test_management_and_nested_commands(self):
        self.model.side_effect = ['{"agent":"health","target":"Jane"}',
                                  '{"agent":"memory","target":"Jane"}', '{"agent":"Austin"}']
        health = Mock(return_value="Jane ready")
        self.send(1, "Luv, how is Jane doing?")
        worker.process(self.client.post("/poll").json(), health=health)
        health.assert_called_once_with("/health", "Jane")
        self.assertIn("Jane · memory", self.ask(2, "What has Jane saved?"))
        with patch.object(worker.production, "execute_action", side_effect=AssertionError), \
             patch.object(worker.personal, "reset_books", side_effect=AssertionError):
            self.assertIn("No changes made", self.ask(3, "Luv, build project demo"))
            for uid, text in enumerate(("Luv, /lorry reset", "/luv /clear", "/luv /approve bad"), 4):
                self.assertIn("I coordinate", self.ask(uid, text))
        self.assertEqual(self.model.call_count, 3)
        self.model.side_effect = ['{"agent":"time"}']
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
        read.assert_called_with("Jane", QUESTION, 1, focus="timing")
        book = worker.performance()
        book.save(1, reviews)
        book.sync([[1, 2, "👎"]])
        self.assertIn("owner 20/100", book.scores("Luv"))
        for role in ROLES:
            self.assertIn("owner unrated", book.scores(role))
        self.assertIn("Jane:timing", book.trace())

    def test_missing_reviewer_and_rejected_lease(self):
        with patch.object(agents, "RUN", self.root):
            self.assertEqual(agents.request_review({}, False), "")
        self.model.side_effect = scripted("jobs")
        with patch.object(worker, "relay", return_value={"accepted": False}):
            worker.process({"id": 1, "prompt": "Luv, check the queue", "lease": "expired"})
        self.assertFalse(worker.performance().path.exists())
