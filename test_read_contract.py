"""Exercise the owner-facing route with synthetic records and adversarial model responses."""
from contextlib import ExitStack, closing
from datetime import datetime
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import intake
import lorry
import reasoning
import personal
import production
import routing
import secretary
import worker
from test_delegation import draft_plan, finance_read, intent, named_routes, lead, finding, judge, plan, reviewed, ruling


class ReadContract(unittest.TestCase):
    def setUp(self):
        self.route = self.enterContext(named_routes())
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
        for prompt, tool, args in [
                ("Lorry, how much did I spend at Shell in January 2022?", "spending", ['{"merchant":"Shell","month":"2022-01"}']),
                ("Lorry, how much has petrol been costing me?", "category_summary", ['{"category":"gas"}'])]:
            with self.subTest(prompt=prompt):
                scope = dict(filters=["merchant"], month_scope="date_range") if tool == "spending" else {}
                reply = self.request(prompt, intent(tool, **scope), *args, judge(), bad, bad, ruling())
                self.assertNotIn("999,999", reply)
                self.assertIn("answer", [c.kwargs["stage"] for c in self.model.call_args_list])
        with patch.object(secretary, "meetings", return_value=[]):
            self.route.return_value = "mail_calendar_tasks"
            answer = self.request("Jane, check my calendar for 2030-01-01", '{"access":"calendar","day":"2030-01-01"}',
                                  *reviewed("calendar", "No events on 2030-01-01.", '{"start":"2030-01-01"}'))
            self.assertEqual(self.model.call_args.kwargs["stage"], "final")
            self.assertNotIn("today", self.model.call_args_list[1].args[1]["sources"])
            self.assertIn("2030-01-01", answer)

    def test_only_approved_general_advice_reaches_the_owner(self):
        self.route.return_value = "cluster_projects"
        draft = "An array groups similar tasks into one Slurm job."
        for result in ("approve", "insufficient"):
            audit = json.dumps(dict(ruling=result, citations=[], score=95, reason="General knowledge."))
            reply = self.request("What is a Slurm array?", intent("chat"), draft, audit)
            self.assertEqual(draft in reply, result == "approve")
            self.assertEqual(self.model.call_args.args[1]["draft"], draft)
            self.assertEqual(self.model.call_args.args[1]["observations"], {})

    def test_no_unchecked_selector_or_prior_month_claims(self):
        for action in ("chat", "clarify_source"):
            fake = json.loads(intent(action))
            fake["summary"] = "You paid 999,999 RUB. Which month?"
            self.assertNotIn("999,999", self.request("Lorry, what did petrol cost me?", json.dumps(fake)))
        reply = self.request("Lorry, what did gas cost me in February 2022?",
                             intent("category_summary"), '{"category":"gas"}', judge(),
                             "Gas was 15 RUB in February 2022.", "", ruling())
        self.assertNotIn("15 RUB in February", reply)
        self.assertNotIn("Worker error", reply)
        self.assertIn("Which merchant", self.request("Lorry, how much did I spend there?",
                                                    intent("clarify_merchant")))

    def test_short_answer_requires_approval_of_the_exact_draft(self):
        prompt = "Lorry, how much did I spend at Shell in January 2022?"
        draft = "Shell purchases totaled 15.00 RUB."
        scope = dict(filters=["merchant"], month_scope="date_range")
        for verdict in (ruling(result="revise"), ruling("R2"), ""):
            self.assertNotIn(draft, self.request(prompt, intent("spending", **scope), '{"merchant":"Shell","month":"2022-01"}', judge(), draft, verdict, ""))
            audit = next(c for c in self.model.call_args_list if c.kwargs["stage"] == "final")
            self.assertEqual(audit.args[1]["draft"], draft)
        self.assertIn(draft, self.request(prompt, *finance_read("spending", draft, '{"merchant":"Shell","month":"2022-01"}', **scope)))
        self.assertNotIn("15.00 RUB", self.request(prompt, ""))

    def test_real_merchant_filters_and_grouping(self):
        prompt = "Lorry, how much did I spend at Shell each month?"
        args = dict(category="all", merchant="Shell", group_by="month")
        reply = self.request(prompt, intent("aggregate", filters=["merchant"]), json.dumps(args),
                             judge(), "Here are the recorded totals.", ruling())
        binding = self.model.call_args_list[1].args[2]
        self.assertIn("month", binding["properties"]["group_by"]["enum"])
        self.assertNotIn("enum", binding["properties"]["merchant"])
        self.assertIn("15.00 RUB", reply)
        self.assertIn("25.00 RUB", reply)
        self.assertNotIn("29.00 RUB", reply)
        self.assertEqual(self.model.call_args.kwargs["stage"], "final")
        for wrong in (dict(args, group_by="hour"), dict(args, merchant=["Shell"]), dict(category="all")):
            with self.subTest(wrong=wrong):
                blocked = self.request(prompt, intent("aggregate", filters=["merchant"]), json.dumps(wrong), json.dumps(wrong), intent("clarify"))
                self.assertNotIn("RUB", blocked)
                self.assertTrue(blocked.endswith("?"))

    def test_literal_series_contract_reaches_binding_once(self):
        prompt = "Lorry, how much did I spend on gas each month in 2022?"
        args = dict(group_by="month", category="gas", start="2022-01-01", end="2022-12-31")
        reply = self.request(prompt, intent("aggregate", month_scope="date_range", filters=["category"]), json.dumps(args),
                             judge(), "Here are the totals.", ruling())
        self.assertIn("29.00 RUB", reply)
        calls = [c for c in self.model.call_args_list if c.kwargs["stage"] == "bind"]
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0].args[1]["question"], prompt)
        self.assertNotIn("merchant", calls[0].args[2]["properties"])

    def test_merchant_word_cannot_redefine_the_category(self):
        text = 'What did I spend at "Gas Station" each month?'
        with ExitStack() as stack:
            turn = worker.prepare_turn("Lorry", worker.intake.Request(text), 1, {}, stack)
            args = dict(group_by="month", category="all", merchant="gas station")
            self.assertEqual(turn.bind_arguments(None, "aggregate", dict(arguments=args), separate=False), args)

    def test_each_merchant_requires_a_separate_read_and_citation(self):
        request = json.loads(lead("transactions", "transactions"))
        for step, merchant in zip(request["scope"]["steps"], ("Shell", "Aldi")):
            step["focus"] = merchant
        reply = self.request("Lorry, how much did I spend at Shell and at Aldi?", intent("divide"), json.dumps(request),
                             '{"merchant":"Shell"}', finding("R1"), intent("next"), '{"merchant":"Aldi"}',
                             finding("R2"), judge("R1", "R2"),
                             "Shell totaled 40 RUB. No Aldi matches.", ruling("R1", "R2"))
        self.assertIn("40 RUB", reply)
        calls = [c for c in self.model.call_args_list[1:] if c.kwargs["stage"] != "progress"]
        for index in (1, 2):
            binding, report = calls[2*index-1].args[1], calls[2*index].args[1]
            self.assertEqual(binding["task_id"], report["task_id"])
            self.assertEqual(report["task_id"], f"T{index}")
            self.assertFalse(binding["observations"])
            self.assertEqual(list(report["observations"]), [f"R{index}"])
        self.assertEqual(set(self.model.call_args.args[1]["required"]), {"R1", "R2"})

    def test_historical_investigation_has_the_same_inputs_for_synonyms(self):
        for name in ("gas", "petrol"):
            text = f"Why was {name} spending high in January 2022?"
            with ExitStack() as stack:
                turn = worker.prepare_turn("Lorry", worker.intake.Request(text), 1, {}, stack)
                self.assertFalse(turn.attempted)
                self.assertIn("2022-01", turn.tools["trace"][1](category="gas", month="2022-01"))
                self.assertIn("15.00", turn.tools["category_summary"][1](category="gas", month="2022-01")["category_detail"])

    def test_cause_and_status_have_distinct_paths(self):
        self.route.return_value = "cluster_projects"
        with closing(production.chain_db()) as db, db:
            db.execute("INSERT INTO chains VALUES('demo','older','{}','failed','seed · SSH timeout')")
        self.assertIn("No recorded FLO run matching demo/missing",
                      self.request("Austin, what is the demo/missing FLO status?",
                                   *reviewed("flo_status", "No recorded FLO run matching demo/missing", '{"project":"demo","run":"missing"}')))
        for text in ("How come FLO demo/older failed?", "What caused the failed FLO demo/older run?",
                     "How come FLO run older failed?", "What caused the failed FLO run older?"):
            with self.subTest(text=text):
                self.assertIsNone(routing.fast_read("Austin, " + text))
                reply = self.request("Austin, " + text, intent("divide"), plan("Explain", "flo_status"), '{"run":"older"}',
                                     finding(), judge(), "The seed step timed out.", ruling())
                self.assertIn("seed step", reply)
                self.assertEqual(self.model.call_args.kwargs["stage"], "final")

    def test_email_delivery_is_not_a_mailbox_read(self):
        self.route.return_value = "mail_calendar_tasks"
        with patch.object(secretary, "review") as review:
            for clause in ("and email me the list", "then email the result", "without opening my mailbox"):
                self.request("Jane, check my tasks " + clause, '{"access":"tasks"}', lead("mail_review"), "")
                self.assertNotIn("mail_review", self.model.call_args_list[1].args[1]["sources"])
            review.assert_not_called()

    def test_sender_filter_survives_routing(self):
        self.route.return_value = "mail_calendar_tasks"
        with patch.object(secretary, "recent", return_value=[]) as mail:
            for text in ("Read my emails from Sam", "Find messages sent by Sam"):
                grant = json.dumps(dict(access="mail", mail_request=text, sender="Sam"))
                self.request("Jane, " + text, grant, *reviewed("mail_review", "No matches."))
                mail.assert_called_with(secretary.INCOMING + ' from:"Sam"')
                mail.reset_mock()
                self.request("Jane, don't " + text, '{"access":"none"}')
                mail.assert_not_called()

    def test_mixed_sources_need_a_complete_plan_and_keep_separate_filters(self):
        self.route.return_value = "mail_calendar_tasks"
        grant = json.dumps(dict(access="calendar+mail", day="2030-01-01", mail_request="emails from Sam",sender="Sam"))
        requests = ("check my calendar for 2030-01-01 and check my emails from Sam",
                    "check my emails from Sam and my calendar for 2030-01-01")
        for text in requests:
            with self.subTest(text=text), ExitStack() as stack:
                self.model.return_value = grant
                turn = worker.prepare_turn("Jane", worker.intake.Request(text), 1, {}, stack)
                self.assertNotIn("today", turn.tools)
                self.assertFalse(turn.attempted)
                self.assertEqual(turn.parameters["calendar"]["start"]["enum"], ["2030-01-01"])
                self.assertEqual(turn.context["mail_filters"]["sender"], "Sam")
                with self.assertRaises(reasoning.InvalidDecision):
                    turn.check_scope(json.loads(plan("Only email", "mail_review"))["scope"], list(turn.tools), "finish")
                with self.assertRaises(reasoning.InvalidArguments):
                    turn.read("calendar", {"start": "2030-02-02"})
                self.assertFalse(turn.attempted)
        with patch.object(secretary, "recent", return_value=[]) as mail, \
                patch.object(secretary, "meetings", return_value=[]) as events:
            reply = self.request("Jane, " + requests[1], grant, plan("Check both", "mail_review", "calendar"),
                                 finding(), '{"start":"2030-01-01"}',
                                 finding("R2"), judge("R1", "R2"), "No matches.", ruling("R1", "R2"))
            self.assertIn("No matches.", reply)
            mail.assert_called_once_with(secretary.INCOMING + ' from:"Sam"')
            start = datetime.fromtimestamp(events.call_args.args[0], secretary.zone())
            self.assertEqual(start.date().isoformat(), "2030-01-01")
            self.assertEqual(self.model.call_args.kwargs["stage"], "final")

    def test_run_name_is_independent_of_word_order_and_modifiers(self):
        self.route.return_value = "cluster_projects"
        with closing(production.chain_db()) as db, db:
            db.execute("INSERT INTO chains VALUES('demo','run99','{}','complete','finished')")
            db.execute("INSERT INTO chains VALUES('demo','foreground','{}','failed','unrelated')")
        for text in ("is FLO run99 still running?", "is run99 running on FLO?"):
            self.request("Austin, " + text, *reviewed("flo_status", "The run finished.", '{"run":"run99"}'))
            self.assertIn("demo/run99", self.model.call_args.args[1]["observations"]["R1"])
        self.assertIn("?", self.request("Austin, is FLO run99 or run100 running?", intent("clarify_source")))

    def test_spending_period_survives_model_interpretation(self):
        args = dict(group_by="month",category="all",start="2022-01-01",end="2022-12-31")
        for question in ("May I see my spending by month in 2022?", "Monthly outgoings for 2022"):
            self.request(question, *finance_read("aggregate", "Recorded totals.", json.dumps(args), month_scope="date_range"))
            data = self.model.call_args_list[2].args[1]["observations"]["R1"]
            self.assertEqual(data["start"], args["start"])
            self.assertEqual(data["end"], args["end"])

    def test_calendar_condition_is_enforced_at_dispatch(self):
        from datetime import timedelta
        day = (datetime.now(secretary.zone()).date() + timedelta(days=1)).isoformat()
        prompt = "Jane, check my inbox only if my calendar is clear tomorrow."
        self.route.return_value = "mail_calendar_tasks"
        grant = json.dumps(dict(access="calendar+mail",mail_request="check my inbox",condition="mail_if_tomorrow_clear"))
        request = json.loads(lead("calendar", "mail_review"))
        request["scope"]["steps"][1].update(when="empty", after="T1")
        calendar = json.dumps(dict(start=day))
        for result, should_open in (([], True), ([("id", None, day, "Busy")], False), (OSError(), False)):
            order = []

            def check(*args):
                order.append("calendar")
                if isinstance(result, Exception):
                    raise result
                return result

            def mail(*args, **kwargs):
                order.append("mail")
                return "No messages"

            with self.subTest(result=result), patch.object(secretary, "meetings", side_effect=check), \
                    patch.object(secretary, "review", side_effect=mail):
                self.request(prompt, grant, json.dumps(request), calendar, finding(), finding("R2"),
                             judge("R1", "R2"), "No messages.", ruling("R1", "R2"))
                self.assertEqual(order, ["calendar", "mail"] if should_open else ["calendar"])
                if should_open:
                    self.assertEqual(self.model.call_args.kwargs["stage"], "final")

        with patch.object(secretary, "meetings") as events, patch.object(secretary, "review") as mail:
            for unsafe in [lead("mail_review"), lead("calendar", "mail_review"), lead("mail_review", "calendar")]:
                self.request(prompt, grant, unsafe, unsafe)
            self.request(prompt, grant, json.dumps(request), "{}", "{}")
            self.request("Jane, check my inbox only if my tasks are done", lead("mail_review"))
            self.request("Jane, check my emails with subject invoices", lead("mail_review"))
            events.assert_not_called()
            mail.assert_not_called()

    def test_mail_paraphrases_and_reminder_preview(self):
        from datetime import timedelta
        self.route.return_value = "mail_calendar_tasks"
        for prompt in ("check my emails sent by Sam", "has Sam emailed me?", "did Sam email me yesterday?"):
            with self.subTest(prompt=prompt), patch.object(secretary, "recent", return_value=[]) as search:
                grant = dict(access="mail",mail_request=prompt,sender="Sam")
                if prompt == "did Sam email me yesterday?":
                    grant["period"] = "yesterday"
                self.request("Jane, " + prompt, json.dumps(grant), *reviewed("mail_review", "No matches."))
                query = search.call_args.args[0]
                self.assertIn('from:"Sam"', query)
                self.assertEqual("after:" in query, "yesterday" in prompt)
        day = (datetime.now(secretary.zone()).date() + timedelta(days=1)).isoformat()
        args = dict(day=day, clock="09:00", title="call Sam")
        reply = self.request("Jane, remind me to call Sam tomorrow at 09:00", '{"access":"tasks"}', *draft_plan("propose_task"),
                             json.dumps(args))
        self.assertIn(f"/task {day} 09:00 call Sam", reply)
        with closing(personal.database()) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM tasks").fetchone()[0], 0)

    def test_equivalent_requests_keep_the_same_read_and_approval(self):
        with closing(personal.database()) as db, db:
            db.execute("""INSERT INTO entries(day,currency,account,description,cents,category)
                          VALUES('2022-02-20','RUB','card','Gas Station',-1123,'groceries')""")
        for text, category, merchant, total in [
                ("how much did I spend on gas each month?", "gas", "", "29.00 RUB"),
                ("how much did I spend on gas each month without transfers?", "gas", "", "29.00 RUB"),
                ('break down my spending at "Gas Station" by month', "all", "gas station", "11.23 RUB")]:
            fields = dict(group_by="month", category=category)
            if merchant:
                fields["merchant"] = merchant
            with self.subTest(text=text):
                selected = ["merchant"] if merchant else ["category"]
                reply = self.request("Lorry, " + text, *finance_read("aggregate", "Recorded totals.", json.dumps(fields),
                                                                    filters=selected))
                self.assertIn(total, reply)
                self.assertEqual(self.model.call_args.kwargs["stage"], "final")
                self.assertEqual(self.model.call_args.args[1]["draft"], reply.removeprefix("Luv · "))
