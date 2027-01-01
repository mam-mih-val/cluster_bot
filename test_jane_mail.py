"""Test source authorization, mail grounding and retention with a scripted local model."""
from contextlib import ExitStack
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import evidence
import personal
import reasoning
import routing
import secretary
import worker
from test_delegation import named_routes, finding, judge, plan, ruling


QUESTION = "Investigate my email about the session."


class JaneMail(unittest.TestCase):
    def setUp(self):
        self.enterContext(named_routes("Jane"))
        root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch.object(personal, "DB", root / "personal.db"))
        self.enterContext(patch.multiple(worker, FILE=root / "history.json", AGENT_SUPERVISION=True,
                                         AGENT_DELEGATION=True, LIMIT=5))
        self.enterContext(patch.object(secretary, "api", side_effect=AssertionError("No Google access")))
        self.enterContext(patch.object(secretary, "recent", return_value=["private-id"]))
        self.msg = dict(subject="Update", text="The meeting was cancelled.", sender="Sam", unread=False,
                        received="Monday", thread="private-thread")
        self.read = self.enterContext(patch.object(secretary, "read_message", return_value=self.msg))
        self.send = self.enterContext(patch.object(worker, "relay", return_value={"accepted": True}))

    def turn(self, question=QUESTION, allowed=("mail",)):
        grant = "+".join(k for k in ("calendar","tasks","mail") if k in allowed)
        values = {"access": grant or "none"}
        if "mail" in allowed:
            values["mail_request"] = question
        with patch.object(worker, "personal_model", return_value=json.dumps(values)):
            return worker.prepare_turn("Jane", worker.intake.Request(question), 1, {}, self.enterContext(ExitStack()))

    def extraction(self, title="Meeting confirmed"):
        item = dict(title=title, quote=self.msg["text"], kind="meeting")
        return json.dumps(dict(results=[dict(index=0, items=[item])]))

    def test_general_gmail_and_composition_requests_have_no_capabilities(self):
        with patch.object(worker, "generate", return_value=("Chat", {"calls": []})), \
                patch.object(secretary, "handle", side_effect=AssertionError("No records")):
            for i, question in enumerate(("how does Gmail work?", "help me write an email to Sam.",
                                          "Как составить письмо?", "review my email draft", "my inbox?"), 1):
                with self.assertRaises(personal.InputError):
                    self.turn(question, ())
        self.read.assert_not_called()

    def test_explicit_grants_and_denials_before_any_preload(self):
        for text, allowed in [
            ("Check my tasks, not my calendar.", {"tasks"}),
            ("Don't open my inbox, just check my tasks.", {"tasks"}),
            ("Don't open my inbox, calendar or tasks.", set()),
            ("Проверь мой календарь, но не читай письма", {"calendar"}),
            ("Check my inbox without opening my calendar", {"mail"}),
            ("Check my email about tomorrow's meetings", {"mail"}),
            ("Check my calendar for emails", {"calendar"}),
            ("Don't open my inbox", set()),
            ("Не проверяй мои задачи", set()),
            ("Что в моей почте?", {"mail"}),
            ("Any new emails from Sam?", {"mail"}),
            ("Check how Gmail works", set()),
            ("Search my Gmail for Ravi", {"mail"}),
            ("Compare Sam's email with my calendar", {"mail", "calendar"}),
        ]:
            with self.subTest(text=text):
                if not allowed:
                    with self.assertRaises(personal.InputError):
                        self.turn(text, allowed)
                    continue
                turn = self.turn(text, allowed)
                self.assertEqual("mail_review" in turn.tools, "mail" in allowed)
                self.assertEqual("calendar" in turn.tools, "calendar" in allowed)
                self.assertEqual("tasks" in turn.tools, "tasks" in allowed)
                self.assertFalse(turn.attempted)
        self.read.assert_not_called()

    def test_contradictory_title_and_approving_reviewer_cannot_confirm_cancellation(self):
        turn = self.turn()
        answers = [plan("Identify meeting status", "mail_review"), self.extraction(),
                   finding(), judge(), "Meeting confirmed.", "Meeting confirmed.", ruling()]
        with patch.object(worker, "personal_model", side_effect=answers):
            text, status = worker.run_specialist(turn, think=False)
        value = turn.observations["mail_review"]
        self.assertIn("M1", value)
        self.assertIn(self.msg["text"], value)
        self.assertNotIn("Meeting confirmed", value)
        self.assertNotIn("Meeting confirmed", reasoning.report(value))
        self.assertNotIn("Meeting confirmed", text)
        self.assertEqual(status, "partial")
        self.assertFalse(evidence.report(turn, status, text)["verified"])
        self.assertTrue(evidence.claim_gap("Встреча подтверждена.", {"mail_review": value}))
        self.assertFalse(evidence.claim_gap("The meeting was cancelled, not confirmed.", {"mail_review": value}))

    def test_filtered_excerpts_reach_verifier_but_not_local_history(self):
        self.msg["text"] += " Code 415993. See https://private.example and sam@example.test."
        answers = [json.dumps(dict(access="mail",mail_request=QUESTION)), plan("Check session", "mail_review"), self.extraction(),
                   finding(), judge(), "Sam's session was cancelled.", ruling()]
        with patch.object(worker, "personal_model", side_effect=answers) as model:
            worker.process(dict(id=5, prompt="Jane, " + QUESTION, lease="fixture"))
        self.assertIn("Sam's session was cancelled.", self.send.call_args.args[1]["reply"])
        final = model.call_args
        self.assertEqual(final.kwargs["stage"], "final")
        facts = json.dumps(final.args[1]["observations"])
        self.assertIn("The meeting was cancelled.", facts)
        for token in ("Meeting confirmed", "private-id", "private-thread", "415993", "private.example", "sam@"):
            self.assertNotIn(token, facts)
        self.assertFalse(worker.saved_investigation("Jane"))
        self.assertFalse(worker.FILE.exists())
        self.assertNotIn("cancelled", str(worker.previous_read("Jane")))
