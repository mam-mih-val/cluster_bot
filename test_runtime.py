"""Full worker conversations on an isolated ledger with scripted model decisions."""
from contextlib import closing
from datetime import date, timedelta
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

import capabilities
import conversation
import personal
import planning
import production
import reasoning
import secretary
import worker
from test_delegation import (draft_plan, finance_read, intent, named_routes, lead, reviewed,
                             finding, judge, lookup, ruling)


def decision(tool, summary="", **fields):
    return json.dumps(dict(tool=tool, summary=summary, **fields))


class Runtime(unittest.TestCase):
    def setUp(self):
        self.route = self.enterContext(named_routes("Lorry"))
        self.route.return_value = "financial_records"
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

    def test_spending_series_is_bound_checked_and_approved(self):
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
            reply = self.request("Lorry, please check how much did I spend on gas each month?",
                                 intent("aggregate", filters=["category"]), '{"group_by":"month","category":"gas"}',
                                 judge(),
                                 "Fuel costs varied.", ruling())
        record = diagnostics.snapshot()["last"]
        self.assertEqual([t[0] for t in record["checks"]], ["aggregate"])
        self.assertFalse(record["issue"])
        calls = self.model.call_args_list
        self.assertEqual([c.kwargs["stage"] for c in calls],
                         ["intent", "bind", "verify", "answer", "final"])
        self.assertNotIn("arguments", calls[0].args[2]["properties"])
        self.assertNotIn("tools", calls[1].args[1])
        self.assertEqual(calls[1].args[2]["required"], ["group_by", "category"])
        self.assertNotIn("amount", calls[1].args[2]["properties"])
        self.assertEqual(reply, "Luv · " + calls[-1].args[1]["draft"])
        self.assertEqual(reply.splitlines()[2:-1], [
            "2026-04 · 390.10 RUB", "2026-02 · 0.00 RUB", "2026-01 · 609.55 RUB",
            "2026-01 · 10.10 USD", "2025-01 · 220.00 RUB"])
        self.assertNotIn("Private station", str(calls))
        self.assertIn("incomplete", reply)
        self.assertEqual(self.db.execute("SELECT count(*) FROM entries").fetchone()[0], 8)

    def test_aggregate_filters_paging_and_changes(self):
        import evidence
        with self.db as db:
            db.execute("DELETE FROM entries")
            db.executemany("""INSERT INTO entries(day,currency,account,description,cents,category)
                              VALUES(?,?,?,?,?,'groceries')""", [
                ("2025-12-31", "RUB", "main", "Market", -230),
                ("2026-01-01", "RUB", "main", "Market", -123),
                ("2026-01-08", "RUB", "main", "Market", -350),
                ("2026-01-08", "RUB", "main", "Bakery", -999),
                ("2026-01-08", "RUB", "other", "Market", -999),
                ("2026-01-08", "USD", "main", "Market", -999)])
        args = dict(category="groceries", currency="RUB", account="main", merchant="market")
        for group, operation, expected in [
                ("week", "sum", [("2026-01-05", "3.50"), ("2025-12-29", "3.53")]),
                ("month", "peak", [("2026-01", "4.73")]),
                ("year", "change", [("2026", "4.73"), ("2025", "2.30")])]:
            filters = dict(args, group_by=group, operation=operation)
            with patch.object(capabilities, "SERIES_SIZE", 1):
                pages = [capabilities.aggregate(self.db, page=i+1, **filters) for i in range(len(expected))]
            self.assertEqual([(r["period"], r["amount"]) for p in pages for r in p["rows"]], expected)
            self.assertTrue(all(evidence.validate_report(p, filters) for p in pages))
            self.assertIsNone(pages[-1]["next_page"])
        self.assertEqual(pages[0]["rows"][0]["change"], "2.43")
        self.assertEqual(pages[0]["next_page"], 2)
        self.assertTrue(evidence.claim_gap("2025 · 4.73 RUB", {"R1": pages[0], "R2": pages[1]}))
        self.assertTrue(evidence.claim_gap("2026 · 4.73 USD", {"R1": pages[0], "R2": pages[1]}))
        pages[0]["rows"][0]["change"] = "2.44"
        self.assertFalse(evidence.validate_report(pages[0], filters))
        empty = capabilities.aggregate(self.db, **args, group_by="month", end="2024-01-01")
        self.assertEqual(empty["rows"], [])

    def test_category_retry_reports_only_registered_field_names(self):
        import agents
        from monitor import diagnostics
        prompt = "Lorry, what costs did I have at the pump?"
        for args, label in [({"category": "gas", "day": "2026-01"}, "category_summary.day unexpected"),
                            ({"private user field": "private value"}, "category_summary unexpected"),
                            ({"category": "private value"}, "category_summary.category invalid"),
                            ({}, "category_summary.category missing")]:
            bad = json.dumps(args)
            with diagnostics.trace("Lorry", 12):
                reply = self.request(prompt, intent("category_summary"), json.dumps(args), bad)
            self.assertIn("Which spending category", reply)
            self.assertNotIn("Local model invalid", reply)
            self.assertEqual(self.model.call_args_list[-2].args[2]["required"], ["category"])
            state = diagnostics.snapshot()
            self.assertFalse(state["last"].get("checks"))
            with patch.object(agents, "request", return_value=dict(state, storage="readable")):
                health = agents.detail("Lorry", False)
            self.assertIn(f"Argument check · {label} ×2", health)
            self.assertIn("arguments ×2", health)
            for value in ("gas", "2026-01", "private", "pump"):
                self.assertNotIn(value, health)

    def test_budget_read_binds_currency_and_history_without_forecast_or_commands(self):
        with self.db as db:
            db.execute("INSERT INTO budgets VALUES(?, 'USD', 50000)", (self.month,))
            db.execute("""INSERT INTO entries(day,currency,account,description,cents,category)
                          VALUES(?, 'USD', 'card', 'Fuel', -1234, 'gas')""", (self.last.isoformat(),))
        with (patch.object(worker.lorry, "monthly", side_effect=AssertionError("Unrequested forecast")),
              patch.object(personal, "accountant", side_effect=AssertionError("Command dispatch"))):
            reply = self.request("Lorry, check my USD budget with one month of history.",
                                 *finance_read("budget", "Checked the budget.", '{"currency":"USD","months":1}',
                                               filters=["currency", "months"]))
        self.assertIn("Checked the budget", reply)
        report = self.model.call_args.args[1]["observations"]["R1"]
        self.assertIn("USD", report)
        self.assertIn("1 recorded", report)
        self.assertIn("12.34", report)
        self.assertNotIn("RUB", report)
        self.assertEqual(self.model.call_args_list[1].args[1]["assignment"], "budget")

    def test_january_budget_and_housing_confirmation(self):
        with patch.object(planning, "date", wraps=date) as clock:
            clock.today.return_value = date(2027, 1, 1)
            self.request("/memory Lorry on")
            with self.db as db:
                db.executemany("INSERT INTO budgets VALUES(?, 'RUB', ?)",
                               [("2026-12", 7000000), ("2027-01", 9200000)])
            answer = self.request("Oi, Lorry, what’s the budget for January?", *finance_read("plan", "2027-01 · 92,000.00 RUB", '{"month":"2027-01"}'))
            for text in (answer, self.model.call_args.args[1]["observations"]["R1"]["report"]):
                self.assertIn("2027-01", text)
                self.assertIn("92,000.00", text)
                self.assertNotIn("70,000", text)
            preview = self.request("Okay, please plan 45000 as a housing for January", *draft_plan("propose_target"),
                                   '{"amount":45000,"category":"housing","period":"January"}')
            self.assertIn("No change made", preview)
            self.assertIn("/plan 45000.00 RUB housing 2027-01", preview)
            self.assertFalse(planning.saved(self.db, "RUB", "2027-01"))
            self.request(preview.splitlines()[-1])
            self.assertEqual(planning.saved(self.db, "RUB", "2027-01"), {"housing": 4500000})
            self.assertEqual(planning.saved(self.db, "RUB", "2027-02"), {})

    def test_draft_currency_reply_only_completes_a_preview(self):
        with self.db as db:
            db.execute("INSERT INTO budgets VALUES(?, 'USD', 50000)", (self.month,))
        prompt = "Okay, please plan 45000 as a housing for January"
        self.assertIn("Which currency", self.request(prompt, *draft_plan("propose_target"),
                                             '{"amount":45000,"category":"housing","period":"January"}'))
        self.assertEqual(self.send.call_args.args[1]["follow"], "Lorry chat")
        answer = self.request("RUB", *draft_plan("propose_target"),
                              '{"amount":45000,"category":"housing","currency":"RUB","period":"January"}', chat_hint="Lorry")
        self.assertIn("No change made", answer)
        self.assertIn("45,000.00 RUB", answer)
        self.assertFalse(self.db.execute("SELECT * FROM spending_plans").fetchall())

    def test_indirect_model_plan_read_gets_actual_requested_month(self):
        with self.db as db:
            db.execute("INSERT INTO budgets VALUES('2028-03', 'RUB', 5550000)")
        self.request("Lorry, how much did I earmark for the third month of 2028?",
                     intent("plan"), '{"month":"2028-03","currency":"RUB"}',
                     judge(), "55,500 RUB.", ruling())
        report = next(iter(self.model.call_args.args[1]["observations"].values()))
        self.assertEqual(report["month"], "2028-03")
        self.assertIn("55,500.00", report["report"])

    def test_bad_plan_after_repair_fails_closed_without_reading(self):
        self.route.return_value = "cluster_projects"
        bad = lead()
        with patch.object(worker, "cluster_read") as read:
            answer = self.request("Austin, what is waiting to run?", intent("divide"), bad, bad)
        self.assertIn("No records were read", answer)
        read.assert_not_called()

    def test_finance_drafts_cannot_be_selected_by_a_read_plan(self):
        import agents
        from monitor import diagnostics
        question = "How are my finances?"
        forged = lead(intent="propose_target")
        with diagnostics.trace("Lorry", 15):
            reply = self.request(question, intent("divide"), forged, forged)
        self.assertIn("No records were read", reply)
        calls = self.model.call_args_list
        self.assertEqual([c.kwargs["stage"] for c in calls], ["intent", "goal", "goal"])
        self.assertFalse(calls[-1].kwargs["think"])
        for call in calls:
            self.assertNotIn("propose_target", str(call))
        state = diagnostics.snapshot()
        self.assertFalse(state["last"].get("checks"))
        with patch.object(agents, "request", return_value=dict(state, storage="readable")):
            health = agents.detail("Lorry", False)
        self.assertIn("Plan check · intent ×2", health)
        self.assertNotIn(question, health)
        reply = self.request(question, intent("draft"), intent("clarify_source"))
        self.assertNotIn("No change made", reply)
        self.assertEqual(self.model.call_args.kwargs["stage"], "access")
        self.assertIn("Nothing was checked", self.request(question, intent("propose_target")))

    def test_invalid_draft_gets_scoped_repair_and_private_diagnostics(self):
        import agents
        from monitor import diagnostics
        bad = decision("propose_target", arguments=dict(category="housing", amount=8900, day="2027-01-01"))
        with diagnostics.trace("Lorry", 12):
            answer = self.request("Lorry, put aside 8900 for my place", *draft_plan("propose_target"),
                                  *([json.dumps(json.loads(bad)["arguments"])] * 2))
        self.assertIn("No change made", answer)
        self.assertTrue(answer.endswith("?"))
        data, schema = self.model.call_args.args[1:3]
        self.assertNotIn("scope", schema["properties"])
        self.assertEqual(set(schema["required"]), {"category", "amount"})
        with patch.object(agents, "request", return_value=dict(diagnostics.snapshot(), storage="readable")):
            health = agents.detail("Lorry", False)
        self.assertIn("arguments ×2", health)
        self.assertNotIn("8900", health)
        self.assertNotIn("housing", health)
        self.assertFalse(self.db.execute("SELECT * FROM spending_plans").fetchall())

    def test_declarations_and_hypotheticals(self):
        for statement in ("I pay 34000 each month for rent", "what if my rent were 34k?", "RUB"):
            for extra in ({}, {"chat_hint":"Lorry"}):
                reply = self.request(statement, decision("record_rent"), **extra)
                self.assertNotIn("Saved", reply)
                self.assertFalse(planning.saved(self.db,"RUB",self.month))

    def test_inspect_before_proposal_and_no_implicit_success(self):
        for text in ("Record this payment", "Make my plan permanent"):
            reply = self.request(text, *draft_plan("propose_target"),
                                 '{"amount":34000,"category":"housing","currency":"RUB","period":"monthly"}')
            self.assertIn("No change made", reply)
            self.assertFalse(planning.saved(self.db,"RUB",self.month))

    def test_invented_change_rejected_and_proposals_never_execute(self):
        claim = lookup("chat", "I saved 55,000 RUB.")
        reply = self.request("Lorry, put aside 55000 RUB for me.", claim)
        self.assertNotIn("saved", reply)
        reply = self.request("Lorry, could we reserve 55k RUB for housing?",
                             *draft_plan("propose_target"), json.dumps(dict(category="housing", amount=55000, currency="RUB")))
        self.assertIn("No change made", reply)
        self.assertEqual(planning.saved(self.db, "RUB", self.month), {})

    def test_conversational_draft_then_literal_confirmation(self):
        with patch.object(planning, "date", wraps=date) as clock:
            clock.today.return_value = date(2026, 12, 31)
            proposal = decision("propose_target", final_read=True, arguments=dict(
                amount=47000, category="housing", period="January"))
            reply = self.request("Okay, put aside 47000 for my place in January",
                                 *draft_plan("propose_target"), json.dumps(json.loads(proposal)["arguments"]))
            self.assertIn("2027-01 only", reply)
            self.assertIn("47,000.00 RUB", reply)
            self.assertEqual(self.model.call_args.args[1]["context"]["available_currencies"], ["RUB"])
            self.assertFalse(planning.saved(self.db, "RUB", "2027-01"))
            again = self.request("Lorry, please plan 47000 rub as a housing expence", *draft_plan("propose_target"), json.dumps(json.loads(proposal)["arguments"]))
            self.assertEqual(again, reply)
            first, confirmation = self.model.call_args_list[:2]
            self.assertNotIn("proposals", first.args[1])
            self.assertIn("January", str(first.args[1]["context"]["recent_exchanges"]))
            request = confirmation.args[1]
            self.assertNotIn("recent_exchanges", request["context"])
            self.assertEqual(set(request["proposals"]), {"propose_target", "chart", "propose_category"})
            self.assertFalse(planning.saved(self.db, "RUB", "2027-01"))
            receipt = self.request(again.splitlines()[-1])
            self.assertIn("Saved 47,000.00 RUB", receipt)
            self.assertEqual(planning.saved(self.db, "RUB", "2027-01"), {"housing": 4700000})
            for month in ("2026-12", "2027-02"):
                self.assertEqual(planning.saved(self.db, "RUB", month), {})

    def test_invalid_arguments_get_a_focused_repair(self):
        args = dict(category="utilities", amount=675.50)
        reply = self.request("Lorry, reserve 675.50 for the bills next month",
                             *draft_plan("propose_target"), json.dumps(dict(args, day="2027-01-01")),
                             json.dumps(dict(args, period="next month")))
        repair = self.model.call_args.args[1]
        self.assertIn("correction", repair)
        self.assertEqual(repair["assignment"], "propose_target")
        schema = self.model.call_args.args[2]["properties"]
        self.assertNotIn("day", schema)
        self.assertNotIn("tool", schema)
        self.assertIn("675.50 RUB", reply)
        self.assertFalse(self.db.execute("SELECT * FROM spending_plans").fetchall())

    def test_draft_clarifies_missing_scope_currency_and_inconsistent_value(self):
        question = "Lorry, plan 72.35 towards my medicine"
        args = dict(category="health", amount=72.35)
        reply = self.request(question, *draft_plan("propose_target"), json.dumps(args))
        self.assertIn("72.35 RUB", reply)
        self.assertIn("specific month?", reply)
        self.assertEqual(self.send.call_args.args[1]["follow"], "Lorry chat")
        mismatch = self.request(question, *draft_plan("propose_target"), json.dumps(dict(args, amount=7235)))
        self.assertNotIn("Lorry, plan", mismatch)
        with self.db as db:
            db.execute("INSERT INTO budgets VALUES(?, 'USD', 50000)", (self.month,))
        reply = self.request(question, *draft_plan("propose_target"), json.dumps(dict(args, period="monthly")))
        self.assertIn("Which currency", reply)
        self.assertFalse(self.db.execute("SELECT * FROM spending_plans").fetchall())

    def test_dated_lookup_keeps_exact_totals_and_separates_possible_transfers(self):
        day = self.last.isoformat()
        question = "Lorry, actually I paid 34000 on " + day
        choice = json.dumps(dict(start=day, end=day, category="housing", amount=34000))
        reply = self.request(question, *finance_read("transactions", "A transfer #1 cannot confirm payment.", choice))
        result = next(iter(self.model.call_args.args[1]["observations"].values()))
        self.assertEqual(result["matched"], 0)
        self.assertEqual(result["signed_total"], "0.00")
        self.assertIn("#1", capabilities.transaction_summary(result))
        self.assertIn("transfer", capabilities.transaction_summary(result))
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
                             *finance_read("transactions", f"No imported records matched those filters on {day}, excluding transfers.", json.dumps(dict(start=day, end=day))))
        self.assertIn("No imported records matched those filters",
                      capabilities.transaction_summary(self.model.call_args.args[1]["observations"]["R1"]))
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
        reply = self.request("Lorry, I paid 71.81 RUB that day", *finance_read("payment_matches", "71.81 RUB within three days, #5.", json.dumps(args)))
        summary = capabilities.matches_summary(self.model.call_args.args[1]["observations"]["R1"])
        self.assertIn("71.81 RUB", summary)
        self.assertIn("#5", summary)
        self.assertIn("71.81 RUB", reply)
        self.assertIn("within three days", reply)
        self.assertIn("#5", reply)
        for text in ("#2", "#3", "#4", "Private", "incomplete"):
            self.assertNotIn(text, reply)
        reply = self.request("Lorry, I paid 72 RUB that day", *finance_read(
            "payment_matches", "Found no imported debit including transfers. A different date or account?",
            json.dumps(dict(args, amount=72))))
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
                     lookup("transactions"), json.dumps(args), decision("transactions"), json.dumps(dict(args, page=2)),
                     decision("finish", "110 RUB."))
        first, second = self.model.call_args.args[1]["observations"].values()
        self.assertEqual(first["signed_total"], "-110.00")
        self.assertEqual(first["next_page"], 2)
        self.assertEqual(len(second["rows"]), 1)
        self.assertIsNone(second["next_page"])
        self.assertEqual(capabilities.transactions(self.db, merchant="' OR 1=1 --")["matched"], 0)

    def test_mail_and_calendar_require_both_and_preserve_event_order(self):
        self.route.return_value = "mail_calendar_tasks"
        self.enterContext(patch.object(worker.intake, "jane_scope", side_effect=[
            worker.routing.JaneRequest({"calendar","mail"}, worker.routing.MailSearch(sender="Sam")),
            worker.routing.JaneRequest({"calendar"})]))
        events = [[("today-id", None, "2030-03-04", "Alpha", "2030-03-05")],
                  [("tomorrow-id", None, "2030-03-05", "Beta", "2030-03-06")]]
        with patch.object(secretary, "review", return_value="Sam wrote about Beta") as mail, \
                patch.object(secretary, "meetings", side_effect=events):
            self.request("Jane, compare emails from Sam with meetings today and tomorrow",
                         lead("mail_review"), lead("mail_review", "today", "tomorrow"),
                         finding(), finding("R2"), finding("R3"), judge("R1", "R2", "R3"),
                         "Beta then Alpha.", ruling("R1", "R2", "R3"))
            self.assertIn("Sam", mail.call_args.args[1])
            self.assertEqual(set(self.model.call_args_list[0].args[1]["outstanding"]), {"calendar", "mail"})
            self.assertIn("correction", self.model.call_args_list[1].args[1])
            self.assertIn("2030-03-06", self.model.call_args.args[1]["observations"]["R3"])
        with patch.object(secretary, "api", return_value={"organizer": {"displayName": "Sam"}}) as api:
            self.request("Jane, who organized the first one?", *reviewed("organizer", "Sam organized it.", '{"position":1}'))
            self.assertEqual(api.call_args.args[0], secretary.EVENTS + "/tomorrow-id")

    def test_constrained_read_includes_end_time_without_mail(self):
        self.route.return_value = "mail_calendar_tasks"
        self.enterContext(patch.object(worker.intake, "jane_scope", return_value=worker.routing.JaneRequest({"calendar"})))
        events = [dict(id="private", start={"dateTime": "2030-03-04T09:00:00Z"},
                       end={"dateTime": "2030-03-04T11:00:00Z"}, summary="Review")]
        with patch.object(secretary, "pages", return_value=events), patch.dict("os.environ", PERSONAL_TZ="UTC"):
            self.request("Jane, check tomorrow's calendar without changing anything",
                         *reviewed("calendar", "Review.", '{"start":"2030-03-04"}'))
        data = self.model.call_args_list[-2].args[1]
        self.assertNotIn("mail_review", self.model.call_args_list[0].args[1]["sources"])
        self.assertNotIn("private", str(data))
        self.assertIn("11:00", next(iter(data["observations"].values()))["rows"][0]["end"])

    @patch.object(worker, "AGENT_SUPERVISION", False)
    def test_queued_read_can_follow_an_array_job_on_second_page(self):
        self.route.return_value = "cluster_projects"
        rows = [f"{i}|PENDING|0|cpu|Priority" for i in range(1, 11)] + ["11_9|PENDING|0|cpu|Priority"]
        with patch.object(worker, "cluster_read", side_effect=["\n".join(rows), "11_9|PENDING|0|cpu|Priority",
                                                               "11_9|RUNNING"]) as read:
            self.request("Austin, anything still waiting?", decision("jobs"), "{}", decision("jobs"), '{"page":2}',
                         decision("job"), '{"job_id":"11_9"}', decision("finish", "11_9 started."))
            read.assert_called_with("job", "11_9")
            self.assertEqual(self.model.call_args_list[2].args[1]["observations"]["jobs"]["next_page"], 2)

    @patch.object(worker, "TEAM_PARALLEL", False)
    def test_joint_checks_are_read_only_and_only_deliver_once(self):
        review = json.dumps(dict(verdict="complete", coverage={"G1": ["R1"]}, reason="Checked."))
        self.route.return_value = "divide"
        split = json.dumps(dict(assignments=[
            dict(source="mail_calendar_tasks", objective="Check tasks", after="none"),
            dict(source="financial_records", objective="Check spending", after="none")]))
        self.request("Jane and Lorry, check my tasks and my spending", split, '{"access":"tasks"}',
                     intent("tasks"), "{}",
                     review, "No tasks.", ruling(),
                     intent("spending_overview"), "{}", review, "One debit.", ruling(), json.dumps(dict(shared_period="none", decision="combine", follow_up="none",
                         citations={"Jane": ["R1"], "Lorry": ["R1"]}, summary="Both checked.")), ruling("Jane", "Lorry"))
        roles = []
        for call in self.model.call_args_list[2:-2]:
            data = call.args[1]
            self.assertNotIn("propose_target", data.get("tools", {}))
            self.assertEqual(data["context"].get("recent_exchanges", []), [])
            if call.kwargs["stage"] == "verify":
                roles.append(data["specialist"])
                self.assertEqual(list(data["sources"].values()), ["tasks" if roles == ["Jane"] else "spending_overview"])
        self.assertEqual(roles, ["Jane", "Lorry"])
        self.assertEqual(self.model.call_args_list[-2].kwargs["stage"], "team")
        self.assertEqual(self.model.call_args.kwargs["stage"], "final")
        self.assertEqual(self.send.call_args.args[1]["reply"], "Luv · Both checked.")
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
        turn.register("one", "First", lambda: "first")
        turn.register("two", "Second", lambda: "second")
        turn.requirements["both"] = {"two"}
        self.model.side_effect = [decision("one"), decision("two", final_read=True), "Checked both."]
        self.assertEqual(turn.run(self.model, think=True), ("Checked both.", "finish"))
        self.assertEqual([call.kwargs["stage"] for call in self.model.call_args_list], ["select", "select", "answer"])
        self.assertEqual(set(self.model.call_args.args[1]["observations"]), {"one", "two"})

        turn = reasoning.Turn("Check one", "")
        turn.register("one", "First", lambda: {"error": "unavailable"})
        self.model.side_effect = [decision("one", final_read=True), decision("finish", "No data.")]
        self.assertIn("Could not verify", turn.run(self.model, think=True)[0])

    def test_model_plan_and_repair_are_bounded(self):
        self.route.return_value = "cluster_projects"
        turn = reasoning.Turn("Compare", "", {"a": ("A", lambda: 1), "b": ("B", lambda: 2)})
        self.model.side_effect = [decision("a", checks=["a", "b"], final_read=True), decision("finish", "Incomplete"),
                                  decision("b"), decision("finish", "Covered")]
        self.assertEqual(turn.run(self.model, think=False), ("Covered", "finish"))
        self.assertEqual(self.model.call_args_list[1].args[1]["outstanding"], ["b"])
        with patch.object(worker, "cluster_read") as read:
            self.request("Austin, inspect the delay", intent("job"), '{"job_id":"4; command"}',
                         decision("jobs", arguments={"page": True}))
            read.assert_not_called()

        for voice, question, tool, args in [
            ("Austin", "look into job 42", "job", {"job_id": "94"}),
            ("Jane", "look at my calendar", "calendar", {"start": "2026-02-30"}),
            ("Jane", "check meetings", "calendar", {"start": "2026-03-01", "end": "2026-01-01"}),
            ("Lorry", "chart my gas costs in RUB", "aggregate",
             {"group_by": "year", "currency": "USD", "category": "gas"}),
        ]:
            with self.subTest(tool=tool, args=args):
                turn = reasoning.Turn(question, "")
                handler = Mock()
                turn.register("other", "Other", handler)
                if voice == "Austin":
                    turn.register(tool, "Job", handler, job_id=dict(type="string", pattern=worker.JOB_ID, required=True))
                elif voice == "Jane":
                    turn.register(tool, "Meetings", handler, start=capabilities.DAY, end=capabilities.DAY)
                else:
                    capabilities.finance(turn, self.db)
                self.model.side_effect = [lookup(tool), json.dumps(args), lookup(tool, arguments=args)]
                self.assertEqual(turn.run(self.model, think=False)[1], "clarify")
                self.assertFalse(turn.attempted)
                handler.assert_not_called()
