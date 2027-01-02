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

        self.count = dict(self.context, read_scope=dict(intent="count", steps=[{"source":"tasks"},{"source":"calendar"}]))
        self.jobs = dict(read_scope=dict(intent="count", steps=[{"source":"jobs"}]))

    def test_paging_depends_on_the_model_plan(self):
        for question in (QUESTION, "Сколько у меня заданий Slurm?", "Check task #42", "How many tasks?"):
            self.assertEqual(self.store.view(question, self.pages, self.context)[0], self.pages)
            projected = self.store.view(question, self.pages, self.count)[0]
            self.assertEqual(projected["tasks"]["matched"], 45)
            self.assertNotIn("rows", projected["tasks"])

    def test_compact_totals_do_not_change_evidence(self):
        saved = deepcopy(self.pages)
        results, ctx = self.store.view(QUESTION, self.pages, self.count, goals={"G1": GOAL})
        self.assertEqual(ctx, {"now": "2027-02-01", "read_scope": self.count["read_scope"]})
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
                self.store.view("How many tasks and calendar events?", pages, self.count)
                self.assertTrue(self.store.claim_gap("45 tasks and 30 events."))

    def test_complete_listing_certifies_only_the_valid_page_chain(self):
        scope = dict(intent="lookup", steps=[dict(source=k, all_pages=True) for k in ("calendar", "tasks")])
        context = dict(self.context, read_scope=scope)
        for broken in (False, True):
            pages = deepcopy(self.pages)
            if broken:
                pages['calendar {"page": 2}']["rows"][0]["handle"] = "E1"
            view, _ = self.store.view("Full list", pages, context)
            self.assertEqual(view, pages)
            self.assertFalse(self.store.counts)
            self.assertEqual(self.store.pagination["tasks"]["distinct_records"], 45)
            self.assertEqual("calendar" in self.store.pagination, not broken)
        self.store.view("Full list", {"tasks": self.pages["tasks"]}, context)
        self.assertFalse(self.store.pagination)

    def test_terminal_first_page_is_verified_without_requesting_an_exhaustive_list(self):
        context = dict(read_scope=dict(intent="lookup", steps=[dict(source="jobs", all_pages=False)]))
        jobs = {"jobs": dict(source="Slurm", page=1, next_page=None, rows=[["123", "PENDING"]])}
        self.store.view("Current queue", jobs, context)
        self.assertEqual(self.store.pagination["jobs"]["terminal_page"], 1)
        self.assertFalse(self.store.job_ids)
        jobs["jobs"]["next_page"] = 2
        self.store.view("Current queue", jobs, context)
        self.assertFalse(self.store.pagination)

    def test_detail_requests_keep_raw_rows(self):
        for text in ("Show task #99", "List all tasks", "Show job 1", "Verify Slurm jobs"):
            self.assertEqual(self.store.view(text, self.pages, self.context), (self.pages, self.context))

    def test_slurm_page_totals_and_single_row_lookup(self):
        self.store.view("How many Slurm jobs?", {"jobs": "No records returned for /jobs."}, self.jobs)
        self.assertFalse(self.store.claim_gap("No jobs."))
        self.assertTrue(self.store.claim_gap("Two jobs."))
        jobs = dict(jobs=capabilities.queue_page("42|RUNNING\n43|PENDING", 1))
        view, _ = self.store.view("How many Slurm jobs?", jobs, self.jobs)
        self.assertEqual(view["jobs"]["page_states"], {"RUNNING": 1, "PENDING": 1})
        self.assertFalse(self.store.claim_gap("Two jobs."))
        self.assertTrue(self.store.claim_gap("3 jobs."))
        view, _ = self.store.view("Check job 43", jobs, {})
        self.assertEqual(view["jobs"]["rows"], jobs["jobs"]["rows"])
        self.assertFalse(self.store.claim_gap("Job 43 is pending."))
        jobs["jobs"]["rows"][0][0] = "42_[1-20]"
        self.store.view("How many Slurm jobs?", jobs, self.jobs)
        self.assertTrue(self.store.claim_gap("2 jobs."))

    def test_count_requires_every_page_even_when_the_selector_requests_one(self):
        turn = reasoning.Turn("How many tasks?", "Jane", supervisor_role="Jane",
                              department=delegation.Department("Jane"), review_capacity=16384-3072)
        turn.register("tasks", "Tasks", task_page, page=capabilities.PAGE)
        refs = ["R1", "R2", "R3"]
        choice = json.loads(lookup("tasks", final_read=True))
        choice["scope"]["intent"] = "count"
        ask = Mock(side_effect=[json.dumps(choice), '{"goals":["Count all tasks"]}',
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
        self.assertIn("rows", turn.department.store.raw["tasks"])

    def test_count_comparison_passes_16k_review_and_preserves_raw_rows(self):
        turn = reasoning.Turn(QUESTION, "Jane", supervisor_role="Jane", context=self.context,
                              department=delegation.Department("Jane"), review_capacity=16384-3072)
        turn.register("tasks", "Tasks", task_page, page=capabilities.PAGE)
        turn.enable_review()
        turn.register("calendar", "Events", event_page, page=capabilities.PAGE)
        refs = [f"R{i}" for i in range(1, 7)]
        draft = "45 tasks and 30 calendar events."
        ask = Mock(side_effect=[plan(GOAL, "tasks", "calendar", intent="count", pages=False),
                                select("tasks"), "{}", select("calendar"), "{}",
                                finding(*refs[:3]), finding(*refs[3:]),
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
