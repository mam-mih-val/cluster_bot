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
        return planning.handle(self.db, planning.command(text), self.today)

    def test_amount_check_requires_the_whole_literal(self):
        for amount in ("34,000", "34 000", "34k", "34000.00"):
            self.assertTrue(planning.amount_stated(f"Set aside {amount} RUB.", 3400000))
            self.assertFalse(planning.amount_stated(f"Set aside {amount} RUB.", 3400))
        for amount in ("-72.35", "7235", "72.351", "72.35k"):
            self.assertFalse(planning.amount_stated(amount, 7235))

    def test_month_slots_are_not_write_instructions(self):
        for text in ("Show me the budget for January", "Please allocate 45k RUB to housing in Jan",
                     "Plan 45k RUB for housing 2027-01", "Don't plan 45000 for housing in January",
                     "/plan -45000 RUB housing 2027-01", "/plan 40 RUB housing January",
                     "Confirm /plan 50 RUB housing monthly", "/plan 40 RUB housing monthly now"):
            with self.assertRaises(ValueError, msg=text):
                planning.command(text)
        draft = planning.draft(self.db, "housing", 4500000, "RUB", "Jan", self.today)
        self.assertEqual(planning.command(draft.splitlines()[-1]),
                         planning.Request("set", "RUB", "housing", 4500000, "2027-01"))
        self.assertFalse(planning.saved(self.db, "RUB", "2027-01"))

    def test_carry_forward_and_override(self):
        self.plan("/plan 40000 RUB housing monthly")
        self.plan("/plan 200000 RUB total monthly")
        self.plan("/plan 42000 RUB housing 2027-01")
        self.plan("/plan 195000 RUB total 2027-01")
        january = planning.overview(self.db,"RUB","2027-01")
        self.assertIn("42,000.00", january)
        self.assertIn("Unallocated 153,000.00", january)
        self.assertIn("Unallocated 160,000.00", planning.overview(self.db,"RUB","2027-02"))
        self.assertIn("40,000.00", self.plan("/plan remove RUB housing 2027-01"))
        self.assertNotIn("Housing", self.plan("/plan remove RUB housing monthly"))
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
        self.plan("/plan 40000 RUB housing monthly")
        self.plan("/plan 15000 RUB groceries monthly")
        self.plan("/plan 90000 RUB total monthly")
        result = lorry.monthly(self.db, "RUB", "2026-12")
        self.assertIn("still reserved 53,500.00", result)
        self.assertIn("Estimated free money · 35,000.00", result)
        self.assertIn("bills still to cover 0.00", result)
        self.assertIn("Housing · planned 40,000.00 · spent 1,500.00", planning.overview(self.db,"RUB","2026-12"))

    def test_prompt_dispatch_and_safe_inputs(self):
        with patch.object(worker, "relay", return_value={"accepted": True}) as send, \
                patch.object(worker, "personal_model", return_value="") as model:
            def run(text):
                worker.process({"id": 30, "lease": "fake", "prompt": text})
                return send.call_args.args[1]["reply"]
            self.assertIn("Saved 40,000.00", run("/plan 40000 RUB housing monthly"))
            self.assertIn("Saved 45,000.00", run("/plan 45000 RUB housing monthly"))
            for text in ("don't set my housing budget to 5", "set my housing budget to 5?",
                         "plan -1 RUB for housing", "plan 10 RUB for madeup"):
                run(text)
            model.side_effect = scripted("plan", role="Lorry", answer="Housing · planned 45,000.00 RUB")
            self.assertIn("Housing · planned 45,000.00", run("show my plan"))
            self.assertEqual(self.db.execute("SELECT count(*) FROM spending_plans").fetchone()[0], 1)

    def test_migration_and_currency(self):
        self.plan("/plan 1000 RUB groceries monthly")
        personal.accountant(self.db, ["/budget", "2026-12", "USD", "300"], None)
        self.assertIn("Specify one currency", planning.handle(self.db, planning.Request("set", category="dining", cents=20000)))
        agents.migrate(self.root)
        with patch.multiple(personal, DATABASE_ROLE="Lorry", DB=self.root / "agents/lorry.db"), closing(personal.database()) as db:
            self.assertEqual(planning.saved(db, "RUB", "2027-01"), {"groceries": 100000})
            self.assertFalse(planning.saved(db, "USD", "2027-01"))
