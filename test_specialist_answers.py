"""Worker through the actual Ollama transport, using synthetic local responses."""
from contextlib import closing
from datetime import date, timedelta
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

import agents
import capabilities
import lorry
import personal
import planning
import reasoning
import worker
from test_delegation import named_routes, judge, finding, lookup, plan as investigation_plan, ruling
from monitor import diagnostics


def response(*pieces):
    return io.BytesIO(b"".join(json.dumps(piece).encode() + b"\n" for piece in pieces))


def first_read(tool, **arguments):
    choice = {"choice": tool}
    if tool in ("aggregate", "spending_overview", "spending"):
        choice["by_account"] = arguments.get("by_account", False)
    return structured(choice), structured(arguments)


def inspected():
    return (structured(json.loads(judge())),)


def compare_plan():
    request = json.loads(investigation_plan("Check January", "spending_overview", "spending_overview",
                                            intent="compare", months=["2025-01", "2025-02"]))
    for step, month in zip(request["scope"]["steps"], request["scope"]["months"]):
        step["focus"] = month
    return request


def select(tool, **arguments):
    decision = {"tool": tool}
    if arguments:
        decision["arguments"] = arguments
    return response({"message": {"content": json.dumps(decision)}, "done": True})


def structured(data):
    return response({"done": True, "message": {"content": json.dumps(data)}})


def approval():
    return structured(json.loads(ruling()))


def final(text):
    return response({"message": {"thinking": "hidden"}},
                    {"message": {"content": text}, "done": True, "prompt_eval_count": 456, "eval_count": 23})


