"""Exercise the owner-facing route with synthetic records and adversarial model responses."""
from contextlib import ExitStack, closing
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import personal
import production
import routing
import secretary
import worker
from test_delegation import lookup, finding, judge, plan, ruling


class ReadContract(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.multiple(worker, FILE=root / "history.json", AGENT_SUPERVISION=True,
                                         AGENT_DELEGATION=True, HOST="", LIMIT=0))
        self.enterContext(patch.object(production, "DB", root / "project.db"))
        self.enterContext(patch.object(personal, "DB", root / "ledger.db"))
        self.enterContext(patch.object(secretary, "api", side_effect=AssertionError("Unexpected Google call")))
        self.send = self.enterContext(patch.object(worker, "relay", return_value={"accepted": True}))
        self.model = self.enterContext(patch.object(worker, "personal_model"))
        with closing(personal.database()) as db, db:
            db.executemany("""INSERT INTO entries(day,currency,account,description,cents,category)
                              VALUES(?,'RUB','card',?,?,'gas')""",
                           [("2022-01-05", "Shell", -1500), ("2022-02-03", "Shell", -2500),
                            ("2022-02-05", "Other", -400)])
        self.uid = 0

    def request(self, prompt, *responses):
        self.uid += 1
        self.model.reset_mock()
        self.model.side_effect = responses
        self.send.reset_mock()
        worker.process(dict(prompt=prompt, id=self.uid, lease="test"))
        self.send.assert_called_once()
        return self.send.call_args.args[1]["reply"]

    def test_untrusted_drafts_and_empty_calendar(self):
        bad = "You spent 999,999 RUB."
        for prompt, responses in [
            ("Lorry, how much did I spend at Shell in January 2022?", [bad]),
            ("Lorry, how much has petrol been costing me?",
             [lookup("category_summary", final_read=True), '{"category":"gas"}', bad]),
        ]:
            with self.subTest(prompt=prompt):
                self.assertNotIn("999,999", self.request(prompt, *responses, ruling()))
        with patch.object(secretary, "meetings", return_value=[]):
            answer = self.request("Jane, check my calendar for 2030-01-01",
                                  lookup("calendar", final_read=True), '{"start":"2030-01-01"}',
                                  "You have an appointment at noon.", ruling())
            self.assertNotIn("noon", answer)
            self.assertIn("2030-01-01", answer)

    def test_short_answer_requires_approval_of_the_exact_draft(self):
        prompt = "Lorry, how much did I spend at Shell in January 2022?"
        draft = "Shell purchases totaled 15.00 RUB."
        for verdict in (ruling(result="revise"), ruling("R2"), ""):
            self.assertNotIn(draft, self.request(prompt, draft, verdict))
            self.assertEqual(self.model.call_args.args[1]["draft"], draft)
        self.assertIn(draft, self.request(prompt, draft, ruling()))
        self.assertIn("15.00 RUB", self.request(prompt, ""))

    def test_real_merchant_filters_and_grouping(self):
        prompt = "Lorry, how much did I spend at Shell each month?"
        args = dict(category="all", merchant="Shell", group_by="month")
        reply = self.request(prompt, lookup("aggregate"), json.dumps(args), '{"goals":["Monthly totals"]}',
                             finding(), judge(), "Here are the recorded totals.", ruling())
        binding = self.model.call_args_list[1].args[2]
        self.assertEqual(binding["properties"]["group_by"]["enum"], ["month"])
        self.assertEqual(binding["properties"]["merchant"]["enum"], ["shell"])
        self.assertIn("15.00 RUB", reply)
        self.assertIn("25.00 RUB", reply)
        self.assertNotIn("29.00 RUB", reply)
        self.assertEqual(self.model.call_args.kwargs["stage"], "final")
        for wrong in (dict(args, group_by="year"), dict(args, merchant="Shell each month"),
                      dict(category="all", group_by="month")):
            with self.subTest(wrong=wrong):
                blocked = self.request(prompt, lookup("aggregate"), json.dumps(wrong),
                                       lookup("aggregate", arguments=wrong))
                self.assertNotIn("RUB", blocked)
                self.assertTrue(blocked.endswith("?"))

    def test_each_merchant_requires_a_separate_read_and_citation(self):
        reply = self.request("Lorry, how much did I spend at Shell and at Aldi?",
                             plan("Check both stores", "transactions"),
                             '{"tool":"transactions","arguments":{"merchant":"Shell"},"final_read":true}',
                             '{"tool":"transactions","final_read":true}', '{"merchant":"Aldi"}',
                             finding("R1", "R2"), judge("R1", "R2"),
                             "Shell totaled 40 RUB. No Aldi matches.", ruling("R1", "R2"))
        self.assertIn("40 RUB", reply)
        self.assertNotIn("finish", self.model.call_args_list[2].args[2]["properties"]["tool"]["enum"])
        self.assertEqual(set(self.model.call_args.args[1]["required"]), {"R1", "R2"})

    def test_historical_investigation_has_the_same_inputs_for_synonyms(self):
        for name in ("gas", "petrol"):
            text = f"Why was {name} spending high in January 2022?"
            with ExitStack() as stack:
                turn = worker.prepare_turn("Lorry", text, text, 1, {}, stack, addressed=True)
                self.assertFalse(turn.initial)
                self.assertIn("2022-01", turn.read("trace", {"category": "gas"}))
                self.assertIn("15.00", turn.read("category_summary", {"category": "gas"})["category_detail"])

    def test_cause_and_status_have_distinct_paths(self):
        with closing(production.chain_db()) as db, db:
            db.execute("INSERT INTO chains VALUES('demo','older','{}','failed','seed · SSH timeout')")
        for text in ("How come FLO demo/older failed?", "What caused the failed FLO demo/older run?"):
            with self.subTest(text=text):
                self.assertIsNone(routing.fast_read("Austin, " + text))
                reply = self.request("Austin, " + text, plan("Explain", "flo_status"), '{"tool":"finish"}',
                                     finding(), judge(), "The seed step timed out.", ruling())
                self.assertIn("seed step", reply)
                self.assertEqual(self.model.call_args.kwargs["stage"], "final")

    def test_sender_filter_survives_routing(self):
        for verb in ("Check", "Look up", "Pull up", "Find"):
            with self.subTest(verb=verb), patch.object(secretary, "recent", return_value=[]) as search:
                finish = dict(json.loads(lookup("mail_review", "No matches.")), tool="finish")
                self.request(f"Jane, {verb} my emails from Sam.", json.dumps(finish), ruling())
                self.assertEqual(self.model.call_args.kwargs["stage"], "final")
                self.assertIn('from:"Sam"', search.call_args.args[0])
                self.assertFalse(routing.mail_allowed(f"Don't {verb.lower()} my emails from Sam."))
