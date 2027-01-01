"""Specialist conversations with real data stores and simulated Ollama decisions."""
from contextlib import closing
from datetime import date, timedelta
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

import lorry
import personal
import planning
import production
import reasoning
import worker
from test_delegation import named_routes, finding, judge, lead, reviewed, ruling


def choose(tool, summary=""):
    return json.dumps({"tool": tool, "summary": summary})


class Conversations(unittest.TestCase):
    def setUp(self):
        self.enterContext(named_routes())
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(personal, "DB", root / "ledger.db"))
        self.enterContext(patch.object(production, "DB", root / "runs.db"))
        self.enterContext(patch.multiple(worker, FILE=root / "history.json", LIMIT=5))
        self.send = self.enterContext(patch.object(worker, "relay", return_value={"accepted": True}))
        self.model = self.enterContext(patch.object(worker, "personal_model"))
        self.db = self.enterContext(closing(personal.database()))
        self.month = date.today().isoformat()[:7]
        self.last = date.today().replace(day=1) - timedelta(days=1)
        self.prompt = "Lorry, I pay 34000 each month for rent"
        with self.db as db:
            for day in [self.last, self.last.replace(day=1) - timedelta(days=1)]:
                db.execute("""INSERT INTO entries(day,description,currency,cents,category,account)
                    VALUES(?, 'Oak apartment', 'RUB', -3400000, 'housing', 'main')""", (day.isoformat(),))
        self.number = 0

    def process(self, prompt, *decisions):
        self.send.reset_mock()
        self.model.reset_mock()
        self.model.side_effect = decisions
        self.number += 1
        worker.process({"id": self.number, "lease": "test", "prompt": prompt})
        self.assertEqual(self.model.call_count, len(decisions))
        return self.send.call_args.args[1]["reply"]

    def test_rent_then_unaddressed_followup_reads_fresh_ledger(self):
        reply = self.process(self.prompt, choose("record_rent"),
                             choose("finish", "I found two matching housing payments. Mind that budget."))
        self.assertIn("two matching", reply)
        self.assertIn("Saved 34,000.00 RUB monthly for housing", reply)
        self.assertIn("2 distinct months", self.model.call_args_list[0].args[1]["observations"]["check_rent"])
        self.assertEqual(self.model.call_args.args[2]["properties"]["tool"]["enum"], ["finish"])
        self.assertIn("2 distinct months", self.model.call_args.args[1]["observations"]["record_rent"])
        self.assertEqual(planning.saved(self.db, "RUB", "2099-02"), {"housing": 3400000})
        self.assertIn("still reserved 34,000.00", lorry.monthly(self.db, "RUB"))
        with self.db as db:
            db.execute("UPDATE entries SET category='transfer' WHERE day=?", (self.last.isoformat(),))
        answer = self.process("Did I pay it last month?", '{"source":"financial_records"}',
                              *reviewed("rent_history", "I found a transfer. Check #1."))
        self.assertIn("transfer", answer)
        router, lookup, _, _, result, audit = [call.args[1] for call in self.model.call_args_list]
        self.assertEqual(audit["draft"], "I found a transfer. Check #1.")
        self.assertEqual(router["recent_specialist"], "Lorry")
        self.assertNotIn("34000", str(router))
        self.assertIn("34000", str(lookup["context"]["recent_exchanges"]))
        self.assertNotIn("record_rent", lookup["sources"])
        self.assertIn("transfer · Oak", result["observations"]["rent_history"])
        self.assertFalse(worker.FILE.exists())
        self.assertEqual(self.db.execute("SELECT count(*) FROM entries").fetchone()[0], 2)

    def test_repeated_declaration_and_existing_target(self):
        for phrase, result in [(self.prompt, "Saved"), ("Lorry, my monthly rent is 34k RUB", "Already planned"),
                               ("Lorry, I pay 50,000 RUB for rent every month", "Kept the existing")]:
            reply = self.process(phrase, choose("record_rent"), choose("finish", "Checked."))
            self.assertIn(result, reply)
        self.assertEqual(self.db.execute("SELECT count(*) FROM spending_plans").fetchone()[0], 1)
        self.assertEqual(planning.saved(self.db, "RUB", self.month), {"housing": 3400000})

    def test_ambiguous_currency_and_monthly_override(self):
        with self.db as db:
            db.execute("INSERT INTO budgets VALUES(?, 'USD', 50000)", (self.month,))
        self.assertIn("Which currency", self.process(self.prompt))
        self.assertEqual(planning.saved(self.db, "RUB", self.month), {})
        planning.handle(self.db, planning.Request("set", "RUB", "housing", 4000000, "this month"))
        reply = self.process("Lorry, my rent is 34k RUB a month", choose("record_rent"), "")
        self.assertIn("Saved 34,000.00", reply)
        self.assertIn("override still applies", reply)
        self.assertEqual(planning.saved(self.db, "RUB", self.month), {"housing": 4000000})

    def test_only_an_owner_declaration_authorizes_an_action(self):
        for raw in ["", choose("record_rent", "unexpected"), '{"tool":"record_rent","summary":"","amount":5}']:
            self.assertIn("No plan changes", self.process(self.prompt, raw))
        for question in [self.prompt + "?", "Lorry, suppose I pay 34000 each month for rent",
                         "Lorry, could you check the account?"]:
            reply = self.process(question, choose("record_rent"))
            self.assertNotIn("record_rent", self.model.call_args.args[1]["sources"])
            self.assertNotIn("Saved", reply)
            self.assertNotIn("record_rent", self.model.call_args.args[2]["properties"]["scope"]["properties"]["intent"]["enum"])
        self.process("Lorry, are these statements current?", lead("accounts"), choose("record_rent"))
        self.assertFalse(self.db.execute("SELECT * FROM spending_plans").fetchall())

    def test_memory_is_scoped_persisted_and_only_written_on_delivery(self):
        self.process("Jane, help me prioritize my physics seminar", lead(intent="clarify"))
        self.assertEqual(self.send.call_args.args[1]["follow"], "Jane chat")
        self.assertIn("goal", worker.previous_read("Jane"))
        approved = json.dumps(dict(ruling="approve", score=90, reason="General advice.", citations=[]))
        self.process("Jane, yes, it is", lead(intent="chat"), "Put the seminar first.", approved)
        self.assertIn("physics", str(self.model.call_args_list[0].args[1]["context"]))
        self.process("Austin, tell me about Slurm", lead(intent="chat"), "It schedules jobs.", approved)
        self.assertNotIn("physics", str(self.model.call_args.args[1]))
        self.send.return_value = {"accepted": False}
        self.process("Jane, I changed my mind", lead(intent="chat"), "Okay.", approved)
        self.assertEqual(len(worker.load()["chats"]["Jane"]), 2)
        self.send.return_value = {"accepted": True}
        self.process("/clear")
        self.assertFalse(worker.load()["chats"])

    def test_large_observation_and_invalid_repeat_are_bounded(self):
        with patch.object(worker, "cluster_read", return_value="PENDING " * 500) as read:
            self.process("Austin, anything still waiting?", *reviewed("jobs", "Partial queue.", "{}"))
            read.assert_called_once()
            view = self.model.call_args_list[-2].args[1]["observations"]["jobs"]
            self.assertEqual(view.strip(), ("PENDING " * 500).strip())

    def test_austin_can_follow_a_job_discovered_in_a_queue_read(self):
        with patch.object(worker, "cluster_read", side_effect=["123_4|PENDING|0|cpu|Priority",
                                                              "123_4|RUNNING|3|cpu|None"]) as read:
            scope = json.loads(lead("jobs", "job"))
            scope["scope"]["steps"][1]["after"] = "T1"
            reply = self.process("Austin, anything still waiting?", json.dumps(scope), "{}",
                                 '{"job_id":"123_4"}', finding("R1"),
                                 finding("R2"), judge("R1", "R2"), "123_4 has now started.", ruling("R1", "R2"))
            self.assertIn("started", reply)
            read.assert_called_with("job", "123_4")
            self.assertNotIn("job_123_4", self.model.call_args_list[0].args[1]["sources"])
            self.assertIn("123_4", str(self.model.call_args_list[2].args[1]["observations"]["jobs"]))


