"""Coverage and claim checks for turn-local, count-only evidence."""
from copy import deepcopy
import json
import unittest
from unittest.mock import Mock

import capabilities
import delegation
import evidence
import reasoning
import records
from test_delegation import finding, judge, lookup, plan, ruling, select


QUESTION = "Compare all my tasks and calendar events."
GOAL = "Compare the number of tasks and events"
TITLE = ("Обсуждение проекта и согласование изменений в расписании команды " * 3)[:132]


def task_page(page=1):
    return dict(source="tasks", matched=45, page=page, next_page=page+1 if page < 3 else None,
                rows=[dict(id=i, state="open", due=None, title=f"{i} {TITLE}")
                      for i in range(1+(page-1)*15, 1+page*15)])


def event_page(page=1):
    return dict(source="Google Calendar", start="2027-02-01", end="2027-02-01",
                page=page, next_page=page+1 if page < 3 else None,
                rows=[dict(handle=f"E{i}", title=f"{i} {TITLE}", all_day=True,
                           start="2027-02-01", end="2027-02-02") for i in range(1+(page-1)*10, 1+page*10)])


class Records(unittest.TestCase):
    def setUp(self):
        self.store = records.Store()
        self.pages = {key + (f' {{"page": {n}}}' if n > 1 else ''): method(n)
                      for key, method in (("tasks", task_page), ("calendar", event_page)) for n in range(1, 4)}
        handles = {r["handle"]: r["title"] for p in self.pages.values() if p["source"] == "Google Calendar"
                   for r in p["rows"]}
        self.context = {"event_handles": handles, "now": "2027-02-01"}

    def test_paging_is_reserved_for_unfiltered_counts(self):
        self.assertEqual(records.count_tools(QUESTION, {"G1": GOAL}), {"tasks", "calendar"})
        self.assertEqual(records.count_tools("How many tasks and calendar events?"), {"tasks", "calendar"})
        self.assertEqual(records.count_tools("Сколько у меня заданий Slurm?"), {"jobs"})
        self.assertEqual(records.count_tools("Compare the number of tasks and meetings."), {"tasks", "calendar"})
        for question in ("Check task #42", "Check job 42", "Count tasks and list their titles",
                         "How many tasks are due today?", "Count my failed jobs", "Compare all jobs"):
            self.assertFalse(records.count_tools(question))
        self.assertFalse(records.count_tools(QUESTION, {"G1": GOAL, "G2": "Find conflicting dates."}))

    def test_compact_totals_do_not_change_evidence(self):
        saved = deepcopy(self.pages)
        results, ctx = self.store.view(QUESTION, self.pages, self.context, goals={"G1": GOAL})
        self.assertEqual(ctx, {"now": "2027-02-01"})
        self.assertEqual(set(results), set(saved))
        self.assertEqual(results["calendar"]["start"], "2027-02-01")
        self.assertEqual(results["calendar"]["end"], "2027-02-01")
        self.assertEqual(results['calendar {"page": 2}']["ids"], [f"E{i}" for i in range(11, 21)])
        self.assertEqual(results["tasks"]["matched"], 45)
        self.assertEqual(results["calendar"]["matched"], 30)
        self.assertEqual(sum(r["page_count"] for r in results.values()), 75)
        self.assertNotIn(TITLE, json.dumps(results, ensure_ascii=False))
        self.assertNotIn(TITLE, repr(self.store))
        self.assertEqual(len(self.context["event_handles"]), 30)
        self.assertEqual(self.store.raw, saved)
        self.assertEqual(self.pages, saved)
        for text in ("45 tasks and 30 calendar events.", "Tasks: 45. Events: 30.", "45 задач, 30 встреч."):
            self.assertFalse(self.store.claim_gap(text))
        for text in ("30 tasks and 45 events.", "45 tasks.", "45 tasks, 30 events and 1 more task. 2 tasks."):
            self.assertTrue(self.store.claim_gap(text))

    def test_incomplete_duplicate_or_inconsistent_records_cannot_certify_counts(self):
        for defect in ("missing", "duplicate", "mixed_ranges", "premature_end", "truncated",
                       "wrong_total", "omitted", "short_page", "redirected"):
            with self.subTest(defect=defect):
                pages = deepcopy(self.pages)
                page = pages['calendar {"page": 2}']
                if defect == "missing":
                    del pages["calendar"]
                if defect == "duplicate":
                    page["rows"][0]["handle"] = "E1"
                if defect == "mixed_ranges":
                    page["end"] = "2027-02-02"
                if defect == "premature_end":
                    page["next_page"] = None
                if defect == "truncated":
                    page["truncated"] = True
                if defect == "wrong_total":
                    pages["tasks"]["matched"] = 46
                if defect == "omitted":
                    page["omitted_rows"] = 1
                if defect == "short_page":
                    page["rows"].pop()
                if defect == "redirected":
                    pages['calendar {"page": 2, "start": "2027-01-01"}'] = pages.pop('calendar {"page": 2}')
                self.store.view("How many tasks and calendar events?", pages, self.context)
                self.assertTrue(self.store.claim_gap("45 tasks and 30 events."))

    def test_detail_requests_keep_raw_rows_or_an_exact_id_subset(self):
        for question in ("List all tasks and calendar events", "Check task #22 and any overlapping events",
                         "How many of my tasks are overdue?", "Count tasks and list their titles"):
            result = self.store.view(question, self.pages, self.context, goals={"G1": GOAL})
            self.assertEqual(result, (self.pages, self.context))
        result = self.store.view(QUESTION, self.pages, self.context, goals={"G1": "Find conflicts."})
        self.assertEqual(result, (self.pages, self.context))
        for question, key, field, expected in [("Compare tasks #1 and #22", "tasks", "id", [1, 22]),
                                               ("Show event E24", "calendar", "handle", ["E24"])]:
            compact, _ = self.store.view(question, self.pages, self.context)
            self.assertEqual([row[field] for name, page in compact.items() if name.startswith(key)
                              for row in page["rows"]], expected)
        self.store.view("Show task #99", self.pages, self.context)
        self.assertTrue(self.store.claim_gap("Task #99 is done."))

    def test_slurm_page_totals_and_single_row_lookup(self):
        self.store.view("How many Slurm jobs?", {"jobs": "No records returned for /jobs."}, {})
        self.assertFalse(self.store.claim_gap("No jobs."))
        self.assertTrue(self.store.claim_gap("Two jobs."))
        jobs = dict(jobs=capabilities.queue_page("42|RUNNING\n43|PENDING", 1))
        view, _ = self.store.view("How many Slurm jobs?", jobs, {})
        self.assertEqual(view["jobs"]["page_states"], {"RUNNING": 1, "PENDING": 1})
        self.assertFalse(self.store.claim_gap("Two jobs."))
        self.assertTrue(self.store.claim_gap("3 jobs."))
        view, _ = self.store.view("Check job 43", jobs, {})
        self.assertEqual(view["jobs"]["rows"], [["43", "PENDING"]])
        self.assertFalse(self.store.claim_gap("Job 43 is pending."))
        jobs["jobs"]["rows"][0][0] = "42_[1-20]"
        self.store.view("How many Slurm jobs?", jobs, {})
        self.assertTrue(self.store.claim_gap("2 jobs."))

    def test_count_requires_every_page_even_when_the_selector_requests_one(self):
        turn = reasoning.Turn("How many tasks?", "Jane", supervisor_role="Jane",
                              department=delegation.Department("Jane"), review_capacity=16384-3072)
        turn.register("tasks", "Tasks", task_page, page=capabilities.PAGE)
        refs = ["R1", "R2", "R3"]
        ask = Mock(side_effect=[lookup("tasks", final_read=True), '{"goals":["Count all tasks"]}',
                                finding(*refs), judge(*refs), "45 tasks.", ruling(*refs)])
        self.assertEqual(turn.run(ask, think=False), ("45 tasks.", "finish"))
        self.assertEqual(turn.department.store.counts, {"tasks": 45})

    def test_semantic_count_checks_full_pages_and_keeps_rows(self):
        turn = reasoning.Turn("Give me the size of my to-do list.", "Jane", supervisor_role="Jane",
                              department=delegation.Department("Jane"), review_capacity=32768-3072)
        turn.register("tasks", "Tasks", task_page, page=capabilities.PAGE)
        choice = json.loads(lookup("tasks", final_read=True))
        choice["scope"]["intent"] = "count"
        refs = ["R1", "R2", "R3"]
        ask = Mock(side_effect=[json.dumps(choice), '{"goals":["Count tasks"]}', finding(*refs),
                                judge(*refs), "45 tasks.", ruling(*refs)])
        self.assertEqual(turn.run(ask, think=False), ("45 tasks.", "finish"))
        self.assertTrue(turn.department.store.claim_gap("44 tasks."))
        self.assertIn("rows", turn.department.view["tasks"])

    def test_count_comparison_passes_16k_review_and_preserves_raw_rows(self):
        turn = reasoning.Turn(QUESTION, "Jane", supervisor_role="Jane", context=self.context,
                              department=delegation.Department("Jane"), review_capacity=16384-3072)
        turn.register("tasks", "Tasks", task_page, page=capabilities.PAGE)
        turn.register("calendar", "Events", event_page, page=capabilities.PAGE)
        refs = [f"R{i}" for i in range(1, 7)]
        draft = "45 tasks and 30 calendar events."
        ask = Mock(side_effect=[plan(GOAL, "tasks", "calendar", intent="compare", pages=False),
                                select("tasks"), select("calendar"), finding(*refs[:3]), finding(*refs[3:]),
                                judge(*refs), draft, ruling(*refs)])
        text, status = turn.run(ask, think=False)
        self.assertEqual((text, status), (draft, "finish"))
        self.assertTrue(evidence.report(turn, status, text)["verified"])
        self.assertEqual(turn.observations, self.pages)
        self.assertEqual(ask.call_args.kwargs["stage"], "final")
        for call in ask.call_args_list:
            if call.kwargs["stage"] in ("verify", "answer", "final"):
                self.assertNotIn(TITLE, str(call.args[1]))
                self.assertEqual(len(call.args[1]["observations"]), 6)
        self.assertNotIn(TITLE, str(evidence.checkpoint(turn, status, text)))
