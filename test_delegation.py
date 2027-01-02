"""Scripted local model responses for hierarchical investigation tests."""
import json
import unittest
from unittest.mock import Mock, patch

import delegation
import evidence
from monitor import diagnostics
import reasoning
import worker


def plan(goal, *tools, intent="investigate", months=(), pages=False):
    steps = [dict(source=k, after="none", all_pages=pages) for k in tools]
    return json.dumps(dict(goals=[goal], scope=dict(intent=intent, months=list(months), steps=steps)))


def lead(*tools, intent="lookup", **options):
    result = json.loads(plan("Check the request", *tools, intent=intent))
    result["scope"].update(options)
    return json.dumps(result)


def intent(name, *, by_account=False, month_scope="other", filters=(), group_by="none"):
    if name in ("aggregate", "spending", "spending_overview", "budget"):
        return json.dumps(dict(choice=name, by_account=by_account, month_scope=month_scope,
                               filters=list(filters), group_by=group_by))
    return json.dumps(dict(choice=name))


def draft_plan(name):
    return [intent("draft"), intent(name)]


def finance_read(tool, answer, *bindings, **scope):
    return [intent(tool, **scope), *bindings, judge(), answer, ruling()]


def reviewed(tool, answer, *bindings):
    return [intent(tool), *bindings, judge(), answer, ruling()]


SOURCES = {"Lorry": "financial_records", "Jane": "mail_calendar_tasks", "Austin": "cluster_projects"}


def named_routes(role="Lorry"):
    """Pin the coordinator's response for specialist-only tests."""
    return patch.object(worker.luv, "select", return_value=SOURCES[role])


def scripted(*sources, role="Austin", arguments=None, answer=None, **scope):
    """Fixture with an explicit plan. Echo only fresh data in adapter tests."""
    def respond(system, data, schema, *, stage, think):
        if stage == "route":
            return json.dumps(dict(source=SOURCES[role]))
        if stage == "intent":
            return intent(sources[0] if len(sources) == 1 else "divide", **scope)
        if stage == "progress":
            return intent("next")
        if stage == "goal":
            return lead(*sources)
        if stage == "bind":
            return json.dumps((arguments or {}).get(data["assignment"], {}))
        if stage == "assistant":
            return finding(*data["sources"])
        if stage == "verify":
            return judge(*data["sources"])
        if stage == "answer":
            for value in data["observations"].values():
                if isinstance(value, dict) and value.get("source") == "spending totals" and not answer:
                    return ", ".join(f"{r['amount']} {r['currency']}" for r in value["rows"]) or "No matching purchases."
            return answer or "\n".join(map(str, data["observations"].values()))
        if stage == "final":
            return ruling(*data["required"])
        raise AssertionError(stage)
    return respond


def lookup(tool, summary="", **fields):
    steps = [] if tool in ("chat", "clarify", "propose_target") else [dict(source=tool, after="none", all_pages=False)]
    scope = dict(intent="chat" if tool == "chat" else "lookup", months=[], steps=steps)
    return json.dumps(dict(tool=tool, summary=summary, scope=scope, **fields))


def finding(*refs, text="Source checked."):
    return json.dumps(dict(finding=text, uncertainty="", citations=list(refs or ("R1",))))


def ruling(*refs, result="approve", reason="Checked.", score=90):
    return json.dumps(dict(ruling=result, score=score, reason=reason, citations=list(refs or ("R1",))))


def judge(*refs):
    return json.dumps(dict(verdict="complete", coverage={"G1": list(refs or ("R1",))}, reason="Checked."))


def select(source):
    return json.dumps(dict(tool=source, final_read=True))


