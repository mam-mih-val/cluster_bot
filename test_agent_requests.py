"""Regression coverage for agent routing, follow-ups and read isolation."""
import asyncio
import json
from contextlib import closing
import os
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import AsyncMock, patch

import personal
import production
import relay
import secretary
import worker
from test_delegation import draft_plan, intent, judge, named_routes, scripted, ruling


FLO = "What’s the status of flo task?"


class AgentRequests(unittest.TestCase):
    def setUp(self):
        self.route = self.enterContext(named_routes("Austin"))
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, QUEUE_DB=str(root / "relay.db"),
                                    PERSONAL_TZ="UTC", WORKER_TOKEN="probe", BOT_TOKEN="123:probe"))
        self.enterContext(patch.object(personal, "DB", root / "ledger.db"))
        self.enterContext(patch.object(production, "DB", root / "run.db"))
        self.enterContext(patch.object(production, "CONFIG", root / "projects.json"))
        self.enterContext(patch.multiple(worker, FILE=root / "history.json", HOST="", LIMIT=5))
        self.enterContext(patch.object(personal, "refresh_ledger", return_value=""))
        self.enterContext(patch.object(secretary, "api", side_effect=AssertionError("unexpected Google call")))
        self.enterContext(patch.object(worker, "cluster_read", return_value="fake queue"))
        self.send = self.enterContext(patch.object(worker, "relay", return_value={"accepted": True}))
        self.model = self.enterContext(patch.object(worker, "personal_model", return_value=""))
        self.chat = self.enterContext(patch.object(worker, "generate", return_value=("stub", {"calls": []})))
        relay.initialize()
        self.uid = 0
        self.request_id = 0

    def process(self, text):
        self.send.reset_mock()
        self.request_id += 1
        worker.process({"id": self.request_id, "prompt": text, "lease": "fake"})
        return self.send.call_args.args[1]

    def ingest(self, text, **extra):
        self.uid += 1
        relay.ingest({"update_id": self.uid, "message": {
            "from": {"id": 7}, "chat": {"id": 7, "type": "private"}, "text": text, **extra}}, 7)
        with closing(relay.db()) as db:
            return db.execute("SELECT prompt,reply FROM jobs WHERE id=?", (self.uid,)).fetchone()

    def pending(self, agent, kind):
        with closing(relay.db()) as db:
            db.execute("INSERT INTO questions VALUES(7,?,?,9,?,1)", (agent, kind, int(time.time())+1800))

    def record_run(self):
        with closing(production.chain_db()) as db, db:
            db.execute("INSERT INTO chains VALUES('demo','run42','{}','ready','waiting to start')")

    def test_resume_with_flo_reference(self):
        self.route.return_value = "cluster_preview"
        self.model.return_value = '{"operation":"resume","project":"ncx-flo","run":"jam2.md2.2026.12.31"}'
        text = "Austin, please resume the flo run on ncx-flo with /flo ncx-flo jam2.md2.2026.12.31"
        with (patch.object(worker, "AUTH", "key"),
              patch.object(production, "resume_chain", return_value=("Review?", "token")) as preview):
            result = self.process(text)
            self.assertEqual(result["approval"], "token")
            preview.assert_called_once()
            self.assertEqual(preview.call_args.args[1:], ("ncx-flo", "jam2.md2.2026.12.31"))
            self.assertFalse(preview.call_args.kwargs)
        with patch.object(production, "execute_action", side_effect=AssertionError):
            self.model.return_value = '{"operation":"none"}'
            for unsafe in (text.replace("on ncx-flo", "on other"), text + " stop",
                           text.replace("please", "do not"), text + " and /approve abc"):
                result = self.process(unsafe)
                self.assertIn("No action taken", result["reply"])
                self.assertFalse(result.get("approval"))
        self.model.assert_called()
        self.chat.assert_not_called()

    def test_mixed_flo_request_is_status_only(self):
        with closing(production.chain_db()) as db, db:
            db.execute("""INSERT INTO chains VALUES('ncx-flo','jam2.md2.2026.12.31','{}','failed',
                         'calibrate · SSH connection lost.')""")
        with patch.object(production, "execute_action", side_effect=AssertionError):
            self.model.side_effect = scripted("flo_status", arguments={"flo_status":{"project":"ncx-flo","run":"jam2.md2.2026.12.31"}})
            result = self.process("Austin, run ncx-flo into the /flo ncx-flo jam2.md2.2026.12.31")
            self.assertIn("calibrate · SSH connection lost", result["reply"])
            self.assertFalse(result.get("approval"))
            self.assertNotIn("follow", result)
            self.route.return_value = "clarify"
            mismatch = self.process("Austin, run other into the /flo ncx-flo jam2.md2.2026.12.31")
            self.assertNotIn("SSH", mismatch["reply"])
            self.assertIn("single worker", self.process("/austin health")["reply"])
        self.model.assert_called()
        self.chat.assert_not_called()

    def test_plain_flo_during_jane_chat(self):
        self.model.side_effect = scripted("flo_status")
        self.record_run()
        self.pending("Jane", "chat")
        self.assertEqual(self.ingest(FLO), (FLO, None))
        job = asyncio.run(relay.poll("Bearer probe"))
        self.assertEqual(job["chat_hint"], "Jane")
        worker.process(job)
        self.assertIn("demo/run42", self.send.call_args.args[1]["reply"])
        self.assertEqual(self.model.call_args.kwargs["stage"], "final")
        self.chat.assert_not_called()

    def test_paraphrases_and_true_followup(self):
        self.model.side_effect = scripted("flo_status")
        self.record_run()
        for text in [FLO, "How’s the FLO task going?", "Is my FLO task finished?",
                     "Any update on the FLO task?", "Is it done?", "/flo status"]:
            with self.subTest(text=text):
                self.assertIn("demo/run42", self.process(text)["reply"])
        self.chat.assert_not_called()
        self.assertEqual(self.model.call_args.kwargs["stage"], "final")

    def test_status_plans_a_single_page_snapshot(self):
        self.model.side_effect = scripted("jobs", answer="1 running, 9 pending on this page only. 12_1, Priority. More rows.")
        rows = ["12_1|RUNNING|02:15|cpu|None"] + [
            f"{i}|PENDING|00:00|cpu|Priority" for i in range(20, 30)]
        worker.cluster_read.return_value = "\n".join(rows)
        reply = self.process("Austin, how are my jobs?")["reply"]
        worker.cluster_read.assert_called_once_with("jobs", page=1)
        for part in ("1 running", "9 pending", "12_1", "Priority", "More rows", "this page only"):
            self.assertIn(part, reply)
        self.assertNotIn("29 ·", reply)
        self.assertNotIn("incomplete", reply)
        self.assertEqual(self.model.call_args.kwargs["stage"], "final")
        self.assertNotIn("active_investigation", worker.previous_read("Austin"))

    def test_prose_ignores_independent_flag_and_failure_never_preloads(self):
        worker.cluster_read.return_value = "42|PENDING|00:00|cpu|Priority"
        self.model.side_effect = scripted("jobs", answer="1 pending")
        worker.process({"id": 1, "lease": "fake", "independent": True, "prompt": "Austin, how are my jobs?"})
        self.assertIn("1 pending", self.send.call_args.args[1]["reply"])
        self.assertEqual(self.model.call_args.kwargs["stage"], "final")
        self.model.reset_mock()
        worker.cluster_read.reset_mock()
        self.model.side_effect = [""]
        reply = self.process("Austin, investigate the delay")["reply"]
        self.assertNotIn("Priority", reply)
        self.assertEqual([c.kwargs["stage"] for c in self.model.call_args_list], ["intent"])
        worker.cluster_read.assert_not_called()

    def test_all_jobs_reads_more_than_the_snapshot(self):
        worker.cluster_read.side_effect = [
            "\n".join(f"{i}|RUNNING|1:00|cpu|None" for i in range(1, 12)),
            "11|PENDING|0:00|cpu|Priority"]
        self.model.side_effect = [intent("all:jobs"),
                                  '{}',
                                  '{"verdict":"complete","reason":"Both pages.","coverage":{"G1":["R1","R2"]}}',
                                  "10 running, 1 pending.", ruling("R1", "R2")]
        self.assertIn("1 pending", self.process("Austin, list all my jobs")["reply"])
        for request in self.model.call_args_list[2:]:
            facts = request.args[1]["checked_facts"]["pagination"]
            self.assertEqual(facts, {"T1": dict(source="jobs", page_sizes=[10, 1], distinct_records=11,
                                                 terminal_page=2, omitted_rows=0, first_id="1", last_id="11")})
        self.assertEqual([call.kwargs["page"] for call in worker.cluster_read.call_args_list], [1, 2])
        self.assertEqual([call.kwargs["stage"] for call in self.model.call_args_list],
                         ["intent", "bind", "verify", "answer", "final"])

    def test_terminal_queue_recheck_uses_the_verified_snapshot_and_requires_approval(self):
        ids = [str(n) for n in range(8101, 8112)]
        rows = [f"{n}|PENDING|0:00|cpu|Priority" for n in ids]
        for verdict, draft in (("approve", "All pending."), ("approve", "Список: " + ", ".join(ids) + "."),
                               ("insufficient", "All pending.")):
            with self.subTest(verdict=verdict, draft=draft):
                worker.cluster_read.reset_mock()
                worker.cluster_read.side_effect = ["\n".join(rows), rows[-1]]
                self.model.reset_mock()
                self.model.side_effect = [
                    intent("all:jobs"), "{}",
                    '{"verdict":"needs_lookup","reason":"Confirm the count.","coverage":{"G1":["R1","R2"]}}',
                    '{"source":"jobs","after":"none"}', judge("R1", "R2"),
                    draft, ruling("R1", "R2", result=verdict)]
                reply = self.process("Austin, show the full queue with all IDs.")["reply"]
                self.assertEqual([c.kwargs["page"] for c in worker.cluster_read.call_args_list], [1, 2])
                self.assertEqual([c.kwargs["stage"] for c in self.model.call_args_list],
                                 ["intent", "bind", "verify", "select", "verify", "answer", "final"])
                if verdict == "approve":
                    self.assertEqual(reply, "Luv · " + self.model.call_args.args[1]["draft"])
                for job_id in ids:
                    self.assertEqual(reply.count(job_id), int(verdict == "approve"))

    def test_indirect_queue_request_routes_and_expands_without_a_phrase_match(self):
        worker.cluster_read.side_effect = [
            "\n".join(f"{i}|PENDING|0:00|cpu|Priority" for i in range(100, 111)),
            "110|PENDING|0:00|cpu|Priority"]
        self.model.side_effect = [
            intent("all:jobs"), "{}",
            '{"verdict":"complete","reason":"Both pages.","coverage":{"G1":["R1","R2"]}}',
            "100 through 110 are pending.", ruling("R1", "R2")]
        reply = self.process("Walk me through everything waiting to run from top to bottom.")["reply"]
        self.assertIn("110", reply)
        self.assertEqual([c.kwargs["page"] for c in worker.cluster_read.call_args_list], [1, 2])
        self.assertEqual([c.kwargs["stage"] for c in self.model.call_args_list],
                         ["intent", "bind", "verify", "answer", "final"])
        self.chat.assert_not_called()

    def test_flo_diagnosis_pins_historical_run_and_refreshes_followup(self):
        self.record_run()
        with closing(production.chain_db()) as db, db:
            db.execute("INSERT INTO chains VALUES('demo','older','{}','failed','seed · SSH timeout')")
        for question, stage in (("Austin, why did the FLO run older fail?", "seed"),
                                ("Why did it stop?", "calibrate"),
                                ("Austin, why did the FLO run older stop?", "merge")):
            with closing(production.chain_db()) as db, db:
                db.execute("UPDATE chains SET detail=? WHERE run='older'", (stage + " · SSH timeout",))
            self.model.reset_mock()
            self.model.side_effect = [
                intent("flo_status"),
                '{"previous":"yes"}' if stage == "calibrate" else '{"run":"older"}',
                '{"verdict":"complete","reason":"Stage recorded.","coverage":{"G1":["R1"]}}',
                f"The {stage} step timed out.", ruling()]
            self.assertIn(stage, self.process(question)["reply"])
            selector = self.model.call_args_list[-3].args[1]
            self.assertIn(f"demo/older · failed · {stage}", selector["observations"]["R1"])
            self.assertNotIn("current_flo", selector["context"])
            self.assertEqual(len(self.model.call_args_list[-2].args[1]["support"]["G1"]), 1)
        worker.cluster_read.assert_not_called()
        self.model.reset_mock()
        self.model.side_effect = scripted("flo_status", arguments={"flo_status":{"project":"demo","run":"missing"}})
        self.assertIn("No recorded", self.process("Austin, why did FLO demo/missing fail?")["reply"])
        self.assertEqual(self.model.call_args.kwargs["stage"], "final")

    def test_job_diagnosis_preserves_array_task(self):
        self.record_run()
        worker.cluster_read.return_value = "123_7|TIMEOUT|1:00|1:0"
        for text in ("Austin, why did job #123_7 fail?", "Why did it fail?"):
            self.model.reset_mock()
            self.model.side_effect = scripted("job", arguments={"job": {"job_id": "123_7"}})
            reply = self.process(text)["reply"]
            self.assertIn("123_7", reply)
            self.assertNotIn("current_flo", self.model.call_args.args[1]["context"])
            worker.cluster_read.assert_called_once_with("job", "123_7")
            worker.cluster_read.reset_mock()

    def test_plural_flo_jobs_preserves_explicit_targets(self):
        self.model.side_effect = scripted("flo_status")
        self.record_run()
        reply = self.process("Austin, what's the status of flo jobs?")["reply"]
        self.assertIn("demo/run42", reply)
        self.assertIn("demo/run42", self.process("Is it done?")["reply"])
        for text, args in (("Austin, status of flo jobs for demo/run99?", {"project":"demo","run":"run99"}),
                           ("Austin, status of flo run called jobs?", {"run":"jobs"})):
            self.model.side_effect = scripted("flo_status", arguments={"flo_status":args})
            self.assertIn("No recorded FLO run matching", self.process(text)["reply"])
        self.assertEqual(self.model.call_args.kwargs["stage"], "final")
        worker.cluster_read.assert_not_called()

    def test_no_automation_does_not_substitute_total_jobs(self):
        self.model.side_effect = scripted("flo_status")
        self.assertIn("No automation recorded", self.process(FLO)["reply"])
        worker.cluster_read.assert_not_called()

    def test_historical_run_does_not_take_unrelated_question(self):
        self.record_run()
        with closing(production.chain_db()) as db, db:
            db.execute("UPDATE chains SET state='complete',detail='finished'")
        self.assertNotIn("demo/run42", self.process("Is it done?")["reply"])

    def test_explicit_run_must_match(self):
        self.model.side_effect = scripted("flo_status")
        self.record_run()
        for request, args in (("/flo demo run99 status", {}), ("Austin, is flo run99 done?", {"run":"run99"}),
                              ("Is FLO run Zeta finished?", {"run":"Zeta"}),
                              ("How is FLO other/run42 going?", {"project":"other","run":"run42"})):
            self.model.side_effect = scripted("flo_status", arguments={"flo_status":args})
            reply = self.process(request)["reply"]
            self.assertNotIn("demo/run42", reply)
            self.assertIn("No ", reply)
        with closing(production.chain_db()) as db, db:
            db.execute("INSERT INTO chains VALUES('other','run42','{}','complete','finished')")
        self.model.side_effect = scripted("flo_status", arguments={"flo_status":{"run":"run42"}})
        self.assertIn("More than one", self.process("Austin, is FLO run42 done?")["reply"])
        self.model.side_effect = scripted("flo_status", arguments={"flo_status":{"project":"other","run":"run42"}})
        self.assertIn("other/run42", self.process("Austin, is FLO other/run42 done?")["reply"])
        self.model.side_effect = scripted("flo_status", arguments={"flo_status":{"previous":"yes"}})
        self.assertIn("other/run42", self.process("Is it done?")["reply"])

    def test_compound_request_executes_both_reads(self):
        self.model.side_effect = scripted("flo_status", "quota")
        self.record_run()
        with patch.object(worker, "route_voice", wraps=worker.route_voice) as route:
            reply = self.process("Austin, show flo status and check my quota")["reply"]
            route.assert_not_called()
        self.assertIn("demo/run42", reply)
        self.assertIn("fake queue", reply)
        worker.cluster_read.assert_called_once_with("quota")
        self.assertEqual(set(self.model.call_args.args[1]["sources"].values()), {"flo_status", "quota"})
        with closing(production.chain_db()) as db, db:
            db.execute("INSERT INTO chains VALUES('demo','run99','{}','complete','done')")
        self.model.side_effect = scripted("flo_status","quota",arguments={"flo_status":{"project":"demo","run":"run42"}})
        reply = self.process("Austin, check my quota and show FLO demo/run42 status")["reply"]
        self.assertIn("demo/run42", reply)
        self.assertNotIn("demo/run99", reply)
        self.route.return_value = "clarify"
        with patch.object(worker, "flo_status") as read:
            reply = self.process("Austin, show FLO run42 status and show FLO run99 status")["reply"]
            self.assertIn("Which records", reply)
            read.assert_not_called()

    def test_team_is_known_to_all_agents(self):
        self.route.return_value = "directory"
        for name in worker.routing.ROLES:
            self.assertIn(name, self.process(f"Who is {name}?")["reply"])
            self.assertIn(name, self.process("Who are your assistants?")["reply"])
            for agent in [None, *worker.routing.ROLES]:
                self.assertIn(name, worker.messages("hello", [], agent)[0]["content"])
        self.assertIn("cluster", self.process("Jane, who is Austin?")["reply"])
        self.route.assert_called()
        self.chat.assert_not_called()

    def test_failed_selection_distinct_from_unsupported(self):
        for source in ("unavailable", "invalid"):
            self.route.return_value = source
            self.assertIn(source, self.process("Jane, am I free on Friday?")["reply"])
        self.chat.assert_not_called()

    def test_address_shared_between_relay_and_worker(self):
        self.pending("Austin", "/job")
        self.assertEqual(self.ingest("Oi Austin, 123")[0], "Oi Austin, 123")
        self.assertEqual(self.ingest("/Jane show my tasks"), ("/Jane show my tasks", None))
        self.assertEqual(worker.route_voice("Jane, /schedule 3"), (None, "Jane, /schedule 3"))

    def test_active_chat_cannot_take_other_agent_request(self):
        self.model.side_effect = scripted("jobs")
        self.pending("Jane", "chat")
        self.ingest("Show my jobs")
        worker.process(asyncio.run(relay.poll("Bearer probe")))
        worker.cluster_read.assert_called_once_with("jobs", page=1)
        self.assertIn("fake queue", self.send.call_args.args[1]["reply"])
        self.assertEqual(self.model.call_args.kwargs["stage"], "final")

    def test_account_prompt_does_not_swallow_other_requests(self):
        with closing(relay.db()) as db:
            db.execute("INSERT INTO statement_wait VALUES(7,NULL,'example',?)", (int(time.time())+600,))
        self.assertEqual(self.ingest("Jane, show my tasks"), ("Jane, show my tasks", None))
        self.assertEqual(self.ingest("RUB checking")[0], "RUB checking")
        self.assertEqual(self.ingest("/account RUB checking")[0], "/statement RUB checking existing")

    def test_currency_answer_is_bound_to_live_relay_question(self):
        self.seed()
        with closing(personal.database()) as db, db:
            db.execute("INSERT INTO budgets VALUES('2020-01', 'RUB', 50000)")
        self.route.return_value = "financial_records"
        self.model.side_effect = [*draft_plan("propose_target"), '{"amount":34000,"period":"monthly","category":"housing"}']
        self.ingest("Lorry, my rent is 34k a month")
        auth = "Bearer probe"
        worker.process(asyncio.run(relay.poll(auth)))
        result = self.send.call_args.args[1]
        self.assertEqual(result["follow"], "Lorry chat")
        asyncio.run(relay.result(relay.Result(**result), auth))
        asyncio.run(relay.publish(AsyncMock(return_value={"message_id": 9}), 7, 1, result["reply"], None, None))
        self.ingest("RUB")
        continuation = asyncio.run(relay.poll(auth))
        self.assertEqual(continuation["chat_hint"], "Lorry")
        self.model.side_effect = [*draft_plan("propose_target"), '{"amount":34000,"period":"monthly","category":"housing","currency":"RUB"}']
        worker.process(continuation)
        self.assertIn("/plan 34000.00 RUB housing monthly", self.send.call_args.args[1]["reply"])

    def test_intervening_status_keeps_explicit_reply(self):
        self.ingest("/build")
        with closing(relay.db()) as db:
            db.execute("UPDATE jobs SET reply='Which project?',follow='Austin /build' WHERE id=1")
        self.ingest("/status")
        asyncio.run(relay.publish(AsyncMock(return_value={"message_id": 9}), 7, 1, "Which project?", None, None))
        reply_ref = {"from": {"id": 123, "is_bot": True}, "message_id": 9}
        self.assertEqual(self.ingest("demo", reply_to_message=reply_ref)[0], "demo")

    def test_calendar_reference_is_scoped_and_expires(self):
        self.route.return_value = "mail_calendar_tasks"
        self.enterContext(patch.object(worker.intake,"jane_scope",return_value=worker.routing.JaneRequest({"calendar"})))
        self.model.side_effect = scripted("tomorrow", role="Jane")
        with patch.object(secretary, "meetings", return_value=[("e", None, "2030-01-02", "Orbit seminar")]):
            self.assertIn("Orbit seminar", self.process("Jane, show my calendar tomorrow")["reply"])
        self.assertFalse(worker.previous_read("Austin"))
        self.assertIn("tomorrow", self.model.call_args.args[1]["sources"].values())
        self.model.side_effect = scripted("organizer", role="Jane")
        with patch.object(secretary, "api", return_value={"organizer":{"displayName":"Sam"}}) as api:
            self.assertIn("Sam", self.process("Jane, who organized that?")["reply"])
            self.assertEqual(api.call_args.args[0], secretary.EVENTS + "/e")
            with patch.object(worker.time, "time", return_value=time.time()+1900):
                self.assertIn("Which event", self.process("Jane, who organized that?")["reply"])
            self.assertEqual(api.call_count, 1)
        self.assertIn("organizer", self.model.call_args.args[1]["sources"].values())
        self.chat.assert_not_called()

    def test_missed_meeting_checks_elapsed_day(self):
        self.route.return_value = "mail_calendar_tasks"
        self.enterContext(patch.object(worker.intake,"jane_scope",return_value=worker.routing.JaneRequest({"calendar"})))
        self.model.side_effect = scripted("earlier", role="Jane")
        with patch.object(secretary.time, "time", return_value=43200), patch.object(
                secretary, "meetings", return_value=[]) as meetings:
            response = self.process("Jane, did I miss any meetings today?")["reply"]
            self.assertIn("attendance", response)
            meetings.assert_called_once_with(0, 43200)

    def test_short_mail_name_and_sender(self):
        self.route.return_value = "mail_calendar_tasks"
        self.enterContext(patch.object(worker.intake,"jane_scope",return_value=worker.routing.JaneRequest({"mail"}, worker.routing.MailSearch(sender="Sam"))))
        self.model.side_effect = scripted("mail_review", role="Jane")
        self.assertIn("Sam", secretary.preview({"text": "x" * 950 + " Sam sent a note."}, "Any emails about Sam?"))
        for text in ["Jane, any emails from Sam?", "Any emails from Sam?"]:
            with patch.object(secretary, "api", return_value={"messages":[]}) as mail:
                self.assertIn("Sam", self.process(text)["reply"])
                self.assertIn('from:"Sam"', mail.call_args.args[1]["q"])
        self.assertIn("Sam", self.model.call_args.args[1]["observations"]["R1"])

    def test_model_mail_selection_preserves_filter(self):
        self.route.return_value = "mail_calendar_tasks"
        self.enterContext(patch.object(worker.intake,"jane_scope",return_value=worker.routing.JaneRequest({"mail"}, worker.routing.MailSearch(sender="Sam"))))
        self.model.side_effect = scripted("mail_review", role="Jane")
        with patch.object(secretary, "review", return_value="results") as review:
            self.process("Was there an email concerning Sam?")
            self.assertIn("Sam", review.call_args.args[1])

    def seed(self):
        with closing(personal.database()) as db, db:
            db.executemany("""INSERT INTO entries(id,day,currency,account,description,cents,category)
                           VALUES(?,?,'USD','test','ABC Market',?,'other')""",
                           [(1,"2020-01-01",-1234),(2,"2020-02-01",-3456)])

    def test_ledger_clear_is_guidance_only(self):
        self.seed()
        self.route.return_value = "clarify"
        for text in ("Lorry, clear all the entries in the ledger", "/lorry clear", "/lorry reset?"):
            prompt, reply = self.ingest(text)
            self.assertIsNone(reply)
            result = self.process(prompt)["reply"]
            self.assertIn("Which records", result)
        with closing(personal.database()) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM entries").fetchone()[0], 2)
        self.model.assert_not_called()

    def test_explicit_scan_intent(self):
        self.seed()
        with patch.object(personal, "scan_vendors", return_value="Reviewed all vendors") as scan:
            self.route.return_value = "clarify"
            answer = self.process("/classify")
            self.assertIn("Reviewed all vendors", answer["reply"])
            self.assertEqual(answer["charge_id"], 2)
            self.process("Lorry, classify my expenses?")
            self.process("Lorry, don't classify my spendings")
            self.process("Lorry, how do I classify my purchases?")
            scan.assert_called_once()

    def test_check_monthly_payment(self):
        self.route.return_value = "financial_records"
        self.model.side_effect = scripted("payments", role="Lorry", arguments={"payments":{"payee":"В. Анна Петровна","amount":34000}})
        from datetime import date
        with closing(personal.database()) as db, db:
            db.executemany("""INSERT INTO entries(id,day,currency,account,description,cents,category)
                VALUES(?,?,'RUB',?,?,?,?)""", [
                (1,"2026-07-03","bank","Перевод для В. Анна Петровна",-3400000,"housing"),
                (2,"2026-08-03","bank","Перевод для В. Анна Петровна",-3400000,"housing"),
                (3,"2026-09-04","second","В Анна Петровна",-3400000,"transfer"),
                (4,"2026-10-08","second","Different payee",-3400000,"other"),
                (5,"2026-11-08","second","В. АННА ПЕТРОВНА",-150000,"other"),
                (6,"2026-04-05","bank","Coffee",-123,"dining"),
                (7,"2026-06-01","bank","Coffee",-123,"dining"),
                (8,"2026-03-01","bank","В. Анна Петровна",-3400000,"housing")])
            before = list(db.iterdump())
        with patch.object(worker.lorry, "date") as clock:
            clock.today.return_value = date(2026,12,30)
            clock.fromisoformat = date.fromisoformat
            text = "Lorry, please check once again, because I pay В. Анна Петровна 34,000 every month"
            answer = self.process(text)["reply"]
            self.assertIn("housing 2, transfer 1", answer)
            self.assertIn("2026-12 · no exact match", answer)
            self.assertIn("#3 · 2026-09-04 · second · 34,000.00 · transfer", answer)
            self.assertIn("#2 · 2026-08-03 · bank · 34,000.00 · housing", answer)
            self.assertIn("2026-11 · no exact match", answer)
            self.assertIn("Outside this period · 1", answer)
            self.assertLess(answer.index("Same amount"), answer.index("#4 ·"))
            self.assertNotIn("Combined budget", answer)
        with closing(personal.database()) as db:
            self.assertEqual(before, list(db.iterdump()))
        self.assertIn("payments", {key.partition(" ")[0] for key in self.model.call_args.args[1]["sources"].values()})

    def test_payment_amount_and_date_ranking(self):
        self.route.return_value = "financial_records"
        self.model.side_effect = scripted("payments", role="Lorry", arguments={"payments":{"payee":"Alex Smith","amount":34000}})
        from datetime import date
        with closing(personal.database()) as db, db:
            db.executemany("""INSERT INTO entries(id,day,currency,account,description,cents,category)
                              VALUES(?,?,'RUB','bank',?,?,'other')""", [
                (1,"2026-07-03","Alex Smith",-3400000),
                (2,"2026-08-04","Alex Smith",-3350000),
                (3,"2026-09-25","Unrelated",-3400000),
                (4,"2026-09-06","Upper limit",-3740000),
                (5,"2026-09-03","Lower limit",-3060000),
                (6,"2026-09-03","Too high",-3740001),
                (7,"2026-09-03","Too low",-3059999)])
        with patch.object(worker.lorry, "date", wraps=date) as clock:
            clock.today.return_value = date(2026,10,1)
            prompt = "Lorry, I pay Alex Smith 34,000 RUB every month"
            result = self.process(prompt)["reply"]
            self.assertIn("Day 3 ±3 days · estimated", result)
            self.assertIn("30,600.00–37,400.00", result)
            self.assertIn("#4 ·", result)
            self.assertIn("#5 ·", result)
            for key in ("#3 ·", "#6 ·", "#7 ·"):
                self.assertNotIn(key, result)
            self.model.side_effect = scripted("payments", role="Lorry", arguments={"payments":{"payee":"Alex Smith","amount":34000,"due":25}})
            explicit = self.process(prompt + " around the 25th")["reply"]
            self.assertIn("Day 25 ±3 days · specified", explicit)
            self.assertIn("#3 ·", explicit)
        self.assertNotIn("record_rent", self.model.call_args_list[0].args[1]["sources"])

    def test_due_date_boundaries(self):
        from datetime import date
        distance = worker.lorry.payment_distance
        self.assertEqual(distance(date(2026,1,1), 31), 1)
        self.assertEqual(distance(date(2024,2,29), 31), 0)
        self.assertEqual(distance(date(2026,2,28), 31), 0)
        self.assertIsNone(worker.lorry.usual_payment_day([date(2026,2,3), date(2026,3,20)]))
        self.assertIsNone(worker.lorry.usual_payment_day([date(2026,2,3), date(2026,2,4)]))

    def test_question_cannot_create_merchant_rule(self):
        self.route.return_value = "financial_records"
        self.seed()
        for text in ["#1 is groceries?", "classify #1 as groceries?", "maybe #1 is groceries",
                     "don't classify #1 as groceries", "transport is flexible?"]:
            self.process("Lorry, " + text)
        with closing(personal.database()) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM entries WHERE category='other'").fetchone()[0], 2)
            self.assertFalse(db.execute("SELECT * FROM merchant_rules").fetchall())
            self.assertFalse(db.execute("SELECT * FROM needs").fetchall())

    def test_spending_keeps_month_and_merchant(self):
        self.seed()
        self.route.return_value = "financial_records"
        for text, args, expected in [
            ("Lorry, how much did I spend in 2020-01 USD?", dict(month="2020-01", currency="USD"), "12.34"),
            ("What did I spend in January 2020 USD?", dict(month="2020-01"), "12.34"),
            ("Lorry, what did I spend at ABC in USD?", dict(merchant="ABC"), "46.90"),
            ("What did I spend at ABC in January 2020 USD?", dict(merchant="ABC",month="2020-01"), "12.34"),
            ("What did I spend at XYZ?", dict(merchant="XYZ"), "No matching")]:
            self.model.side_effect = scripted("spending", role="Lorry", arguments={"spending":args},
                                              filters=args.keys() - {"month"},
                                              month_scope="date_range" if "month" in args else "other")
            self.assertIn(expected, self.process(text)["reply"])

    def test_previous_month_and_job_references(self):
        self.route.return_value = "financial_records"
        self.model.side_effect = scripted("spending", role="Lorry", month_scope="date_range", filters=["currency"],
                                          arguments={"spending": dict(month="2020-02", currency="USD")})
        self.seed()
        self.process("/month 2020-01 USD")
        self.assertIn("34.56", self.process("And February 2020?")["reply"])
        self.route.return_value = "cluster_projects"
        self.model.side_effect = scripted("job", arguments={"job": {"job_id": "456"}})
        self.process("/job 456")
        self.process("Is it done?")
        worker.cluster_read.assert_called_with("job", "456")
        self.process("/clear")
        self.assertEqual(worker.previous_read("Austin"), {})

    def test_independent_read_lease_during_slow_scan(self):
        self.model.side_effect = scripted("flo_status")
        self.record_run()
        self.ingest("Jane, check my inbox")
        self.ingest("/flo status")
        self.assertEqual(asyncio.run(relay.poll("Bearer probe"))["id"], 1)
        self.assertEqual(asyncio.run(relay.poll("Bearer probe")), {})
        read = asyncio.run(relay.poll_read("Bearer probe"))
        self.assertEqual(read["id"], 2)
        self.assertEqual(asyncio.run(relay.poll_read("Bearer probe")), {})
        worker.process({**read, "independent": True})
        self.assertIn("demo/run42", self.send.call_args.args[1]["reply"])
        self.assertFalse(worker.FILE.exists())
        self.model.assert_not_called()

    def test_read_cannot_skip_queued_write(self):
        for text in ["/mail", "/schedule 1", "/jobs"]:
            self.ingest(text)
        asyncio.run(relay.poll("Bearer probe"))
        self.assertEqual(asyncio.run(relay.poll_read("Bearer probe")), {})
        with self.assertRaises(relay.HTTPException):
            asyncio.run(relay.poll_read("Bearer wrong"))

    def test_blocked_scan_does_not_delay_flo_in_worker_loop(self):
        self.model.side_effect = scripted("flo_status")
        """Exercise the actual worker threads and relay endpoints with no network."""
        import threading

        self.record_run()
        self.ingest("/mail")
        self.ingest("/flo status")
        started = threading.Event()
        release = threading.Event()
        complete = {1: threading.Event(), 2: threading.Event()}
        stop = []
        auth = "Bearer probe"

        def scan(*args, **kwargs):
            started.set()
            release.wait(20)
            return secretary.MailScan()

        def transport(path, payload):
            if path == "/result":
                result = asyncio.run(relay.result(relay.Result(**payload), auth))
                if result["accepted"]:
                    complete[payload["id"]].set()
                return result
            endpoint = {"/poll": relay.poll, "/poll-read": relay.poll_read, "/heartbeat": relay.heartbeat}[path]
            return asyncio.run(endpoint(auth))

        with (patch.object(worker, "relay", side_effect=transport),
              patch.object(worker, "deliver_reports", return_value=None),
              patch.object(secretary, "loop", return_value=None),
              patch.object(secretary, "scan", side_effect=scan),
              patch.object(worker.signal, "signal", side_effect=lambda _, fn: stop.append(fn))):
            main = threading.Thread(target=worker.main, daemon=True)
            main.start()
            try:
                self.assertTrue(started.wait(8))
                self.assertTrue(complete[2].wait(8))
                self.assertFalse(complete[1].is_set())
                with closing(relay.db()) as db:
                    self.assertIn("demo/run42", db.execute("SELECT reply FROM jobs WHERE id=2").fetchone()[0])
            finally:
                release.set()
                if stop:
                    stop[0]()
                main.join(timeout=5)
            self.assertFalse(main.is_alive())
            self.assertTrue(complete[1].wait(5))

    def test_queue_acknowledgement_is_edited_in_place(self):
        self.ingest("some private text")
        with closing(relay.db()) as db:
            db.execute("UPDATE jobs SET queued=0")
            row = relay.next_delivery(db)
            self.assertIn("Queued", row[2])
            self.assertNotIn("private", row[2])
            call = AsyncMock(return_value={"message_id": 3})
            asyncio.run(relay.publish(call, 7, *row))
            self.assertIsNone(relay.next_delivery(db))
            job = asyncio.run(relay.poll("Bearer probe"))
            self.assertIn("Luv is reviewing", relay.next_delivery(db)[2])
            asyncio.run(relay.result(relay.Result(**job, reply="finished"), "Bearer probe"))
            asyncio.run(relay.publish(call, 7, *relay.next_delivery(db)))
            self.assertEqual(call.await_args.args[0], "editMessageText")
            self.assertEqual(call.await_args.kwargs["text"], "finished")
            self.assertIsNone(relay.next_delivery(db))

    def test_plain_classification_previews_scope_and_preserves_explicit_command(self):
        self.seed()
        self.route.return_value = "financial_records"
        self.model.side_effect = [*draft_plan("propose_category"), '{"entry":1,"category":"groceries"}']
        self.assertIn("/category 1 groceries", self.process("1 is groceries")["reply"])
        with closing(personal.database()) as db:
            self.assertFalse(db.execute("SELECT * FROM merchant_rules").fetchall())
        self.assertIn("Updated 2 charges", self.process("/classify 1 groceries")["reply"])

    def test_failed_agent_routing_is_explicit_for_lookups(self):
        self.route.return_value = "unavailable"
        self.assertIn("No records checked", self.process("Find my appointments this afternoon")["reply"])
        self.chat.assert_not_called()

    def test_reads_without_an_agent_name(self):
        self.model.side_effect = scripted("jobs", "quota")
        self.process("Show my jobs and check my quota")
        self.assertEqual([c.args[0] for c in worker.cluster_read.call_args_list], ["jobs", "quota"])
        self.assertEqual(set(self.model.call_args.args[1]["sources"].values()), {"jobs", "quota"})

    def test_sender_search_requests_only_metadata(self):
        self.route.return_value = "mail_calendar_tasks"
        self.enterContext(patch.object(worker.intake,"jane_scope",return_value=worker.routing.JaneRequest({"mail"}, worker.routing.MailSearch(sender="Sam"))))
        self.model.side_effect = scripted("mail_review", role="Jane")
        results = [{"messages":[{"id":"abc"}]}, {"payload":{"headers":[
            {"name":"Subject","value":"Project review"},{"name":"From","value":"Sam"}]}}]
        with patch.object(secretary, "api", side_effect=results) as api:
            reply = self.process("Could you check my emails from Sam please?")["reply"]
            self.assertIn("Project review", reply)
            self.assertEqual(api.call_args.args[1]["format"], "metadata")
            self.assertEqual(api.call_args.args[1]["metadataHeaders"], ["From","Subject"])
        self.assertIn("Project review", self.model.call_args.args[1]["observations"]["R1"])

    def test_explicit_status_keeps_target_for_followup(self):
        self.model.side_effect = scripted("flo_status")
        self.record_run()
        with closing(production.chain_db()) as db, db:
            db.execute("INSERT INTO chains VALUES('demo','older','{}','complete','finished')")
        self.process("/flo demo older status")
        self.model.side_effect = scripted("flo_status", arguments={"flo_status":{"previous":"yes"}})
        self.assertIn("demo/older", self.process("Is it done?")["reply"])
        self.model.side_effect = scripted("flo_status", arguments={"flo_status":{"run":"run99"}})
        self.assertIn("No recorded", self.process("Austin, is run99 done?")["reply"])
