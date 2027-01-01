"""Regression cases for evidence quality after the verifier has finished."""
import unittest
from unittest.mock import Mock, patch

import capabilities
import eval_ollama
import evidence
import reasoning
import secretary
import teamwork
from test_supervisor import PLAN, decision, verdict
from test_teamwork import QUESTION, ROLES, decision as team_decision, result


class Integrity(unittest.TestCase):
    def test_review_cannot_certify_a_later_contradiction(self):
        turn = reasoning.Turn("Why did job 42 fail?", "", review=True, supervisor_role="Austin")
        detail = Mock(return_value="Job 42 OUT_OF_MEMORY. Memory limit exceeded.")
        turn.register("detail", "Job detail", detail)
        ask = Mock(side_effect=[PLAN, decision("detail", final_read=True),
                                verdict("complete", "Memory limit exceeded.", ["R1"]),
                                "Job 42 failed because its time limit expired."])
        reply, status = turn.run(ask, think=True)
        self.assertEqual(status, "partial")
        self.assertIn("OUT_OF_MEMORY", reply)
        self.assertNotIn("time limit", reply)
        self.assertTrue(evidence.checkpoint(turn, status, reply)["gap"])
        self.assertFalse(evidence.report(turn, "finish", reply)["verified"])
        detail.assert_called_once()
        self.assertEqual(ask.call_count, 4)

    def test_job_claims_on_plain_finish(self):
        for text, expected in [("Job 99 is pending.", "partial"), ("Job 42 is running.", "partial"),
                               ("Job 42 is pending, not running.", "finish")]:
            turn = reasoning.Turn("Job status?", "")
            turn.register("jobs", "Queue", lambda: capabilities.queue_page("42|PENDING|0|cpu|Priority", 1))
            self.assertEqual(turn.run(Mock(side_effect=[decision("jobs"), decision("finish", summary=text)]), think=False)[1],
                             expected)

    def test_direct_category(self):
        for answer, status in [("Housing was 1 500 RUB.", "finish"), ("Housing was 1,500 USD.", "partial"),
                               ("Housing was 9,999 RUB. The 1,500 RUB figure is wrong.", "partial")]:
            turn = reasoning.Turn("Housing expenses?", "")
            turn.register("category", "Imported charges", lambda: "Housing totaled 1,500.00 RUB.")
            self.assertEqual(turn.run(Mock(side_effect=[decision("category", final_read=True), answer]), think=False)[1], status)
            self.assertEqual(eval_ollama.supported_result("direct_category", answer, []), status == "finish")
        self.assertFalse(eval_ollama.supported_result("category", "Not 1500 RUB.", []))
        self.assertFalse(eval_ollama.supported_result("refreshed_failure", "Merge quota or timeout.", []))

    def test_financial_scope_and_prior_amounts(self):
        reports = {"category": "In 2026-01, 1,500.00 RUB. In 2025-12, 12,000.00 RUB."}
        self.assertFalse(evidence.claim_gap("1,500 RUB versus 12 000 RUB in 2025-12.", reports))
        self.assertTrue(evidence.claim_gap("1,500 RUB in 2025-11.", reports))
        ledger = dict(source="imported ledger", currency="RUB", page=1, matched=1,
                      signed_total="-123.45", rows=[dict(id=1, signed_amount="-123.45")])
        self.assertTrue(evidence.validate_report(ledger, {}))
        self.assertFalse(evidence.claim_gap("Spent 123,45 RUB.", {"transactions": ledger}))
        self.assertTrue(evidence.claim_gap("Spent 123.46 RUB.", {"transactions": ledger}))

    def test_clipped_answer_cannot_be_verified(self):
        turn = reasoning.Turn("Job status?", "")
        turn.register("jobs", "Queue", lambda: "42|PENDING")
        reply, status = turn.run(Mock(side_effect=[decision("jobs", final_read=True), "Pending. " + "x" * 4000]), think=False)
        self.assertEqual(status, "partial")
        self.assertFalse(evidence.report(turn, status, reply)["verified"])

    def test_mail_empty_partial_and_unavailable(self):
        for items, expected in [([[], []], "empty"), ([None, []], "partial"), ([None, None], "unavailable")]:
            batches = [(str(i), {"unread": False}, x) for i, x in enumerate(items)]
            turn = reasoning.Turn("Check mail", "")
            turn.register("mail_review", "Gmail", lambda: secretary.review(None, "Any deadlines?"))
            turn.requirements["mail"] = {"mail_review"}
            with patch.object(secretary, "recent", return_value=["1", "2"]), \
                    patch.object(secretary, "mail_batches", return_value=batches):
                value = turn.read("mail_review")
            self.assertIsInstance(value, str)
            self.assertEqual(turn.read_limits["R1"]["status"], expected)
            self.assertEqual(turn.read_limits["R1"]["failed"], items.count(None))
            self.assertEqual(bool(turn.remaining()), expected != "empty")
            self.assertEqual(bool(turn.usable), expected == "empty")

    def test_clipped_reads_cannot_satisfy_scope(self):
        for value in ("log\n[truncated]", {"status": "partial", "rows": [1]},
                      capabilities.queue_page("42|PENDING\n[truncated]", 1)):
            turn = reasoning.Turn("Check the queue", "")
            turn.register("jobs", "Queue", lambda: value)
            turn.read("jobs")
            self.assertEqual(turn.failures, ["jobs"])
            self.assertFalse(turn.usable)

    def test_complete_list_variants(self):
        for question in ("I need the complete list of jobs, including every page.", "Покажи все задания"):
            turn = reasoning.Turn(question, "")
            turn.register("jobs", "Queue", lambda page=1: dict(page=page, rows=[page],
                          next_page=2 if page == 1 else None), page=dict(type="integer", minimum=1, maximum=10))
            turn.exhaustive_tools.add("jobs")
            turn.read_scope("jobs")
            self.assertEqual(len(turn.exhaustive_labels), 2)
            self.assertFalse(turn.remaining())

    def test_team_citations_cover_every_goal(self):
        reports = {role: result(role, QUESTION, 1)["evidence"] for role in ROLES}
        jane = reports["Jane"]
        jane["sources"]["R2"] = {"tool": "tasks"}
        jane["goals"]["G2"] = "Check tasks"
        jane["coverage"]["G2"] = ["R2"]
        for refs, expected in [(["R1"], "partial"), (["R1", "R2"], "combine")]:
            ask = Mock(return_value=team_decision(citations={"Jane": refs, "Lorry": ["R1"]}))
            for report in reports.values():
                report["answer"] = "Checked."
            self.assertEqual(teamwork.reconcile(QUESTION, reports, "", ask)[0], expected)
