"""Check associations in the actual prose returned by a specialist."""
import json
import unittest

import evidence


def month(period, currency="RUB", *, housing="80.00", groceries="20.00", total="100.00"):
    return dict(source="monthly spending", month=period, currency=currency, total=total,
                essentials=housing, categories={"housing": dict(amount=housing, essential=True),
                                                "groceries": dict(amount=groceries, essential=False)})


class Comparisons(unittest.TestCase):
    def setUp(self):
        self.reports = dict(R2=month("2025-02", housing="65.12", groceries="84.88", total="150.00"),
                            R1=month("2025-01"))

    def test_slurm_state_pairs(self):
        records = dict(source="Slurm", rows=[["42", "RUNNING"], ["43", "PENDING"]])
        for report in [records, "Job | State\n42|RUNNING\n43|PENDING", "Job 42 is running. Job 43 is pending."]:
            with self.subTest(report=report):
                sources = {"jobs": report}
                for text in ["Job 42 is pending and job 43 is running.", "42: PENDING", "Job #43 timed out.",
                             "Job 45 is pending.", "Задание 43 выполняется."]:
                    self.assertTrue(evidence.claim_gap(text, sources), text)
                for text in ["42 | running\n43 | pending", "Job 43 is pending, not running.", "1 running, 1 pending."]:
                    self.assertFalse(evidence.claim_gap(text, sources), text)

    def test_queue_counts_are_not_job_ids(self):
        records = {"jobs": "1|RUNNING\n10|PENDING"}
        self.assertFalse(evidence.job_gap("1 running, 1 pending.", records))
        self.assertTrue(evidence.job_gap("10 running, 1 pending.", records))
        self.assertTrue(evidence.job_gap("Job 1 is pending.", records))

    def test_slurm_specific_failure_and_array(self):
        sources = {"failed": "123_2|OUT_OF_MEMORY|2:00\n123_4|TIMEOUT|4:00"}
        self.assertTrue(evidence.job_gap("Job 123_4 ran out of memory.", sources))
        self.assertFalse(evidence.job_gap("Job 123_2 failed. Job 123_4 timed out.", sources))

    def test_bind_month_category_and_currency(self):
        for claim in ["2025-01 was 150 RUB and 2025-02 was 100 RUB.", "150 RUB in 2025-01.",
                      "January was 150 RUB.", "January groceries total 80 RUB.", "January 2024: 100 RUB.",
                      "January total 20 RUB.", "2025-01 housing was 80 USD.",
                      "January 2025 essentials were 20 RUB."]:
            self.assertTrue(evidence.claim_gap(claim, self.reports), claim)
        for claim in ["2025-01 100 RUB and 2025-02 150 RUB.", "100 RUB in January.",
                      "100 RUB in January and 150 RUB in February.",
                      "2025-01 housing total 80 RUB.", "February groceries were 84,88 RUB."]:
            self.assertFalse(evidence.claim_gap(claim, self.reports), claim)
        mixed = dict(self.reports, forecast="The forecast is 120 RUB.")
        self.assertTrue(evidence.claim_gap("2025-01 total 150 RUB.", mixed))
        self.assertFalse(evidence.claim_gap("Forecast 120 RUB.", mixed))
        combined = dict(self.reports, category="Housing totaled 80 RUB.")
        self.assertFalse(evidence.claim_gap("Spending rose by 50 RUB.", combined))

    def test_exact_changes_are_not_totals(self):
        changes = evidence.comparisons(self.reports)
        self.assertEqual(json.loads(json.dumps(changes)), {"monthly_changes": [
            dict(currency="RUB", from_month="2025-01", to_month="2025-02",
                 change=dict(total="50.00", essentials="-14.88", housing="-14.88", groceries="64.88"))]})
        for claim in ["Spending increased by 50 RUB.", "Housing decreased by 14.88 RUB.",
                      "Groceries rose by 64,88 RUB.", "Расходы выросли на 50 RUB.",
                      "Spending rose from 100 RUB to 150 RUB."]:
            self.assertFalse(evidence.claim_gap(claim, self.reports), claim)
        for claim in ["2025-01 was 50 RUB.", "Spending decreased by 50 RUB.", "Housing rose by 14.88 RUB.",
                      "Groceries increased by 64.87 RUB.", "Spending increased by 100 RUB."]:
            self.assertTrue(evidence.claim_gap(claim, self.reports), claim)

    def test_no_cross_currency_or_unreconciled_deltas(self):
        self.assertFalse(evidence.comparisons(dict(R1=month("2025-01"), R2=month("2025-02", "USD"))))
        self.assertFalse(evidence.comparisons(dict(R1=month("2025-01"), R2=month("2025-02", total="999.00"))))
        conflicting = dict(self.reports, R3=month("2025-02"))
        self.assertFalse(evidence.comparisons(conflicting))
        self.assertTrue(evidence.claim_gap("Spending increased by 50 RUB.", conflicting))
