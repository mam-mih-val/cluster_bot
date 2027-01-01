"""Script the model boundary while exercising actual review, packing and budgeting."""
import json
import unittest
from unittest.mock import Mock, patch

import evidence
import reasoning
import worker
from monitor import diagnostics
from reasoning import Turn


def decision(tool, **kwargs):
    return json.dumps(dict(tool=tool, **kwargs))


def complete(*refs, **kwargs):
    return json.dumps(dict(verdict="complete", reason="Checked.", coverage={"G1": refs}, **kwargs))


PLAN = json.dumps(dict(goals=["Find the cause."], hypotheses=["Memory limit", "Timeout"]))
SIMPLE = json.dumps(dict(goals=["Check each source."]))


class InvestigationState(unittest.TestCase):
    def test_hypotheses_carry_citations_and_conflicts_trigger_fresh_read(self):
        turn = Turn("Why did job 321 fail?", "", review=True, supervisor_role="Austin", review_capacity=13000)
        turn.register("queue", "Queue", lambda: "Possibly memory.")
        turn.register("logs", "Logs", lambda: "Inconsistent reports.")
        turn.register("accounting", "Accounting", lambda: "Time limit.")
        first = dict(H1=dict(supports=["R1"], opposes=["R2"]), H2=dict(supports=[], opposes=[]))
        final = dict(H1=dict(supports=[], opposes=["R3"]), H2=dict(supports=["R3"], opposes=[]))
        ask = Mock(side_effect=[PLAN, decision("queue"), decision("logs", final_read=True),
                                complete("R1", "R2", tests=first), decision("accounting", final_read=True),
                                complete("R3", tests=final), "Time limit."])
        self.assertEqual(turn.run(ask, think=True), ("Time limit.", "finish"))
        calls = [c.args[1] for c in ask.call_args_list]
        self.assertEqual(calls[1]["hypotheses"]["H1"]["status"], "untested")
        self.assertEqual(calls[4]["hypotheses"]["H1"]["status"], "conflicting")
        self.assertEqual(calls[4]["sources"]["R2"], "logs")
        self.assertEqual(calls[6]["hypotheses"]["H2"]["status"], "supported")
        self.assertEqual(calls[6]["hypotheses"]["H1"]["status"], "challenged")
        self.assertEqual(turn.supervisor.retries, 1)
        self.assertNotIn("hypotheses", evidence.snapshot(turn, "finish"))

    def test_invalid_hypothesis_citations_fail_closed(self):
        for refs in (["R9"], ["R1", "R1"], [{}]):
            turn = Turn("Why did it fail?", "", review=True, supervisor_role="Austin")
            turn.register("logs", "Logs", lambda: "Check failed")
            tests = dict(H1=dict(supports=refs, opposes=[]), H2=dict(supports=[], opposes=[]))
            ask = Mock(side_effect=[PLAN, decision("logs", final_read=True), complete("R1", tests=tests)])
            self.assertEqual(turn.run(ask, think=True)[1], "unavailable")
            self.assertEqual(turn.supervisor.assessments, {})

    def test_unsupported_cause_cannot_be_confirmed(self):
        turn = Turn("Why did it fail?", "", review=True, supervisor_role="Austin")
        turn.register("logs", "Logs", lambda: "Unknown")
        tests = dict.fromkeys(["H1", "H2"], dict(supports=[], opposes=[]))
        ask = Mock(side_effect=[PLAN, decision("logs", final_read=True), complete("R1", tests=tests),
                                "Cause unknown."])
        self.assertEqual(turn.run(ask, think=True)[1], "partial")

    def test_months_read_but_only_one_cited(self):
        turn = Turn("Compare January and February 2025", "", review=True, supervisor_role="Lorry")
        turn.required_months.update(("2025-01", "2025-02"))
        turn.register("monthly", "Totals", lambda month: dict(month=month), month={"type": "string"})
        ask = Mock(side_effect=[SIMPLE, decision("monthly", arguments=dict(month="2025-01")),
                                decision("monthly", arguments=dict(month="2025-02"), final_read=True),
                                complete("R1"), "January only."])
        self.assertEqual(turn.run(ask, think=True)[1], "partial")
        self.assertEqual(turn.supervisor.verdict, "partial")
        self.assertEqual(ask.call_args_list[3].args[1]["required_citations"], [["R1"], ["R2"]])

    def test_ledger_reconciliation_and_scope(self):
        page = dict(source="imported ledger", currency="RUB", signed_total="-12.40", matched=2,
                    page=1, rows=[dict(id=1, signed_amount="-10.00")], next_page=2)
        second = dict(page, page=2, rows=[dict(id=2, signed_amount="-2.40")], next_page=None)
        self.assertFalse(evidence.page_conflicts({"one": [page, second]}))
        self.assertFalse(evidence.page_conflicts({"one": [page], "two": [dict(second, currency="USD")]}))
        for changed in (dict(second, matched=3), dict(second, rows=page["rows"]),
                        dict(second, rows=[dict(id=2, signed_amount="-2.39")])):
            self.assertTrue(evidence.page_conflicts({"one": [page, changed]}))

    def test_changed_page_totals_override_complete_verdict(self):
        turn = Turn("List all entries", "", review=True, supervisor_role="Lorry")
        turn.exhaustive_tools.add("entries")
        turn.register("entries", "List", lambda page=1: dict(rows=[page], page=page, matched=page+1,
                      next_page=2 if page == 1 else None), page={"type": "integer", "minimum": 1, "maximum": 100})
        ask = Mock(side_effect=[SIMPLE, decision("entries", final_read=True), complete("R1", "R2"),
                                "Could not confirm the total."])
        reply, status = turn.run(ask, think=True)
        self.assertEqual(status, "partial")
        self.assertIn("scope changed", reply)
        self.assertEqual(turn.supervisor.verdict, "contradiction")

    def test_invalid_report_is_never_usable(self):
        report = dict(source="monthly spending", month="2025-01", currency="RUB",
                      categories={"rent": dict(amount="1,234.56", essential=True)},
                      total="1,234.56", essentials="1,234.56")
        self.assertTrue(evidence.validate_report(report, {}))
        for bad in [dict(report, total="1,234.55"), dict(report, essentials="0.00"),
                    dict(report, month="2025-03"), dict(report, currency="USD")]:
            turn = Turn("Compare totals", "")
            turn.register("summary", "Totals", lambda **kw: bad)
            turn.read("summary", dict(month="2025-01", currency="RUB"))
            self.assertFalse(turn.usable)
            self.assertEqual(turn.failures, ["summary"])

    def test_log_middle_survives_compaction(self):
        log = "Start\n" + "running\n" * 900 + "FATAL disk quota for job 321\n" + "waiting\n" * 900 + "End"
        data = dict(question="Why did job 321 stop?", context={}, observations={"log": log})
        result = reasoning.compact("system", data, 1200)["observations"]["log"]
        self.assertTrue(result.startswith("Start"))
        self.assertIn("FATAL disk quota for job 321", result)
        self.assertTrue(result.endswith("End"))
        self.assertIn("[partial result]", result)

    def test_row_priority_preserves_question_match_and_error(self):
        rows = [dict(id=i, note="x"*200) for i in range(10)]
        rows[4]["note"] = "Timeout"
        rows[6]["note"] = "Kalinka"
        data = dict(question="Find Kalinka", context={}, observations={"page": dict(rows=rows)})
        page = reasoning.compact("system", data, 600)["observations"]["page"]
        ids = [row["id"] for row in page["rows"]]
        self.assertTrue({4, 6} <= set(ids))
        self.assertEqual(ids, sorted(ids))
        self.assertGreater(page["omitted_rows"], 0)

    def test_deadline_during_page_one_stops_reads_and_fallback(self):
        turn = Turn("List all jobs", "")
        with patch.object(reasoning, "time") as clock, patch.object(worker, "AGENT_TURN_SECONDS", 5):
            clock.monotonic.return_value = 0
            def slow():
                clock.monotonic.return_value = 6
                return dict(rows=[1], page=1, next_page=2)
            turn.register("jobs", "Jobs", slow, page={"type": "integer", "minimum": 1, "maximum": 100})
            other = Mock()
            turn.register("other", "Other", other)
            with patch.object(worker, "personal_model", side_effect=[decision("jobs"), "{}"]) as model, diagnostics.trace("Austin", 5):
                result, status = worker.run_specialist(turn, think=True)
            self.assertEqual(status, "partial")
            self.assertIn("Time limit", result)
            self.assertEqual([c.kwargs["stage"] for c in model.call_args_list], ["select", "bind"])
            other.assert_not_called()
            self.assertEqual(turn.attempted, {"jobs"})
        self.assertIsNone(reasoning.deadline.get())

    def test_short_budget_uses_fast_mode_and_discards_late_output(self):
        turn = Turn("Why did it fail?", "", review=True, supervisor_role="Austin")
        turn.register("logs", "Logs", Mock())
        with patch.object(reasoning, "time") as clock, patch.object(worker, "AGENT_TURN_SECONDS", 45):
            clock.monotonic.return_value = 0
            def late(*args, **kwargs):
                clock.monotonic.return_value = 46
                return PLAN
            with patch.object(worker, "personal_model", side_effect=late) as model:
                reply, status = worker.run_specialist(turn, think=True)
            self.assertEqual(status, "partial")
            self.assertFalse(model.call_args.kwargs["think"])
            self.assertNotIn("Memory", reply)
            self.assertFalse(turn.attempted)
