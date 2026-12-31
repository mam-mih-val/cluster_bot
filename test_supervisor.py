"""Exercise the same-model supervisor with scripted decisions and real Turn validation."""
import json
import unittest
from unittest.mock import Mock

from monitor import diagnostics
from reasoning import Turn


def decision(tool, **kwargs):
    return json.dumps(dict(tool=tool, **kwargs))


def verdict(status, reason="More detail needed.", refs=()):
    return json.dumps(dict(verdict=status, reason=reason, coverage={"G1": list(refs)}))


PLAN = json.dumps({"goals": ["Identify the job failure"]})
FINISH = decision("finish", summary="Unsupported selector opinion.")


class Supervision(unittest.TestCase):
    def turn(self):
        turn = Turn("Why did the job fail?", "", supervisor_role="Austin")
        turn.register("queue", "Queue", lambda: "Failed job 42")
        turn.register("detail", "Job detail", lambda: "42 exceeded memory")
        return turn

    def test_review_correction_is_blind_and_requires_new_evidence(self):
        turn = self.turn()
        ask = Mock(side_effect=[PLAN, decision("queue"), FINISH, verdict("continue", "Check job 42."),
                                decision("detail"), FINISH, verdict("complete", "Job detail.", ["R2"]),
                                "Job 42 exceeded memory."])
        with diagnostics.trace("Austin", 1):
            self.assertEqual(turn.run(ask, think=True), ("Job 42 exceeded memory.", "finish"))
        self.assertEqual([c.kwargs["stage"] for c in ask.call_args_list],
                         ["goal", "select", "select", "verify", "select", "select", "verify", "answer"])
        first, correction, last = [ask.call_args_list[i].args[1] for i in (3, 4, 6)]
        self.assertNotIn("Unsupported selector opinion", str(ask.call_args_list))
        self.assertEqual(first["observations"], {"R1": "Failed job 42"})
        self.assertEqual(last["sources"], {"R1": "queue", "R2": "detail"})
        self.assertNotIn("tools", last)
        self.assertNotIn("review_gap", last)
        self.assertEqual(correction["review_gap"], "Check job 42.")
        self.assertNotIn("finish", ask.call_args_list[4].args[2]["properties"]["tool"]["enum"])
        self.assertEqual(diagnostics.snapshot()["last"]["verdicts"], ["continue", "complete"])
        self.assertNotIn("job 42", str(diagnostics.snapshot()["last"]))

    def test_retry_cap_and_thinking_preference(self):
        turn = self.turn()
        turn.register("logs", "More details", lambda: "No accounting details")
        turn.register("other", "Another source", lambda: "Unused")
        steps = [PLAN]
        for tool in ("queue", "detail", "logs"):
            steps.extend([decision(tool), FINISH, verdict("contradiction")])
        ask = Mock(side_effect=steps + ["The reports disagree."])
        answer, status = turn.run(ask, think=False)
        self.assertEqual(status, "partial")
        self.assertIn("disagree", answer)
        self.assertEqual(turn.supervisor.retries, 2)
        self.assertNotIn("other", turn.attempted)
        self.assertTrue(all(not c.kwargs["think"] for c in ask.call_args_list))
        self.assertIn("unresolved", ask.call_args.args[1])

    def test_invalid_or_fabricated_coverage_never_approves(self):
        for invalid in ("", "{", verdict("complete"), verdict("complete", refs=["R8"]),
                        '{"verdict":"complete","coverage":{},"reason":"yes"}',
                        '{"verdict":"complete","coverage":{"G1":["R1"]},"reason":"yes","tool":"detail"}'):
            with self.subTest(invalid=invalid):
                turn = self.turn()
                ask = Mock(side_effect=[PLAN, decision("queue"), FINISH, invalid])
                text, status = turn.run(ask, think=True)
                self.assertEqual(status, "unavailable")
                self.assertNotIn("Unsupported", text)
                self.assertEqual(turn.attempted, {"queue"})

    def test_failed_source_cannot_be_cited(self):
        turn = self.turn()
        turn.register("failure", "Unavailable", lambda: {"error": "timeout"})
        ask = Mock(side_effect=[PLAN, decision("failure"), decision("queue"), FINISH,
                                verdict("complete", refs=["R1"])])
        self.assertEqual(turn.run(ask, think=True)[1], "unavailable")
        self.assertEqual(ask.call_args.args[1]["sources"], {"R2": "queue"})

    def test_clarify_partial_and_blocked(self):
        for code in ("clarify", "partial", "blocked"):
            with self.subTest(code=code):
                steps = [PLAN, decision("queue"), FINISH, verdict(code, "Which job?")]
                if code != "clarify":
                    steps.append("Only the queue was available.")
                answer, status = self.turn().run(Mock(side_effect=steps), think=True)
                if code == "clarify":
                    self.assertEqual((answer, status), ("Which job?", "clarify"))
                else:
                    self.assertEqual(status, "partial")
                    self.assertIn("Only the queue", answer)

    def test_invalid_plan_degrades_without_trusting_selector_completion(self):
        ask = Mock(side_effect=['{"goals":["check"],"tool":"detail"}', decision("queue"), FINISH])
        answer, status = self.turn().run(ask, think=True)
        self.assertEqual(status, "partial")
        self.assertIn("review unavailable", answer)
        self.assertNotIn("Unsupported", answer)

    def test_repeated_read_still_requires_review(self):
        ask = Mock(side_effect=[PLAN, decision("queue"), decision("queue"),
                                verdict("complete", refs=["R1"]), "Job failed."])
        self.assertEqual(self.turn().run(ask, think=True), ("Job failed.", "finish"))
        self.assertEqual(ask.call_args_list[-2].kwargs["stage"], "verify")

    def test_proposals_excluded_and_actions_stay_on_original_path(self):
        turn = self.turn()
        proposal = Mock()
        turn.register("draft", "Offer draft", proposal)
        turn.stops.add("draft")
        ask = Mock(side_effect=[PLAN, decision("draft"), decision("draft")])
        self.assertEqual(turn.run(ask, think=True)[1], "invalid")
        self.assertNotIn("draft", ask.call_args_list[0].args[1]["sources"])
        proposal.assert_not_called()
        turn = self.turn()
        turn.actions["save"] = ("Prebound action", Mock(return_value="Receipt"))
        turn.initial = ["queue"]
        ask = Mock(return_value=decision("save"))
        self.assertEqual(turn.run(ask, think=True), ("Receipt", "finish"))
        self.assertEqual([c.kwargs["stage"] for c in ask.call_args_list], ["select"])
