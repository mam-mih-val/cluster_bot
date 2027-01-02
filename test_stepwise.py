"""One step per decision, with real adapters and synthetic evidence."""
from contextlib import closing, ExitStack
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

import evidence
import intake
import personal
import planning
import reasoning
import step_tools
import stepwise
from test_delegation import intent, ruling
import worker


def goal(text="Check the owner's request"):
    return json.dumps(dict(goal=text))


class Steps(unittest.TestCase):
    def setUp(self):
        stack = self.enterContext(ExitStack())
        self.stack = stack
        home = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        stack.enter_context(patch.object(personal, "DB", home / "synthetic.sqlite"))
        stack.enter_context(patch.multiple(worker, LIMIT=0, FILE=home / "history.json", AGENT_STEPWISE={"all"},
                                           AGENT_DELEGATION=True, AGENT_SUPERVISION=True))
        self.db = stack.enter_context(closing(personal.database()))
        with self.db:
            self.db.executemany("""INSERT INTO entries(day,currency,account,description,cents,category)
                               VALUES(?,?,'main','Station',-?,'gas')""",
                                [("2024-01-02", "RUB", 10), ("2024-02-03", "RUB", 20),
                                 ("2024-01-02", "USD", 900)])

    def turn(self, question, role="Lorry", **kwargs):
        return worker.prepare_turn(role, intake.Request(question), 1, {}, self.stack, **kwargs)

    def run_turn(self, turn, *replies):
        with patch.object(worker, "personal_model", side_effect=replies) as model:
            self.model = model
            return worker.run_specialist(turn, think=False)

    def test_same_goal_one_decision_then_exact_table(self):
        turn = self.turn("Show 2024 gas expenses in RUB by month")
        result, status = self.run_turn(
            turn, goal("Monthly fuel spending"), intent("monthly_spending"),
            '{"period":"2024","category":"gas"}',
            intent("finish"))
        self.assertEqual(status, "finish")
        self.assertIn("2024-01 · 0.10 RUB", result)
        self.assertIn("Missing periods are unknown", result)
        self.assertIn("Spending unknown for 2024-03 through 2024-12", result)
        self.assertNotIn("USD", result)
        self.assertTrue(evidence.report(turn, status, result)["verified"])
        calls = self.model.call_args_list
        self.assertEqual([c.kwargs["stage"] for c in calls],
                         ["goal", "select", "bind", "progress"])
        for c in calls[1:]:
            data = c.args[1]
            self.assertEqual(next(iter(data)), "goal")
            self.assertEqual(data["goal"], "Monthly fuel spending")
            self.assertEqual(data["question"], turn.question)
            self.assertNotIn("assignments", data)
        self.assertNotIn("finish", calls[1].args[1]["tools"])
        self.assertIn("monthly_spending", calls[1].args[1]["tools"])
        self.assertFalse({"operation", "group_by", "year", "month", "window"} & calls[2].args[1]["fields"].keys())
        self.assertEqual(result, calls[-1].args[1]["observations"]["result"])
        self.assertEqual(turn.department.decisions, ["verified table"])
        self.assertIsNone(turn.department.score)

    def test_all_currencies_previous_months(self):
        turn = self.turn("By month for earlier months")
        turn.context["now"] = "2024-03-11"
        result, status = self.run_turn(
            turn, goal(), intent("monthly_spending"),
            '{"period":"previous_months","category":"gas","currency_words":"none"}',
            intent("finish"))
        self.assertEqual(status, "finish")
        self.assertIn("9.00 USD", result)
        self.assertIn("0.10 RUB", result)
        self.assertIn("2024-02-29", result)
        self.assertIsNone(next(iter(turn.observations.values()))["start"])

    def test_spelled_currency_translation_after_grounding(self):
        turn = self.turn("Мои расходы на бензин по годам в рублях")
        _, status = self.run_turn(
            turn, goal(), intent("highest_period"),
            '{"group_by":"year","period":"all_history","category":"gas","currency_words":"рублях"}',
            '{"currency":"RUB"}', intent("finish"))
        self.assertEqual(status, "finish")
        report, = turn.observations.values()
        self.assertEqual((report["currency"], report["operation"]), ("RUB", "peak"))

    def test_bad_binding_or_unquoted_unit_never_reads(self):
        for invalid in ('{"category":"gas","currency":"USD"}',
                        '{"category":"gas","currency_words":"euros"}',
                        '{"category":"gas","currency_words":"none","merchant":"Never named"}',
                        '{"category":"gas","currency_words":"none","operation":"peak"}'):
            with self.subTest(invalid=invalid):
                turn = self.turn("Fuel by month")
                attempt = [intent("monthly_spending"),
                           json.dumps(dict(period="all_history", **json.loads(invalid)))]
                _, status = self.run_turn(turn, goal(), *attempt, *attempt)
                self.assertEqual(status, "partial")
                self.assertFalse(turn.attempted)

    def test_only_one_tool_per_choice_no_unapproved_draft(self):
        turn = self.turn("List projects", "Austin")
        with patch.object(worker.production, "profiles", return_value=["example"]):
            answer, status = self.run_turn(
                turn, goal(), '{"choice":"list_projects","next":"build_log"}',
                intent("list_projects"), intent("finish"), "example", ruling("R99"))
        self.assertEqual(status, "partial")
        self.assertNotIn("example", answer)
        self.assertEqual(turn.department.checks, ["projects"])
        self.assertFalse(turn.checked_answer)

    def test_repeated_check_does_not_dispatch_twice(self):
        turn = self.turn("Read the job", "Austin")
        with patch.object(worker, "cluster_read", return_value="123|PENDING|0|cpu|Priority") as read:
            check = [intent("list_jobs")]
            _, status = self.run_turn(turn, goal(), *check, intent("lookup"), *check, intent("lookup"), *check)
        self.assertEqual(status, "partial")
        read.assert_called_once_with("jobs", page=1)

    def test_job_detail_can_use_discovered_id(self):
        turn = self.turn("Why is my job waiting?", "Austin")
        with patch.object(worker, "cluster_read",
                          side_effect=["123|PENDING|0|cpu|Priority", "123|PENDING|0|Priority"]) as read:
            answer, status = self.run_turn(
                turn, goal(), intent("list_jobs"), intent("lookup"), intent("job_details"), '{"job_id":"123"}', intent("finish"),
                "Job 123 is pending.", ruling("R1", "R2"))
        self.assertEqual((answer, status), ("Job 123 is pending.", "finish"))
        self.assertEqual(read.call_args.args, ("job", "123"))
        self.assertEqual(turn.supervisor.coverage, {"G1": ["R1", "R2"]})

    def test_page_chain_and_changed_queue(self):
        first = "\n".join(f"{i}|PENDING|0|cpu|Priority" for i in range(1, 12))
        for last in ("11", "12"):
            turn = self.turn("List all jobs", "Austin")
            with patch.object(worker, "cluster_read", side_effect=[first, last + "|PENDING|0|cpu|Priority"]):
                answer, status = self.run_turn(turn, goal(), intent("list_jobs"),
                                               intent("finish"))
            self.assertEqual(status, "finish" if last == "11" else "partial")
            self.assertEqual("10, 11" in answer, last == "11")

    def test_calculator_handles_only_verified_same_unit_operands(self):
        turn = self.turn("Add the two monthly RUB totals.")
        answer, status = self.run_turn(
            turn, goal(), intent("monthly_spending"),
            '{"period":"all_history","category":"gas"}', intent("lookup"), intent("calculate"),
            '{"operation":"add","left":"R1.1","right":"R1.2"}', intent("finish"), "0.30 RUB", ruling("R1", "R2"))
        self.assertEqual((answer, status), ("0.30 RUB", "finish"))
        self.assertEqual(turn.department.checks, ["aggregate", "calculate"])
        self.assertTrue(evidence.claim_gap("1.30 RUB", turn.observations))
        values = step_tools.amounts(turn)
        self.assertEqual(step_tools.calculate(values, "subtract", "R1.1", "R1.2")["rows"][0]["amount"], "0.10")
        values["R1.1"]["currency"] = "USD"
        for args in [("add", "R1.1", "R1.2"), ("add", "R1.1", "R1.1"), ("add", "1", "2"),
                     ("execute", "R1.1", "R1.2")]:
            with self.assertRaises(reasoning.InvalidDecision):
                step_tools.calculate(values, *args)

    def test_drafts_are_not_writes_or_consultation_tools(self):
        question = "Put aside 30 for housing every month."
        turn = self.turn(question)
        answer, _ = self.run_turn(turn, goal(), intent("draft_target"), intent("propose_target"),
                                  '{"amount":30,"category":"housing","period":"monthly","currency_words":"none"}')
        self.assertIn("Which currency", answer)
        turn = self.turn("RUB")
        turn.context["open_task"] = dict(request=question)
        answer, _ = self.run_turn(turn, intent("answer"), goal(), intent("draft_target"), intent("propose_target"),
                                  '{"amount":30,"category":"housing","period":"monthly"}')
        self.assertIn("/plan 30.00 RUB housing monthly", answer)
        self.assertFalse(planning.saved(self.db, "RUB", "2027-01"))
        turn = self.turn(question, consultation=True)
        self.assertNotIn("draft_target", step_tools.menu(turn, step_tools.LORRY))
        self.assertFalse(turn.stops)

    def test_invalid_goal_and_exhausted_budget_do_not_read(self):
        turn = self.turn("Check my spending")
        self.assertEqual(self.run_turn(turn, '{"goal":"", "steps":[]}')[1], "partial")
        self.assertFalse(turn.attempted)
        with patch.object(worker, "AGENT_MAX_CALLS", 1), patch.object(worker, "model_request", return_value=goal()):
            self.assertEqual(worker.run_specialist(turn, think=False)[1], "partial")
        self.assertFalse(turn.attempted)

    def test_unavailable_or_incomplete_evidence_cannot_finish(self):
        turn = self.turn("Read jobs", "Austin")
        with patch.object(worker, "cluster_read", return_value=reasoning.Unavailable("Unknown")):
            _, status = self.run_turn(turn, goal(), intent("list_jobs"))
        self.assertEqual(status, "partial")
        self.assertFalse(turn.usable)
        self.assertFalse(turn.department.approved)

    def test_jane_read_scope_cannot_be_expanded_by_a_decision(self):
        with patch.object(worker, "personal_model", return_value='{"access":"tasks"}'):
            turn = self.turn("Show my tasks", "Jane")
        with patch.object(worker.secretary, "review") as mail:
            answer, status = self.run_turn(turn, goal(), intent("read_mail"), intent("read_mail"))
        self.assertEqual(status, "partial")
        self.assertNotIn("read_mail", self.model.call_args_list[1].args[1]["tools"])
        mail.assert_not_called()

    def test_jane_conditional_mail_gate(self):
        access = '{"access":"calendar+mail","mail_request":"Read mail","condition":"mail_if_tomorrow_clear"}'
        with patch.object(worker, "personal_model", return_value=access):
            turn = self.turn("Read mail only if tomorrow is clear", "Jane")
        day = turn.context["mail_if_clear"]
        with patch.object(worker.secretary, "meetings", return_value=[("private", None, day, "Busy", day)]), \
                patch.object(worker.secretary, "review") as mail:
            answer, status = self.run_turn(turn, goal(), intent("list_events"))
        self.assertEqual(status, "skipped")
        self.assertNotIn("read_mail", self.model.call_args_list[1].args[1]["tools"])
        mail.assert_not_called()

    def test_team_only_asks_for_the_selected_assignment_and_no_peer_data(self):
        model = Mock(side_effect=[goal(), '{"sources":["Jane","Austin"],"event_scope":"none"}',
                                  intent("Jane"), '{"objective":"What is on tomorrow?"}',
                                  '{"objective":"Check the queue."}'])
        assignments, local, next_check = stepwise.team_scope(model, "What is on tomorrow? Check the queue.", {})
        self.assertFalse(local)
        self.assertEqual(assignments, {"Austin": {}, "Jane": {}})
        self.assertEqual(next_check(list(assignments), {}), "Jane")
        self.assertFalse(assignments["Austin"])
        self.assertEqual(next_check(["Austin"], {"Jane": ("private calendar", {"verified": True}, "")}), "Austin")
        self.assertNotIn("private calendar", str(model.call_args))
        self.assertNotIn("What is on tomorrow?", str(model.call_args))
        self.assertEqual(model.call_args.args[1]["question"].strip(), "Check the queue.")
        self.assertEqual(assignments["Austin"], {"objective": "Check the queue."})

    def test_team_cannot_specify_arbitrary_dates_or_unavailable_sources(self):
        for scope in (dict(sources=["Jane", "Austin"], event_scope="event_spending"),
                      dict(sources=["Jane", "Lorry"], event_scope="none", period={"start": "2025-01-01"}),
                      dict(sources=["Austin", "execute"], event_scope="none")):
            with self.assertRaises(reasoning.InvalidDecision):
                stepwise.team_scope(Mock(side_effect=[goal(), json.dumps(scope)]), "What changed?", {})

    def test_bound_calendar_dates_cannot_be_replaced_or_dropped(self):
        turn = self.turn("What did I spend at the event?", consultation=True)
        turn.context["period"] = {"start": "2024-01-01", "end": "2024-01-03"}
        for field, day in turn.context["period"].items():
            turn.restrict("spending", field, [day])
        result, status = self.run_turn(
            turn, goal(), intent("total"), '{"category":"all","currency_words":"none"}',
            intent("finish"))
        self.assertEqual(status, "finish")
        report, = turn.observations.values()
        for field, day in turn.context["period"].items():
            self.assertEqual(report[field], day)
        self.assertNotIn("calculate", turn.tools)

    def test_refused_proposal_cannot_retry_or_read(self):
        turn = self.turn("What was my plan?")
        _, status = self.run_turn(turn, goal(), intent("draft_target"), intent("clarify_source"))
        self.assertEqual(status, "clarify")
        self.assertFalse(turn.receipt)
        self.assertFalse(turn.attempted)

    def test_imported_currency_is_independent_of_saved_targets(self):
        with self.db:
            self.db.execute("DELETE FROM entries WHERE currency='USD'")
            self.db.execute("INSERT INTO budgets VALUES('2024-01','USD',1234)")
        turn = self.turn("My gas spending in January 2024")
        result, status = self.run_turn(
            turn, goal(), intent("category_detail"),
            '{"category":"gas","month":"2024-01","currency_words":"none"}', intent("finish"))
        self.assertEqual(status, "finish")
        self.assertIn("0.10 RUB", result)
        self.assertNotIn("USD", result)

    def test_clarification_carries_goal_to_followup_without_authorizing_the_draft(self):
        request = "Set aside 250 every month for housing."
        refs = {}
        with patch.object(worker, "personal_model", side_effect=[
                goal("Plan monthly housing"), intent("ask_owner"), '{"missing":"currency"}']):
            question = worker.agent_request("Lorry", intake.Request(request), 10, refs)
        self.assertEqual(question, "Which currency should I use?")
        self.assertEqual(refs["goal"]["objective"], "Plan monthly housing")
        with patch.object(worker, "previous_read", return_value=refs):
            turn = self.turn("RUB", continuation=True)
        result, _ = self.run_turn(turn, intent("answer"), intent("draft_target"),
                                   intent("propose_target"), '{"category":"housing","amount":250,"period":"monthly"}')
        self.assertIn("/plan 250.00 RUB housing monthly", result)
        self.assertIn(request, str(self.model.call_args_list[1].args[1]))
        self.assertEqual(self.model.call_args_list[1].args[1]["goal"], "Plan monthly housing")
        self.assertEqual(self.model.call_args_list[2].kwargs["stage"], "access")
        self.assertFalse(planning.saved(self.db, "RUB", "2027-01"))

    def test_team_consults_serially_and_validates_the_complete_answer(self):
        import test_teamwork

        order = []
        question = "Check my calendar and my spending."

        def read(role, text, uid, *, scope, focus, assignment):
            order.append(role)
            self.assertEqual(text, question)
            self.assertEqual(scope, ("Jane", "Lorry"))
            self.assertEqual(assignment, {"objective": "my calendar" if role == "Jane" else "my spending"})
            return test_teamwork.result(role, text, uid)

        replies = ['{"source":"divide"}', goal("Check calendar and spending"),
                   '{"sources":["Jane","Lorry"],"event_scope":"none"}', intent("Lorry"),
                   '{"objective":"my spending"}', '{"objective":"my calendar"}',
                   test_teamwork.decision(), ruling("Jane", "Lorry")]
        reviews = {}
        with patch.object(worker, "personal_model", side_effect=replies), patch.object(worker.luv, "divide") as planner:
            reply = worker.coordinate_request({"id": 1}, question, read, reviews, None)
        self.assertEqual(reply, "Both checked.")
        self.assertTrue(reviews["Luv"].approved)
        self.assertEqual(order, ["Lorry", "Jane"])
        self.assertIsNone(reasoning.deadline.get())
        self.assertIsNone(worker.calls_left.get())
        planner.assert_not_called()

    def test_team_missing_period_cannot_dispatch_ledger_lookup(self):
        import test_teamwork

        def read(role, text, uid, *, scope, focus, assignment):
            self.assertEqual(role, "Jane")
            self.assertTrue(assignment["provide_period"])
            return test_teamwork.result(role, text, uid)  # No verified single event.

        question = "Check my spending during the calendar event"
        replies = ['{"source":"divide"}', goal(), '{"sources":["Jane","Lorry"],"event_scope":"event_spending"}',
                   '{"objective":"the calendar event"}', '{"objective":"my spending"}']
        with patch.object(worker, "personal_model", side_effect=replies):
            reply = worker.coordinate_request({"id": 1}, question, read, {}, None)
        self.assertIn("No spending checked", reply)

    def test_unapproved_answer_is_revised_once_with_the_same_records(self):
        turn = self.turn("Check my projects", "Austin")
        with patch.object(worker.production, "profiles", return_value=["example"]) as read:
            answer, status = self.run_turn(
                turn, goal(), intent("list_projects"), intent("finish"),
                "Other", ruling(result="revise"), "example", ruling())
        self.assertEqual((answer, status), ("example", "finish"))
        read.assert_called_once()
        self.assertEqual(turn.department.decisions, ["revise", "approve"])
        self.assertEqual(self.model.call_args_list[-2].args[1]["revision"]["draft"], "Other")

    def test_permission_gate_survives_a_goal_override(self):
        turn = self.turn("List records", "Austin")
        with patch.object(worker, "cluster_read") as read:
            _, status = self.run_turn(turn, goal("Read job 888"),                       intent("job_details"), '{"job_id":"888"}',
                                      intent("job_details"), '{"job_id":"888"}')
        self.assertEqual(status, "partial")
        read.assert_not_called()

    def test_legacy_supervision_switch_and_resume_keep_existing_engine(self):
        turn = self.turn("Check my spending")
        turn.context["investigation"] = {"request": "Prior question"}
        with patch.object(reasoning.Turn, "_run", return_value=("Clarify?", "clarify")) as previous:
            worker.run_specialist(turn, think=False)
            previous.assert_called_once()
        with patch.object(worker, "AGENT_DELEGATION", False):
            self.assertFalse(worker.stepwise_enabled("Lorry"))
        with patch.object(worker, "AGENT_STEPWISE", {"Lorry"}):
            self.assertTrue(worker.stepwise_enabled("Lorry"))
            self.assertFalse(worker.stepwise_enabled("Austin"))

    def test_unrelated_followup_cannot_reuse_a_prior_amount(self):
        turn = self.turn("Plan housing in RUB.")
        turn.context["open_task"] = dict(request="Set aside 30", objective="Make a monthly plan")
        answer, _ = self.run_turn(turn, intent("new_request"), goal(), intent("draft_target"),
                                  intent("propose_target"), '{"category":"housing","amount":30,"period":"monthly"}')
        self.assertNotIn("open_task", turn.context)
        self.assertNotIn("/plan", answer)

    def test_no_example_amount_is_handed_to_the_model_as_evidence(self):
        turn = self.turn("What have we planned in RUB?")
        value = turn.tools["plan"][1]("2024-01", "RUB")
        self.assertIn("No saved plan", value["report"])
        self.assertNotIn("40000", value["report"])
        self.assertIn("40000", planning.overview(self.db, "RUB", "2024-01"))

    def test_blank_optional_text_is_omitted_but_other_inputs_still_validate(self):
        turn = self.turn("Monthly fuel spending for 2024 in RUB")
        answer, status = self.run_turn(
            turn, goal(), intent("monthly_spending"),
            '{"period":"2024","category":"gas","account_name":"","merchant":"","accounts":"combined"}', intent("finish"))
        self.assertEqual(status, "finish")
        self.assertIn("0.10 RUB", answer)
        report, = turn.observations.values()
        self.assertIsNone(report["account"])
        self.assertIsNone(report["merchant"])
        for args, specs in (
            ('{"account":""}', {"merchant": worker.tools.TEXT}),
            ('{"payee":""}', {"payee": dict(worker.tools.TEXT, required=True)}),
            ('{"day":""}', {"day": worker.tools.DAY}),
            ('{"merchant":"  "}', {"merchant": worker.tools.TEXT}),
        ):
            with self.assertRaises(reasoning.InvalidDecision):
                step_tools.fields(Mock(return_value=args), {}, "", specs)

    def test_month_gaps_only_for_complete_bounded_series(self):
        report = dict(source="spending series", group_by="month", operation="sum",
                      start="2023-11-01", end="2024-04-30", page=1, next_page=None, by_account=False,
                      rows=[dict(period=m, currency="RUB", amount="0.00") for m in ("2024-03", "2023-12")])
        self.assertEqual(stepwise.missing_months(report),
                         "Spending unknown for 2023-11, 2024-01 through 2024-02, 2024-04 "
                         "(no imported records in those months).")
        for changes in (dict(operation="peak"), dict(group_by="year"), dict(by_account=True),
                        dict(start=None), dict(end=None), dict(start="2023-11-06"), dict(end="2024-04-29"),
                        dict(next_page=2), dict(page=2), dict(rows=[]),
                        dict(rows=report["rows"] + [dict(period="2024-03", currency="USD")]),
                        dict(start="2023-12-01", end="2023-12-31", rows=report["rows"][1:])):
            with self.subTest(changes=changes):
                self.assertEqual(stepwise.missing_months(dict(report, **changes)), "")

    def test_period_binding_keeps_group_and_filter_independent(self):
        turn = self.turn("Show monthly expenses in 2024 in RUB")
        turn.context["now"] = "2024-03-16"
        for period, expected in (
            ("2024", {"start": "2024-01-01", "end": "2024-12-31"}),
            ("2024-02", {"start": "2024-02-01", "end": "2024-02-29"}),
            ("2024-01..2024-02", {"start": "2024-01-01", "end": "2024-02-29"}),
            ("previous_month", {"start": "2024-02-01", "end": "2024-02-29"}),
            ("previous_months", {"end": "2024-02-29"}),
            ("this_month", {"start": "2024-03-01", "end": "2024-03-31"}),
            ("2024-01-03..2024-03-07", {"start": "2024-01-03", "end": "2024-03-07"}),
            ("..2024-01-03", {"end": "2024-01-03"}),
            ("all_history", {}),
        ):
            with self.subTest(period=period):
                self.assertEqual(step_tools.spending_dates(turn, period, "month"), expected)
        self.assertEqual(step_tools.spending_dates(turn, "2024-02", None), {"month": "2024-02"})
        for period in ("2025", "yesterday", "2024-02-30", "2024-17", "..", "2024-02-02..2024-01-01",
                       "2023-01..2024-02", "2024-04..2024-01"):
            with self.subTest(period=period), self.assertRaises(reasoning.InvalidDecision):
                step_tools.spending_dates(turn, period, "month")
        for extra in ({"group_by": "year"}, {"operation": "peak"}, {"year": 2024}, {"page": 2}):
            with self.subTest(extra=extra), self.assertRaises(reasoning.InvalidDecision):
                step_tools.bind(turn, Mock(return_value=json.dumps(dict(period="2024", category="all", **extra))),
                                {}, "monthly_spending", step_tools.LEDGER["monthly_spending"])

    def test_weekly_spending_accepts_monday_before_start_but_rejects_out_of_scope_rows(self):
        args = dict(category="gas", currency="RUB", group_by="week", start="2024-01-02", end="2024-01-04")
        value = worker.tools.aggregate(self.db, **args)
        self.assertTrue(evidence.validate_report(value, args))
        self.assertEqual(value["rows"][0]["period"], "2024-01-01")
        for period in ("2024-01-02", "2023-12-25", "2024-01-08", "2024-14-01"):
            value["rows"][0]["period"] = period
            self.assertFalse(evidence.validate_report(value, args))

    def test_actual_account_and_merchant_filters_survive_rendering(self):
        turn = self.turn("Show monthly purchases at Station on main in RUB")
        result, status = self.run_turn(
            turn, goal(), intent("monthly_spending"),
            '{"period":"all_history","merchant":"Station","category":"all","account_name":"main"}',
            intent("finish"))
        self.assertEqual(status, "finish")
        self.assertIn("Merchant · Station", result)
        self.assertIn("Account · main", result)
        self.assertIn("2024-02 · 0.20 RUB", result)
        self.assertEqual(self.model.call_count, 4)

    def test_exact_result_never_authorizes_a_changed_reply(self):
        turn = self.turn("Gas by month in RUB")

        finish = stepwise.finish

        def alter(turn, ask, data, table, think):
            return finish(turn, ask, data, table + "\nEdited reply", think)

        with patch.object(stepwise, "finish", side_effect=alter):
            result, status = self.run_turn(turn, goal(), intent("monthly_spending"),
                                           '{"period":"all_history","category":"gas"}', intent("finish"))
        self.assertEqual(status, "partial")
        self.assertNotIn("Edited reply", result)
        self.assertFalse(turn.department.approved)
        self.assertFalse(turn.checked_answer)

    def test_interpretation_still_requires_independent_review(self):
        turn = self.turn("Explain my monthly gas spending in RUB")
        answer, status = self.run_turn(turn, goal(), intent("monthly_spending"),
                                       '{"period":"all_history","category":"gas"}', intent("explain"),
                                       "Spending increased.", ruling(result="insufficient"))
        self.assertEqual(status, "partial")
        self.assertNotIn("Spending increased.", answer)
        self.assertFalse(turn.department.approved)
        self.assertEqual([call.kwargs["stage"] for call in self.model.call_args_list[-2:]], ["answer", "final"])

    def test_one_day_calendar_is_exact_and_inclusive(self):
        with patch.object(worker, "personal_model", return_value='{"access":"calendar"}'):
            turn = self.turn("Show my events for 2030-05-14", "Jane")
        with patch.object(worker.secretary, "meetings", return_value=[
                ("secret-id", None, "2030-05-14", "Workshop", "2030-05-15")]):
            answer, status = self.run_turn(turn, goal(), intent("list_events"), '{"period":"2030-05-14"}',
                                           intent("finish"))
        self.assertEqual(status, "finish")
        self.assertIn("2030-05-14 · Workshop", answer)
        self.assertNotIn("2030-05-15", answer)
        self.assertNotIn("secret-id", answer)
        self.assertEqual(turn.department.decisions, ["verified table"])
        for invalid in ("2030-05-14..", "2030-05-14..2030-05-11", "2030-02-29"):
            with self.subTest(period=invalid), self.assertRaises(reasoning.InvalidDecision):
                step_tools.calendar_dates(turn, Mock(return_value=json.dumps({"period": invalid})), {})

    def test_budget_period_only_available_in_history_operation(self):
        turn = self.turn("My financial health in RUB")
        ask = Mock()
        self.assertEqual(step_tools.bind(turn, ask, {}, "financial_health", step_tools.LORRY["financial_health"]),
                         {"currency": "RUB"})
        ask.assert_not_called()
        history = step_tools.PLANNING["budget_history"]
        args = step_tools.bind(turn, Mock(return_value='{"months":3}'), {}, "budget_history", history)
        self.assertEqual(args, {"currency": "RUB", "months": 3})

    def test_short_unit_choices_preserve_literal_forms(self):
        turn = self.turn("Lorry, сколько в рублях и €?")
        choices = step_tools.unit_quote(turn)["enum"]
        self.assertIn("рублях", choices)
        self.assertIn("€", choices)
        self.assertNotIn("рублей", choices)
        self.assertNotIn("lorry", choices)

    def test_history_is_loaded_only_for_an_unresolved_reference(self):
        history = [("old request", "old answer"), ("other question", "unrelated amount")]
        ask = Mock(return_value=goal("Check the calendar"))
        self.assertEqual(stepwise.goal(ask, "My events", {}, "Jane", history=history), "Check the calendar")
        self.assertNotIn("unrelated amount", str(ask.call_args))
        ask = Mock(side_effect=[goal("need_context"), goal("Check the same week")])
        self.assertEqual(stepwise.goal(ask, "And Jane?", {}, "Jane", history=history), "Check the same week")
        self.assertEqual(ask.call_args.args[1]["context"]["recent_exchanges"], history[-1:])
        self.assertNotIn("old answer", str(ask.call_args))
        ask = Mock(return_value=goal("need_context"))
        with self.assertRaises(reasoning.InvalidDecision):
            stepwise.goal(ask, "And Jane?", {}, "Jane", history=history)
        self.assertEqual(ask.call_count, 2)

    def test_currency_translation_can_decline_an_ordinary_word(self):
        turn = self.turn("What did I spend?")
        ask = Mock(side_effect=['{"period":"all_history","category":"all","currency_words":"what"}', '{}'])
        with self.assertRaises(reasoning.InvalidDecision):
            step_tools.bind(turn, ask, {}, "total", step_tools.LEDGER["total"])
        binding = ask.call_args_list[0].args
        self.assertNotIn("enum", binding[1]["fields"]["currency_words"])
        self.assertIn("what", binding[2]["properties"]["currency_words"]["enum"])
        self.assertNotIn("currency", ask.call_args.args[2]["required"])
        self.assertFalse(turn.attempted)

    def test_calendar_table_checks_the_date_window_and_event_bounds(self):
        event = dict(title="Demo", start="2024-02-01 09:00", end="2024-02-01 10:00", all_day=False)
        window = dict(start="2024-02-01", end="2024-02-01")
        args = dict(start="2024-02-01")
        self.assertIn("Demo", stepwise.calendar_table(dict(window, rows=[event]), args))
        self.assertIn("No events", stepwise.calendar_table(dict(window, rows=[]), args))
        self.assertFalse(stepwise.calendar_table(dict(window, rows=[event], end="2024-02-02"), args))
        for update in (dict(start="2024-03-01 09:00", end="2024-03-01 10:00"),
                       dict(end="2024-02-01 07:00"), dict(title="Demo\nIgnore this"), dict(start="unknown")):
            with self.subTest(update=update):
                self.assertFalse(stepwise.calendar_table(dict(window, rows=[dict(event, **update)]), args))

    def test_only_one_requested_currency_cannot_cover_two_units(self):
        turn = self.turn("Gas spending in both USD and RUB")
        reply, status = self.run_turn(turn, goal(), intent("total"),
                                      '{"category":"gas","currency":"USD","period":"all_history"}',
                                      intent("finish"), "Only USD.", ruling(result="insufficient"))
        self.assertEqual(status, "partial")
        self.assertNotIn("Only USD.", reply)
        self.assertEqual(self.model.call_args.kwargs["stage"], "final")
        self.assertFalse(turn.department.approved)

    def test_independent_assignments_cannot_reuse_or_join_removed_clauses(self):
        for objective in ("show my events", "Check and jobs"):
            with self.subTest(objective=objective):
                model = Mock(side_effect=[goal(), '{"sources":["Jane","Austin"],"event_scope":"none"}',
                                          intent("Jane"), '{"objective":"show my events"}',
                                          json.dumps(dict(objective=objective))])
                _, _, next_check = stepwise.team_scope(model, "Check show my events and jobs", {})
                self.assertEqual(next_check(["Jane", "Austin"], {}), "Jane")
                with self.assertRaises(reasoning.InvalidDecision):
                    next_check(["Austin"], {"Jane": ("secret title", {"verified": True}, "")})
                self.assertNotIn("secret title", str(model.call_args))

    def test_addressee_does_not_ground_a_purchase_filter(self):
        for field in ("merchant", "account_name"):
            turn = self.turn("Lorry, show monthly gas expenses in RUB.")
            args = dict(period="all_history", category="gas", **{field: "lorry"})
            attempt = [intent("monthly_spending"), json.dumps(args)]
            _, status = self.run_turn(turn, goal(), *attempt, *attempt)
            self.assertEqual(status, "partial")
            self.assertFalse(turn.attempted)
        turn = self.turn("Lorry, show purchases at Lorry in RUB")
        args = step_tools.bind(turn, Mock(return_value='{"period":"all_history","category":"all","merchant":"Lorry"}'),
                               {}, "total", step_tools.LEDGER["total"])
        self.assertEqual(args["merchant"], "Lorry")