class EvidenceCoverage(unittest.TestCase):
    def test_two_months_require_two_returned_scopes(self):
        turn = reasoning.Turn("Compare January and February 2025 spending", "")
        turn.register("spending_overview", "Monthly total", lambda month: {"month": month, "total": 0},
                      month={"type": "string"})
        ask = Mock(side_effect=[
            json.dumps(dict(tool="spending_overview", arguments={"month": "2025-01"}, final_read=True)),
            choose("finish", "Both checked."),
            json.dumps(dict(tool="spending_overview", arguments={"month": "2025-02"})),
            choose("finish", "Both zero.")])
        self.assertEqual(turn.run(ask, think=True), ("Both zero.", "finish"))
        second = ask.call_args_list[1]
        self.assertNotIn("finish", second.args[2]["properties"]["tool"]["enum"])
        self.assertEqual(second.args[1]["outstanding"], ["month 2025-02"])
        self.assertEqual(turn.limit, 6)
        self.assertTrue(all(call.kwargs["think"] for call in ask.call_args_list))

    def test_failed_read_does_not_cover_required_source(self):
        for error in ({"error": "timeout"}, {"needs": "currency"}, None, "", reasoning.Unavailable("Offline")):
            with self.subTest(error=error):
                turn = reasoning.Turn("Check jobs", "", requirements={"queue": {"jobs"}})
                turn.register("jobs", "Queue", lambda: error)
                turn.read("jobs")
                self.assertEqual(turn.remaining(), ["queue"])
                self.assertIn("jobs", turn.attempted)
                self.assertFalse(turn.successful)

    def test_optional_failure_is_partial(self):
        turn = reasoning.Turn("Check jobs", "")
        turn.register("jobs", "Queue", lambda: {"error": "timeout"})
        ask = Mock(side_effect=[choose("jobs"), choose("finish", "Unknown.")])
        self.assertEqual(turn.run(ask, think=True)[1], "partial")

    def test_investigation_reviews_each_result_even_with_thinking_disabled(self):
        turn = reasoning.Turn("Why did the jobs fail?", "")
        turn.register("job", "Details", lambda job: str(job),
                      job={"type": "integer", "minimum": 1, "maximum": 10})
        ask = Mock(side_effect=[json.dumps(dict(tool="job", arguments={"job": i}, final_read=True))
                                for i in range(1, 7)] + [choose("finish", "Inspected six.")])
        self.assertEqual(turn.run(ask, think=False), ("Inspected six.", "finish"))
        self.assertEqual(turn.limit, 10)
        self.assertTrue(all(not call.kwargs["think"] for call in ask.call_args_list))
        self.assertEqual(len(ask.call_args.args[1]["observations"]), 6)

    def test_pagination_prompts_review(self):
        turn = reasoning.Turn("List jobs", "")
        turn.register("jobs", "Queue", lambda page=1: {"rows": [page], "next_page": 2 if page == 1 else None},
                      page={"type": "integer", "minimum": 1, "maximum": 2})
        ask = Mock(side_effect=['{"tool":"jobs","final_read":true}', '{"tool":"jobs","arguments":{"page":2}}',
                                choose("finish", "Two jobs.")])
        self.assertEqual(turn.run(ask, think=True), ("Two jobs.", "finish"))
        self.assertEqual([call.kwargs["think"] for call in ask.call_args_list], [False, True, True])

    def test_explicit_first_page_cannot_count_as_fresh_evidence(self):
        turn = reasoning.Turn("Show all jobs", "")
        jobs = Mock(return_value={"rows": [1], "page": 1, "next_page": 2})
        turn.register("jobs", "Queue", jobs, page={}, state={})
        turn.read("jobs", {"state": "running"})
        with self.assertRaises(reasoning.RepeatedRead):
            turn.read("jobs", {"page": 1, "state": "running"})
        jobs.assert_called_once()
        turn.read("jobs", {"page": 1, "state": "pending"})
        self.assertEqual(len(turn.usable), 2)

    def test_exhaustive_list_needs_next_page_with_matching_filters(self):
        turn = reasoning.Turn("Show all jobs", "")
        turn.register("jobs", "Queue", lambda state, page=1: {"page": page, "rows": [1],
                      "next_page": 2 if page == 1 else None}, page={}, state={})
        turn.read("jobs", {"state": "running"})
        turn.read("jobs", {"state": "pending", "page": 2})
        self.assertIn("jobs page 2 with the same filters", turn.remaining())
        turn.read("jobs", {"state": "running", "page": 2})
        self.assertNotIn("jobs page 2 with the same filters", turn.remaining())

    def test_budget_exhaustion_preserves_outstanding_scope(self):
        turn = reasoning.Turn("List all jobs", "", limit=1)
        turn.register("jobs", "Jobs", lambda: {"page": 1, "rows": [1], "next_page": 2}, page={})
        ask = Mock(return_value=choose("jobs"))
        reply, status = turn.run(ask, think=True)
        self.assertEqual(status, "partial")
        self.assertIn("jobs page 2", reply)
        ask.assert_called_once()

    def test_exhaustive_read_stops_on_invalid_next_page(self):
        turn = reasoning.Turn("Show all jobs", "")
        jobs = Mock(return_value={"page": 1, "rows": [1], "next_page": 99})
        turn.register("jobs", "Queue", jobs, page={"type": "integer", "minimum": 1, "maximum": 1000})
        turn.read_scope("jobs")
        jobs.assert_called_once()
        self.assertFalse(turn.usable)
        self.assertIn("jobs", turn.failures)

    def test_compact_prioritizes_current_rows_over_old_answer(self):
        old = ["Which jobs?", "a" * 1800]
        rows = ["b" * 300] * 3
        data = {"context": {"recent_exchanges": [old]}, "observations": {"jobs": {"rows": rows}}}
        packed = reasoning.compact("System", data, 1000)
        self.assertEqual(packed["observations"]["jobs"]["rows"], rows)
        self.assertEqual(packed["context"]["recent_exchanges"][0][0], old[0])
        self.assertEqual(len(old[1]), 1800)

    def test_large_reports_preserve_diagnostic_tail(self):
        report = "Start " + "x" * 6000 + " Final error"
        data = {"context": {}, "observations": {"log": report}}
        self.assertEqual(reasoning.compact("system", data, 16384), data)
        packed = reasoning.compact("system", data, 1400)["observations"]["log"]
        self.assertTrue(packed.startswith("Start"))
        self.assertTrue(packed.endswith("Final error"))
        self.assertIn("[partial result]", packed)
        self.assertGreater(len(packed), 1500)