class Departments(unittest.TestCase):
    def turn(self, role="Austin"):
        turn = reasoning.Turn("Investigate the delay", "Lead", supervisor_role=role,
                              department=delegation.Department(role), review_capacity=13312)
        turn.enable_review()
        turn.context["recent_exchanges"] = [["Private history", "Old answer"]]
        return turn

    def test_single_source_contexts_and_exact_draft_approval(self):
        for role, first, second in [("Austin", "jobs", "quota"), ("Jane", "calendar", "tasks"),
                                    ("Lorry", "plan", "transactions")]:
            with self.subTest(role=role):
                turn = self.turn(role)
                turn.register(first, "First check", lambda: "First evidence")
                turn.register(second, "Second check", lambda: "Second evidence")
                forbidden = Mock(side_effect=AssertionError("No proposals"))
                turn.register("draft", "Propose change", forbidden)
                turn.stops.add("draft")
                ask = Mock(side_effect=[plan("Find the cause", first, second), select(first), select(second),
                                        finding("R1", text="Note A"), finding("R2", text="Note B"),
                                        judge("R1", "R2"), "A careful reply.", ruling("R1", "R2")])
                with diagnostics.trace(role, 1):
                    text, status = turn.run(ask, think=True)
                self.assertEqual((text, status), ("A careful reply.", "finish"))
                self.assertTrue(evidence.report(turn, status, text)["verified"])
                self.assertFalse(evidence.report(turn, status, "Changed reply.")["verified"])
                calls = ask.call_args_list
                self.assertEqual([c.kwargs["stage"] for c in calls], [
                    "goal", "select", "select", "assistant", "assistant", "verify", "answer", "final"])
                self.assertNotIn("draft", calls[0].args[1]["sources"])
                self.assertEqual(list(calls[1].args[1]["tools"]), [first, second])
                self.assertEqual(list(calls[2].args[1]["tools"]), [second])
                for pos, tool, ref, raw in [(3, first, "R1", "First evidence"), (4, second, "R2", "Second evidence")]:
                    data = calls[pos].args[1]
                    self.assertEqual(data["assignment"], tool)
                    self.assertEqual(data["observations"], {ref: raw})
                    self.assertNotIn("Private history", str(data))
                    self.assertNotIn("Note A", str(data))
                    self.assertNotIn("tools", data)
                    self.assertFalse(calls[pos].kwargs["think"])
                for call in calls[5:7]:
                    self.assertEqual(set(call.args[1]["assistant_reports"]), {first, second})
                self.assertNotIn("assistant_reports", calls[-1].args[1])
                self.assertNotIn("Note A", str(calls[-1]))
                self.assertEqual(calls[-1].args[1]["draft"], text)
                self.assertEqual(calls[-1].args[1]["observations"], calls[5].args[1]["observations"])
                self.assertNotIn("Private history", str(calls[-1]))
                self.assertNotIn("Note A", str(diagnostics.snapshot()))
                self.assertNotIn("Note A", str(evidence.checkpoint(turn, status, text)))
                forbidden.assert_not_called()

    def test_assistants_have_no_action_authority_and_must_cite_only_their_records(self):
        for bad in ["", "{}", finding("R9"), finding("R1", "R1"), finding(text=" "),
                    json.dumps(dict(json.loads(finding()), tool="approve"))]:
            turn = self.turn()
            turn.register("jobs", "Queue", lambda: "pending")
            ask = Mock(side_effect=[plan("Check", "jobs"), select("jobs"), bad])
            text, status = turn.run(ask, think=False)
            self.assertEqual(status, "partial")
            self.assertFalse(evidence.report(turn, status, text)["verified"])
            self.assertEqual(ask.call_count, 3)

    def test_invalid_final_never_publishes_candidate_or_correction(self):
        for bad in ["", "{", ruling("R2"), ruling("R1", "R1"), ruling(result="insufficient", reason="private"),
                    ruling(result="invalid"), json.dumps(dict(json.loads(ruling()), command="write"))]:
            turn = self.turn()
            turn.register("jobs", "Queue", lambda: "pending")
            ask = Mock(side_effect=[plan("Check", "jobs"), select("jobs"), finding(), judge(), "private draft", bad])
            text, status = turn.run(ask, think=False)
            self.assertEqual(status, "partial")
            self.assertNotIn("private", text)
            self.assertFalse(evidence.report(turn, status, text)["verified"])
            self.assertFalse(turn.checked_answer)

    def test_one_revision_has_its_own_review_and_never_replays_a_tool(self):
        for final, expected in [("approve", "finish"), ("revise", "partial")]:
            turn = self.turn()
            read = Mock(return_value="pending")
            turn.register("jobs", "Queue", read)
            ask = Mock(side_effect=[plan("Check", "jobs"), select("jobs"), finding(), judge(),
                                    "Rejected text", ruling(result="revise", reason="Explain scope"),
                                    "Corrected answer", ruling(result=final)])
            text, status = turn.run(ask, think=False)
            self.assertEqual(status, expected)
            self.assertNotIn("Rejected text", text)
            self.assertEqual("Corrected answer" in text, final == "approve")
            self.assertEqual(ask.call_args_list[-2].args[1]["revision"]["correction"], "Explain scope")
            self.assertEqual(ask.call_args.args[1]["draft"], "Corrected answer")
            read.assert_called_once()

    def test_deterministic_validation_prevents_rubber_stamp(self):
        turn = self.turn()
        turn.register("jobs", "Queue", lambda: "42|RUNNING\n43|PENDING")
        ask = Mock(side_effect=[plan("Check", "jobs"), select("jobs"), finding(), judge(),
                                "Job 42 is pending.", "Job 42 is running.", ruling()])
        self.assertEqual(turn.run(ask, think=False), ("Job 42 is running.", "finish"))
        self.assertEqual([c.kwargs["stage"] for c in ask.call_args_list[-3:]], ["answer", "answer", "final"])

    def test_targeted_recheck_keeps_unaffected_report(self):
        turn = self.turn()
        turn.plan_first = True
        jobs = Mock(return_value="pending")
        quota = Mock(return_value="exceeded")
        turn.register("jobs", "Queue", jobs)
        turn.register("quota", "Quota", quota)
        ask = Mock(side_effect=[intent("divide"), plan("Find cause", "jobs"), finding(), judge(),
                                "Initial guess", ruling(result="investigate", reason="Check quota"),
                                json.dumps(dict(source="quota", after="none")), finding("R2"), judge("R1", "R2"), "Quota exceeded.",
                                ruling("R1", "R2")])
        self.assertEqual(turn.run(ask, think=False), ("Quota exceeded.", "finish"))
        self.assertEqual(ask.call_args_list[6].args[1]["gap"], "Check quota")
        self.assertEqual(set(ask.call_args_list[-2].args[1]["assistant_reports"]), {"T1", "T2"})
        self.assertNotIn("assistant_reports", ask.call_args.args[1])
        self.assertNotIn("Initial guess", str(ask.call_args))
        jobs.assert_called_once()
        quota.assert_called_once()

    def test_budget_includes_retry_and_resets(self):
        turn = self.turn()
        turn.register("jobs", "Jobs", lambda: "pending")
        with patch.object(worker, "AGENT_MAX_CALLS", 2), patch.object(worker, "model_request",
                side_effect=[worker.ThinkingLimit, plan("Check", "jobs")]) as model:
            answer, status = worker.run_specialist(turn, think=True)
        self.assertEqual(model.call_count, 2)
        self.assertIsNone(worker.calls_left.get())
        self.assertEqual(status, "partial")
        self.assertIn("call limit", answer)
        self.assertFalse(turn.observations)

    def test_missing_scope_requires_repair_before_first_read(self):
        turn = self.turn()
        turn.review = False
        turn.question = "What's waiting?"
        read = Mock(return_value="Pending")
        turn.register("jobs", "Queue", read)
        ask = Mock(side_effect=[select("jobs"), select("jobs")])
        _, status = turn.run(ask, think=False)
        self.assertEqual(status, "clarify")
        read.assert_not_called()

    def test_oversized_helper_and_analyst_input_fail_before_inference(self):
        with patch.object(worker, "AGENT_CONTEXT_SIZE", 4096), patch.object(worker.urllib.request, "build_opener") as network:
            for stage, data in [(None, ["x" * 14000]), ("assistant", dict(context={}, observations={"R1": "x" * 14000}))]:
                self.assertFalse(worker.model_request("Check", data, False, think=False, stage=stage))
            network.assert_not_called()

    def test_invalid_plan_does_not_grant_access(self):
        for tool in ("unregistered", "draft"):
            turn = self.turn()
            turn.register("jobs", "Queue", lambda: "pending")
            turn.register("draft", "Propose", Mock(side_effect=AssertionError))
            turn.stops.add("draft")
            ask = Mock(side_effect=[plan("Check", tool), select("draft"), select("draft")])
            self.assertNotEqual(turn.run(ask, think=False)[1], "finish")
            self.assertFalse(turn.observations)

    def test_short_lookups_require_approval_and_actions_keep_receipts(self):
        turn = self.turn()
        turn.review = False
        turn.question = "Lookup"
        turn.register("jobs", "Queue", lambda: "Pending.")
        ask = Mock(side_effect=[lookup("jobs", final_read=True), "Pending.", ruling()])
        self.assertEqual(turn.run(ask, think=False), ("Pending.", "finish"))
        self.assertEqual([c.kwargs["stage"] for c in ask.call_args_list], ["select", "answer", "final"])
        turn = self.turn()
        turn.register("check", "Read", lambda: "Checked")
        turn.actions["save"] = ("Bound action", lambda: "Receipt")
        ask = Mock(side_effect=['{"tool":"check"}', '{"tool":"save"}'])
        self.assertEqual(turn.run(ask, think=False), ("Receipt", "finish"))
        self.assertEqual([c.kwargs["stage"] for c in ask.call_args_list], ["select", "select"])
        self.assertNotIn("save", ask.call_args_list[0].args[1]["tools"])
