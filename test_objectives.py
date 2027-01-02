"""End-to-end decision contracts with scripted choices and a temporary ledger."""
from contextlib import closing, ExitStack
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

import capabilities
import personal
import reasoning
import secretary
import worker
from test_delegation import finding, intent, judge, lead, ruling
from test_teamwork import decision, result


MONTHS = ["2025-01", "2025-02"]
QUESTION = "Compare RUB gas spending in January and February 2025."
ASSIGNMENTS = [
    dict(source="financial_records", objective="Total spending during the trip", after="calendar_dates"),
    dict(source="mail_calendar_tasks", objective="Establish trip dates", after="none"),
]


class Objectives(unittest.TestCase):
    def setUp(self):
        home = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch.object(personal, "DB", home / "ledger.db"))
        self.enterContext(patch.multiple(worker, FILE=home / "history.json", LIMIT=0, AGENT_SUPERVISION=True,
                                         AGENT_DELEGATION=True, AGENT_PERFORMANCE=False, TEAM_PARALLEL=True))
        self.model = self.enterContext(patch.object(worker, "personal_model"))
        with closing(personal.database()) as db, db:
            db.executemany("""INSERT INTO entries(day,currency,account,description,cents,category)
                            VALUES(?,'RUB',?,'sample',?,'gas')""",
                           [('2025-01-10', 'main', -1000), ('2025-02-04', 'main', -2000),
                            ('2025-01-12', 'second', -3000), ('2025-02-10', 'second', -6000)])

    def check(self, question, replies, *, role="Lorry", adapters=None, expected="finish"):
        self.model.side_effect = replies
        with ExitStack() as resources:
            turn = worker.prepare_turn(role, worker.intake.Request(question), 1, {}, resources)
            for name, handler in (adapters or {}).items():
                turn.tools[name] = (turn.tools[name][0], handler)
            answer, status = worker.run_specialist(turn, think=True)
        self.stages = [c.kwargs["stage"] for c in self.model.call_args_list]
        self.assertEqual(status, expected, (answer, self.stages, turn.remaining()))
        return turn

    def test_direct_grouped_read_keeps_evidence_and_final_review(self):
        turn = self.check("How much did each RUB account spend on gas in January 2025?", [
            intent("spending_overview"), '{"month":"2025-01","currency":"RUB","category":"gas","by_account":true}',
            judge(), "Checked.", ruling()])
        self.assertEqual(self.stages, ["intent", "bind", "verify", "answer", "final"])
        report, = turn.observations.values()
        self.assertEqual(report["accounts"], {"main": {"gas": "10.00"}, "second": {"gas": "30.00"}})

    def test_two_typed_totals_cover_both_months(self):
        scope = json.loads(lead("spending", "spending", intent="compare", months=MONTHS, currencies=["RUB"]))
        for step, month in zip(scope["scope"]["steps"], MONTHS):
            step["focus"] = month
        turn = self.check(QUESTION, [intent("divide"), json.dumps(scope),
                          *[json.dumps(dict(category="gas", currency="RUB", month=m)) for m in MONTHS],
                          finding(), finding("R2"), judge("R1", "R2"), "Checked.", ruling("R1", "R2")])
        self.assertEqual([v["rows"][0]["amount"] for v in turn.observations.values()], ["40.00", "80.00"])
        self.assertFalse(turn.remaining())

    def test_account_coverage_is_required_in_each_month(self):
        series = dict(category="gas", currency="RUB", group_by="month", start="2025-01-01", end="2025-02-28")
        turn = self.check(QUESTION + " Split by main and second.", [intent("divide"),
                          lead("aggregate", intent="compare", accounts=["main", "second"], months=MONTHS,
                               currencies=["RUB"]), json.dumps(series), finding(), judge(), "Checked.", ruling()])
        label, = turn.observations
        self.assertEqual(len(turn.observations[label]["rows"]), 4)
        turn.observations[label]["rows"].pop()
        self.assertTrue(turn.remaining())
        with closing(personal.database()) as db:
            turn.observations[label] = capabilities.aggregate(db, **series)
        self.assertTrue(turn.remaining())

    def test_missing_month_reopens_before_review(self):
        turn = self.check(QUESTION, [intent("divide"),
                          lead("spending_overview", intent="compare", months=MONTHS, currencies=["RUB"]),
                          '{"month":"2025-01"}', '{"source":"spending_overview","after":"none"}',
                          '{"month":"2025-02"}', finding(), finding("R2"), judge("R1", "R2"),
                          "Checked.", ruling("R1", "R2")])
        recheck = self.model.call_args_list[self.stages.index("select")]
        self.assertIn("2025-02", str(recheck.args[1]["outstanding"]))
        self.assertFalse(turn.remaining())

    def test_reconsider_wrong_tool_after_rejected_arguments(self):
        bad = '{"group_by":"account","category":"all"}'
        turn = self.check("Compare expenses by account.", [
            intent("aggregate"), bad, bad, intent("spending"), '{"by_account":true}', judge(), "Checked.", ruling()])
        self.assertIn("progress", self.stages)
        self.assertEqual(turn.successful, {"spending"})

    def test_lead_can_end_optional_work_after_checking_the_first_result(self):
        plan = json.loads(lead("projects", "quota"))
        plan["scope"]["steps"][1]["optional"] = True
        quota = Mock()
        turn = self.check("List projects and investigate any quota errors.", [
            intent("divide"), json.dumps(plan), intent("review"), finding(), judge(), "Checked.", ruling()],
            role="Austin", adapters=dict(projects=Mock(return_value="Healthy."), quota=quota))
        quota.assert_not_called()
        self.assertFalse(turn.remaining())
        self.assertIn("Healthy.", str(self.model.call_args_list[self.stages.index("progress")].args[1]))

    def test_independent_work_survives_failed_prerequisite(self):
        plan = json.loads(lead("projects", "jobs", "quota"))
        plan["scope"]["steps"][1]["after"] = "T1"
        adapters = dict(projects=Mock(return_value=reasoning.Unavailable("offline")),
                        jobs=Mock(), quota=Mock(return_value="Available."))
        self.check("List projects and their jobs, and check quota.", [intent("divide"), json.dumps(plan)],
                   role="Austin", adapters=adapters, expected="partial")
        adapters["jobs"].assert_not_called()
        adapters["quota"].assert_called_once()

    def divide(self, tasks, read, replies, health=None):
        self.model.side_effect = ['{"source":"divide"}', json.dumps(dict(assignments=tasks)), *replies]
        question = ("Check Lorry's health and my spending." if health else
                    "Use the trip dates from my calendar to total spending.")
        return worker.coordinate_request({"id": 7}, question, read, {}, health)

    def test_verified_calendar_interval_is_pinned_in_lorry_service(self):
        calls = []

        def consult(role, text, uid, **kwargs):
            calls.append((role, kwargs["assignment"]))
            return worker.consult(role, text, uid, **kwargs)

        with patch.object(secretary, "meetings", return_value=[("id", None, "2025-01-10", "Private", "2025-01-12")]):
            answer = self.divide(ASSIGNMENTS, consult, [
                '{"access":"calendar"}', intent("calendar"), '{"start":"2025-01-01","end":"2025-01-31"}',
                judge(), "Trip dates checked.", ruling(), intent("spending"),
                '{"start":"2025-01-10","end":"2025-01-12"}', '{"start":"2025-01-10","end":"2025-01-11"}',
                judge(), "10.00 RUB.", ruling(), decision(shared_period="none"), ruling("Jane", "Lorry")])
        self.assertEqual(answer, "Both checked.")
        self.assertEqual([r for r, _ in calls], ["Jane", "Lorry"])
        self.assertEqual(calls[1][1], dict(objective=ASSIGNMENTS[0]["objective"],
                                           period=dict(start="2025-01-10", end="2025-01-11")))
        self.assertNotIn("Private", str(self.model.call_args))
        self.assertEqual([c.kwargs["stage"] for c in self.model.call_args_list].count("bind"), 3)

    def test_ambiguous_calendar_results_cannot_supply_dates(self):
        events = [("id", None, "2025-01-10", "Trip", "2025-01-12"),
                  ("id2", None, "2025-01-15", "Trip", "2025-01-17")]
        read = Mock(wraps=worker.consult)
        with patch.object(secretary, "meetings", return_value=events):
            answer = self.divide(ASSIGNMENTS, read, [
                '{"access":"calendar"}', intent("calendar"), '{"start":"2025-01-01","end":"2025-01-31"}',
                judge(), "Calendar checked.", ruling()])
        self.assertIn("No spending checked", answer)
        read.assert_called_once()

    def test_changed_dates_retire_dependent_result_within_one_retry(self):
        first = dict(start="2025-01-10", end="2025-01-11")
        second = dict(start="2025-01-15", end="2025-01-16")

        def report(role, period, focus=""):
            reply = result(role, "", 7, focus=focus)
            if role == "Jane":
                reply["evidence"]["period"] = period
                reply["evidence"]["sources"]["R1"].update(page=1, page_size=1)
            else:
                reply["answer"] = "Obsolete totals."
                reply["evidence"]["sources"]["R1"].update(period)
            return reply

        read = Mock(side_effect=[report("Jane", first), report("Lorry", first), report("Jane", second, "timing")])
        answer = self.divide(ASSIGNMENTS, read, [decision("recheck", "Jane:timing")])
        self.assertEqual(read.call_count, 3)
        self.assertIn("Calendar dates changed", answer)
        self.assertNotIn("Obsolete totals", answer)

    def test_missing_or_stale_prerequisite_never_opens_ledger(self):
        for period, age in [(None, 0), ({"start": "bad", "end": "2025-01-10"}, 0),
                            ({"start": "2025-01-10", "end": "2025-01-11"}, 301)]:
            reply = result("Jane", "", 7, age=age)
            reply["evidence"]["period"] = period
            reply["evidence"]["sources"]["R1"].update(page=1, page_size=1)
            read = Mock(return_value=reply)
            self.assertIn("No spending checked", self.divide(ASSIGNMENTS, read, []))
            read.assert_called_once()
            self.assertEqual(read.call_args.args[0], "Jane")

    def test_invalid_division_fails_before_dispatch(self):
        for bad in [dict(source="cluster_preview"), dict(source="health:Lorry"), dict(after="T2")]:
            read = Mock()
            response = self.divide([dict(ASSIGNMENTS[0], **bad), ASSIGNMENTS[1]], read, [])
            self.assertIn("No records were read", response)
            read.assert_not_called()

    def test_management_and_specialist_share_one_final_review(self):
        tasks = [dict(source="health:Lorry", objective="Check health", after="none"),
                 dict(ASSIGNMENTS[0], objective="Check spending", after="none")]
        health = Mock(return_value="Lorry ready.")
        read = Mock(return_value=result("Lorry", "", 7))
        answer = self.divide(tasks, read, [decision(citations={"Lorry": ["R1"], "Luv": ["R1"]}),
                                           ruling("Lorry", "Luv")], health=health)
        self.assertEqual(answer, "Both checked.")
        health.assert_called_once_with("/health", "Lorry")
        self.assertIn("Lorry ready.", str(self.model.call_args.args[1]["observations"]))
