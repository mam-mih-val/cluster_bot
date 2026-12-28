from contextlib import closing
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

import lorry
import personal
import worker
from test_personal import workbook


class ForecastTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(personal, "DB", root / "ledger.db"))
        self.con = self.enterContext(closing(personal.database()))

    def upload(self, entries, account="main", cur="RUB", suggest=None):
        raw = workbook([["Date", "Description", "Amount"], *entries])
        return personal.import_statement(self.con, raw, cur, account, suggest)

    def cmd(self, text):
        return personal.accountant(self.con, text.split(), None)

    def test_income_bills_and_current_spending(self):
        main, card = [], []
        for month in ("2025-12", "2026-01"):
            main.extend([(month+"-03", "Salary", 2000), (month+"-04", "Rent", -700),
                         (month+"-06", "Internal transfer", -200), (month+"-11", "Refund", 100)])
            card.extend([(month+"-07", "Internet", -50), (month+"-11", "Groceries", -200),
                         (month+"-15", "Metro", -100), (month+"-15", "Internal transfer", 200)])
        self.upload(main + [("2026-02-03", "Rent", -710)])
        self.upload(card + [("2026-02-04", "Groceries", -45), ("2026-02-05", "Cafe", -20)], "card")
        self.upload([("2025-12-16", "Salary", 1500)], "bank", "EUR")
        self.assertIn("Choose a currency", self.cmd("/forecast"))
        result = lorry.monthly(self.con, "RUB", "2026-02")
        self.assertIn("excluding refunds 2,000.00", result)
        self.assertIn("paid 710.00", result)
        self.assertIn("bills still to cover 50.00", result)
        self.assertIn("typical 300.00 · still needed 255.00", result)
        self.assertIn("Estimated free money · 920.00 RUB", result)
        self.cmd("/budget 2026-02 RUB 1000")
        self.assertIn("shortfall · 80.00", lorry.monthly(self.con, "RUB", "2026-02"))
        lorry.answer(self.con, "Transport is flexible", 1, Mock())
        self.assertIn("free money · 20.00", lorry.monthly(self.con, "RUB", "2026-02"))

    def test_learn_past_and_future_and_protect_overrides(self):
        first = self.upload([("2025-12-08", "Bright ref 123456", -60)])
        self.assertNotIn("How should I classify", first)
        second = self.upload([("2026-01-08", "BRIGHT ref 123457", -60)],
                             suggest=lambda labels: {labels[0]: "shopping"})
        self.assertIn("Reply /classify 2", second)
        self.assertNotIn("123457", second)
        self.assertIn("unconfirmed charges 60.00", lorry.monthly(self.con, "RUB", "2026-02"))
        self.assertIn("Reply /classify 2", self.cmd("/recurring"))
        self.assertIn("Use /classify", self.cmd("/classify 2 bogus bill"))
        self.assertIn("Updated 2", self.cmd("/classify 2 utilities bill"))
        self.assertIn("bills still to cover 60.00", lorry.monthly(self.con, "RUB", "2026-02"))
        self.assertIn("No unclear", self.cmd("/recurring"))
        self.cmd("/category 1 education")
        self.cmd("/classify 2 subscriptions bill")
        with closing(personal.database()) as reopened:
            self.con = reopened
            guess = Mock()
            reply = self.upload([("2026-02-08", "Bright ref 123458", -60)], suggest=guess)
            guess.assert_not_called()
            self.assertNotIn("How should I classify", reply)
            self.upload([("2026-02-09", "Bright ref 123459", -60)], "other")
            self.upload([("2026-02-10", "Bright ref 123460", -60)], cur="USD")
            self.assertEqual([r[0] for r in reopened.execute("SELECT category FROM entries ORDER BY id")],
                             ["education", "subscriptions", "subscriptions", "other", "other"])

    def test_forecast_offline_and_flexible(self):
        self.upload([("2025-12-03", "Unclear", -90), ("2026-01-03", "Unclear", -90)])
        self.cmd("/classify 2 shopping flexible")
        model = Mock()
        reply = lorry.answer(self.con, "How much free money do I have?", 1, model)
        model.assert_not_called()
        self.assertIn("No income history", reply)
        self.assertNotIn("unconfirmed charges", reply)
        self.assertEqual(worker.route_voice("Lorry, 2 is shopping flexible"),
                         ("Lorry", "/classify 2 shopping flexible"))

    def test_merchant_normalization_and_budget_reply(self):
        rows = []
        for month in ("2025-12", "2026-01"):
            desc = (f"Операция по карте: 0000******1234, дата создания транзакции: {month}-19, "
                    "место совершения операции: RU/CITY/Example merchant, MCC: 0000")
            rows.append((month+"-19", desc, -100))
        result = self.upload(rows)
        self.assertIn("example merchant", result)
        self.assertNotIn("1234", result)
        self.assertIn("Updated 2 charges", self.cmd("/classify 2 rent"))
        self.assertIn("bills still to cover 100.00", self.cmd("/forecast RUB"))
        self.assertIn("Forecast", lorry.answer(self.con, "What's my budget?", 1, Mock()))
        self.assertEqual(worker.route_voice("Lorry what bills are coming up?"),
                         ("Lorry", "what bills are coming up?"))

    def test_single_correction_does_not_cancel_bill(self):
        self.upload([("2025-12-04", "Provider", -70), ("2026-01-04", "Provider", -70),
                     ("2026-02-01", "Provider", -10)])
        self.cmd("/classify 1 utilities bill")
        self.cmd("/category 3 shopping")
        result = lorry.monthly(self.con, "RUB", "2026-02")
        self.assertIn("Already spent 10.00", result)
        self.assertIn("bills still to cover 70.00", result)

    def test_only_current_and_duplicate(self):
        records = [("2025-12-02", "Alpha", -20), ("2026-01-02", "Alpha", -20)]
        self.upload(records)
        self.assertNotIn("How should I classify", self.upload(records))
        self.assertIn("previous month", lorry.monthly(self.con, "RUB", "2025-12"))
        self.cmd("/classify 1 transfer")
        self.assertIn("previous month", lorry.monthly(self.con, "RUB", "2026-02"))