class ContextLimits(unittest.TestCase):
    def test_forward_progress_extends_exhaustive_reads_only_to_hard_cap(self):
        turn = reasoning.Turn("List all jobs", "")
        turn.register("jobs", "Queue", lambda page=1: dict(page=page, rows=[page], next_page=page+1),
                      page={"type": "integer", "minimum": 1, "maximum": 100})
        turn.configure()
        turn.read_scope("jobs")
        self.assertEqual(len(turn.observations), 12)
        self.assertIn("jobs page 13 with the same filters", turn.remaining())

    def test_only_required_months_earn_additional_reads(self):
        for month, limit in (("2025-01", 7), ("2024-12", 6)):
            turn = reasoning.Turn("Compare January and February 2025", "")
            turn.register("monthly", "Month", lambda month: {"month": month}, month={"type": "string"})
            turn.configure()
            for m in ["2024-01", "2024-02", "2024-03", "2024-04", "2024-05", month]:
                turn.read("monthly", {"month": m})
            self.assertEqual(turn.limit, limit)

    def test_latest_answer_keeps_subject_and_tail(self):
        pairs = [["job A", "done"], ["job B", "ю" * 10000 + "quota"]]
        history = worker.messages("Why?", pairs)[1:-1]
        self.assertEqual(history[0]["content"], "job B")
        self.assertTrue(history[1]["content"].endswith("quota"))
        self.assertEqual(len(history), 2)

    def test_long_reply_keeps_final_caveat(self):
        reply = reasoning.bounded_reply("Result " + "x" * 4000 + " missing data")
        self.assertLessEqual(len(reply), 3200)
        self.assertIn("[partial result]", reply)
        self.assertTrue(reply.endswith("missing data"))
