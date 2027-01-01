"""Exercise joint evidence collection without external services or a model."""
from datetime import datetime, timedelta, timezone
import json
import threading
import unittest
from unittest.mock import Mock, patch

from monitor import diagnostics
import reasoning
import routing
import teamwork
import worker
from test_delegation import ruling


QUESTION = "Jane and Lorry, check my calendar and my spending for the same month."
ROLES = ("Jane", "Lorry")


def result(role, text, uid, *, scope=(), focus="", age=0, peer="", month="2026-01"):
    checked = datetime.now(timezone.utc) - timedelta(seconds=age)
    source = dict(tool="calendar" if role == "Jane" else "spending_overview", month=month)
    facts = dict(answer_checked=True, final_approved=True, status="finish", checked_at=checked.isoformat(), failed=[], outstanding=[],
                 verdict="complete", coverage={"G1": ["R1"]}, goals={"G1": "Check scope"},
                 sources={"R1": source})
    return dict(role=role, job_id=uid, focus=focus, answer=f"{role} checked {month}.",
                verified=True, evidence=facts, peer_check=peer)


def decision(kind="combine", follow="none", summary="Both checked.", **kwargs):
    data = dict(shared_period="month", decision=kind, follow_up=follow, summary=summary,
                citations={"Jane": ["R1"], "Lorry": ["R1"]})
    data.update(kwargs)
    return json.dumps(data)


