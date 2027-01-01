from contextlib import closing
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

import lorry
import personal
import production
import worker
from test_delegation import named_routes, reviewed
from test_personal import workbook


class Lorry(unittest.TestCase):
    def setUp(self):
        self.enterContext(named_routes())
        tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(personal, "DB", tmp/"ledger"))
        self.enterContext(patch.object(production, "DB", tmp/"queue"))
        self.con = self.enterContext(closing(personal.database()))
        self.ask = Mock(return_value="")
        self.rows = [["Date", "Description", "Amount"],
                     ["2020-12-01", "Salary", 1000], ["2020-12-03", "Rent", -400],
                     ["2021-02-01", "Metro", -20], ["2021-02-02", "Internal transfer", -900]]
        personal.import_statement(self.con, workbook(self.rows), "RUB", "bank")

    def chat(self, q):
        return lorry.answer(self.con, q, 42, self.ask)

    def test_housing_question(self):
        question = "Lorry, what are my housing costs?"
        voice, prompt = worker.route_voice(question)
        self.assertEqual(voice, "Lorry")
        reply = "Housing averaged 200.00 RUB in the previous two recorded months."
        with patch.object(worker, "personal_model", side_effect=reviewed("category", reply)) as model:
            self.assertEqual(worker.agent_request(question, voice, prompt, 1), reply)
            self.assertEqual([c.kwargs["stage"] for c in model.call_args_list], ["goal", "assistant", "verify", "answer", "final"])
            self.assertIn("200.00", model.call_args_list[1].args[1]["observations"]["R1"])
        answer = self.chat(prompt)
        self.ask.assert_not_called()
        self.assertIn("Budget average · 200.00", answer)
        self.assertIn("Months with charges · 1 · Average 400.00", answer)
        self.assertIn("2021-02 · 0.00", answer)
        self.assertIn("#2 · 2020-12-03", answer)
        self.assertNotIn("Metro", answer)
        self.assertIn("2020-12 · 400.00", self.chat("How much did I spend on housing in December 2020?"))

    def test_budget(self):
        result = self.chat("What's my budget?")
        self.assertIn("Estimated monthly budget 210.00", result)
        self.assertIn("Income 500.00 · Spending 210.00 · Net 290.00", result)
        self.assertIn("housing 200.00", result)
        self.assertIn("Spending 20.00", self.chat("last 1 month"))
        personal.import_statement(self.con, workbook(self.rows), "USD", "bank2")
        self.assertIn("Include one currency", self.chat("budget"))
        self.assertIn("210.00", self.chat("budget RUB"))

    def test_current_month(self):
        today = lorry.date.today().isoformat()
        personal.import_statement(self.con, workbook([self.rows[0], [today, "Rent", -100]]),
                                  "RUB", "bank")
        with self.con:
            self.con.execute("INSERT INTO budgets VALUES(?,?,?)", (today[:7], "RUB", 50000))
        reply = self.chat("budget")
        self.assertIn("Limit 500.00 · Remaining 400.00", reply)
        self.assertIn("Estimated monthly budget 210.00", reply)

    def test_memory(self):
        self.chat("Transport is flexible")
        self.chat("I can walk to school")
        with closing(personal.database()) as new:
            result = lorry.answer(new, "What can I cut?", 43, self.ask)
        self.assertIn("Review for savings 10.00", result)
        self.ask.assert_not_called()
        self.assertIn("I can walk", str(lorry.chat_history(self.con)))
        self.chat("forget me")
        self.assertIn("Likely essentials 210.00", self.chat("budget"))

    def test_chart(self):
        with patch.object(worker, "relay", return_value={"accepted": True}) as send:
            worker.process({"id":42, "lease":"x", "prompt":"Lorry, graph spending"})
            self.assertIn("charts queued", send.call_args.args[1]["reply"])
        with closing(production.report_database()) as db:
            name, data = db.execute("SELECT filename,data FROM report_outbox").fetchone()
        self.assertTrue(name.startswith("lorry-RUB"))
        self.assertTrue(data.startswith(b"%PDF-"))

    def test_classification(self):
        raw = workbook([self.rows[0], ["2021-02-01", "Foo 123", -10]])
        self.ask.return_value = '{"categories":["dining"]}'
        personal.import_statement(self.con, raw, "RUB", "bank", lambda x: lorry.categorize(x, self.ask))
        self.assertEqual(self.ask.call_args.args[1], ["Foo #"])
        self.assertIn("dining 5.00", self.chat("budget"))
        for response in ('{"categories":["transfer"]}', 'bad'):
            self.ask.return_value = response
            self.assertEqual(lorry.categorize(["Foo"], self.ask), {})
        with patch.object(worker,"URL","https://external.example"), patch.object(worker.urllib.request,"build_opener") as post:
            self.assertEqual(worker.personal_model("x", {}, False), "")
            post.assert_not_called()
