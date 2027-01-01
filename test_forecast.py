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
        personal.finance_request(self.con, dict(prompt="/needs transport flexible", id=1), "/needs transport flexible", {}, {}, Mock(), None, None)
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
        reply = self.cmd("/forecast RUB")
        model.assert_not_called()
        self.assertIn("No income history", reply)
        self.assertNotIn("unconfirmed charges", reply)
        self.assertEqual(worker.route_voice("Lorry, 2 is shopping flexible"),
                         (None, "Lorry, 2 is shopping flexible"))

    def test_charge_ids_across_review_forecast_and_followup(self):
        receipt = self.upload([("2026-01-08", "Bright", -60), ("2025-12-08", "Bright", -60),
                               ("2025-12-09", "Cloud", -40), ("2026-01-09", "Cloud", -40)])
        for text in (receipt, self.cmd("/recurring RUB"), self.cmd("/classify")):
            self.assertIn("#1 · “bright”", text)
            self.assertIn("/classify 1 CATEGORY to apply", text)
        forecast = lorry.monthly(self.con, "RUB", "2026-02")
        self.assertRegex(forecast, r"bright .*latest #1")
        self.assertRegex(forecast, r"cloud .*latest #4")
        self.assertIn("Use /classify 4 CATEGORY", self.cmd("/classify #4 invalid"))
        self.assertIn("#4 · “cloud”", self.cmd("/classify #1 utilities bill"))
        self.assertIn("Updated 2 charges", self.cmd("/classify #4 shopping flexible"))
        self.assertIn("No unclear", self.cmd("/recurring"))
        self.assertEqual(worker.route_voice("Lorry, show spending IDs"), (None, "Lorry, show spending IDs"))

    def test_classification_help_without_recurring_charges(self):
        self.assertIn("No spending", self.cmd("/classify"))
        self.upload([("2026-01-01", "Salary", 300), ("2026-01-02", "Metro ref 12345678", -10),
                     ("2026-01-03", "Internal transfer", -70)])
        help_text = self.cmd("/classify")
        self.assertIn("#2 · 2026-01-02 · metro", help_text)
        self.assertIn("/entries 2026-01 RUB", help_text)
        for excluded in ("#1", "#3", "12345678"):
            self.assertNotIn(excluded, help_text)
        invalid = self.cmd("/classify 1 shopping")
        self.assertIn("Nothing changed", invalid)
        self.assertIn("#2 · 2026-01-02", invalid)
        self.assertIn("Category updated", self.cmd("/category #2 transport"))

    def test_generic_bank_transfer_rule_finds_counterpart(self):
        self.upload([("2026-01-03", "Альфа-банк. Операция по счету", -90)], "sber")
        self.upload([("2026-01-04", "Входящий перевод", 90)], "alfa")
        self.assertIn("Matched 1 of 1", self.cmd("/classify 1 transfer flexible"))
        self.assertIn("alfa #2", self.cmd("/transfer 1"))
        self.assertIn("sber #1", self.cmd("/transfer 2"))
        self.assertIn("sber #1 → alfa #2", self.cmd("/transfers"))
        self.upload([("2026-01-03", "Incoming transfer", 90)], "third")
        self.assertIn("Possible matches", self.cmd("/transfer 1"))
        self.assertEqual([r[0] for r in self.con.execute("SELECT category FROM entries ORDER BY id")],
                         ["transfer", "income", "income"])

    def test_charge_explanation_never_writes(self):
        self.upload([("2026-01-03", "Example", -90)])
        ask = Mock(return_value='{"category":"housing","kind":"bill"}')
        self.assertIn("housing bill", lorry.suggest_charge(self.con, 1, "that is rent", ask))
        self.assertFalse(self.con.execute("SELECT * FROM merchant_rules").fetchall())
        self.assertIn("unsure", lorry.suggest_charge(self.con, 1, "maybe", Mock(return_value="")))

    def test_accept_redundant_transfer_type(self):
        self.upload([("2026-01-03", "Example", -90), ("2026-02-03", "Example", -90)])
        for suffix in ["flexible", "bill", "essential"]:
            self.assertIn("excluded from spending", self.cmd("/classify 2 transfer " + suffix))
        self.assertIn("Use /classify 2", self.cmd("/classify 2 transfer bogus"))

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
        self.assertIn("Forecast", personal.finance_request(self.con, dict(prompt="/budget", id=1), "/budget", {}, {}, Mock(), None, None))
        self.assertEqual(worker.route_voice("Lorry what bills are coming up?"),
                         (None, "Lorry what bills are coming up?"))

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

    def test_category_defaults_and_override(self):
        self.upload([("2026-01-03", "Example", -90)])
        for cat, kind in [("groceries", "essential"), ("transport", "essential"), ("housing", "bill"),
                          ("fees", "flexible"), ("other", "flexible"), ("shopping", "flexible")]:
            self.assertIn(f"{cat} · {kind}", self.cmd("/classify 1 " + cat))
        self.assertIn("fees · essential", self.cmd("/classify 1 fees essential"))
        personal.finance_request(self.con, dict(prompt="/needs fees essential", id=1), "/needs fees essential", {}, {}, Mock(), None, None)
        self.assertIn("fees · essential", self.cmd("/classify 1 fees"))

    def test_vendor_noise_and_old_rule(self):
        self.upload([("2026-01-03", "Альфа-банк. Операция по счету ****1234", -90),
                     ("2026-01-05", "Альфа Банк RUS операция по счету ****5678", -100)])
        with self.con:
            self.con.execute("INSERT INTO merchant_rules VALUES(?,?,?,?,?)",
                             ("RUB", "main", "альфа банк rus операция по счету", "transfer", "flexible"))
        self.assertIn("Reclassified 2", self.cmd("/vendors"))
        self.assertIn("No unclear", self.cmd("/vendors"))
        self.assertEqual(lorry.merchant("Example*12345 MOSKVA RUS"), lorry.merchant("Example"))
        self.assertNotEqual(lorry.merchant("Payment 12345"), lorry.merchant("Payment 65432"))
        self.assertNotEqual(lorry.merchant("Example fees"), lorry.merchant("Example"))

    def test_known_merchants(self):
        for category, names in {
            "groceries": ["Lavka", "Yandex*Lavka", "ВкусВилл", "vkusvill", "VV", "diksy", "diksi",
                          "Dixy", "Дикси", "Magnit", "Pyatyorochka", "Пятёрочка", "Perekrestok"],
            "dining": ["Yandex Eda", "YEDA", "eda", "Яндекс.Еда"],
            "gas": ["Gazprom*189*GPN", "Lukoil", "Lukoyl", "Tatneft", "Rosneft", "Роснефть"],
            "fees": ["Gosuslugi", "Госуслуги"],
            "taxi": ["Yandex.Go", "GO", "Яндекс Го"],
            "public transport": ["Metro", "Мосгортранс"],
        }.items():
            for name in names:
                self.assertEqual(personal.classify(name + " MOSKVA RUS", -20), category, name)
        for name in ["Gazprom Bank", "GO Fitness", "VV Records", "Mango", "Комиссия за Yandex Go"]:
            self.assertIsNone(lorry.brand_category(name))
        self.assertEqual(personal.classify("Dixy", 20), "income")

    def test_refresh_all_accounts_and_protect_overrides(self):
        self.upload([("2026-01-01", "Yandex Go", -10), ("2026-01-02", "Gazprom", -20)])
        self.upload([("2026-01-02", "Diksi", -30), ("2026-01-03", "VV", -40),
                     ("2026-01-04", "Lavka", -50)], "card")
        self.cmd("/category 4 health")
        self.cmd("/classify 5 shopping")
        with self.con:
            self.con.execute("UPDATE entries SET category='other' WHERE id<=3")
        self.assertIn("Reclassified 3", self.cmd("/classify"))
        self.assertIn("Reclassified 0", self.cmd("/classify"))
        self.assertEqual([r[0] for r in self.con.execute("SELECT category FROM entries ORDER BY id")],
                         ["taxi", "gas", "groceries", "health", "shopping"])
        self.assertIn("public transport · essential", self.cmd("/classify 1 public transport"))
        self.assertIn("taxi · flexible", self.cmd("/classify 1 taxi"))
        self.assertIn("gas · essential", self.cmd("/classify 2 gas"))

    def test_vendor_passes_and_saved_aliases(self):
        rows = [("2026-01-03", "gazprom*45231*gpn moskva rus", -75),
                ("2026-01-07", "GAZPROM … GPN", -80),
                ("2026-01-09", "Gazprom bank", -10)]
        reply = self.upload(rows)
        self.assertNotIn("How should I classify", reply)
        self.assertNotIn("45231", reply)
        self.assertIn("No unclear", self.cmd("/vendors RUB main"))
        self.upload([("2026-02-01", "Gazprom GPN", -60)], "second")
        self.assertIn("Checked 2", self.cmd("/vendors"))
        self.assertIn("Updated 2 charges", self.cmd("/classify 2 transport essential"))
        guess = Mock()
        self.upload([("2026-02-02", "Gazprom*321*GPN Moscow RU", -100)], suggest=guess)
        guess.assert_not_called()
        self.assertEqual([r[0] for r in self.con.execute("SELECT category FROM entries ORDER BY id")],
                         ["transport", "transport", "other", "gas", "transport"])
        self.assertIn("No unclear", self.cmd("/vendors"))
        self.assertEqual(worker.route_voice("Lorry, please review similar vendors"), (None, "Lorry, please review similar vendors"))

    def test_corrections_revisit_guesses_and_stop_on_conflict(self):
        self.upload([("2026-01-01", "North*012*Market Moskva RUS", -50),
                     ("2026-02-01", "North Market", -45),
                     ("2026-03-01", "North Market", -40)],
                    suggest=lambda labels: {k:"shopping" for k in labels})
        self.assertIn("Reclassified 2", self.cmd("/category 1 groceries"))
        self.assertIn("No unclear", self.cmd("/vendors"))
        self.cmd("/category 2 dining")
        self.assertEqual([r[0] for r in self.con.execute("SELECT category FROM entries ORDER BY id")],
                         ["groceries","dining","other"])
        self.cmd("/category 2 groceries")
        self.assertEqual(self.con.execute("SELECT category FROM entries WHERE id=3").fetchone()[0], "groceries")
        guess = Mock()
        self.upload([("2026-04-02", "North*445*Market", -20)], suggest=guess)
        guess.assert_not_called()
        self.assertNotEqual(lorry.merchant("North Market fee"), lorry.merchant("North Market"))
