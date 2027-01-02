"""End-to-end regression tests for investigations that expand, refresh or cross periods."""
from contextlib import closing
import json
import sqlite3
import unittest
from unittest.mock import Mock

import capabilities
import delegation
import evidence
import reasoning
from test_comparisons import month
from test_delegation import finding, judge, lookup, plan, ruling, select


def turn(role, question):
    return reasoning.Turn(question, "Check the records", supervisor_role=role,
                          department=delegation.Department(role), review_capacity=13312)


def read(name, **kwargs):
    return json.dumps(dict(tool=name, arguments=kwargs, final_read=True))


def request_read(option, *refs):
    return json.dumps(dict(json.loads(finding(*refs)), follow_up=option))


class ReviewContract(unittest.TestCase):
    def test_late_source_escalates_and_rejection_is_private(self):
        for last in (True, False):
            case = turn("Austin", "Is there a connection between my queue and quota?")
            case.register("jobs", "Queue", lambda: "42|PENDING|0|cpu|Priority")
            case.register("quota", "Quota", lambda: "20% used")
            choices = [lookup("jobs"), json.dumps(dict(tool="quota", final_read=last)),
                       '{"goals":["Check queue and quota"]}']
            if not last:
                choices.append('{"tool":"finish","summary":"Unsupported shortcut."}')
            ask = Mock(side_effect=choices + [finding(), finding("R2"), judge("R1", "R2"),
                                               "Quota blocked the queue.", ruling(result="insufficient")])
            text, status = case.run(ask, think=False)
            self.assertEqual(status, "partial")
            self.assertNotIn("Quota blocked", text)
            self.assertNotIn("shortcut", text)
            self.assertEqual(ask.call_args.kwargs["stage"], "final")
            self.assertFalse(evidence.report(case, status, text)["verified"])

    def test_single_approval_is_not_a_team_handoff(self):
        case = turn("Austin", "Check queue")
        case.register("jobs", "Queue", lambda: "42|PENDING")
        text, status = case.run(Mock(side_effect=[lookup("jobs", final_read=True), "Job 42 is pending.", ruling()]), think=False)
        result = evidence.report(case, status, text)
        self.assertEqual(status, "finish")
        self.assertTrue(result["evidence"]["answer_checked"])
        self.assertTrue(result["evidence"]["final_approved"])
        self.assertFalse(result["verified"])

    def test_clarification_cannot_smuggle_a_conclusion(self):
        for via_lead in (True, False):
            case = turn("Austin", "Investigate the delay of job 42")
            case.enable_review()
            case.register("jobs", "Queue", lambda: "42|PENDING")
            invented = "Job 42 has completed. What next?"
            replies = [plan("Check delay", "jobs"), '{"tool":"jobs"}']
            if via_lead:
                replies += ['{"tool":"finish"}', finding(), json.dumps(dict(
                    verdict="clarify", reason=invented, coverage={"G1": []}))]
            else:
                replies.append(json.dumps(dict(tool="clarify", summary=invented)))
            text, status = case.run(Mock(side_effect=replies), think=False)
            self.assertEqual(status, "clarify")
            self.assertTrue(text.endswith("?"))
            self.assertNotIn("completed", text)

    def test_one_live_refresh_retires_old_record_and_reissues_citation(self):
        case = turn("Austin", "Investigate why job 42 was delayed.")
        case.enable_review()
        jobs = Mock(side_effect=["42|PENDING", "42|RUNNING"])
        case.register("jobs", "Queue", jobs, page=capabilities.PAGE)
        ask = Mock(side_effect=[plan("Check job", "jobs"), select("jobs"), finding(text="Waiting"),
                                judge(), "Job 42 is pending.", ruling(result="investigate", reason="Refresh queue."),
                                read("jobs", page=1), finding("R2", text="Running"), judge("R2"),
                                "Job 42 is running.", ruling("R2")])
        answer, status = case.run(ask, think=False)
        self.assertEqual((answer, status), ("Job 42 is running.", "finish"))
        self.assertEqual(jobs.call_count, 2)
        final = ask.call_args.args[1]
        self.assertEqual(final["observations"], {"R2": "42|RUNNING"})
        self.assertNotIn("Waiting", str(final))
        self.assertEqual(set(final["observed_at_ns"]), {"R2"})
        handoff = evidence.report(case, status, answer)
        self.assertEqual(set(handoff["evidence"]["sources"]), {"R2"})
        self.assertTrue(handoff["verified"])
        self.assertFalse(case.refreshable("jobs"))

    def test_failed_refresh_never_displays_the_old_state(self):
        case = turn("Austin", "Investigate the delay.")
        case.enable_review()
        case.register("jobs", "Queue", Mock(side_effect=["42|PENDING", reasoning.Unavailable("Offline")]))
        ask = Mock(side_effect=[plan("Check queue", "jobs"), select("jobs"), finding(), judge(),
                                "Pending.", ruling(result="investigate"), select("jobs")])
        text, status = case.run(ask, think=False)
        self.assertNotEqual(status, "finish")
        self.assertNotIn("pending", text.lower())
        self.assertIn("refresh", text.lower())

    def test_assistant_authority_is_limited_to_worker_bound_lookups(self):
        for token in ("job 42 from R1", "job 43 from R1", "job 99 from R1", "save"):
            case = turn("Austin", "Investigate the delay of job 42.")
            case.enable_review()
            case.register("jobs", "Queue", lambda: capabilities.queue_page("42|PENDING\n43|RUNNING", 1))
            detail = Mock(return_value="42|PENDING|0|cpu|Priority")
            case.register("job", "Detail", detail, job_id=dict(type="string", required=True, pattern=r"\d+"))
            choices = [plan("Find cause", "jobs"), select("jobs"), request_read(token)]
            if token == "job 42 from R1":
                choices += [finding(), finding("R2"), judge("R1", "R2"), "Pending due to priority.", ruling("R1", "R2")]
            ask = Mock(side_effect=choices)
            _, status = case.run(ask, think=False)
            self.assertEqual(ask.call_args_list[2].args[1]["available_reads"], ["job 42 from R1"])
            if token == "job 42 from R1":
                detail.assert_called_once_with(job_id="42")
                self.assertEqual(status, "finish")
                self.assertEqual(list(ask.call_args_list[4].args[1]["observations"]), ["R2"])
            else:
                detail.assert_not_called()
                self.assertEqual(status, "partial")

    def test_an_assistant_can_request_a_page_but_cannot_edit_filters(self):
        case = turn("Jane", "Investigate the schedule")
        case.enable_review()
        pages = Mock(side_effect=lambda start, page=1: dict(page=page, rows=[page], next_page=2 if page==1 else None))
        case.register("calendar", "Schedule", pages, start=capabilities.DAY, page=capabilities.PAGE)
        ask = Mock(side_effect=[plan("Check dates", "calendar"), read("calendar", start="2027-01-01"),
                                request_read("next page of R1"), finding("R1","R2"), judge("R1","R2"),
                                "Both checked.", ruling("R1","R2")])
        self.assertEqual(case.run(ask, think=False)[1], "finish")
        self.assertEqual(pages.call_args.kwargs, dict(start="2027-01-01",page=2))
        self.assertEqual(case.department.extra_reads, 1)


