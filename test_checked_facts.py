"""Regression checks for the same factual bindings in prompts and delivery."""
import json
import unittest

import evidence
from test_comparisons import month


class CheckedFacts(unittest.TestCase):
    def setUp(self):
        self.queue = {"jobs": "42|RUNNING\n43|PENDING"}
        self.spending = {"R1": month("2025-01"), "R2": month("2025-02", housing="130.00", total="150.00")}

    def test_multilingual_state_order_and_unknown_ids(self):
        for bad in ("Pending: job 42. Running: job 43.",
                    "Job 42 is currently pending. Job 43 is currently running.",
                    "В очереди: задание 42. Выполняется: задание 43.",
                    "Задание №43 сейчас выполняется.", "99: RUNNING", "Running: job 99.",
                    "Job #99 has completed.", "Running: #99."):
            self.assertTrue(evidence.claim_gap(bad, self.queue), bad)
        for good in ("Pending: job 43. Running: job 42.", "Job 42 is currently running.",
                     "Задание №43 сейчас в очереди.", "42: RUNNING. 43: pending."):
            self.assertFalse(evidence.claim_gap(good, self.queue), good)

    def test_status_counts_require_complete_coverage(self):
        expected = {"job_states": {"RUNNING": ["42"], "PENDING": ["43"]},
                    "job_counts": {"RUNNING": 1, "PENDING": 1}}
        self.assertEqual(evidence.checked_facts(self.queue), expected)
        for bad in ("Only two jobs are running.", "3 pending.", "Running: 2.", "Два задания выполняются."):
            self.assertTrue(evidence.claim_gap(bad, self.queue), bad)
        for good in ("One job is running, one is pending.", "1 running, 1 pending.",
                     "Одно задание выполняется.", "0 failed, 1 running."):
            self.assertFalse(evidence.claim_gap(good, self.queue), good)
        first = dict(source="Slurm", page=1, rows=[["42", "RUNNING", "private"]], next_page=2)
        second = dict(source="Slurm", page=2, rows=[["43", "PENDING"]], next_page=None)
        self.assertEqual(evidence.checked_facts({"jobs": first}), {"job_states": {"RUNNING": ["42"]}})
        self.assertEqual(evidence.checked_facts({"R2": second, "R1": first}), expected)
        duplicate = dict(second, rows=[["42", "PENDING"]])
        self.assertFalse(evidence.checked_facts({"R2": duplicate, "R1": first}))
        self.assertNotIn("job_counts", evidence.checked_facts(dict(self.queue, history="44|FAILED")))

    def test_standalone_running_count_and_empty_queue(self):
        running = {"n_jobs": "Running jobs on cluster: 3 (array tasks counted separately)"}
        self.assertEqual(evidence.checked_facts(running), {"job_counts": {"RUNNING": 3}})
        self.assertTrue(evidence.job_gap("Only two jobs are running.", running))
        self.assertTrue(evidence.job_gap("Job 1 is running.", running))
        self.assertTrue(evidence.job_gap("0 pending.", running))
        self.assertFalse(evidence.job_gap("3 running jobs.", running))
        empty = {"jobs": "No records returned for /jobs."}
        self.assertTrue(evidence.job_gap("Job 42 is pending.", empty))
        self.assertTrue(evidence.job_gap("1 pending.", empty))
        self.assertFalse(evidence.job_gap("No jobs pending.", empty))

    def test_compact_counts_do_not_invent_individual_bindings(self):
        aggregate = {"jobs": dict(source="Slurm", page=1, page_states={"RUNNING": 1, "PENDING": 1},
                                  page_count=2, ids=["42", "43"], next_page=None)}
        self.assertEqual(evidence.checked_facts(aggregate), {"job_counts": {"RUNNING": 1, "PENDING": 1}})
        self.assertTrue(evidence.claim_gap("Job 42 is running.", aggregate))
        self.assertTrue(evidence.claim_gap("Two jobs are running.", aggregate))
        self.assertFalse(evidence.claim_gap("1 running, 1 pending.", aggregate))

    def test_currency_period_index_and_russian_inflections(self):
        facts = json.loads(json.dumps(evidence.checked_facts(dict(self.spending, usd=month("2025-01", "USD")))))
        self.assertEqual(facts["monthly_spending"]["RUB"]["2025-01"]["total"], "100.00")
        self.assertEqual(facts["monthly_spending"]["RUB"]["2025-02"]["total"], "150.00")
        self.assertEqual(facts["monthly_spending"]["USD"]["2025-01"]["housing"], "80.00")
        rejected = ("Январь 150 RUB, февраль 100 RUB.", "January 150 ₽, February 100 ₽.",
                    "Январь 150 ₽, февраль 100 ₽.", "В январе 2025 г. — 150 рублей.",
                    "За февраль — 100 руб.", "В феврале — 100₽.", "100 ₽ в феврале.",
                    "Итого за март 100 ₽.", "В январе 100 $.", "Расходы выросли на 55 ₽.")
        for claim in rejected:
            self.assertTrue(evidence.claim_gap(claim, self.spending), claim)
        for claim in ("Январь 100 ₽, февраль 150 ₽.", "В январе 2025 г. — 100 рублей.",
                      "За февраль — 150 руб.", "В феврале — ₽150.", "Расходы выросли на 50 ₽.",
                      "100 ₽ в январе и 150 ₽ в феврале.", "Расходы выросли с 100 ₽ до 150 ₽."):
            self.assertFalse(evidence.claim_gap(claim, self.spending), claim)
        self.assertEqual(list(evidence.money_mentions("Цена 1\u202f500,00 ₽.")), [(1500, "RUB")])

    def test_trend_without_numbers_must_match_every_currency(self):
        sources = {currency + period: month(period, currency, housing=housing, total=total)
                   for currency in ["RUB", "USD"]
                   for period, housing, total in [("2025-01", "80.00", "100.00"), ("2025-02", "30.00", "50.00")]}
        self.assertTrue(evidence.claim_gap("Spending rose in both currencies.", sources))
        self.assertTrue(evidence.claim_gap("Расходы выросли в обеих валютах.", sources))
        self.assertFalse(evidence.claim_gap("Spending fell in both currencies.", sources))
        sources["USD2025-02"] = month("2025-02", "USD", housing="180.00", total="200.00")
        self.assertTrue(evidence.claim_gap("Spending fell in both currencies.", sources))

    def test_no_projection_of_conflicting_or_invalid_values(self):
        self.assertEqual(evidence.checked_facts(dict(self.spending, stale=month("2025-02"))), {})
        self.assertEqual(evidence.checked_facts(dict(stale=month("2025-02", total="900.00"))), {})
        self.assertFalse(evidence.checked_facts(dict(unrelated="A random note.")))
