from contextlib import closing
from datetime import date
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import agents
import lorry
import personal
import planning
import worker
from test_delegation import named_routes, scripted


class Planning(unittest.TestCase):
    def setUp(self):
        self.enterContext(named_routes())
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(personal, "DB", self.root / "personal.db"))
        self.enterContext(patch.object(worker, "FILE", self.root / "history.json"))
        self.db = self.enterContext(closing(personal.database()))
        self.today = date(2026, 12, 3)

    def plan(self, text):
        return planning.handle(self.db, planning.parse(text), self.today)

    def test_month_slots_are_not_write_instructions(self):
        self.assertIsNone(planning.month_request("May I check my budget?", self.today))
        self.assertEqual(planning.month_request("Check my budget for May", self.today).period, "2027-05")
        for text in ("Show me the budget for January", "January budget?", "What's my plan in Jan 2027?"):
            self.assertEqual(planning.month_request(text, self.today), planning.Request("show", period="2027-01"))
        for text in ("Please allocate 45k RUB to housing in Jan", "January, reserve 45,000 RUB for housing"):
            self.assertEqual(planning.month_request(text, self.today),
                             planning.Request("draft", "RUB", "housing", 4500000, "2027-01"))
        for text in ("Plan 45k RUB for housing 2027-01", "Don't plan 45000 for housing in January",
                     "Plan -45000 housing January", "Plan 45k or 50k for housing in January",
                     "Compare my January budget with March", "Plan 40k for housing and health for January",
                     "January budget and show my spending", "Reserve 45k for housing January 2027 and repeat"):
            self.assertIsNone(planning.month_request(text, self.today), text)

    def test_carry_forward_and_override(self):
        self.plan("Plan 40k RUB for housing")
        self.plan("Set my monthly budget to 200,000 RUB")
        self.plan("Change my housing budget to 42,000 RUB for next month")
        self.plan("Change my budget to 195k for 2027-01")
        january = self.plan("Show my plan for next month")
        self.assertIn("42,000.00", january)
        self.assertIn("Unallocated 153,000.00", january)
        self.assertIn("Unallocated 160,000.00", self.plan("show my plan for 2027-02"))
        self.assertIn("40,000.00", self.plan("Remove my housing plan for next month"))
        self.assertNotIn("Housing", self.plan("Remove my housing plan"))
        self.assertIn("Budget 195,000.00", personal.summary(self.db, "2027-01", "RUB"))
        self.assertIn("Budget 200,000.00", personal.summary(self.db, "2027-02", "RUB"))
        self.assertFalse(self.db.execute("SELECT * FROM entries").fetchall())

    def test_forecast_replaces_estimates(self):
        with self.db as db:
            for month in ("2026-10", "2026-11"):
                for desc, category, cents in [("Salary","salary",10000000), ("Rent","housing",-3400000),
                                              ("Market","groceries",-2000000)]:
                    db.execute("INSERT INTO entries(day,currency,account,description,cents,category) VALUES(?,'RUB','a',?,?,?)",
                               (month+"-03",desc,cents,category))
            db.execute("INSERT INTO entries(day,currency,account,description,cents,category) VALUES('2026-12-02','RUB','a','Rent',-150000,'housing')")
        self.plan("Plan 40k for housing")
        self.plan("Plan 15k for groceries")
        self.plan("Set my budget to 90k")
        result = lorry.monthly(self.db, "RUB", "2026-12")
        self.assertIn("still reserved 53,500.00", result)
        self.assertIn("Estimated free money · 35,000.00", result)
        self.assertIn("bills still to cover 0.00", result)
        self.assertIn("Housing · planned 40,000.00 · spent 1,500.00", self.plan("show my plan"))

    def test_prompt_dispatch_and_safe_inputs(self):
        with patch.object(worker, "relay", return_value={"accepted": True}) as send, \
                patch.object(worker, "personal_model", return_value="") as model:
            def run(text):
                worker.process({"id": 30, "lease": "fake", "prompt": "Lorry, " + text})
                return send.call_args.args[1]["reply"]
            self.assertIn("Saved 40,000.00", run("please set my housing budget to 40k RUB"))
            self.assertIn("Saved 45,000.00", run("correct my housing budget to 45000"))
            for text in ("don't set my housing budget to 5", "set my housing budget to 5?",
                         "plan -1 RUB for housing", "plan 10 RUB for madeup"):
                run(text)
            model.side_effect = scripted("plan")
            self.assertIn("Housing · planned 45,000.00", run("show my plan"))
            self.assertEqual(self.db.execute("SELECT count(*) FROM spending_plans").fetchone()[0], 1)

    def test_migration_and_currency(self):
        self.plan("plan 1000 RUB for groceries")
        personal.accountant(self.db, ["/budget", "2026-12", "USD", "300"], None)
        self.assertIn("Specify one currency", self.plan("plan 200 for dining"))
        agents.migrate(self.root)
        with patch.multiple(personal, DATABASE_ROLE="Lorry", DB=self.root / "agents/lorry.db"), closing(personal.database()) as db:
            self.assertEqual(planning.saved(db, "RUB", "2027-01"), {"groceries": 100000})
            self.assertFalse(planning.saved(db, "USD", "2027-01"))
