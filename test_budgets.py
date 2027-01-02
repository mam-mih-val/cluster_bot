"""Adaptive specialist history and generation limits, without a live model."""
from contextlib import closing
import io
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import budgets
import delegation
import personal
import reasoning
import worker
from test_delegation import finding, judge, plan, ruling, select


class AdaptiveBudgets(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, AGENT_TOKENIZER_FILE=""))
        self.enterContext(patch.multiple(worker, AGENT_CONTEXT_SIZE=32768, AGENT_MAX_TOKENS=None,
                                         MODEL="test", URL="http://127.0.0.1:7777", LIMIT=5))
        self.enterContext(patch.multiple(budgets, OVERRIDES=dict.fromkeys(budgets.TARGETS), HISTORY=None))
        self.open = self.enterContext(patch.object(worker.urllib.request, "build_opener")).return_value.open

    @staticmethod
    def response(text):
        return io.BytesIO((json.dumps(dict(done=True, message=dict(content=text))) + "\n").encode())

    def request(self, stage, data, think=True):
        self.open.return_value = self.response("ok")
        self.assertEqual(worker.model_request("test", data, False, stage=stage, think=think), "ok")
        body = json.loads(self.open.call_args.args[0].data)
        self.assertEqual(body["options"]["num_ctx"], worker.AGENT_CONTEXT_SIZE)
        return body["options"]["num_predict"], json.loads(body["messages"][1]["content"])

    def test_setting_precedence_and_validation(self):
        with patch.dict(os.environ, CONTEXT_SIZE="32768", AGENT_CONTEXT_SIZE="auto"):
            self.assertEqual(budgets.context_size(), 32768)
            os.environ["AGENT_CONTEXT_SIZE"] = "8192"
            self.assertEqual(budgets.context_size(), 8192)
            for bad in ("0", "-1", "32K"):
                os.environ["AGENT_CONTEXT_SIZE"] = bad
                with self.assertRaisesRegex(ValueError, "AGENT_CONTEXT_SIZE"):
                    budgets.context_size()

    def test_32k_investigation_through_ollama_transport(self):
        case = reasoning.Turn("Investigate job 42", "Lead", review=True, supervisor_role="Austin",
                              department=delegation.Department("Austin"))
        case.register("jobs", "Queue", lambda: "42|PENDING")
        case.context["recent_exchanges"] = [["private dialogue", "old reply"]]
        self.open.side_effect = [self.response(value) for value in
                                 [plan("Check queue", "jobs"), select("jobs"), finding(),
                                  judge(), "Job 42 is pending.", ruling()]]
        self.assertEqual(worker.run_specialist(case, think=True), ("Job 42 is pending.", "finish"))
        payloads = [json.loads(call.args[0].data) for call in self.open.call_args_list]
        self.assertEqual([p["options"]["num_predict"] for p in payloads],
                         [2048, 2048, 1024, 4096, 4096, 3072])
        self.assertTrue(all(p["options"]["num_ctx"] == 32768 for p in payloads))
        self.assertIn("private dialogue", str(payloads[0]))
        self.assertNotIn("private dialogue", str(payloads[2]))
        self.assertNotIn("private dialogue", str(payloads[-1]))
        self.assertNotIn("assistant_reports", str(payloads[-1]))

    def test_status_and_named_chat_use_the_same_configuration(self):
        with patch.object(worker.opener, "open", return_value=io.BytesIO(b'{"models":[]}')):
            status = worker.command("/model", {"pairs": [], "think": False})
        for value in ["context 32768", "history 7104", "verify 4096", "final 3072", "global cap auto"]:
            self.assertIn(value, status)
        with patch.object(budgets, "HISTORY", 0):
            pairs = [["yesterday", "private"]]
            self.assertEqual(len(worker.messages("Hello", pairs, "Jane")), 2)
            self.assertEqual(len(worker.messages("Hello", pairs)), 4)

    def test_limits_scale_and_simple_calls_remain_short(self):
        self.assertEqual(worker.agent_budget(24576).limit("verify"), 3072)
        self.assertEqual(worker.agent_budget(65536).limit("final"), 3072)
        data = dict(context={}, observations={})
        for stage, limit in [("route", 128), ("intent", 128), ("progress", 128), ("goal", 1024), ("select", 512),
                             ("verify", 768), ("final", 512), ("assistant", 1024)]:
            self.assertEqual(self.request(stage, data, think=False)[0], limit)
        self.assertEqual(self.request("answer", data)[0], 3072)
        self.assertEqual(self.request("answer", dict(data, goals={"G1": "Check"}))[0], 4096)
        with patch.dict(budgets.OVERRIDES, verify=5000, assistant=640):
            self.assertEqual(self.request("verify", data)[0], 5000)
            self.assertEqual(self.request("assistant", data, think=False)[0], 640)
            with patch.object(worker, "AGENT_MAX_TOKENS", 3072):
                self.assertEqual(self.request("verify", data)[0], 3072)
                self.assertEqual(self.request("answer", dict(data, goals={"G1": "Check"}))[0], 3072)

    def test_long_evidence_shrinks_output_before_losing_rows(self):
        data = dict(context={}, goals={"G1": "Check"}, observations={"R1": "x"*60000})
        for stage in ("verify", "answer", "final"):
            limit, packed = self.request(stage, data)
            self.assertEqual(packed, data)
            self.assertEqual(limit + reasoning.prompt_tokens("test", data), 32768)
            self.assertGreaterEqual(limit, 1024)
        self.open.reset_mock()
        for stage in ("verify", "answer", "final", "assistant", "team"):
            oversized = dict(data, observations={"R1": "x"*66000})
            self.assertEqual(worker.model_request("test", oversized, False, stage=stage), "")
        self.open.assert_not_called()

    def test_drop_history_before_spending_generation_allowance(self):
        observations = {"R1": "x"*54000}
        data = dict(context={"recent_exchanges": [["old", "x"*6000], ["which?", "last"]]},
                    observations=observations)
        limit, packed = self.request("verify", data)
        self.assertEqual(limit, 4096)
        self.assertEqual(packed["observations"], observations)
        self.assertEqual(packed["context"]["recent_exchanges"], [["which?", "last"]])
        self.assertEqual(len(data["context"]["recent_exchanges"]), 2)

    def test_tokenizer_measures_serialized_history_and_prompt(self):
        class Bytes:
            def encode(self, text, add_special_tokens):
                self.ids = text.encode()
                return self

        pairs = [["old", "old"], ["new", 'я"\\'*1000 + "tail"]]
        with patch.dict(os.environ, AGENT_TOKENIZER_FILE="local"), patch.object(
                reasoning, "load_tokenizer", return_value=Bytes()):
            recent = reasoning.recent_history(pairs, 500)
            self.assertEqual(len(recent), 1)
            self.assertEqual(recent[0][0], "new")
            self.assertTrue(recent[0][1].endswith("tail"))
            self.assertLessEqual(reasoning.cost(recent), 500)
            data = dict(context={}, observations={"R1": "я"*15000})
            limit, packed = self.request("verify", data)
            self.assertEqual(data, packed)
            self.assertEqual(limit, 32768 - 256 - len("test") - reasoning.cost(data))

    def test_recent_history_grows_and_retains_longer_exchanges_across_reloads(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch.object(worker, "FILE", root / "history.json"))
        self.enterContext(patch.object(personal, "DB", root / "ledger.db"))
        con = self.enterContext(closing(personal.database()))
        for role in ("Austin", "Jane", "Lorry"):
            for i in range(6):
                question = f"{role}-{i} " + "q"*900
                worker.save_turn(role, dict(question=question, tools=[]), "a"*1450)
            large = worker.specialist_history(role, con)
            self.assertGreater(sum(len(q)+len(a) for q, a in large), 8000)
            self.assertGreater(len(large[-1][1]), 1200)
            self.assertEqual(large[-1][0], question)
            self.assertLessEqual(reasoning.token_count(reasoning.serialized(large)), 7104)
            with patch.object(worker, "AGENT_CONTEXT_SIZE", 16384):
                small = worker.specialist_history(role, con)
            self.assertLess(len(small), len(large))
            self.assertEqual(small, large[-len(small):])
            with patch.object(budgets, "HISTORY", 0):
                self.assertFalse(worker.specialist_history(role, con))
            with patch.object(budgets, "HISTORY", 250):
                one = worker.specialist_history(role, con)
                self.assertEqual(len(one), 1)
                self.assertLessEqual(reasoning.token_count(reasoning.serialized(one)), 250)
