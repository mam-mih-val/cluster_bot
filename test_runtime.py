"""Full worker conversations on an isolated ledger with scripted model decisions."""
from contextlib import closing
from datetime import date, timedelta
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import capabilities
import conversation
import personal
import planning
import production
import reasoning
import secretary
import worker
from test_delegation import finding, lookup, plan as investigation_plan, ruling


def decision(tool, summary="", **fields):
    return json.dumps(dict(tool=tool, summary=summary, **fields))


class Runtime(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.multiple(worker, FILE=root / "history.json", HOST="", LIMIT=5))
        self.enterContext(patch.object(production, "DB", root / "projects.db"))
        self.enterContext(patch.object(personal, "DB", root / "ledger.db"))
        self.db = self.enterContext(closing(personal.database()))
        self.model = self.enterContext(patch.object(worker, "personal_model"))
        self.send = self.enterContext(patch.object(worker, "relay", return_value={"accepted": True}))
        self.enterContext(patch.object(secretary, "api", side_effect=AssertionError("No network")))
        self.month = date.today().isoformat()[:7]
        self.last = date.today().replace(day=1) - timedelta(days=1)
        self.uid = 0
        with self.db as db:
            db.execute("""INSERT INTO entries(day,currency,account,description,cents,category)
                          VALUES(?,'RUB','main','Oak',-3400000,'transfer')""", (self.last.isoformat(),))

    def request(self, text, *choices, **extra):
        self.uid += 1
        self.model.reset_mock()
        self.model.side_effect = choices
        self.send.reset_mock()
        worker.process(dict(prompt=text, id=self.uid, lease="test", **extra))
        self.send.assert_called_once()
        self.assertEqual(self.model.call_count, len(choices))
        return self.send.call_args.args[1]["reply"]

    def test_monthly_gas_transcript_reads_the_ledger_once_without_ollama(self):
        from monitor import diagnostics
        with self.db as db:
            db.execute("DELETE FROM entries")
            db.executemany("""INSERT INTO entries(day,currency,account,description,cents,category)
                              VALUES(?,?,?,'Private station',?,?)""", [
                ("2026-01-01", "RUB", "card", -51055, "gas"),
                ("2026-01-23", "RUB", "private", -9900, "gas"),
                ("2026-01-23", "USD", "second", -1010, "gas"),
                ("2026-01-24", "RUB", "main", 40000, "gas"),
                ("2026-01-28", "RUB", "main", -30000, "transfer"),
                ("2026-02-28", "RUB", "main", -12000, "groceries"),
                ("2026-04-01", "RUB", "main", -39010, "gas"),
                ("2025-01-01", "RUB", "old", -22000, "gas")])
        with diagnostics.trace("Lorry", 1):
            reply = self.request("Lorry, please check how much did I spend on gas each month?")
        record = diagnostics.snapshot()["last"]
        self.assertEqual([t[0] for t in record["checks"]], ["monthly_category"])
        self.assertFalse(record["issue"])
        self.assertEqual(record["calls"], 0)
        self.assertEqual(reply.splitlines()[1:-1], [
            "2026-04 · 390.10 RUB", "2026-02 · 0.00 RUB", "2026-01 · 609.55 RUB",
            "2026-01 · 10.10 USD", "2025-01 · 220.00 RUB"])
        self.assertNotIn("Private station", reply)
        self.assertIn("incomplete", reply)
        self.assertEqual(self.db.execute("SELECT count(*) FROM entries").fetchone()[0], 8)
        limited = self.request("Lorry, show my fuel spending by month in 2026 in RUB")
        self.assertIn("609.55 RUB", limited)
        self.assertNotIn("USD", limited)
        self.assertNotIn("2025", limited)
        self.assertIn("No imported entries", self.request("Lorry, how much did I spend on gas each month in EUR?"))

    def test_monthly_lookup_preserves_scope_and_supports_continuation(self):
        import lorry
        for text in ("Check how much I spent on public transport every month",
                     "How much did I spend each month on public transport?",
                     "Show my public transport expenses by month"):
            self.assertEqual(lorry.monthly_category_request(text), ("public transport", None, None, 1))
        for text in ("How much did I spend on gas each month at Shell?",
                     "How much did I spend on gas each month and on food?",
                     "What are my average monthly gas expenses?",
                     "How much did I spend on gas last month?",
                     "Set my gas budget to 2000 each month", "Don't show my gas spending by month",
                     "Check how much I spent on gas each month for account Main"):
            self.assertIsNone(lorry.monthly_category_request(text), text)
        with self.db as db:
            db.execute("DELETE FROM entries")
        self.assertIn("No statements", self.request("Lorry, show my gas spending by month"))
        with self.db as db:
            db.executemany("""INSERT INTO entries(day,currency,account,description,cents,category)
                              VALUES(?,'RUB','test','private',-123,'groceries')""",
                           [(f"2020-{i:02d}-02",) for i in range(1, 10)])
        with patch.object(lorry, "MONTHLY_PAGE_SIZE", 8):
            first = self.request("Lorry, show my groceries spending by month in 2020 in RUB")
            self.assertIn("2020-09 · 1.23 RUB", first)
            self.assertNotIn("2020-01 ·", first)
            follow = first.split("More months · ")[1]
            self.assertIn("in 2020 in RUB page 2", follow)
            second = self.request(follow)
            self.assertIn("2020-01 · 1.23 RUB", second)
            self.assertNotIn("2020-02 ·", second)
            self.assertNotIn("More months", second)

    def test_category_retry_reports_only_registered_field_names(self):
        import agents
        from monitor import diagnostics
        prompt = "Lorry, what costs did I have at the pump?"
        for args, label in [({"category": "gas", "month": "2026-01"}, "category_summary.month unexpected"),
                            ({"private user field": "private value"}, "category_summary unexpected"),
                            ({"category": "private value"}, "category_summary.category invalid"),
                            ({}, "category_summary.category missing")]:
            bad = lookup("category_summary", arguments=args)
            with diagnostics.trace("Lorry", 12):
                reply = self.request(prompt, bad, bad)
            self.assertIn("Which spending category", reply)
            self.assertNotIn("Local model invalid", reply)
            self.assertEqual(self.model.call_args.args[2]["properties"]["arguments"]["required"], ["category"])
            state = diagnostics.snapshot()
            self.assertFalse(state["last"].get("checks"))
            with patch.object(agents, "request", return_value=dict(state, storage="readable")):
                health = agents.detail("Lorry", False)
            self.assertIn(f"Argument check · {label} ×2", health)
            self.assertIn("arguments ×2", health)
            for value in ("gas", "2026-01", "private", "pump"):
                self.assertNotIn(value, health)

    def test_january_budget_and_housing_transcript_without_inference(self):
        with patch.object(planning, "date", wraps=date) as clock:
            clock.today.return_value = date(2027, 1, 1)
            self.request("/memory Lorry on")
            with self.db as db:
                db.executemany("INSERT INTO budgets VALUES(?, 'RUB', ?)",
                               [("2026-12", 7000000), ("2027-01", 9200000)])
            answer = self.request("Oi, Lorry, what’s the budget for January?")
            self.assertIn("2027-01", answer)
            self.assertIn("92,000.00", answer)
            self.assertNotIn("70,000", answer)
            preview = self.request("Okay, please plan 45000 as a housing for January")
            self.assertIn("No change made", preview)
            self.assertIn("Lorry, plan 45,000.00 RUB for housing 2027-01", preview)
            self.assertFalse(planning.saved(self.db, "RUB", "2027-01"))
            self.request(preview.splitlines()[-1])
            self.assertEqual(planning.saved(self.db, "RUB", "2027-01"), {"housing": 4500000})
            self.assertEqual(planning.saved(self.db, "RUB", "2027-02"), {})

    def test_draft_currency_reply_only_completes_a_preview(self):
        with self.db as db:
            db.execute("INSERT INTO budgets VALUES(?, 'USD', 50000)", (self.month,))
        prompt = "Okay, please plan 45000 as a housing for January"
        self.assertIn("Which currency", self.request(prompt))
        self.assertEqual(self.send.call_args.args[1]["follow"], "Lorry chat")
        answer = self.request("RUB", chat_hint="Lorry")
        self.assertIn("No change made", answer)
        self.assertIn("45,000.00 RUB", answer)
        self.assertFalse(self.db.execute("SELECT * FROM spending_plans").fetchall())

    def test_indirect_model_plan_read_gets_actual_requested_month(self):
        with self.db as db:
            db.execute("INSERT INTO budgets VALUES('2028-03', 'RUB', 5550000)")
        self.request("Lorry, how much did I earmark for the third month of 2028?",
                     lookup("plan", arguments=dict(month="2028-03", currency="RUB"), final_read=True),
                     "55,500 RUB.")
        report = next(iter(self.model.call_args.args[1]["observations"].values()))
        self.assertEqual(report["month"], "2028-03")
        self.assertIn("55,500.00", report["report"])

    def test_bad_plan_after_repair_requests_clarification_without_reading(self):
        bad = decision("jobs", scope={"intent": "lookup", "steps": [], "months": []})
        with patch.object(worker, "cluster_read") as read:
            answer = self.request("Austin, what is waiting to run?", bad, bad)
        self.assertIn("Which single lookup", answer)
        self.assertEqual(self.send.call_args.args[1]["follow"], "Austin chat")
        read.assert_not_called()

    def test_invalid_draft_gets_scoped_repair_and_private_diagnostics(self):
        import agents
        from monitor import diagnostics
        bad = decision("propose_target", arguments=dict(category="housing", amount=8900, day="2027-01-01"))
        with diagnostics.trace("Lorry", 12):
            answer = self.request("Lorry, put aside 8900 for my place", bad, bad)
        self.assertIn("No change made", answer)
        self.assertTrue(answer.endswith("?"))
        data, schema = self.model.call_args.args[1:3]
        self.assertNotIn("scope", schema["properties"])
        self.assertEqual(set(data["required_arguments"]), {"category", "amount"})
        with patch.object(agents, "request", return_value=dict(diagnostics.snapshot(), storage="readable")):
            health = agents.detail("Lorry", False)
        self.assertIn("arguments ×2", health)
        self.assertNotIn("8900", health)
        self.assertNotIn("housing", health)
        self.assertFalse(self.db.execute("SELECT * FROM spending_plans").fetchall())

    def test_declarations_and_hypotheticals(self):
        for statement in ("Rent costs me 34000 every month", "I pay 34000 in rent every month",
                          "Every month I pay 34000 for rent", "My rent is 34k a month"):
            reply = self.request("Lorry, " + statement, decision("record_rent"), decision("finish", "Check #1."))
            self.assertIn("34,000.00 RUB", reply)
            self.assertIn("transfer", self.model.call_args_list[0].args[1]["observations"]["check_rent"])
        for statement in ("Is my monthly rent 34000", "I may pay 34000 rent monthly", "I pay not 34000 for rent per month",
                          "My rent is 34000 or 35000 every month", "I pay 34000 for rent this month",
                          "My rent is 34000 RUB a month?", "My rent is -34000 per month"):
            self.assertIsNone(planning.rent_declaration(statement), statement)

    def test_inspect_before_proposal_and_no_implicit_success(self):
        prompt = "Lorry, every month I pay 34000 for rent"
        reply = self.request(prompt, decision("finish", "One matching transfer."))
        self.assertIn("No changes made", reply)
        self.assertFalse(planning.saved(self.db, "RUB", self.month))
        reply = self.request(prompt, decision("transactions", arguments={"include": "debits"}),
                             decision("record_rent"), decision("finish", "One matching transfer."))
        self.assertIn("Saved 34,000.00 RUB", reply)
        self.assertEqual(len(self.model.call_args_list[1].args[1]["observations"]), 2)

    def test_currency_continuation_and_receipt_replay(self):
        with self.db as db:
            db.execute("INSERT INTO budgets VALUES(?, 'USD', 50000)", (self.month,))
        self.assertIn("Which currency", self.request("Lorry, I pay 34000 each month for rent"))
        self.assertEqual(self.send.call_args.args[1]["follow"], "Lorry chat")
        state = conversation.load(worker.FILE.with_suffix(".state.db"), "Lorry")
        self.assertEqual(state["pending_rent"]["choices"], ["RUB", "USD"])
        self.assertFalse(worker.previous_read("Jane"))
        reply = self.request("RUB", decision("record_rent"), decision("finish", "One possible transfer."),
                             chat_hint="Lorry")
        self.assertIn("Saved 34,000.00 RUB", reply)
        self.assertFalse(planning.saved(self.db, "USD", self.month))
        self.assertNotIn("pending_rent", worker.previous_read("Lorry"))
        self.request("Lorry, show my plan", "Housing.")
        self.assertIn("34,000", str(self.model.call_args.args[1]["observations"]))
        self.request("Did I pay it last month?", '{"agent":"Lorry"}', lookup("rent_history"),
                     decision("finish", "One transfer, payee uncertain."))
        self.assertIn("transfer · Oak", self.model.call_args.args[1]["observations"]["rent_history"])
        # A delayed redelivery cannot overwrite a new plan or create another receipt.
        planning.handle(self.db, planning.Request("set", "RUB", "housing", 5000000))
        replay = planning.rent_check(self.db, planning.Request("set", "RUB", "housing", 3400000),
                                     save=True, job_id=2)
        self.assertIn("Saved 34,000.00 RUB", replay)
        self.assertEqual(planning.saved(self.db, "RUB", self.month), {"housing": 5000000})
        self.assertEqual(self.db.execute("SELECT count(*) FROM plan_receipts").fetchone()[0], 1)

    def test_no_pending_authority_without_relay_hint(self):
        with self.db as db:
            db.execute("INSERT INTO budgets VALUES(?, 'USD', 50000)", (self.month,))
        self.request("Lorry, my monthly rent is 34k")
        self.request("Lorry, RUB", lookup("clarify", "What should I check?"))
        self.assertNotIn("record_rent", self.model.call_args.args[1]["tools"])
        self.assertEqual(planning.saved(self.db, "RUB", self.month), {})

    def test_invented_change_rejected_and_proposals_never_execute(self):
        claim = lookup("chat", "I saved 55,000 RUB.")
        reply = self.request("Lorry, put aside 55000 RUB for me.", claim, claim)
        self.assertNotIn("saved", reply)
        reply = self.request("Lorry, could we reserve 55k RUB for housing?",
                             lookup("propose_target", arguments=dict(category="housing",
                                                                       amount=55000, currency="RUB")))
        self.assertIn("No change made", reply)
        self.assertEqual(planning.saved(self.db, "RUB", self.month), {})

    def test_conversational_draft_then_literal_confirmation(self):
        with patch.object(planning, "date", wraps=date) as clock:
            clock.today.return_value = date(2026, 12, 31)
            proposal = decision("propose_target", final_read=True, arguments=dict(
                amount=47000, category="housing", period="January"))
            reply = self.request("Okay, put aside 47000 for my place in January", '{"agent":"Lorry"}',
                                 lookup(**json.loads(proposal)))
            self.assertIn("2027-01 only", reply)
            self.assertIn("47,000.00 RUB", reply)
            self.assertEqual(self.model.call_args.args[1]["context"]["available_currencies"], ["RUB"])
            self.assertFalse(planning.saved(self.db, "RUB", "2027-01"))
            again = self.request("Lorry, please plan 47000 rub as a housing expence", proposal)
            self.assertEqual(again, reply)
            request = self.model.call_args.args[1]
            self.assertIn("January", str(request["context"]["recent_exchanges"]))
            self.assertEqual(set(request["tools"]), {"propose_target"})
            self.assertFalse(planning.saved(self.db, "RUB", "2027-01"))
            receipt = self.request(again.splitlines()[-1])
            self.assertIn("Saved 47,000.00 RUB", receipt)
            self.assertEqual(planning.saved(self.db, "RUB", "2027-01"), {"housing": 4700000})
            for month in ("2026-12", "2027-02"):
                self.assertEqual(planning.saved(self.db, "RUB", month), {})

    def test_invalid_arguments_get_a_focused_repair(self):
        args = dict(category="utilities", amount=675.50)
        reply = self.request("Lorry, reserve 675.50 for the bills next month",
                             decision("propose_target", arguments=dict(args, day="2027-01-01")),
                             decision("propose_target", arguments=dict(args, period="next month")))
        repair = self.model.call_args.args[1]
        self.assertIn("correction", repair)
        self.assertEqual(set(repair["tools"]), {"propose_target"})
        schema = self.model.call_args.args[2]["properties"]
        self.assertNotIn("day", schema["arguments"]["properties"])
        self.assertNotIn("chat", schema["tool"]["enum"])
        self.assertIn("675.50 RUB", reply)
        self.assertFalse(self.db.execute("SELECT * FROM spending_plans").fetchall())

    def test_draft_clarifies_missing_scope_currency_and_inconsistent_value(self):
        question = "Lorry, plan 72.35 towards my medicine"
        args = dict(category="health", amount=72.35)
        reply = self.request(question, decision("propose_target", arguments=args))
        self.assertIn("72.35 RUB", reply)
        self.assertIn("specific month?", reply)
        self.assertEqual(self.send.call_args.args[1]["follow"], "Lorry chat")
        mismatch = self.request(question, decision("propose_target", arguments=dict(args, amount=7235)))
        self.assertNotIn("Lorry, plan", mismatch)
        with self.db as db:
            db.execute("INSERT INTO budgets VALUES(?, 'USD', 50000)", (self.month,))
        reply = self.request(question, decision("propose_target", arguments=dict(args, period="monthly")))
        self.assertIn("Which currency", reply)
        self.assertFalse(self.db.execute("SELECT * FROM spending_plans").fetchall())

    def test_dated_lookup_keeps_exact_totals_and_separates_possible_transfers(self):
        day = self.last.isoformat()
        question = "Lorry, actually I paid 34000 on " + day
        choice = lookup("transactions", arguments=dict(start=day, end=day, category="housing", amount=34000))
        reply = self.request(question, choice, "")
        result = next(iter(self.model.call_args.args[1]["observations"].values()))
        self.assertEqual(result["matched"], 0)
        self.assertEqual(result["signed_total"], "0.00")
        self.assertIn("#1", reply)
        self.assertIn("transfer", reply)
        self.assertIn("cannot confirm", reply)
        self.assertNotIn("Oak", reply)
        self.assertNotIn("incomplete", reply)
        self.assertEqual(self.db.execute("SELECT category FROM entries").fetchone()[0], "transfer")
        self.assertFalse(self.db.execute("SELECT * FROM spending_plans").fetchall())

    def test_empty_search_without_an_amount_discloses_its_scope(self):
        day = self.last.isoformat()
        reply = self.request("Lorry, did anything post on " + day + "?",
                             lookup("transactions", arguments=dict(start=day, end=day)), "")
        self.assertIn("No imported records matched those filters", reply)
        self.assertIn("excluding transfers", reply)
        self.assertIn(day, reply)
        self.assertNotIn("0 matching records", reply)

    def test_payment_candidates_are_bounded_and_use_currency_units(self):
        day = self.last + timedelta(days=2)
        with self.db as db:
            db.executemany("""INSERT INTO entries(day,currency,account,description,cents,category)
                VALUES(?,?,'private','Private label',?,'other')""", [
                (day.isoformat(), "RUB", 7181), (day.isoformat(), "USD", -7181),
                ((day - timedelta(days=4)).isoformat(), "RUB", -7181),
                (self.last.isoformat(), "RUB", -7181)])
        args = dict(amount=71.81, day=day.isoformat(), currency="RUB")
        reply = self.request("Lorry, I paid 71.81 RUB that day", lookup("payment_matches", arguments=args), "")
        self.assertIn("71.81 RUB", reply)
        self.assertIn("within three days", reply)
        self.assertIn("#5", reply)
        for text in ("#2", "#3", "#4", "Private", "incomplete"):
            self.assertNotIn(text, reply)
        reply = self.request("Lorry, I paid 72 RUB that day", lookup(
            "payment_matches", arguments=dict(args, amount=72)), "")
        self.assertIn("no imported debit", reply)
        self.assertIn("including transfers", reply)
        self.assertIn("different date or account?", reply)
        self.assertNotIn("0 matching records", reply)
        for amount in (True, 0, -2, 1.001, float("nan"), float("inf"), "2"):
            with self.assertRaises(reasoning.InvalidDecision):
                reasoning.validate({"amount": amount}, {"amount": capabilities.AMOUNT})

    @patch.object(worker, "AGENT_SUPERVISION", False)
    def test_filtered_ledger_totals_across_pages(self):
        with self.db as db:
            db.executemany("""INSERT INTO entries(day,currency,account,description,cents,category)
                              VALUES('2020-01-10','RUB','test',?,-1000,'other')""",
                           [("Ёлка",)] * 11 + [("Different",)])
        args = dict(merchant="ёлка", start="2020-01-01", end="2020-01-31", currency="RUB")
        self.request("Lorry, what was my January 2020 RUB total at Ёлка?",
                     lookup("transactions", arguments=args), decision("transactions", arguments=dict(args, page=2)),
                     decision("finish", "110 RUB."))
        first, second = self.model.call_args.args[1]["observations"].values()
        self.assertEqual(first["signed_total"], "-110.00")
        self.assertEqual(first["next_page"], 2)
        self.assertEqual(len(second["rows"]), 1)
        self.assertIsNone(second["next_page"])
        self.assertEqual(capabilities.transactions(self.db, merchant="' OR 1=1 --")["matched"], 0)

    @patch.object(worker, "AGENT_SUPERVISION", False)
    def test_mail_and_calendar_require_both_and_preserve_event_order(self):
        events = [[("today-id", None, "2030-03-04", "Alpha", "2030-03-05")],
                  [("tomorrow-id", None, "2030-03-05", "Beta", "2030-03-06")]]
        with patch.object(secretary, "review", return_value="Sam wrote about Beta") as mail, \
                patch.object(secretary, "meetings", side_effect=events):
            self.request("Jane, compare emails from Sam with tomorrow's meetings",
                         decision("finish", "Only mail."), decision("today"), decision("tomorrow"),
                         decision("finish", "Beta then Alpha.", events=["E2", "E1"]))
            self.assertIn("Sam", mail.call_args.args[1])
            self.assertEqual(self.model.call_args_list[0].args[1]["outstanding"], ["calendar"])
            self.assertIn("correction", self.model.call_args_list[1].args[1])
            self.assertIn("2030-03-06", self.model.call_args.args[1]["observations"]["tomorrow"])
        with patch.object(secretary, "api", return_value={"organizer": {"displayName": "Sam"}}) as api:
            self.request("Jane, who organized the first one?")
            self.assertEqual(api.call_args.args[0], secretary.EVENTS + "/tomorrow-id")

    def test_constrained_read_includes_end_time_without_mail(self):
        events = [dict(id="private", start={"dateTime": "2030-03-04T09:00:00Z"},
                       end={"dateTime": "2030-03-04T11:00:00Z"}, summary="Review")]
        with patch.object(secretary, "pages", return_value=events), patch.dict("os.environ", PERSONAL_TZ="UTC"):
            self.request("Jane, check tomorrow's calendar without changing anything",
                         lookup("calendar", arguments=dict(start="2030-03-04")), decision("finish", "Review."))
        data = self.model.call_args.args[1]
        self.assertNotIn("mail_review", data["tools"])
        self.assertNotIn("private", str(data))
        self.assertIn("11:00", next(iter(data["observations"].values()))["rows"][0]["end"])

    @patch.object(worker, "AGENT_SUPERVISION", False)
    def test_queued_read_can_follow_an_array_job_on_second_page(self):
        rows = [f"{i}|PENDING|0|cpu|Priority" for i in range(1, 12)]
        with patch.object(worker, "cluster_read", side_effect=["\n".join(rows), "11_9|PENDING|0|cpu|Priority",
                                                               "11_9|RUNNING"]) as read:
            self.request("Austin, anything still waiting?", decision("jobs"), decision("jobs", arguments={"page": 2}),
                         decision("job", arguments={"job_id": "11_9"}), decision("finish", "11_9 started."))
            read.assert_called_with("job", "11_9")
            self.assertEqual(self.model.call_args_list[1].args[1]["observations"]["jobs"]["next_page"], 2)

    @patch.object(worker, "TEAM_PARALLEL", False)
    def test_joint_checks_are_read_only_and_only_deliver_once(self):
        review = json.dumps(dict(verdict="complete", coverage={"G1": ["R1"]}, reason="Checked."))
        self.request("Jane and Lorry, check my tasks and my spending", '{"agent":"team"}',
                     investigation_plan("Check tasks", "tasks"), decision("tasks"), decision("finish"),
                     finding(), review, "No tasks.", ruling(),
                     investigation_plan("Check spending", "spending_overview"), decision("spending_overview"),
                     decision("finish"), finding(), review, "One debit.", ruling(), json.dumps(dict(decision="combine", follow_up="none",
                         citations={"Jane": ["R1"], "Lorry": ["R1"]}, summary="Both checked.")), ruling("Jane", "Lorry"))
        roles = []
        for call in self.model.call_args_list[1:-2]:
            data = call.args[1]
            self.assertNotIn("propose_target", data.get("tools", {}))
            self.assertEqual(data["context"].get("recent_exchanges", []), [])
            if call.kwargs["stage"] == "verify":
                roles.append(data["specialist"])
                self.assertEqual(list(data["sources"].values()), ["tasks" if roles == ["Jane"] else "spending_overview"])
        self.assertEqual(roles, ["Jane", "Lorry"])
        self.assertEqual(self.model.call_args_list[-2].kwargs["stage"], "team")
        self.assertEqual(self.model.call_args.kwargs["stage"], "final")
        self.assertEqual(self.send.call_args.args[1]["reply"], "Both checked.")
        reports = self.model.call_args.args[1]["observations"]
        self.assertEqual(set(reports), {"Jane", "Lorry"})
        self.assertEqual(reports["Lorry"]["sources"]["R1"]["tool"], "spending_overview")
        self.assertEqual(reports["Jane"]["coverage"], {"G1": ["R1"]})
        self.assertEqual(reports["Jane"]["answer"], "No tasks.")
        self.assertNotIn("recent_exchanges", str(reports))
        self.assertFalse(worker.previous_read(None))
        with self.assertRaises(ValueError):
            worker.consult("Austin", "Jane and Lorry, check my tasks and spending", 2)

    def test_direct_answer_cannot_skip_checks_or_hide_failures(self):
        turn = reasoning.Turn("Check both", "")
        turn.bind_read("one", "First", lambda: "first")
        turn.register("two", "Second", lambda: "second")
        turn.requirements["both"] = {"two"}
        self.model.side_effect = [decision("two", final_read=True), "Checked both."]
        self.assertEqual(turn.run(self.model, think=True), ("Checked both.", "finish"))
        self.assertEqual([call.kwargs["stage"] for call in self.model.call_args_list], ["select", "answer"])
        self.assertEqual(set(self.model.call_args.args[1]["observations"]), {"one", "two"})

        turn = reasoning.Turn("Check one", "")
        turn.register("one", "First", lambda: {"error": "unavailable"})
        self.model.side_effect = [decision("one", final_read=True), decision("finish", "No data.")]
        self.assertIn("Could not verify", turn.run(self.model, think=True)[0])

    def test_model_plan_and_repair_are_bounded(self):
        turn = reasoning.Turn("Compare", "", {"a": ("A", lambda: 1), "b": ("B", lambda: 2)})
        self.model.side_effect = [decision("a", checks=["a", "b"], final_read=True), decision("finish", "Incomplete"),
                                  decision("b"), decision("finish", "Covered")]
        self.assertEqual(turn.run(self.model, think=False), ("Covered", "finish"))
        self.assertEqual(self.model.call_args_list[1].args[1]["outstanding"], ["b"])
        with patch.object(worker, "cluster_read") as read:
            self.request("Austin, inspect the delay", decision("job", arguments={"job_id": "4; command"}),
                         decision("jobs", arguments={"page": True}))
            read.assert_not_called()
