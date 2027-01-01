"""Exercise Jane's actual task adapter and source gates without accessing Google."""
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import personal
import reasoning
import routing
import secretary
import worker


class JaneScope(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch.object(personal, "DB", root / "personal.db"))
        self.enterContext(patch.object(worker, "FILE", root / "history.json"))
        self.db = self.enterContext(closing(personal.database()))
        self.enterContext(patch.object(secretary, "api", side_effect=AssertionError("Unexpected Google request")))

    def turn(self, question):
        turn = reasoning.Turn(question, "")
        worker.jane_tools(turn, self.db, 1, {})
        return turn

    def seed(self, n):
        with self.db:
            self.db.execute("DELETE FROM tasks")
            self.db.executemany("INSERT INTO tasks(id,state,title,source,event) VALUES(?,?,?,?,?)",
                                [(i, "open", f"Task {i}", f"gmail:{i}", f"private-event-{i}")
                                 for i in range(1, n+1)])
            self.db.execute("INSERT INTO tasks(state,title) VALUES('done','hidden')")

    def test_all_tasks_preserve_page_coverage(self):
        for n, pages in ((0, 1), (15, 1), (16, 2), (31, 3)):
            with self.subTest(n=n):
                self.seed(n)
                turn = self.turn("List all my tasks")
                turn.configure()
                turn.read_scope("tasks")
                self.assertFalse(turn.remaining())
                self.assertEqual(len(turn.observations), pages)
                self.assertEqual(set(turn.observations), turn.exhaustive_labels)
                self.assertEqual(len(turn.citation_groups()), pages)
                ids = []
                for index, page in enumerate(turn.observations.values(), 1):
                    self.assertEqual(page["matched"], n)
                    self.assertEqual(page["page"], index)
                    self.assertEqual(page["next_page"], index+1 if index < pages else None)
                    ids.extend(row["id"] for row in page["rows"])
                    self.assertNotIn("gmail:", str(page))
                    self.assertNotIn("private-event", str(page))
                self.assertEqual(ids, list(range(1, n+1)))

    def test_indirect_request_does_not_accept_preloaded_page(self):
        self.seed(16)
        turn = self.turn("Walk me through my tasks from top to bottom")
        turn.read("tasks")
        turn.apply_scope(dict(intent="lookup", steps=[dict(source="tasks", after="none", all_pages=True)],
                              months=[]), ["tasks"], "finish")
        self.assertTrue(turn.remaining())
        turn.continue_pages()
        self.assertFalse(turn.remaining())
        self.assertEqual(turn.observations['tasks {"page": 2}']["rows"][0]["id"], 16)

    def test_slash_and_filtered_reports_stay_plain_text(self):
        self.seed(16)
        page = secretary.handle(self.db, ["/tasks", "2"], 1)
        self.assertEqual(page, "#16 · open · choose a time · Task 16")
        self.assertNotIn("#16", secretary.handle(self.db, ["/tasks"], 1))
        self.assertEqual(secretary.tasks(self.db, ids=[16]), page)

    def test_mail_permissions_use_literal_owner_scope(self):
        for text in ("Check my email for deadlines", "проверь мою почту на наличие дедлайнов",
                     "Покажи письма от Анны", "посмотри мою почту, ничего не меняя"):
            with self.subTest(text=text):
                voice, route = worker.route_voice("Jane, " + text)
                self.assertEqual((voice, route), ("Jane", "/mail " + text))
                turn = self.turn(text)
                self.assertEqual(turn.requirements["mail"], {"mail_review"})
                self.assertEqual(set(turn.tools), {"mail_review"})
                with patch.object(secretary, "review", return_value="No matches") as review:
                    turn.read("mail_review")
                    self.assertEqual(review.call_args.args[1], text)
        for text in ("Don't check my email", "check my calendar, not my inbox",
                     "Не проверяй мою почту", "Проверь календарь без доступа к почте",
                     "Проверь мой календарь, но не читай письма", "Как составить письмо?",
                     "Проверь точность, я почти закончил"):
            with self.subTest(text=text):
                self.assertFalse(routing.mail_allowed(text))
                self.assertNotIn("mail_review", self.turn(text).tools)
                self.assertFalse(worker.route_voice("Jane, " + text)[1].startswith("/mail"))

    def test_calendar_tasks_and_consultations(self):
        both = self.turn("Проверь мой календарь и мои задачи")
        self.assertEqual(set(both.requirements), {"tasks", "calendar"})
        self.assertEqual(set(self.turn("Check my email and tasks").tools), {"mail_review", "tasks"})
        consultation = reasoning.Turn("Jane and Austin, check my tasks and Slurm", "",
                                      context={"consultation": True})
        worker.jane_tools(consultation, self.db, 2, {})
        self.assertEqual(set(consultation.tools), {"tasks"})
        for text in ("Проверь мой календарь и мой бюджет", "Check my calendar and my budget",
                     "Проверь мои задачи и мои расходы без изменений"):
            self.assertEqual(routing.consultation_scope(text), ("Jane", "Lorry"))
        self.assertEqual(routing.consultation_scope("Сравни мою очередь Slurm и мои встречи"),
                         ("Austin", "Jane"))
        for text in ("Проверь мой календарь, но не смотри мой бюджет",
                     "Проверь мои расходы без доступа к моей почте",
                     "Check my spending, not my inbox", "Jane and Austin, do not check Slurm"):
            self.assertFalse(routing.consultation_scope(text))
