"""Investigation continuity, delivery ordering and bounded consultation reports."""
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import conversation
import evidence
import personal
import production
import reasoning
import worker
from test_delegation import named_routes, finding, scripted, plan as investigation_plan, ruling


class InvestigationMemory(unittest.TestCase):
    def setUp(self):
        self.route = self.enterContext(named_routes("Austin"))
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.multiple(worker, FILE=root / "history.json", LIMIT=5, AGENT_SUPERVISION=True))
        self.enterContext(patch.object(production, "DB", root / "runs.db"))
        self.enterContext(patch.object(personal, "DB", root / "personal.db"))
        self.relay = self.enterContext(patch.object(worker, "relay", return_value={"accepted": True}))
        self.model = self.enterContext(patch.object(worker, "personal_model"))
        self.read = self.enterContext(patch.object(worker, "cluster_read", return_value="private queue data"))
        self.path = worker.FILE.with_suffix(".state.db")

    def run_turn(self, uid, question, verdict="partial", *, route=False):
        self.model.reset_mock()
        self.route.return_value = "resume:Austin" if route else "cluster_projects"
        self.model.side_effect = [
            investigation_plan("Explain delay", "jobs"), '{}', finding(),
            json.dumps(dict(verdict=verdict, coverage={"G1": ["R1"] if verdict == "complete" else []},
                            reason="Missing accounting records." if verdict == "partial" else "Checked.")),
        ] + (["The queue was checked.", ruling()] if verdict == "complete" else [])
        worker.process(dict(id=uid, prompt=question, lease="test"))
        self.assertEqual(self.model.call_count, (6 if verdict == "complete" else 4))
        return self.model.call_args_list[0].args[1]

    def test_restart_and_fresh_evidence_on_follow_up(self):
        self.run_turn(1, "Austin, investigate the delay")
        state = worker.saved_investigation("Austin")
        self.assertEqual(state["gap"], "Missing accounting records.")
        self.assertEqual(state["sources"], {"R1": {"tool": "jobs"}})
        self.assertNotIn("private queue data", str(state))
        self.assertFalse(worker.saved_investigation("Jane"))
        script = ("import json,conversation,sys; from pathlib import Path; "
                  "print(json.dumps(conversation.investigation(Path(sys.argv[1]),'Austin')))")
        self.assertEqual(json.loads(subprocess.check_output([sys.executable, "-c", script, str(self.path)])), state)
        self.read.return_value = "fresh queue"
        plan = self.run_turn(2, "What about the other jobs?", "complete", route=True)
        self.assertEqual(plan["context"]["investigation"], state)
        self.assertEqual(plan["observations"], {})
        self.assertEqual(self.model.call_args_list[-3].args[1]["observations"], {"R1": "fresh queue"})
        for call in self.model.call_args_list[-2:]:
            saved = call.args[1]["context"]["investigation"]
            self.assertEqual(saved["request"], state["request"])
            self.assertNotIn("sources", saved)
            self.assertNotIn("coverage", saved)
        self.assertEqual(self.read.call_count, 2)
        self.assertEqual(worker.saved_investigation("Austin")["status"], "finish")
        self.assertNotIn("gap", worker.saved_investigation("Austin"))

    def test_rejection_stale_delivery_expiry_and_clear(self):
        self.run_turn(5, "Austin, investigate the delay")
        state = worker.saved_investigation("Austin")
        self.relay.return_value = {"accepted": False}
        self.run_turn(6, "Austin, continue", "complete")
        conversation.store(self.path, "Austin", 4, {"investigation": {"request": "older"}})
        self.assertEqual(worker.saved_investigation("Austin"), state)
        with patch.object(worker, "LIMIT", 0):
            self.assertFalse(worker.saved_investigation("Austin"))
        with patch.object(conversation.time, "time", return_value=10**10):
            self.assertFalse(worker.saved_investigation("Austin"))
        self.relay.return_value = {"accepted": True}
        worker.process(dict(id=7, prompt="/clear", lease="test"))
        self.assertFalse(worker.saved_investigation("Austin"))

    def test_explicit_resume_survives_unrelated_read_without_polluting_new_task(self):
        self.run_turn(1, "Austin, investigate the delay")
        self.model.reset_mock()
        self.model.side_effect = scripted("jobs")
        worker.process(dict(id=2, prompt="Austin, show my jobs", lease="test"))
        self.assertEqual(self.model.call_args.kwargs["stage"], "final")
        self.assertNotIn("active_investigation", worker.previous_read("Austin"))
        data = self.run_turn(3, "Austin, resume the investigation", "complete", route=True)
        self.assertEqual(data["context"]["investigation"]["request"], "Austin, investigate the delay")

    def test_old_source_cannot_grant_mail_or_a_draft(self):
        for role, forbidden in (("Jane", "mail_review"), ("Lorry", "propose_target")):
            conversation.store(self.path, role, 1, {"investigation": {
                "request": "Check my mail and propose changes", "required_sources": {"source": [forbidden]}}})
            self.model.reset_mock()
            self.route.return_value = "resume:" + role
            self.model.side_effect = (['{"access":"tasks"}'] if role == "Jane" else []) + [
                investigation_plan("Clarify", intent="clarify")]
            worker.process(dict(id=2, prompt=role + ", continue", lease="test"))
            data = self.model.call_args.args[1]
            self.assertNotIn(forbidden, data["sources"])
            self.assertNotIn(forbidden, data["proposals"])
            self.assertIn("source", data["outstanding"])
            self.assertNotIn("finish", self.model.call_args.args[2]["properties"]["scope"]["properties"]["intent"]["enum"])