class CurrencyCoverage(unittest.TestCase):
    def monthly(self, question):
        case = turn("Lorry", question)
        case.enable_review()
        case.register("spending_overview", "Actuals", lambda **args: month(args["month"], args["currency"]),
                      month=capabilities.MONTH, currency=capabilities.CURRENCY)
        return case

    def test_spending_comparison_checks_account_category_partitions(self):
        db = self.enterContext(closing(sqlite3.connect(":memory:")))
        db.executescript("""
            CREATE TABLE entries(id INTEGER, day TEXT, currency TEXT, account TEXT, cents INTEGER, category TEXT);
            CREATE TABLE needs(category TEXT, essential INTEGER);
            CREATE TABLE budgets(currency TEXT);
            CREATE TABLE spending_plans(currency TEXT);
            INSERT INTO entries VALUES
                (1, '2025-01-02', 'RUB', 'Main', -10000, 'housing'),
                (2, '2025-02-01', 'RUB', 'Savings', -5000, 'groceries'),
                (3, '2025-02-11', 'RUB', 'Main', -9000, 'transfer');
        """)
        question = 'Compare housing and groceries in accounts "Main" and "Savings" in January and February 2025.'
        for name in ("Savings", "Unknown"):
            case = turn("Lorry", question.replace("Savings", name))
            capabilities.finance(case, db, proposals=False)
            scope = json.loads(plan("Compare spending", "spending_overview", "spending_overview",
                                    intent="compare"))["scope"]
            for step, period in zip(scope["steps"], ("2025-01", "2025-02")):
                step["focus"] = period
            scope.update(months=["2025-01","2025-02"], accounts=["Main",name], categories=["housing","groceries"])
            case.validate_assignments(scope, list(case.tools))
            for period in ("2025-01", "2025-02"):
                case.read("spending_overview", dict(month=period, currency="RUB"))
            self.assertFalse(case.failures)
            self.assertEqual(bool(case.remaining()), name == "Unknown")
            jan, feb = case.observations.values()
            self.assertEqual(jan["accounts"]["Savings"]["groceries"], "0.00")
            self.assertEqual(feb["accounts"]["Main"]["housing"], "0.00")
            changes = evidence.comparisons(case.observations)["monthly_changes"][0]["change"]
            self.assertEqual(changes["account Main / housing"], "-100.00")
            self.assertEqual(changes["account Savings / groceries"], "50.00")
            self.assertTrue(evidence.claim_gap("January account Savings total 100 RUB.", case.observations))
            self.assertFalse(evidence.claim_gap("January account Main total 100 RUB.", case.observations))
            jan["accounts"]["Savings"]["groceries"] = "1.00"
            self.assertFalse(evidence.validate_report(jan, {}))
        self.assertNotIn("accounts", capabilities.spending_overview(db, month="2025-02"))

    def test_unspecified_currency_still_requires_matching_endpoints(self):
        case = self.monthly("Compare spending in January and February 2025.")
        scope = json.loads(plan("Check spending", "spending_overview", intent="compare"))["scope"]
        scope["months"] = ["2025-01", "2025-02"]
        case.apply_scope(scope, list(case.tools), "finish")
        case.read("spending_overview", dict(month="2025-01", currency="RUB"))
        case.read("spending_overview", dict(month="2025-02", currency="USD"))
        self.assertEqual(set(case.remaining()), {"spending_overview 2025-01 USD",
                                                 "spending_overview 2025-02 RUB"})

    def test_both_currencies_need_both_months_and_all_four_citations(self):
        for question in ["Compare RUB and USD spending in January and February 2025.",
                         "Сравни расходы в рублях и долларах за январь и февраль 2025."]:
            for mode in ("partial", "missing citation", "complete"):
                case = self.monthly(question)
                case.comparison_units = {"USD","RUB"}
                replies = [plan("Compare spending", "spending_overview", intent="compare",
                                months=["2025-01","2025-02"])]
                for cur, period in [("RUB","01"), ("USD","02"), ("USD","01"), ("RUB","02")]:
                    replies.append(read("spending_overview", month="2025-"+period, currency=cur))
                    if mode == "partial" and len(replies)==3:
                        break
                refs = ["R1","R2","R3","R4"]
                if mode == "partial":
                    replies.append("")
                else:
                    replies += [finding(*refs), judge(*refs if mode == "complete" else refs[:3])]
                    if mode == "complete":
                        replies += ["Spending was unchanged in both currencies.", ruling(*refs)]
                ask = Mock(side_effect=replies)
                text, status = case.run(ask, think=False)
                self.assertEqual(evidence.report(case,status,text)["verified"], mode == "complete")
                if mode == "partial":
                    self.assertEqual(set(case.remaining()), {"spending_overview 2025-01 USD",
                                                             "spending_overview 2025-02 RUB"})
                    self.assertNotIn("finish", ask.call_args.args[2]["properties"]["tool"]["enum"])
                if mode == "complete":
                    self.assertEqual(set(ask.call_args.args[1]["checked_facts"]["monthly_spending"]), {"RUB","USD"})
                    self.assertNotIn("assistant_reports", ask.call_args.args[1])
