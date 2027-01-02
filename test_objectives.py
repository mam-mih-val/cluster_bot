"""End-to-end decision contracts with scripted choices and a temporary ledger."""
from contextlib import closing, ExitStack
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

import capabilities
import evidence
import personal
import reasoning
import secretary
import teamwork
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
        self.answer = answer
        self.stages = [c.kwargs["stage"] for c in self.model.call_args_list]
        self.assertEqual(status, expected, (answer, self.stages, turn.remaining()))
        return turn

    def test_monthly_scope_repairs_a_single_total_before_reading(self):
        with closing(personal.database()) as db, db:
            db.executemany("""INSERT INTO entries(day,currency,account,description,cents,category)
                              VALUES(?,'RUB','main','sample',?,'gas')""",
                           [("2026-12-01", -555), ("2027-01-01", -9900)])
        question = "Hey! What are my last months spending on gas?"
        six = [f"2026-{i:02d}" for i in range(7, 13)]
        # Reproduce an incompatible direct plan. The model gets one fast chance
        # to revisit its assumptions, without an unscoped read or a long recheck.
        wrong = dict(choice="spending", by_account=False, month_scope="specified_months", months=six)
        corrected = dict(choice="aggregate", by_account=False, month_scope="previous_months")
        pooled = Mock(side_effect=AssertionError("A pooled total cannot answer the monthly question."))
        with patch.object(worker, "datetime", wraps=worker.datetime) as clock:
            clock.now.return_value = clock(2027, 1, 2)
            turn = self.check(question, [json.dumps(wrong), json.dumps(corrected), '{"category":"gas"}',
                                         judge(), "Monthly totals.", ruling()], adapters={"spending": pooled})
        self.assertEqual(self.stages, ["intent", "intent", "bind", "verify", "answer", "final"])
        retry, binder = self.model.call_args_list[1:3]
        self.assertFalse(retry.kwargs["think"])
        self.assertEqual(retry.args[1]["question"], question)
        self.assertNotIn("spending", retry.args[2]["properties"]["choice"]["enum"])
        self.assertNotIn("draft", retry.args[2]["properties"]["choice"]["enum"])
        self.assertNotIn("2026-07", str(retry.args[1]))
        self.assertEqual(binder.args[1]["fixed_arguments"], dict(group_by="month", end="2026-12-31"))
        self.assertFalse({"start", "end", "group_by"} & binder.args[2]["properties"].keys())
        self.assertEqual(turn.successful, {"aggregate"})
        self.assertFalse(turn.required_months)
        self.assertIn("2025-01 · 40.00 RUB", self.answer)
        self.assertIn("2026-12 · 5.55 RUB", self.answer)
        self.assertNotIn("2027-01", self.answer)
        self.assertNotIn("2026-07", self.answer)

    def test_calendar_scope_comes_from_model_not_prompt_words(self):
        question = "Could you check fuel costs?"
        for scope, tool, expected in [
                (dict(month_scope="previous_month"), "spending", dict(month="2025-02")),
                (dict(month_scope="previous_months"), "aggregate", dict(group_by="month", end="2025-02-28")),
                (dict(month_scope="specified_months", months=MONTHS), "aggregate",
                 dict(group_by="month", start="2025-01-01", end="2025-02-28"))]:
            with self.subTest(scope=scope), patch.object(worker, "datetime", wraps=worker.datetime) as clock:
                self.model.reset_mock()
                clock.now.return_value = clock(2025, 3, 1)
                choice = json.dumps(dict(choice=tool, by_account=False, **scope))
                turn = self.check(question, [choice, '{"category":"gas"}', judge(), "Checked.", ruling()])
                label, = turn.observations
                self.assertEqual(json.loads(label.partition(" ")[2]), dict(category="gas", **expected))
                self.assertEqual(self.stages, ["intent", "bind", "verify", "answer", "final"])

    def test_direct_grouped_read_keeps_evidence_and_final_review(self):
        turn = self.check("How much did each RUB account spend on gas in January 2025?", [
            intent("spending_overview", by_account=True), '{"month":"2025-01","currency":"RUB","category":"gas"}',
            judge(), "Checked.", ruling()])
        self.assertEqual(self.stages, ["intent", "bind", "verify", "answer", "final"])
        self.assertIn("account main / gas · 10.00 RUB", self.answer)
        self.assertIn("account second / gas · 30.00 RUB", self.answer)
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
        # Reject the impossible plan first. A capable source can still return only
        # part of the interval and must then be rechecked with fresh evidence.
        turn = self.check(QUESTION, [intent("divide"),
                          lead("spending_overview", intent="compare", months=MONTHS, currencies=["RUB"]),
                          lead("aggregate", intent="compare", months=MONTHS, currencies=["RUB"]),
                          '{"group_by":"month","category":"gas","end":"2025-01-31"}',
                          '{"source":"aggregate","after":"none"}',
                          '{"group_by":"month","category":"gas","start":"2025-02-01"}',
                          finding(), finding("R2"), judge("R1", "R2"),
                          "Checked.", ruling("R1", "R2")])
        self.assertEqual(self.stages[:4], ["intent", "goal", "goal", "bind"])
        self.assertEqual(turn.successful, {"aggregate"})
        recheck = self.model.call_args_list[self.stages.index("select")]
        self.assertIn("2025-02", str(recheck.args[1]["outstanding"]))
        self.assertFalse(turn.remaining())

    def test_reconsider_wrong_tool_after_rejected_arguments(self):
        bad = '{"group_by":"account","category":"all"}'
        turn = self.check("Compare expenses by account.", [
            intent("aggregate", by_account=True), bad, bad, '{"choice":"spending"}', '{"by_account":true}', judge(), "Checked.", ruling()])
        self.assertIn("progress", self.stages)
        self.assertEqual(turn.successful, {"spending"})
        self.assertEqual(turn.department.assignments["T1"].requirement, "aggregate")
        self.assertIn("aggregate", turn.requirements)

    def test_lead_can_end_optional_work_after_checking_the_first_result(self):
        plan = json.loads(lead("projects", "quota"))
        plan["scope"]["steps"][1]["optional"] = True
        quota = Mock()
        turn = self.check("List projects and investigate any quota errors.", [
            intent("divide"), json.dumps(plan), finding(), intent("review"), judge(), "Checked.", ruling()],
            role="Austin", adapters=dict(projects=Mock(return_value="Healthy."), quota=quota))
        quota.assert_not_called()
        self.assertFalse(turn.remaining())
        self.assertIn("Healthy.", str(self.model.call_args_list[self.stages.index("progress")].args[1]))

    def test_independent_work_survives_failed_prerequisite(self):
        plan = json.loads(lead("projects", "jobs", "quota"))
        plan["scope"]["steps"][1]["after"] = "T1"
        adapters = dict(projects=Mock(return_value=reasoning.Unavailable("offline")),
                        jobs=Mock(), quota=Mock(return_value="15 GB available."))
        self.check("List projects and their jobs, and check quota.", [intent("divide"), json.dumps(plan),
                   finding("R2", text="15 GB available."), ruling("R2")],
                   role="Austin", adapters=adapters, expected="partial")
        self.assertIn("15 GB available.", self.answer)
        adapters["jobs"].assert_not_called()
        adapters["quota"].assert_called_once()

    def test_goal_citations_and_amounts_cannot_swap_months(self):
        plan = json.loads(lead("spending", "spending", intent="compare", months=MONTHS))
        plan["goals"] = MONTHS
        for i, step in enumerate(plan["scope"]["steps"]):
            step.update(focus=MONTHS[i], goal=f"G{i+1}")
        bindings = [json.dumps(dict(month=month, category="gas", currency="RUB")) for month in MONTHS]
        swapped = json.dumps(dict(verdict="complete", coverage={"G1": ["R2"], "G2": ["R1"]}, reason="OK"))
        turn = self.check(QUESTION, [intent("divide"), json.dumps(plan), *bindings, finding(), finding("R2"),
                                     swapped], expected="partial")
        self.assertNotIn("answer", self.stages)
        self.assertEqual(turn.supervisor.verdict, "partial")
        sources = dict(turn.observations, accounts="Two registered accounts.")
        self.assertTrue(evidence.claim_gap("2025-01 gas was 80 RUB.\n2025-02 gas was 40 RUB.", sources))
        self.assertTrue(evidence.claim_gap("January gas was 999 RUB.", sources))
        self.assertFalse(evidence.claim_gap("January gas was 40 RUB. February gas was 80 RUB.", sources))

    def test_specific_pairs_do_not_require_a_full_table(self):
        with closing(personal.database()) as db, db:
            db.execute("""INSERT INTO entries(day,currency,account,description,cents,category)
                          VALUES('2025-02-01','RUB','main','groceries',-700,'groceries')""")
        categories = ["gas", "groceries"]
        plan = json.loads(lead("spending", "spending", intent="compare", months=MONTHS, categories=categories))
        bindings = []
        for month, category, step in zip(MONTHS, categories, plan["scope"]["steps"]):
            target = dict(month=month, category=category, currency="RUB")
            step.update(focus=category, target=target)
            bindings.append(json.dumps(target))
        turn = self.check("Compare January gas to February groceries.", [
            intent("divide"), json.dumps(plan), *bindings, finding(), finding("R2"), judge("R1", "R2"),
            "January gas was 40 RUB. February groceries were 7 RUB.", ruling("R1", "R2")])
        self.assertEqual(len(turn.comparison_groups()), 2)
        self.assertNotIn("select", self.stages)

    def test_monthly_comparison_survives_partial_boundaries_and_resume(self):
        data = dict(category="gas", group_by="month", start="2025-01-12", end="2025-02-04")
        turn = self.check(QUESTION, [intent("divide"), lead("aggregate", intent="compare", months=MONTHS),
                                     json.dumps(data), ""], expected="partial")
        self.assertEqual(turn.covered_months, set())
        saved = evidence.checkpoint(turn, "partial", self.answer)
        self.model.reset_mock()
        # A truncated retry cannot change the period, even on a new turn.
        self.model.side_effect = [intent("aggregate"), json.dumps(dict(data, start="2025-01-01", end="2025-01-31")),
                                  '{"category":"gas"}', judge(), "Checked.", ruling()]
        with patch.object(worker, "saved_investigation", return_value=saved), ExitStack() as stack:
            request = worker.intake.Request("Continue", source="resume:Lorry")
            resumed = worker.prepare_turn("Lorry", request, 2, {}, stack)
            self.assertEqual(worker.run_specialist(resumed, think=True)[1], "finish")
            self.assertEqual(resumed.required_months, set(MONTHS))
            self.assertTrue(set(MONTHS) <= resumed.covered_months)
            self.assertEqual(len(resumed.observations), 1)
            self.assertEqual(resumed.supervisor.goals["G1"], QUESTION)

    def test_progress_cannot_drop_required_quota_even_in_consultation(self):
        question = "List registered projects and free quota."
        self.model.side_effect = [intent("divide"), lead("projects", "quota"), finding(), intent("time")]
        with patch.object(worker.production, "profiles", return_value={"orion": {}}):
            reply = worker.consult("Austin", question, 1, scope=("Austin", "Jane"))
        self.assertFalse(reply["verified"])
        self.assertIn("quota", reply["evidence"]["outstanding"])
        self.assertEqual(self.model.call_args.kwargs["stage"], "progress")
        self.assertNotIn("time", self.model.call_args.args[2]["properties"]["choice"]["enum"])

    def test_project_identifier_comes_only_from_declared_parent(self):
        plan = json.loads(lead("projects", "project_status"))
        plan["scope"]["steps"][1]["after"] = "T1"
        status = Mock(return_value="Clean.")
        with patch.object(worker.production, "profiles", return_value={"orion": {}}):
            self.check("Check my only project.", [
                intent("divide"), json.dumps(plan), finding(text="Found orion."), intent("next"),
                '{"project":"unknown"}', '{"project":"orion"}', finding("R2"), judge("R1", "R2"),
                "Clean.", ruling("R1", "R2")], role="Austin", adapters=dict(project_status=status))
        status.assert_called_once_with(project="orion")
        binder = self.model.call_args_list[self.stages.index("bind")].args[1]
        self.assertEqual(binder["prerequisite_finding"]["finding"], "Found orion.")

    def test_optional_failure_does_not_block_required_evidence(self):
        plan = json.loads(lead("projects", "quota"))
        plan["scope"]["steps"][1]["optional"] = True
        turn = self.check("List registered projects, optionally quota.", [
            intent("divide"), json.dumps(plan), finding(text="Registered project orion."), intent("next"),
            judge(), "Registered project orion. Quota unavailable.", ruling()], role="Austin",
            adapters=dict(projects=Mock(return_value="orion"), quota=Mock(return_value=reasoning.Unavailable("offline"))))
        report = evidence.report(turn, "finish", self.answer)
        self.assertTrue(report["verified"])
        self.assertEqual(report["evidence"]["optional_unavailable"], ["quota"])
        self.assertEqual(list(report["evidence"]["sources"]), ["R1"])
        self.assertNotIn("offline", str(self.model.call_args))

    def test_rejected_partial_finding_and_failed_local_check_are_never_published(self):
        self.check("List projects and check quota.", [
            intent("divide"), lead("projects", "quota"), finding(text="Project orion."), intent("next"),
            ruling(result="insufficient")], role="Austin", expected="partial",
            adapters=dict(projects=Mock(return_value="orion"), quota=Mock(return_value=reasoning.Unavailable("offline"))))
        self.assertNotIn("orion", self.answer)
        local = {"battery": lambda: reasoning.Unavailable("offline"), "time": lambda: "12:00"}
        _, report, _ = teamwork.local_checks(local, worker.luv.Review())
        self.assertIsNone(report)

    def test_independent_calendar_counts_keep_their_own_page_chains(self):
        plan = json.loads(lead("calendar", "calendar", intent="count"))
        for step, day in zip(plan["scope"]["steps"], ("10", "12")):
            step.update(focus="January " + day)
        with patch.object(secretary, "meetings", side_effect=[
                [("evt1", None, "2025-01-10", "Demo", "2025-01-11")], []]):
            self.check("How many meetings on January 10 and 12 separately?", [
                '{"access":"calendar"}', intent("divide"), json.dumps(plan), '{"start":"2025-01-10"}',
                '{"start":"2025-01-12"}', finding(), finding("R2"), judge("R1", "R2"), "Counts.",
                ruling("R1", "R2")], role="Jane")
        self.assertIn("2025-01-10 · 1 calendar event", self.answer)
        self.assertIn("2025-01-12 · 0 calendar events", self.answer)

    def test_large_reports_are_reviewed_separately_before_combining(self):
        large = "A bounded record for an independent check. " * 825
        with patch.object(worker, "AGENT_CONTEXT_SIZE", 32768):
            turn = self.check("Review projects and quota.", [
                intent("divide"), lead("projects", "quota"), finding(), intent("next"), finding("R2"),
                ruling(), ruling("R2"), judge("R1", "R2"), "Checked.", ruling("R1", "R2")],
                role="Austin", adapters=dict(projects=Mock(return_value=large), quota=Mock(return_value=large)))
        audits = [c.args[1] for c in self.model.call_args_list if c.kwargs["stage"] == "final"]
        self.assertEqual(len(audits), 3)
        self.assertEqual(audits[0]["observations"], {"R1": large})
        self.assertIn("verified_finding", audits[-1]["observations"]["R1"])
        self.assertEqual(turn.observations["projects"], large)
        self.assertFalse(turn.evidence_trimmed)

    def test_second_chat_decision_can_recover_a_finance_request(self):
        self.model.side_effect = ['{"source":"conversation_only"}', '{"source":"financial_records"}']
        job = {"id": 7}
        self.assertIsNone(worker.coordinate_request(job, QUESTION, None, {}, None))
        self.assertEqual(job["voice"], "Lorry")
        self.assertEqual(job["prompt"], QUESTION)
        self.assertNotIn("cluster_preview", self.model.call_args.args[2]["properties"]["source"]["enum"])

    def test_calendar_handoff_allows_a_separate_budget_and_rejects_invented_total(self):
        tasks = [*ASSIGNMENTS, dict(source="financial_records", objective="Read saved plan", after="none")]
        with patch.object(secretary, "meetings", return_value=[("id", None, "2025-01-10", "Trip", "2025-01-12")]):
            answer = self.divide(tasks, worker.consult, [
                '{"access":"calendar"}', intent("calendar"), '{"start":"2025-01-01","end":"2025-01-31"}',
                judge(), "Trip dates checked.", ruling(), lead("spending", "plan"),
                '{"start":"2025-01-10","end":"2025-01-11"}', finding(), '{"month":"2025-01"}', finding("R2"),
                judge("R1", "R2"), "10 RUB.", ruling("R1", "R2"),
                decision(shared_period="none", citations={"Jane": ["R1"], "Lorry": ["R1", "R2"]},
                         summary="Trip spending was 999 RUB.")])
        self.assertIn("10 RUB", answer)
        self.assertNotIn("999", answer)
        self.assertEqual(self.model.call_args.kwargs["stage"], "team")
        sources = self.model.call_args.args[1]["observations"]["Lorry"]["sources"]
        self.assertEqual(sources["R1"]["amounts"][0][1:], ("RUB", "10"))
        self.assertEqual(sources["R2"]["tool"], "plan")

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
