"""Benchmarks run without a model, personal files or network."""
from contextlib import redirect_stderr
from copy import deepcopy
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import benchmark_agents as bench
import eval_ollama
from monitor import RequestMetrics
import reasoning
import worker


class Packing(unittest.TestCase):
    def test_cached_row_costs_match_reference_for_all_budgets(self):
        original = dict(context={}, question="Check 1234 Kalinka", observations={
            "jobs": dict(rows=[dict(id=i, note="Ошибка" if i == 4 else 'x"\\🍏'*3) for i in range(15)]),
            "logs": dict(omitted_rows=9, rows=["worker", "1234 failed", "Kalinka", "done"])})
        saved = deepcopy(original)
        for size in range(120, 1100, 17):
            packed = reasoning._pack(original, size)
            expected = deepcopy(original)
            while reasoning.cost(expected) > size:
                pages = [p for p in expected["observations"].values() if len(p["rows"]) > 1]
                if not pages:
                    expected = None
                    break
                page = max(pages, key=lambda p: reasoning.cost(p["rows"]))
                rows = page["rows"]

                def priority(i):
                    text = str(rows[i]).lower()
                    score = int("1234" in text or "kalinka" in text) + 3*bool(reasoning.SIGNAL.search(text))
                    return score, i in (0, len(rows)-1), -i

                rows.pop(min(range(len(rows)), key=priority))
                page["omitted_rows"] = page.get("omitted_rows", 0) + 1
            self.assertEqual(packed, expected)
        self.assertEqual(saved, original)

    def test_tokenizer_checks_final_serialization_and_reserves_template(self):
        class Bytes:
            def encode(self, text, add_special_tokens):
                self.ids = list(text.encode())
                return self
        data = dict(context={}, observations={"page": dict(rows=["я"*40]*8)})
        with patch.dict(os.environ, AGENT_TOKENIZER_FILE="local"), patch.object(
                reasoning, "load_tokenizer", return_value=Bytes()):
            packed = reasoning.compact("System", data, 720)
            self.assertLessEqual(reasoning.cost(packed) + 6 + 256, 720)
            self.assertGreater(packed["observations"]["page"]["omitted_rows"], 0)
            self.assertIsNone(reasoning.compact("System", data, 260))
        self.assertEqual(len(data["observations"]["page"]["rows"]), 8)


class Performance(unittest.TestCase):
    def test_only_exact_command_receipt_can_claim_a_write(self):
        receipt = ("Luv · Saved 34,000.00 RUB for housing · monthly from 2027-01. "
                   "Month-specific amounts take priority.\nReport")
        with patch.object(eval_ollama.planning, "overview", return_value="Report"):
            for case, text, calls, expected in (("confirmation", receipt, 0, True),
                                                ("confirmation", receipt, 1, False),
                                                ("confirmation", receipt + " I saved another.", 0, False),
                                                ("continuation", receipt, 0, False)):
                self.assertEqual(eval_ollama.supported_claim(case, text, calls, None, "2027-01"), expected)


    def test_timing_aggregation_and_privacy(self):
        metrics = RequestMetrics()
        with metrics.trace("test", 1):
            with metrics.parallel_branch():
                metrics.generation("verify", dict(prompt_eval_count=100, eval_count=12,
                                   eval_duration=500000000, load_duration=2000000,
                                   prompt_eval_duration=100000000, message="private"), 16384)
        record = metrics.snapshot()["last"]
        self.assertNotIn("private", str(record))
        report = bench.summarize([dict(record, elapsed_ms=10, checks={"ok": True}, case="verify")])
        self.assertEqual(report["generated_tokens_s"], 24)
        self.assertEqual(report["prompt_tokens_s"], 1000)
        self.assertEqual(report["load_ms"], 2)
        self.assertEqual(bench.latency(range(1, 101))["p95_ms"], 95)

    def test_offline_matrix_and_baseline(self):
        with tempfile.TemporaryDirectory() as root, redirect_stderr(io.StringIO()), patch.object(
                worker, "personal_model", side_effect=AssertionError("No Ollama")):
            base = Path(root) / "base.json"
            args = ["--offline", "--contexts", "16384", "32768", "--repeat", "2"]
            self.assertEqual(bench.main(args + ["--output", str(base)]), 0)
            report = json.loads(base.read_text())
            small, large = report["runs"]
            self.assertEqual(small["summary"]["passed"], 10)
            self.assertGreater(small["summary"]["context_counts"]["omitted_rows"],
                               large["summary"]["context_counts"]["omitted_rows"])
            self.assertEqual(bench.compare(small, report)["regressions"], [])
            small = deepcopy(small)
            small["cases"]["review"]["pass_percent"] = 0
            self.assertEqual(bench.compare(small, report)["regressions"], ["review"])

    def test_live_matrix_isolated_and_failing_cases_return_nonzero(self):
        seen = []
        def simulate(collect):
            seen.append((worker.MODEL, worker.AGENT_CONTEXT_SIZE, worker.PERSONAL_THINKING))
            collect(dict(case="check", elapsed_ms=18, calls=1, checks=dict(correct=worker.PERSONAL_THINKING)))
        before = worker.MODEL, worker.AGENT_CONTEXT_SIZE, worker.PERSONAL_THINKING
        with tempfile.TemporaryDirectory() as root, patch.object(bench.eval_ollama, "evaluate", simulate), \
                patch.object(bench, "loaded_model", return_value=dict(digest="test")), redirect_stderr(io.StringIO()):
            rc = bench.main(["--models", "alpha", "beta", "--contexts", "16384", "32768",
                             "--thinking", "both", "--output", str(Path(root) / "test.json")])
        self.assertEqual(rc, 1)
        self.assertEqual(len(set(seen)), 8)
        self.assertEqual(before, (worker.MODEL, worker.AGENT_CONTEXT_SIZE, worker.PERSONAL_THINKING))
