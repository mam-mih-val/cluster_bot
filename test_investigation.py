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
        self.enterContext(patch.object(worker, "FILE", Path(root) / "history.json"))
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

    @patch.object(worker, "AGENT_SUPERVISION", False)
    def test_focused_checks_in_one_call(self):
        def model(system, data, schema, **kwargs):
            results = data["observations"]
            self.assertIn("34,000.00", results["monthly_housing"])
            self.assertEqual(len(results), 2)
            self.assertIn("transfer · Alex Smith", results["trace_housing"])
            self.assertNotIn("trace_housing", schema["properties"]["tool"]["enum"])
            return '{"tool":"finish","summary":"Check transfer #2."}'
        answer = self.query(model)
        self.assertIn("Check transfer #2.", answer)
        self.assertEqual(answer, "Lorry · Check transfer #2.")

    def test_unavailable_and_unsupported(self):
        for raw in ("", '{"tool":"/lorry reset","summary":""}', '{"tool":"monthly_housing","summary":""}'):
            answer = self.query(lambda *a, **k: raw)
            self.assertIn("transfer · Alex Smith", answer)
            self.assertIn("incomplete", answer)
            self.assertEqual(self.db.execute("SELECT count(*) FROM entries").fetchone()[0], 2)

    def test_transcript(self):
        with self.db as db:
            db.execute("""INSERT INTO entries(id,day,currency,account,description,cents,category)
                          VALUES(4030,?,'RUB','alfa','Different label',-3400000,'other')""", (date.today().isoformat(),))
        with patch.object(worker, "relay", return_value={"accepted": True}) as send, \
                patch.object(worker, "personal_model", return_value="") as model:
            def run(text):
                worker.process({"id": 403, "lease": "fake", "prompt": text})
                return send.call_args.args[1]["reply"]
            report = run("The housing expenses are quite low, why so?")
            self.assertIn("#4030", report)
            self.assertEqual([c.kwargs["stage"] for c in model.call_args_list], ["goal", "select"])
            model.reset_mock()
            self.assertIn("Nothing changed", run("4030 is a housing payment?"))
            self.assertIn("other → housing", run("4030 is a housing payment"))
            self.assertIn("Already classified", run("Lorry, classify transaction 4030 as housing payment"))
            report = run("Lorry, I pay 34000 each month for rent")
            self.assertIn("#4030", report)
            self.assertIn("transfer", report)
            self.assertFalse(self.db.execute("SELECT * FROM spending_plans").fetchall())
            self.assertFalse(self.db.execute("SELECT * FROM merchant_rules").fetchall())
            model.assert_called_once()
            self.assertIn("record_rent", model.call_args.args[1]["tools"])

    def test_bound(self):
        def select(system, data, schema, **kwargs):
            if data["tools"]:
                return '{"tool":"' + next(iter(data["tools"])) + '","summary":""}'
            return '{"tool":"finish","summary":"ok"}'
        tools = {str(i): ("read", lambda: "result") for i in range(9)}
        turn = reasoning.Turn("question", "", tools)
        summary, status = turn.run(select, think=False)
        self.assertEqual(len(turn.observations), 4)
        self.assertEqual(status, "finish")
        self.assertEqual(summary, "ok")
