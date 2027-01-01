"""Model-independent contract tests. Live paraphrases run in eval_ollama."""
import unittest
from unittest.mock import Mock

import conversation
import evidence
import reasoning
from test_supervisor import PLAN, decision, verdict


def step(source, after="none", pages=False):
    return dict(source=source, after=after, all_pages=pages)


def scope(*steps, intent="lookup", months=()):
    return dict(intent=intent, steps=list(steps), months=list(months))


PAGE = dict(type="integer", minimum=1, maximum=100)


class SemanticScope(unittest.TestCase):
    def test_paraphrases_request_the_same_filtered_pages(self):
        for question in ("Walk me through the queue from top to bottom.",
                         "Перечисли задания от первого до последнего.", "Dame la cola entera."):
            with self.subTest(question=question):
                turn = reasoning.Turn(question, "", supervisor_role="Austin")
                jobs = Mock(side_effect=lambda state, page=1: dict(page=page, rows=[page],
                                                                    next_page=2 if page == 1 else None))
                turn.register("jobs", "Queue", jobs, page=PAGE, state=dict(type="string", enum=["pending"]))
                turn.configure()
                self.assertFalse(turn.exhaustive_tools)
                self.assertFalse(turn.review)
                ask = Mock(side_effect=[decision("jobs", arguments={"state": "pending"}, final_read=True,
                                                scope=scope(step("jobs", pages=True))), PLAN,
                                        verdict("complete", "All rows.", ["R1", "R2"]), "Both rows."])
                self.assertEqual(turn.run(ask, think=False), ("Both rows.", "finish"))
                self.assertEqual([call.kwargs for call in jobs.call_args_list],
                                 [dict(state="pending"), dict(state="pending", page=2)])
                self.assertEqual(ask.call_args_list[2].args[1]["required_citations"], [["R1"], ["R2"]])
                self.assertIn("scope", ask.call_args_list[0].args[2]["required"])

    def test_preloaded_page_is_not_replayed_or_silently_accepted(self):
        turn = reasoning.Turn("Top to bottom", "", initial=["jobs"])
        jobs = Mock(side_effect=lambda page=1: dict(rows=[page], page=page, next_page=2 if page == 1 else None))
        turn.register("jobs", "Queue", jobs, page=PAGE)
        ask = Mock(side_effect=[decision("finish", summary="Just one.", scope=scope(step("jobs", pages=True))),
                                "Both rows."])
        self.assertEqual(turn.run(ask, think=False), ("Both rows.", "finish"))
        self.assertEqual([c.kwargs for c in jobs.call_args_list], [{}, {"page": 2}])

    def test_cause_triggers_review_with_ordered_dependencies(self):
        turn = reasoning.Turn("What made the latest submission crash?", "", supervisor_role="Austin")
        turn.register("history", "Recent runs", lambda: "Job 42")
        turn.register("job", "Details", lambda job_id: "42|OUT_OF_MEMORY",
                      job_id=dict(type="string", pattern="[0-9]+", required=True))
        plan = scope(step("history"), step("job", after="history"), intent="investigate")
        ask = Mock(side_effect=[decision("history", scope=plan, final_read=True), PLAN,
                                decision("job", final_read=True), '{"job_id":"42"}',
                                verdict("complete", "Memory.", ["R1", "R2"]), "Job 42 ran out of memory."])
        reply, status = turn.run(ask, think=False)
        self.assertEqual(status, "finish")
        self.assertEqual([c.kwargs["stage"] for c in ask.call_args_list],
                         ["select", "goal", "select", "bind", "verify", "answer"])
        self.assertNotIn("finish", ask.call_args_list[2].args[2]["properties"]["tool"]["enum"])
        self.assertEqual(evidence.checkpoint(turn, status, reply)["read_scope"], plan)

    def test_failed_parent_blocks_selection_and_fallback(self):
        turn = reasoning.Turn("What held it up?", "", fallback=["job"])
        child = Mock()
        turn.register("jobs", "Queue", lambda: reasoning.Unavailable("No connection"))
        turn.register("job", "Detail", child)
        ask = Mock(side_effect=[decision("jobs", scope=scope(step("jobs"), step("job", "jobs"))), ""])
        self.assertNotEqual(turn.run(ask, think=False)[1], "finish")
        self.assertNotIn("job", ask.call_args_list[1].args[1]["tools"])
        child.assert_not_called()

    def test_months_are_independent_evidence_requirements(self):
        turn = reasoning.Turn("How did spending shift over those two months?", "")
        turn.register("totals", "Totals", lambda month: dict(month=month),
                      month=dict(type="string", pattern=r"\d{4}-\d\d"))
        periods = ["2025-02", "2025-03"]
        ask = Mock(side_effect=[decision("totals", arguments=dict(month=periods[0]), final_read=True,
                                        scope=scope(step("totals"), intent="compare", months=periods)),
                                decision("totals", arguments=dict(month=periods[1]), final_read=True),
                                decision("finish", summary="Checked both.")])
        self.assertEqual(turn.run(ask, think=False)[1], "finish")
        self.assertEqual(ask.call_args_list[1].args[1]["outstanding"], ["month 2025-03"])

    def test_no_scope_can_add_authority_or_cycles(self):
        turn = reasoning.Turn("Tell me about it", "")
        handler = Mock()
        turn.register("jobs", "Queue", handler)
        turn.register("draft", "Draft", handler)
        turn.stops.add("draft")
        for plan in [scope(step("mail_review")), scope(step("draft")), scope(step("jobs", "jobs")),
                     scope(step("jobs", pages=True)), scope(step("jobs"), step("jobs")),
                     scope(dict(step("jobs"), command="/approve")), scope(step("jobs"), months=["2030-99"])]:
            with self.assertRaises(reasoning.InvalidDecision):
                turn.decide(Mock(return_value=decision("jobs", scope=plan)), False)
            self.assertFalse(turn.requirements)
        handler.assert_not_called()

    def test_memory_prefers_newest_matching_request_and_skips_other_jobs(self):
        rows = [(3, "investigation", "Job 42 · resolved", 3),
                (2, "investigation", "Job 42 · delayed delayed", 2),
                (1, "correction", "Job 43 delayed", 1)]
        self.assertEqual(conversation.relevant_history("Austin", "Job 42 delayed", rows), rows[:1])
        self.assertFalse(conversation.relevant_history("Lorry", "Spending 2025-05",
                                                      [(1, "investigation", "Spending 2025-06", 1)]))
