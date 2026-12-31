"""Worker through the actual Ollama transport, using synthetic local responses."""
from contextlib import closing
from datetime import date, timedelta
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import capabilities
import lorry
import personal
import planning
import reasoning
import worker
from monitor import diagnostics


def response(*pieces):
    return io.BytesIO(b"".join(json.dumps(piece).encode() + b"\n" for piece in pieces))


def select(tool, **arguments):
    decision = {"tool": tool}
    if arguments:
        decision["arguments"] = arguments
    return response({"message": {"content": json.dumps(decision)}, "done": True})


def final(text):
    return response({"message": {"thinking": "hidden"}},
                    {"message": {"content": text}, "done": True, "prompt_eval_count": 456, "eval_count": 23})


class Answers(unittest.TestCase):
    def setUp(self):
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
        answer = self.process("Lorry, how much have I spent on living expenses this month?", select("spending_overview"),
                              select("finish"), final("Essential categories total 9,600 RUB. Check #2."))
        self.assertIn("9,600", answer)
        self.assertEqual([r["think"] for r in self.requests], [False, False, True])
        self.assertTrue(all(r["options"]["num_ctx"] == 16384 for r in self.requests))
        self.assertNotIn("format", self.requests[-1])
        self.assertNotIn("tools", self.inputs[-1])
        overview = self.inputs[-1]["observations"]["spending_overview"]
        self.assertEqual(overview["essentials"], "9,600.00")
        self.assertEqual(overview["total"], "9,800.00")
        self.assertEqual(overview["largest"]["id"], 2)
        self.assertNotIn("hidden", str(lorry.chat_history(self.db)))
        self.assertEqual(diagnostics.snapshot()["last"]["generations"][-1], ("answer", 456, 23, 16384))
        self.process("And what did housing cost?", response({"message": {"content": '{"agent":"Lorry"}'}}),
                     select("category_summary", category="housing"), select("finish"), final("Housing is 1,500 RUB."))
        result = self.process("But I paid roughly 25000 RUB a month in rent",
                              response({"message": {"content": '{"agent":"Lorry"}'}}),
                              select("payment_matches", amount=25000, currency="RUB"),
                              select("finish"), final("Check transfer #4. The amount alone cannot confirm rent."))
        self.assertIn("transfer #4", result)
        self.assertIn("1,500 RUB", str(self.inputs[1]["context"]["recent_exchanges"]))
        self.assertNotIn("record_rent", self.inputs[1]["tools"])
        self.assertNotIn("rent_history", self.inputs[1]["tools"])
        evidence = next(iter(self.inputs[-1]["observations"].values()))
        self.assertEqual(evidence["months"][str(self.day)[:7]]["closest"][0]["id"], 4)
        self.assertEqual(evidence["months"][str(self.last)[:7]]["closest"][0]["id"], 5)
        self.assertEqual(planning.saved(self.db, "RUB", str(self.day)[:7]), {})

    def test_partial_category_is_distinct_from_household_total(self):
        reply = self.process("Lorry, how much does everyday life cost me?",
                             select("category_summary", category="groceries"), TimeoutError())
        observation = next(iter(self.inputs[-1]["observations"].values()))
        self.assertIn("8,100.00", observation["category_detail"])
        self.assertEqual(observation["whole_month"]["essentials"], "9,600.00")
        self.assertIn("9,600.00", reply)
        self.assertIn("9,800.00", reply)
        self.assertNotIn("Private label", reply)
        self.assertNotIn("category_detail", reply)

    def test_repeated_read_can_finish_without_another_query(self):
        result = self.process("Lorry, compare my expenses", select("spending_overview"),
                              select("spending_overview"), select("spending_overview"),
                              final("Essential categories total 9,600 RUB."))
        self.assertIn("9,600", result)
        self.assertNotIn("format", self.requests[-1])
        self.assertEqual(len(diagnostics.snapshot()["last"]["checks"]), 1)

    def test_unavailable_does_not_publish_transaction_rows_or_lose_followup(self):
        reply = self.process("Lorry, please explain these outgoings", select("transactions"), TimeoutError())
        self.assertIn("4 matching records", reply)
        self.assertEqual(diagnostics.snapshot()["last"]["issue"], "model_timeout")
        for value in ("Private label", "signed_total", "rows", "{", "main"):
            self.assertNotIn(value, reply)
        self.assertFalse(lorry.chat_history(self.db))
        self.process("Lorry, was that recurring?",
                     response({"message": {"content": '{"tool":"clarify","summary":"Which payment?"}'}}))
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
            reply = self.process("Lorry, what are my housing expenses?", select("finish"), bad)
            self.assertIn("1,500.00", reply)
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