class Answers(unittest.TestCase):
    def setUp(self):
        self.enterContext(named_routes("Lorry"))
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(personal, "DB", root / "ledger.db"))
        self.enterContext(patch.multiple(worker, FILE=root / "history.json", LIMIT=5,
                                        MODEL="sample", URL="http://localhost:11434",
                                        AGENT_CONTEXT_SIZE=16384, AGENT_MAX_TOKENS=3072,
                                        PERSONAL_THINKING=True))
        self.send = self.enterContext(patch.object(worker, "relay", return_value={"accepted": True}))
        self.ollama = self.enterContext(patch.object(worker.urllib.request, "build_opener")).return_value.open
        self.db = self.enterContext(closing(personal.database()))
        self.day = date.today()
        self.last = self.day.replace(day=1) - timedelta(days=1)
        with self.db as db:
            db.executemany("""INSERT INTO entries(id,day,currency,account,description,cents,category)
                VALUES(?,?,'RUB','main','Private label',?,?)""", [
                (1, self.day.isoformat(), -150000, "housing"),
                (2, self.day.isoformat(), -810000, "groceries"),
                (3, self.day.isoformat(), -20000, "dining"),
                (4, self.day.isoformat(), -2470000, "transfer"),
                (5, self.last.isoformat(), -2500000, "housing"),
            ])
        self.uid = 0

    def process(self, prompt, *responses):
        self.uid += 1
        self.send.reset_mock()
        self.ollama.reset_mock()
        self.ollama.side_effect = responses
        with diagnostics.trace("Lorry", self.uid):
            worker.process({"id": self.uid, "lease": "test", "prompt": prompt})
        self.send.assert_called_once()
        self.requests = [json.loads(c.args[0].data) for c in self.ollama.call_args_list]
        self.inputs = [json.loads(r["messages"][1]["content"]) for r in self.requests]
        return self.send.call_args.args[1]["reply"]

    def test_ordinary_question_then_correction(self):
        answer = self.process("Lorry, how much have I spent on living expenses this month?", *first_read("spending_overview"),
                              *inspected(), final("Essential categories total 9,600 RUB. Check #2."), approval())
        self.assertIn("9,600", answer)
        self.assertEqual([r["think"] for r in self.requests], [False, False, True, True, True])
        self.assertTrue(all(r["options"]["num_ctx"] == 16384 for r in self.requests))
        self.assertNotIn("format", self.requests[-2])
        self.assertNotIn("tools", self.inputs[-1])
        overview = next(iter(self.inputs[-2]["observations"].values()))
        self.assertEqual(overview["essentials"], "9,600.00")
        self.assertEqual(overview["total"], "9,800.00")
        self.assertEqual(overview["largest"]["id"], 2)
        self.assertNotIn("hidden", str(lorry.chat_history(self.db)))
        self.assertEqual(diagnostics.snapshot()["last"]["generations"][-2], ("answer", 456, 23, 16384))
        self.process("And what did housing cost?",
                     *first_read("category_summary", category="housing"), *inspected(), final("Housing is 1,500 RUB."), approval())
        result = self.process("But I paid roughly 25000 RUB a month in rent",

                              *first_read("payment_matches", amount=25000, currency="RUB"),
                              *inspected(), final("Check transfer #4. The amount alone cannot confirm rent."), approval())
        self.assertIn("transfer #4", result)
        self.assertIn("1,500 RUB", str(self.inputs[0]["context"]["recent_exchanges"]))
        self.assertNotIn("record_rent", self.inputs[0]["sources"])
        self.assertNotIn("rent_history", self.inputs[-2]["observations"])
        evidence = next(iter(self.inputs[-1]["observations"].values()))
        self.assertEqual(evidence["months"][str(self.day)[:7]]["closest"][0]["id"], 4)
        self.assertEqual(evidence["months"][str(self.last)[:7]]["closest"][0]["id"], 5)
        self.assertEqual(planning.saved(self.db, "RUB", str(self.day)[:7]), {})

    def test_planning_timeout_never_preloads_the_category(self):
        reply = self.process("Lorry, what are my housing expenses?", TimeoutError())
        self.ollama.assert_called_once()
        request, = self.requests
        self.assertFalse(request["stream"])
        self.assertEqual(list(request["format"]["properties"]), ["choice", "by_account", "month_scope", "months"])
        self.assertIn("category_summary", self.inputs[0]["sources"])
        self.assertEqual(self.inputs[0]["observations"], {})
        self.assertNotIn("Private label", str(request))
        self.assertNotIn("1,500", reply)
        self.assertIn("Nothing was checked", reply)
        state = diagnostics.snapshot()
        self.assertFalse(state["last"].get("checks"))
        with patch.object(agents, "request", return_value=dict(state, storage="readable")):
            health = agents.detail("Lorry", False)
        self.assertIn("Calls · intent", health)
        self.assertNotIn("1,500", health)

    def test_answer_deadline_includes_startup_and_never_sends_late_text(self):
        with patch.object(worker, "time", wraps=worker.time) as clock:
            clock.monotonic.side_effect = [0, 359, 361]
            self.ollama.return_value = final("late answer")
            with diagnostics.trace("Lorry", 2):
                result = worker.model_request("Report", {"context": {}, "observations": {}}, False,
                                              think=False, stage="answer")
        self.assertEqual(result, "")
        self.assertEqual(diagnostics.snapshot()["last"]["issue"], "model_timeout")

    def test_distinct_months_and_currency_required_for_recurring_amount(self):
        earlier = self.last.replace(day=1) - timedelta(days=1)
        with self.db as db:
            db.executemany("""INSERT INTO entries(day,currency,account,description,cents,category)
                VALUES(?,?,'main','Private label',-2500000,'housing')""",
                [(self.last.isoformat(), "RUB"), (earlier.isoformat(), "USD")])
        for question, excluded in [("what are my housing expenses in RUB?", "#4"),
                                   ("how much did I spend on housing last month in RUB?", "1,500.00")]:
            self.process("Lorry, " + question, *first_read("category_summary", category="housing", currency="RUB",
                              month=str(self.day if excluded=="#4" else self.last)[:7]), *inspected(), final("Checked."), approval())
            category = self.inputs[-1]["observations"]["R1"]["category_detail"]
            self.assertIn("50,000.00 RUB", category)
            self.assertNotIn(excluded, category)

    def test_single_lookup_gets_a_focused_binding_and_review(self):
        reply = self.process("Lorry, what does everyday life cost me?", *first_read("spending_overview"),
                             *inspected(), final("Essential categories total 9,600 RUB."), approval())
        self.assertIn("9,600", reply)
        self.assertEqual([r["think"] for r in self.requests], [False, False, True, True, True])
        self.assertEqual(self.inputs[1]["task_id"], "T1")
        self.assertNotIn("tools", self.inputs[-1])
        self.assertEqual(self.inputs[-2]["observations"]["spending_overview"]["total"], "9,800.00")

    def test_comparison_streams_thinking_and_reviews_both_periods(self):
        data = compare_plan()
        data["goals"].append("Check February")
        for i, step in enumerate(data["scope"]["steps"], 1):
            step["goal"] = f"G{i}"
        verify = final(json.dumps({"verdict": "complete", "coverage": {"G1": ["R1"], "G2": ["R2"]},
                                   "reason": "Both monthly totals checked."}))
        reply = self.process("Lorry, compare spending in January and February 2025", structured({"choice": "divide"}), final(json.dumps(data)),
                             structured({"month": "2025-01"}), structured({"month": "2025-02"}),
                             structured(json.loads(finding("R1"))), structured(json.loads(finding("R2"))), verify,
                             final("No imported spending in either month."), final(ruling("R1", "R2")))
        self.assertIn("either month", reply)
        self.assertEqual(self.inputs[3]["outstanding"], ["month 2025-02"])
        self.assertFalse(self.inputs[3]["observations"])
        self.assertTrue(all(r["stream"] for r in self.requests if r["think"]))
        self.assertEqual([r["think"] for r in self.requests], [False, True] + [False] * 4 + [True] * 3)
        self.assertEqual([r["options"]["num_predict"] for r in self.requests],
                         [128, 1536, 384, 384, 512, 512, 2048, 3072, 1536])
        self.assertEqual(self.inputs[0]["observations"], {})
        self.assertNotIn("propose_target", self.inputs[0]["sources"])
        self.assertNotIn("tools", self.inputs[4])
        self.assertEqual(diagnostics.snapshot()["last"]["verdicts"], ["complete"])
        self.assertNotIn("hidden", str(self.inputs))

    def test_goal_limit_recovers_once_and_keeps_review(self):
        truncated = response({"done": True, "done_reason": "length", "eval_count": 1536,
                              "message": {"content": "discarded fragment"}})
        reply = self.process("Lorry, compare spending in January and February 2025", structured({"choice": "divide"}), truncated,
                             structured(compare_plan()), structured({"month": "2025-01"}),
                             structured({"month": "2025-02"}), structured(json.loads(finding("R1"))), structured(json.loads(finding("R2"))),
                             final(judge("R1", "R2")), final("Both months checked."), final(ruling("R1", "R2")))
        self.assertIn("Both months checked", reply)
        self.assertEqual([r["think"] for r in self.requests], [False, True] + [False] * 5 + [True] * 3)
        self.assertEqual(self.inputs[1], self.inputs[2])
        self.assertEqual(self.requests[1]["format"], self.requests[2]["format"])
        self.assertTrue(self.requests[2]["stream"])
        self.assertEqual(self.requests[2]["options"]["num_predict"], 1024)
        self.assertNotIn("discarded fragment", str(self.inputs))
        trace = diagnostics.snapshot()["last"]
        self.assertEqual(trace["issue"], "model_output_limit")
        self.assertEqual(trace["verdicts"], ["complete"])
        self.assertEqual(len(trace["checks"]), 2)
        self.assertEqual(trace["calls"], 10)

    def test_selector_timeout_does_not_disable_verification_or_replay_reads(self):
        turn = reasoning.Turn("Why did the job fail?", "", supervisor_role="Austin", review=True)
        with patch.object(worker, "personal_model", side_effect=[
                '{"goals":["Check failure"]}', worker.ThinkingLimit,
                '{"tool":"detail","final_read":true}',
                '{"verdict":"complete","coverage":{"G1":["R1"]},"reason":"Checked."}',
                "Memory exceeded."]) as model:
            detail = Mock(return_value="Out of memory")
            turn.register("detail", "Job details", detail)
            with diagnostics.trace("Austin", 1):
                self.assertEqual(worker.run_specialist(turn, think=True), ("Memory exceeded.", "finish"))
        detail.assert_called_once_with()
        self.assertEqual([(c.kwargs["stage"], c.kwargs["think"]) for c in model.call_args_list],
                         [("goal", True), ("select", True), ("select", False),
                          ("verify", True), ("answer", True)])
        self.assertEqual(diagnostics.snapshot()["last"]["context_counts"], {"fallback_select": 1})

    def test_slow_thinking_retries_only_answer_and_resets_next_turn(self):
        class SlowStream(io.BytesIO):
            def __iter__(self):
                yield b'{"message":{"thinking":"private","content":" "}}'
                if issue == "model_timeout":
                    raise TimeoutError
                clock.monotonic.return_value += 91
                yield b'{"message":{"thinking":"still private"}}'

        for issue in ("model_timeout", "model_thinking_limit"):
            with self.subTest(issue=issue), patch.object(worker, "time", wraps=worker.time) as clock:
                clock.monotonic.return_value = 0
                slow = SlowStream()
                decision = structured({"choice": "spending_overview", "by_account": False})
                reply = self.process("Lorry, what does everyday life cost me?", decision, structured({}), *inspected(), slow,
                                     final("Essential categories total 9,600 RUB."), approval())
                self.assertIn("9,600", reply)
                self.assertTrue(slow.closed)
                self.assertEqual(self.inputs[3], self.inputs[4])
                self.assertNotIn("private", str(self.inputs[-1]))
                self.assertEqual([r["think"] for r in self.requests], [False, False, True, True, False, True])
                trace = diagnostics.snapshot()["last"]
                self.assertEqual(len(trace["checks"]), 1)
                self.assertEqual(trace["issue"], issue)
        self.process("Lorry, what does everyday life cost me?", *first_read("spending_overview"),
                     *inspected(), final("9,600 RUB."), approval())
        self.assertTrue(self.requests[-2]["think"])

    def test_second_limit_withholds_unapproved_report(self):
        def limited():
            return response({"done": True, "done_reason": "length", "message": {"content": "fragment"}})
        decision = structured({"choice": "spending_overview", "by_account": False})
        reply = self.process("Lorry, what does everyday life cost me?", decision, structured({}), *inspected(), limited(), limited())
        self.assertEqual(len(self.requests), 5)
        self.assertNotIn("fragment", reply)
        self.assertNotIn("9,600", reply)

    def test_partial_category_is_distinct_from_household_total(self):
        reply = self.process("Lorry, how much does everyday life cost me?",
                             *first_read("category_summary", category="groceries"), TimeoutError())
        observation = next(iter(self.inputs[-1]["observations"].values()))
        self.assertIn("8,100.00", observation["category_detail"])
        self.assertEqual(observation["whole_month"]["essentials"], "9,600.00")
        self.assertNotIn("9,600.00", reply)
        self.assertNotIn("9,800.00", reply)
        self.assertNotIn("Private label", reply)
        self.assertNotIn("category_detail", reply)

    @patch.object(worker, "AGENT_SUPERVISION", False)
    def test_repeated_read_can_finish_without_another_query(self):
        scope = json.loads(lookup("spending_overview"))
        scope["scope"]["intent"] = "compare"
        result = self.process("Lorry, compare my expenses", structured(scope), structured({}),
                              select("spending_overview"), structured({}), final("Essential categories total 9,600 RUB."))
        self.assertIn("9,600", result)
        self.assertNotIn("format", self.requests[-1])
        self.assertEqual(len(diagnostics.snapshot()["last"]["checks"]), 1)
        self.assertEqual(len(self.requests), 5)

    def test_unavailable_does_not_publish_transaction_rows_or_lose_followup(self):
        reply = self.process("Lorry, please explain these outgoings", *first_read("transactions"), TimeoutError())
        self.assertNotIn("4 matching records", reply)
        self.assertEqual(diagnostics.snapshot()["last"]["issue"], "model_timeout")
        for value in ("Private label", "signed_total", "rows", "{", "main"):
            self.assertNotIn(value, reply)
        self.assertFalse(lorry.chat_history(self.db))
        self.process("Lorry, was that recurring?",
                     structured({"choice": "clarify_source"}))
        previous = self.inputs[0]["context"]["previous_incomplete_check"]
        self.assertIn("outgoings", previous["question"])
        self.assertEqual(previous["checks"], ["transactions"])
        self.assertNotIn("Private label", str(previous))

    def test_incomplete_or_unsafe_synthesis(self):
        for bad, issue in [(response({"message": {"content": "private partial"}}), "model_incomplete_stream"),
                           (response({"done": True, "done_reason": "length",
                                      "message": {"content": "private partial"}}), "model_output_limit"),
                           (final('{"rows":[{"label":"private partial"}]}'), "unsafe_answer"),
                           (final("I saved private partial"), "unsafe_answer")]:
            reply = self.process("Lorry, what are my housing expenses?", *first_read("category_summary", category="housing"),
                                 *inspected(), bad, TimeoutError())
            self.assertNotIn("1,500.00", reply)
            self.assertNotIn("Private label", reply)
            self.assertNotIn("private partial", reply)
            self.assertEqual(diagnostics.snapshot()["last"]["issue"], issue)

    def test_compaction_keeps_totals_and_original_goal(self):
        page = {"rows": [{"note": "ю" * 500}] * 10, "matched": 500, "signed_total": "-100"}
        data = {"context": {"recent_exchanges": [["old", "x"*3000], ["last", "reply"]]},
                "observations": {"transactions": page}, "question": "What changed?"}
        packed = reasoning.compact("system", data, 1700)
        self.assertEqual(packed["question"], data["question"])
        self.assertEqual(packed["context"]["recent_exchanges"], [["last", "reply"]])
        result = packed["observations"]["transactions"]
        self.assertEqual(result["matched"], 500)
        self.assertEqual(len(result["rows"]) + result["omitted_rows"], 10)
        self.assertEqual(len(page["rows"]), 10)
        self.assertIsNone(reasoning.compact("system", data, 100))

    def test_separate_currencies_and_tolerance(self):
        with self.db as db:
            db.execute("INSERT INTO budgets VALUES(?, 'USD', 50000)", (str(self.day)[:7],))
        self.assertIn("needs", capabilities.spending_overview(self.db))
        self.assertIn("needs", capabilities.payment_matches(self.db, 25000))
        exact = capabilities.payment_matches(self.db, 25000, "RUB", 0)
        self.assertEqual(exact["months"][str(self.day)[:7]]["count"], 0)
        self.assertEqual(exact["months"][str(self.last)[:7]]["count"], 1)