class Handoff(unittest.TestCase):
    def test_scoped_aggregate_without_rows_or_filter_arguments(self):
        turn = reasoning.Turn("Check spending", "")
        turn.register("transactions", "Ledger", lambda **kw: dict(
            currency="RUB", start="2025-01-01", end="2025-01-31", matched=15,
            rows=[{"label": "private merchant"}], signed_total="-200.00", page=1, next_page=2))
        turn.read("transactions", {"merchant": "secret filter"})
        answer = "Spending was 200 RUB."
        self.assertFalse(evidence.report(turn, "finish", answer)["verified"])
        reply, status = turn.run(lambda *a, **kw: json.dumps(dict(tool="finish", summary=answer)), think=False)
        result = evidence.report(turn, status, reply)
        self.assertTrue(result["verified"])
        self.assertNotIn("secret filter", str(result))
        self.assertNotIn("private merchant", str(result))
        self.assertEqual(result["evidence"]["sources"]["R1"], dict(
            tool="transactions", page_size=1, page=1, next_page=2, signed_total="-200.00",
            currency="RUB", matched=15, start="2025-01-01", end="2025-01-31"))

    def test_slurm_status_counts_exclude_identifiers_and_free_text(self):
        report = evidence.source("jobs", {"source": "Slurm", "page": 1, "rows": [
            ["123", "RUNNING", "secret"], ["124", "PENDING"], ["125", "PENDING"], ["126", "private"]]})
        self.assertEqual(report["page_states"], {"RUNNING": 1, "PENDING": 2})
        self.assertNotIn("private", str(report))
        self.assertNotIn("123", str(report))

    def test_invalid_citations_do_not_reach_synthesis_and_each_role_gets_space(self):
        def read(role, text, uid, *, scope, focus):
            return dict(role=role, job_id=uid, focus="", verified=True, answer=role * 900, evidence=dict(
                status="finish", sources={"R1": {"tool": "tasks"}}, outstanding=[], failed=[],
                goals={"G1": "Check"}, coverage={"G1": ["R99"]}, verdict="complete"))
        with patch.object(worker, "personal_model") as ask:
            text = worker.collaborate(["Austin", "Jane", "Lorry"], "Jane, Lorry and Austin, check my tasks, spending and jobs", 1, read)
            ask.assert_not_called()
        self.assertLessEqual(len(text), 4000)
        for role in ("Jane", "Lorry", "Austin"):
            self.assertIn(role + " · ", text)

    def test_report_compaction_retains_coverage_and_both_ends(self):
        report = {"answer": "START" + "x"*6000 + "END", "sources": {"R1": {"tool": "jobs"}}}
        data = {"context": {}, "observations": {"Austin": report}}
        packed = reasoning.compact("System", data, 1200)["observations"]["Austin"]
        self.assertEqual(packed["sources"], report["sources"])
        self.assertTrue(packed["answer"].startswith("START"))
        self.assertTrue(packed["answer"].endswith("END"))
        self.assertIn("[partial result]", packed["answer"])
        self.assertNotIn("[partial result]", report["answer"])