class JointChecks(unittest.TestCase):
    def setUp(self):
        self.ask = self.enterContext(patch.object(worker, "personal_model",
                                     side_effect=[decision(), ruling(*ROLES)]))
        self.enterContext(patch.object(worker, "TEAM_PARALLEL", True))
        self.enterContext(patch.object(worker, "AGENT_TURN_SECONDS", 360))

    def combine(self, read):
        return worker.collaborate(ROLES, QUESTION, 17, read)

    def test_concurrent_checks_ordered_results_and_independent_metrics(self):
        barrier = threading.Barrier(2)
        def read(role, text, uid, *, scope=(), focus=""):
            with diagnostics.inference("select"):
                self.assertLessEqual(reasoning.seconds_left(), 360)
                barrier.wait(timeout=3)
            return result(role, text, uid)
        with diagnostics.trace("Ornith", 17):
            self.assertEqual(self.combine(read), "Both checked.")
        self.assertEqual(diagnostics.snapshot()["last"]["calls"], 2)
        self.assertIsNone(reasoning.deadline.get())
        self.assertEqual(tuple(self.ask.call_args.args[1]["observations"]), ROLES)

    def test_missing_specialist_approval_blocks_combination(self):
        def read(role, text, uid, *, scope=(), focus=""):
            report = result(role, text, uid)
            if role == "Jane":
                if marker is None:
                    report["evidence"].pop("final_approved")
                else:
                    report["evidence"]["final_approved"] = marker
                    report["verified"] = False
            return report

        for marker in (None, False):
            reply = self.combine(read)
            self.ask.assert_not_called()
            self.assertIn("Final specialist approval missing", reply)
            self.assertNotIn("Jane checked", reply)

    def test_rejected_combination_keeps_only_individual_answers(self):
        self.ask.side_effect = [decision(summary="Invented connection."), ruling(*ROLES, result="insufficient")]
        text = self.combine(result)
        self.assertNotIn("Invented connection", text)
        self.assertIn("Joint answer unverified", text)
        self.assertIn("Jane checked", text)
        self.assertIn("Lorry checked", text)

    def test_peer_check_sends_only_original_question_and_fixed_focus(self):
        def read(role, text, uid, *, scope=(), focus=""):
            return result(role, text, uid, focus=focus, peer="Lorry:totals" if role == "Jane" else "")
        calls = Mock(side_effect=read)
        self.assertEqual(self.combine(calls), "Both checked.")
        self.assertEqual(calls.call_count, 3)
        calls.assert_called_with("Lorry", QUESTION, 17, focus="totals", scope=ROLES)
        self.assertEqual(self.ask.call_count, 2)
        self.assertEqual(self.ask.call_args_list[-2].args[1]["context"]["rechecked"], "Lorry:totals")

    def test_supervisor_peer_option_is_bounded(self):
        turn = reasoning.Turn(QUESTION, "", supervisor_role="Jane",
                              context=dict(consultation=True, peer_options=["Lorry:totals"]))
        turn.register("calendar", "Read", lambda: "One event")
        ask = Mock(side_effect=['{"goals":["Check calendar"]}', '{"tool":"calendar","final_read":true}',
                                json.dumps(dict(verdict="complete", coverage={"G1": ["R1"]},
                                                reason="Checked", peer_check="Lorry:totals")), "One event."])
        self.assertEqual(turn.run(ask, think=False)[1], "finish")
        self.assertEqual(turn.supervisor.peer_check, "Lorry:totals")
        self.assertEqual(ask.call_args_list[2].args[2]["properties"]["peer_check"]["enum"],
                         ["none", "Lorry:totals"])

    def test_conflict_rechecked_once_and_old_report_replaced(self):
        def read(role, text, uid, *, scope=(), focus=""):
            month = "2026-02" if role == "Jane" and not focus else "2026-01"
            return result(role, text, uid, focus=focus, month=month)
        self.ask.side_effect = [decision("recheck", "Jane:timing", "Untrusted extra text."), decision(), ruling(*ROLES)]
        calls = Mock(side_effect=read)
        self.assertEqual(self.combine(calls), "Both checked.")
        calls.assert_called_with("Jane", QUESTION, 17, focus="timing", scope=ROLES)
        self.assertTrue(self.ask.call_args_list[0].args[1]["context"]["disjoint"]["month"])
        self.assertNotIn("2026-02", str(self.ask.call_args.args[1]))
        self.assertNotIn("Untrusted extra text", str(calls.call_args_list))
        self.assertEqual(self.ask.call_args_list[-2].args[2]["properties"]["follow_up"]["enum"], ["none"])

    def test_period_conflict_overrides_unsupported_combination(self):
        def read(role, text, uid, *, scope=(), focus=""):
            return result(role, text, uid, month="2026-01" if role == "Jane" else "2026-02")
        reply = self.combine(read)
        self.assertIn("conflict", reply)
        self.assertNotIn("Both checked.", reply)
        self.assertIn("Jane ·", reply)
        self.assertIn("Lorry ·", reply)
        reports = self.ask.call_args.args[1]["observations"]
        self.assertTrue(teamwork.disjoint_periods("month", reports))
        self.ask.side_effect = [decision(shared_period="none"), ruling(*ROLES)]
        self.assertIn("Both checked.", self.combine(read))

    def test_stale_report_gets_one_refresh_or_is_hidden(self):
        def read(role, text, uid, *, scope=(), focus=""):
            return result(role, text, uid, age=700 if role == "Jane" else 0, focus=focus)
        calls = Mock(side_effect=read)
        reply = self.combine(calls)
        self.assertEqual(calls.call_count, 3)
        self.assertIn("expired", reply)
        self.assertNotIn("Jane checked", reply)
        self.ask.assert_not_called()

    def test_unavailable_peer_preserves_verified_answer_without_synthesis(self):
        def read(role, text, uid, *, scope=(), focus=""):
            if role == "Lorry":
                raise OSError("Private details")
            return result(role, text, uid)
        reply = self.combine(read)
        self.assertIn("Jane checked", reply)
        self.assertIn("unavailable", reply)
        self.assertNotIn("Private details", reply)
        self.ask.assert_not_called()

    def test_disallow_bad_envelopes_and_peer_requests(self):
        for bad in (dict(job_id=18), dict(role="Austin"), dict(focus="status"),
                    dict(peer_check="Austin:status"), dict(peer_check="Jane:timing"),
                    dict(peer_check="Lorry:/approve"), dict(verified=False)):
            with self.subTest(bad=bad):
                def read(role, text, uid, *, scope=(), focus=""):
                    return dict(result(role, text, uid), **(bad if role == "Jane" else {}))
                reader = Mock(side_effect=read)
                self.assertIn("incomplete", self.combine(reader))
                self.assertEqual(reader.call_count, 2)
                self.ask.assert_not_called()

    def test_invalid_citations_commands_and_recursive_rechecks(self):
        self.ask.side_effect = None
        for response in (decision(citations={"Jane": ["R2"], "Lorry": ["R1"]}),
                         decision(citations={"Jane": ["R1"]}), decision("recheck", "Austin:status"),
                         decision(summary="I deleted your tasks."), decision(tool="write"), "{"):
            with self.subTest(response=response):
                self.ask.return_value = response
                read = Mock(side_effect=result)
                self.assertIn("incomplete", self.combine(read))
                self.assertEqual(read.call_count, 2)
        self.ask.return_value = decision("recheck", "Jane:coverage")
        read = Mock(side_effect=result)
        self.assertIn("incomplete", self.combine(read))
        self.assertEqual(read.call_count, 3)

    def test_deadline_and_authority_limits(self):
        self.ask.side_effect = None
        self.ask.return_value = decision("recheck", "Jane:coverage")
        with patch.object(worker, "AGENT_TURN_SECONDS", 20):
            read = Mock(side_effect=result)
            self.assertIn("follow-up", self.combine(read))
            self.assertEqual(read.call_count, 2)
        with self.assertRaises(ValueError):
            worker.consult("Jane", QUESTION, 17, focus="totals")
        with self.assertRaises(ValueError):
            worker.consult("Austin", QUESTION, 17)
        read = Mock()
        worker.collaborate(["Jane", "Austin"], QUESTION, 17, read)
        read.assert_not_called()
        with self.assertRaises(ValueError):
            worker.consult("Austin", QUESTION, 17, scope=ROLES)
