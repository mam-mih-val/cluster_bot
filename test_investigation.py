from contextlib import closing
from datetime import date, timedelta
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import personal
import reasoning
import worker


class Investigation(unittest.TestCase):
    def setUp(self):
        root = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.object(personal, "DB", Path(root) / "test.db"))
        self.db = self.enterContext(closing(personal.database()))
        last = date.today().replace(day=1) - timedelta(days=1)
        with self.db as db:
            for day, category in [(last, "housing"), (date.today(), "transfer")]:
                db.execute("""INSERT INTO entries(day,currency,account,description,cents,category)
                    VALUES(?,'RUB','sber','Alex Smith',-3400000,?)""", (day.isoformat(), category))

    def query(self, model):
        with patch.object(worker, "relay", return_value={"accepted": True}) as send, \
                patch.object(worker, "personal_model", side_effect=model):
            worker.process({"id": 42, "lease": "fake",
                            "prompt": "Lorry, my housing expenses look suspiciously low. Can you investigate?"})
            return send.call_args.args[1]["reply"]

    def test_observations_inform_next_lookup(self):
        def model(system, data, schema, **kwargs):
            results = data["observations"]
            self.assertIn("34,000.00", results["monthly_housing"])
            if len(results) == 1:
                return '{"tool":"trace_housing","summary":""}'
            self.assertIn("transfer · Alex Smith", results["trace_housing"])
            self.assertNotIn("trace_housing", schema["properties"]["tool"]["enum"])
            return '{"tool":"finish","summary":"Check transfer #2."}'
        answer = self.query(model)
        self.assertIn("Check transfer #2.", answer)
        self.assertIn("#2 ·", answer)

    def test_unavailable_and_unsupported(self):
        for raw in ("", '{"tool":"/lorry reset","summary":""}', '{"tool":"monthly_housing","summary":""}'):
            answer = self.query(lambda *a, **k: raw)
            self.assertIn("transfer · Alex Smith", answer)
            self.assertIn("incomplete", answer)
            self.assertEqual(self.db.execute("SELECT count(*) FROM entries").fetchone()[0], 2)

    def test_bound(self):
        def select(system, data, schema, **kwargs):
            return '{"tool":"' + next(iter(data["tools"]), "finish") + '","summary":"ok"}'
        tools = {str(i): ("read", lambda: "result") for i in range(9)}
        summary, evidence = reasoning.investigate("question", tools, select, instructions="")
        self.assertEqual(len(evidence), 4)
        self.assertEqual(summary, "ok")
