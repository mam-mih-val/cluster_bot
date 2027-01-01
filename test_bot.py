import asyncio
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from fastapi.testclient import TestClient

import monitor
import relay
import worker


class TestBot(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        env = patch.dict(
            os.environ,
            QUEUE_DB=tmp.name + "/db",
            WORKER_TOKEN="a" * 48,
            RELAY_URL="http://testserver",
        )
        env.start()
        self.addCleanup(env.stop)
        file = patch.object(worker, "FILE", Path(tmp.name) / "history.json")
        file.start()
        self.addCleanup(file.stop)
        relay.initialize()
        self.client = TestClient(relay.app)
        self.client.headers["authorization"] = "Bearer " + "a" * 48

    def send(self, i, text, user=7):
        relay.ingest(
            {
                "update_id": i,
                "message": {
                    "from": {"id": user},
                    "chat": {"id": user, "type": "private"},
                    "text": text,
                },
            },
            7,
        )

    def test_whitespace_cannot_turn_prose_into_a_command(self):
        text = " /lorry reset"
        self.send(1, text)
        self.send(2, "/clear ")
        with relay.closing(relay.db()) as con:
            rows = con.execute("SELECT prompt, reply FROM jobs ORDER BY id").fetchall()
        self.assertEqual(rows[0], (text, None))
        self.assertIn("malformed", rows[1][1])
        with (patch.object(worker, "personal_model", return_value='{"source":"clarify"}') as model,
              patch.object(worker.personal, "reset_books", side_effect=AssertionError),
              patch.object(worker, "relay", return_value={"accepted": True})):
            worker.process(dict(id=1, lease="test", prompt=rows[0][0]))
            self.assertEqual(model.call_args.args[1]["request"], text)

    def test_help_topics_are_local(self):
        prompts = ["/help", "/start", "/help austin", "/help flo", "/accountant",
                   "/help lorry", "/secretary", "/help jane", "/help unknown", "/queue"]
        for i, prompt in enumerate(prompts, 1):
            self.send(i, prompt)
        with relay.closing(relay.db()) as con:
            replies = [r[0] for r in con.execute("SELECT reply FROM jobs ORDER BY id")]
            self.assertFalse(con.execute("SELECT * FROM statement_wait").fetchall())
        self.assertEqual(replies[0], replies[1])
        self.assertNotIn("/queue", replies[0])
        self.assertIn("/jobs count", replies[2])
        self.assertIn("auto from", replies[3])
        self.assertEqual(replies[4], replies[5])
        self.assertEqual(replies[6], replies[7])
        self.assertIn("Unknown help topic", replies[8])
        self.assertIn("0 pending", replies[9])
        self.assertTrue(all(0 < len(reply) < 4096 for reply in replies))

    def test_grouped_commands(self):
        commands = {"/jobs 123_4": "/job 123_4", "/jobs count": "/n_jobs",
                    "/jobs history": "/history", "/jobs failed": "/failed",
                    "/monitor stop all": "/unmonitor all", "/monitor list": "/monitors",
                    "/project": "/projects", "/mode fast": "/fast", "/mode think": "/think",
                    "/transfer review": "/transfers", "/jobs": "/jobs", "/n_jobs": "/n_jobs"}
        for i, prompt in enumerate(commands, 1):
            self.send(i, prompt)
        with relay.closing(relay.db()) as con:
            self.assertEqual([r[0] for r in con.execute("SELECT prompt FROM jobs ORDER BY id")],
                             list(commands.values()))
        for prompt in ("/jobs count extra", "/monitor stop all extra", "/project list"):
            self.assertEqual(relay.direct_command(prompt), prompt)

    def test_chat(self):
        self.send(1, "hello")
        self.send(1, "duplicate")
        relay.initialize()
        job = self.client.post("/poll").json()
        self.assertEqual(job["prompt"], "hello")
        self.assertEqual(self.client.post("/poll").json(), {})

        def fake_relay(path, data):
            return self.client.post(path, json=data).json()

        stream = io.BytesIO(
            b'{"message":{"thinking":"hidden"}}\n{"message":{"content":"h"}}\n{"message":{"content":"i"},"done":true}\n'
        )
        with (
            patch.object(worker, "relay", fake_relay),
            patch.object(worker, "personal_model", return_value='{"source":"conversation_only"}'),
            patch.object(worker.opener, "open", return_value=stream) as mock,
        ):
            worker.process(job)
        payload = json.loads(mock.call_args.args[0].data)
        self.assertFalse(payload["think"])
        self.assertEqual(payload["messages"][-1]["content"], "hello")
        self.assertEqual(worker.load()["pairs"], [["hello", "hi"]])
        with relay.closing(relay.db()) as con:
            self.assertEqual(
                con.execute("SELECT reply FROM jobs").fetchall(), [("Luv · hi",)]
            )

    def test_auth_cancel(self):
        self.send(1, "other", 8)
        self.assertEqual(self.client.post("/poll").json(), {})
        self.send(2, "query")
        self.assertEqual(
            self.client.post(
                "/poll", headers={"Authorization": "Bearer bad"}
            ).status_code,
            401,
        )
        job = self.client.post("/poll").json()
        self.send(3, "/cancel")
        self.assertFalse(
            self.client.post("/result", json=dict(job, reply="late")).json()["accepted"]
        )

    def test_disconnect(self):
        self.send(1, "retry")
        job = self.client.post("/poll").json()
        with relay.closing(relay.db()) as con:
            con.execute("UPDATE jobs SET until_ts=0")
        retry = self.client.post("/poll").json()
        self.assertNotEqual(job["lease"], retry["lease"])
        self.assertFalse(
            self.client.post("/result", json=dict(job, reply="late")).json()["accepted"]
        )

    def test_telegram_loop(self):
        import asyncio

        import httpx

        original = httpx.AsyncClient
        sent = []

        async def telegram(request):
            import json

            body = json.loads(request.content)
            if request.url.path.endswith("/sendMessage"):
                sent.append(body)
                return httpx.Response(200, json={"result": {"message_id": 5}})
            await asyncio.sleep(0.01)
            return httpx.Response(
                200,
                json={
                    "result": [
                        {
                            "update_id": 10,
                            "message": {
                                "chat": {"type": "private", "id": 7},
                                "from": {"id": 7},
                                "text": "/status",
                            },
                        }
                    ]
                },
            )

        def fake(**kwargs):
            return original(transport=httpx.MockTransport(telegram), **kwargs)

        with (
            patch.dict(os.environ, OWNER_ID="7", BOT_TOKEN="fake"),
            patch.object(httpx, "AsyncClient", fake),
        ):

            async def run():
                task = asyncio.create_task(relay.telegram())
                for _ in range(100):
                    if sent:
                        break
                    await asyncio.sleep(0.01)
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)

            asyncio.run(run())
        self.assertEqual(sent[0]["chat_id"], 7)
        self.assertIn("offline", sent[0]["text"])

    def test_lorry_delivered_question_survives_restart(self):
        import personal
        from test_personal import workbook
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(personal, "DB", root / "books.db"))
        self.enterContext(patch.object(personal, "refresh_ledger", return_value=""))
        raw = workbook([["Date", "Description", "Amount"],
                        ["2026-01-02", "Example", -30], ["2026-02-02", "Example", -30]])
        with relay.closing(personal.database()) as con:
            personal.import_statement(con, raw, "RUB", "bank")

        def run(prompt, uid):
            self.send(uid, prompt)
            job = self.client.post("/poll").json()
            with patch.object(worker, "relay", lambda path, payload: self.client.post(path, json=payload).json()):
                worker.process(job)
            with relay.closing(relay.db()) as con:
                row = con.execute("SELECT id,reply,preview,mid FROM jobs").fetchone()
            asyncio.run(relay.publish(AsyncMock(return_value={"message_id": uid}), 7, *row))
            return row[1]

        self.assertIn("Reply /classify 2", run("/vendors", 1))
        relay.initialize()
        with patch.object(worker, "personal_model", return_value='{"source":"clarify"}') as model:
            self.assertIn("Which records", run("That's what I pay my landlord", 2))
            self.assertEqual(model.call_args.args[1]["request"], "That's what I pay my landlord")
            self.assertEqual(model.call_args.args[1]["pending"], "2")
        with relay.closing(personal.database()) as con:
            self.assertFalse(con.execute("SELECT * FROM merchant_rules").fetchall())
        self.assertIn("Updated 2 charges", run("/classify 2 transfer", 3))
        with relay.closing(personal.database()) as con:
            self.assertEqual(con.execute("SELECT count(*) FROM entries WHERE category='transfer'").fetchone()[0], 2)
        self.send(4, "groceries")
        self.assertEqual(self.client.post("/poll").json()["prompt"], "groceries")

    def test_late_charge_prompt(self):
        self.send(1, "/vendors")
        self.send(2, "/classify")
        for uid, entry in [(2, 4655), (1, 4481)]:
            with relay.closing(relay.db()) as con, con:
                con.execute("UPDATE jobs SET charge_id=? WHERE id=?", (entry, uid))
            asyncio.run(relay.publish(AsyncMock(return_value={"message_id": uid}), 7,
                                      uid, "Question", None, None))
        self.send(3, "That’s housing")
        job = self.client.post("/poll").json()
        self.assertEqual(job["prompt"], "That’s housing")
        self.assertEqual(job["pending"], "4655")

    def test_interleaved_questions(self):
        import personal
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(personal, "DB", root / "db"))
        with relay.closing(personal.database()) as con, con:
            con.execute("INSERT INTO tasks(id,title,state) VALUES(8,'Call','suggested')")

        def run(uid, prompt):
            self.send(uid, prompt)
            job = self.client.post("/poll").json()
            with patch.object(worker, "relay", lambda path, payload: self.client.post(path, json=payload).json()):
                worker.process(job)
            with relay.closing(relay.db()) as con:
                row = con.execute("SELECT id,reply,preview,mid FROM jobs").fetchone()
            asyncio.run(relay.publish(AsyncMock(return_value={"message_id": uid}), 7, *row))
            return row[1]

        self.assertIn("Which project", run(1, "/build"))
        self.assertIn("Which task", run(2, "/schedule"))
        relay.initialize()
        self.assertIn("future local time", run(3, "/schedule 8 preview"))
        with patch.object(worker, "AUTH", "key"), patch.object(worker.production, "handle",
                return_value=("Approve?", "a"*32)) as handle:
            self.assertIn("Approve?", run(4, "/build ncx-flo"))
            self.assertEqual(handle.call_args.args[0], "/build ncx-flo")
        with patch.object(worker.secretary, "api") as api:
            self.assertIn("/schedule 8 2099-01-02 11:30", run(5, "/schedule 8 preview 2099-01-02 11:30"))
            api.assert_not_called()
        self.assertIn("Which stage", run(6, "/flo demo run42"))
        self.send(7, "/cancel")
        self.send(8, "auto")
        self.assertEqual(self.client.post("/poll").json()["prompt"], "auto")

    def test_memory_keeps_next_reply(self):
        with relay.closing(relay.db()) as con:
            con.execute("INSERT INTO questions VALUES(7,'Jane','/schedule 8',42,?,1)",
                        (int(relay.time.time()) + 1800,))
        self.send(1, "/memory")
        job = self.client.post("/poll").json()
        self.client.post("/result", json=dict(job, reply="History"))
        with relay.closing(relay.db()) as con:
            self.assertIn("Jane · /schedule 8", con.execute("SELECT reply FROM jobs").fetchone()[0])
        self.send(2, "tomorrow at 14:00")
        job = self.client.post("/poll").json()
        self.assertEqual(job["prompt"], "tomorrow at 14:00")
        self.assertEqual(job["pending"], "/schedule 8")

    def test_specialist_memory_is_literal_and_preserves_pending_question(self):
        with relay.closing(relay.db()) as con, con:
            con.execute("INSERT INTO questions VALUES(7,'Jane','/schedule 8',42,?,1)",
                        (int(relay.time.time()) + 1800,))
        self.send(1, "/memory Jane on", user=8)
        self.assertEqual(self.client.post("/poll").json(), {})
        self.send(2, "/memory Jane prefer Use UTC")
        job = self.client.post("/poll").json()
        self.assertEqual(job["prompt"], "/memory Jane prefer Use UTC")
        self.assertFalse(job.get("chat_hint"))
        self.client.post("/result", json=dict(job, reply="ok"))
        self.send(3, "tomorrow at 14:00")
        job = self.client.post("/poll").json()
        self.assertEqual(job["prompt"], "tomorrow at 14:00")
        self.assertEqual(job["pending"], "/schedule 8")

    def test_scoped_chat_history(self):
        data = {"pairs": [["private", "general"]], "think": False}
        with patch.object(worker, "generate", return_value=("Which date?", {"calls": []})) as generate:
            worker.answer({"voice": "Jane", "prompt": "plan my week"}, data)
            worker.save(data)
            worker.answer({"voice": "Austin", "prompt": "hello"}, worker.load())
            self.assertEqual(len(generate.call_args.args[0]["messages"]), 2)
            worker.answer({"voice": "Jane", "prompt": "Friday"}, worker.load())
            self.assertEqual([m["content"] for m in generate.call_args.args[0]["messages"][1:]],
                             ["plan my week", "Which date?", "Friday"])
        worker.command("/clear", data)
        self.assertFalse(data["chats"])

    def test_plain_replies_never_generate_classification_commands(self):
        with relay.closing(relay.db()) as con, con:
            con.execute("INSERT INTO questions VALUES(7,'Lorry','2601',1,?,1)", (int(relay.time.time())+900,))
        for uid, text in enumerate((r"\classify", "public transport", "transfer", "yes", "maybe groceries"), 1):
            self.send(uid, text)
            job = self.client.post("/poll").json()
            self.assertEqual(job["prompt"], text)
            self.client.post("/result", json=dict(job, reply="ok"))

    def test_preview_edit(self):
        self.send(1, "hi")
        job = self.client.post("/poll").json()
        call = AsyncMock(return_value={"message_id": 43})
        status = dict(job, reply="Luv is reviewing your request.", activity=True)
        self.assertTrue(self.client.post("/progress", json=status).json()["accepted"])
        for path, txt in [("/progress", "partial"), ("/result", "full")]:
            self.assertTrue(
                self.client.post(path, json=dict(job, reply=txt)).json()["accepted"]
            )
            self.assertFalse(self.client.post("/progress", json=status).json()["accepted"])
            with relay.closing(relay.db()) as con:
                row = con.execute("SELECT id,reply,preview,mid FROM jobs").fetchone()
            asyncio.run(relay.publish(call, 7, *row))
        self.assertEqual(call.await_args_list[0].args, ("sendMessage",))
        self.assertEqual(call.await_args_list[0].kwargs["text"], "partial ▍")
        self.assertEqual(call.await_args.args, ("editMessageText",))
        self.assertEqual(call.await_args.kwargs["message_id"], 43)
        self.assertEqual(call.await_args.kwargs["text"], "full")

    def test_commands(self):
        for i, cmd in enumerate(["/think", "/fast", "/stats", "/memory", "/clear"], 1):
            self.send(i, cmd)
            job = self.client.post("/poll").json()
            self.assertEqual(job["prompt"], cmd)
            data = worker.load()
            data["pairs"] = [["x", "y"]]
            self.assertTrue(worker.answer(job, data))
            worker.save(data)
            self.client.post("/result", json=dict(job, reply="ok"))
            self.assertEqual(worker.load()["think"], i == 1)
        self.assertEqual(worker.load()["pairs"], [])

    def test_context(self):
        self.assertEqual(
            len(worker.messages("new", [["x" * 5000, "a"], ["old", "b"]])), 4
        )
        self.assertIsNone(worker.messages("x" * 5000, []))

    def test_migration(self):
        with relay.closing(relay.db()) as con:
            con.execute("ALTER TABLE jobs DROP COLUMN mid")
            con.execute("ALTER TABLE jobs DROP COLUMN preview")
        self.send(3, "stored")
        relay.initialize()
        self.assertEqual(self.client.post("/poll").json()["prompt"], "stored")

    def test_cancel_memory(self):
        with patch.object(worker, "relay", return_value={"accepted": False}):
            worker.process({"id": 1, "lease": "x", "prompt": "/think"})
        self.assertFalse(worker.FILE.exists())

    def test_nonstream_stats(self):
        event = {
            "message": {"content": "yes"},
            "done": True,
            "eval_count": 20,
            "eval_duration": 2000000000,
        }
        data = worker.load()
        with (
            patch.object(worker, "STREAM", False),
            patch.object(
                worker.opener,
                "open",
                return_value=io.BytesIO(json.dumps(event).encode()),
            ),
        ):
            self.assertEqual(worker.answer({"prompt": "test"}, data), "yes")
        self.assertIn("10.00 tok/s", worker.command("/stats", data))

    def test_model_offline(self):
        with patch.object(worker.opener, "open", side_effect=OSError("private")):
            reply = worker.command("/model", worker.load())
        self.assertIn("unreachable", reply)
        self.assertNotIn("private", reply)

    def test_native_roundtrip(self):
        calls = [
            {"function": {"name": name, "arguments": {}}}
            for name in ("get_current_time", "get_disk_usage")
        ]
        first = io.BytesIO(
            (
                json.dumps({"message": {"tool_calls": calls}})
                + '\n{"done":true,"eval_count":3}\n'
            ).encode()
        )
        second = io.BytesIO(
            b'{"done":true,"message":{"content":"answer"},"eval_count":4}\n'
        )
        data = worker.load()
        with patch.object(worker.opener, "open", side_effect=[first, second]) as client:
            self.assertEqual(worker.answer({"prompt": "time and disk"}, data), "answer")
        before, after = [json.loads(c.args[0].data) for c in client.call_args_list]
        self.assertEqual(len(before["tools"]), 5)
        self.assertNotIn("tools", after)
        self.assertEqual(after["messages"][-3]["tool_calls"], calls)
        self.assertIn("GiB", after["messages"][-1]["content"])
        self.assertIn("7 tokens", data["stats"])
        self.assertEqual(data["pairs"], [["time and disk", "answer"]])

    def test_invalid_batch(self):
        valid = {"function": {"name": "get_current_time", "arguments": {}}}
        for bad in [
            valid,
            None,
            {"function": {"name": "shell", "arguments": {}}},
            {"function": {"name": "get_disk_usage", "arguments": {"path": "/"}}},
        ]:
            with (
                patch.object(
                    worker, "generate", return_value=("", {"calls": [valid, bad]})
                ),
                patch.object(worker, "read_tool") as read,
            ):
                self.assertIn(
                    "No tools ran", worker.answer({"prompt": "test"}, worker.load())
                )
                read.assert_not_called()

    def test_shortcuts(self):
        for i, cmd in enumerate(worker.SHORTCUTS, 1):
            self.send(i, cmd)
            job = self.client.post("/poll").json()
            self.assertEqual(job["prompt"], cmd)
            with (
                patch.object(worker, "generate") as generate,
                patch.object(
                    worker.opener, "open", return_value=io.BytesIO(b'{"models":[]}')
                ),
            ):
                reply = worker.answer(job, worker.load())
                self.assertTrue(reply)
                generate.assert_not_called()
            self.client.post("/result", json=dict(job, reply=reply))

    def test_one_batch_only(self):
        event = {"calls": [{"function": {"name": "get_current_time", "arguments": {}}}]}
        with (
            patch.object(
                worker, "generate", side_effect=[("", event), ("", event.copy())]
            ),
            patch.object(worker, "read_tool", return_value="time") as read,
        ):
            self.assertEqual(worker.answer({"prompt": "test"}, worker.load()), "time")
            read.assert_called_once()

    def test_no_native(self):
        with (
            patch.object(worker, "NATIVE", False),
            patch.object(
                worker, "generate", return_value=("ok", {"calls": []})
            ) as generate,
        ):
            self.assertEqual(worker.answer({"prompt": "test"}, worker.load()), "ok")
            self.assertNotIn("tools", generate.call_args.args[0])

    def test_cluster_routes(self):
        for i, cmd in enumerate(
            (
                "/cluster",
                "/jobs",
                "/n_jobs",
                "/job 12_3",
                "/failed",
                "/history",
                "/quota",
                "/nodes",
            ),
            1,
        ):
            self.send(i, cmd)
            job = self.client.post("/poll").json()
            self.assertEqual(job["prompt"], cmd)
            with (
                patch.object(worker, "HOST", ""),
                patch.object(worker.subprocess, "run") as run,
            ):
                self.assertIn("disabled", worker.answer(job, worker.load()))
                run.assert_not_called()
            self.client.post("/result", json=dict(job, reply="ok"))

    @patch.object(worker, "HOST", "hpc")
    def test_bad_job(self):
        with patch.object(worker.subprocess, "run") as run:
            for i, job in enumerate(["12;id", "1 2", "-1", "1_2_3", "12\n"], 1):
                self.assertIn("Use /job", worker.cluster_read("job", job))
                self.assertFalse(
                    worker.validate_calls(
                        [
                            {
                                "function": {
                                    "name": "slurm_job",
                                    "arguments": {"job_id": job},
                                }
                            }
                        ]
                    )
                )
            self.send(10, "/job 12;id")
            self.assertEqual(self.client.post("/poll").json(), {})
            run.assert_not_called()

    @patch.object(worker, "HOST", "hpc")
    def test_key_query(self):
        with patch.object(worker.subprocess, "run") as run:
            run.return_value.returncode = 0
            run.return_value.stdout = "12_3|RUNNING|00:15|0:0"
            reply = worker.answer({"prompt": "/job 12_3"}, worker.load())
            self.assertIn("RUNNING", reply)
            argv = run.call_args.args[0]
            self.assertIn("-oPreferredAuthentications=publickey", argv)
            self.assertIn("-oStrictHostKeyChecking=yes", argv)
            self.assertIn("-j 12_3", argv[-1])
            self.assertEqual(argv[-2], "hpc")

    @patch.object(worker, "HOST", "hpc")
    @patch.object(worker, "AUTH", "password")
    def test_password_offline(self):
        with patch.object(worker.subprocess, "run") as run:
            run.return_value.returncode = 255
            run.return_value.stderr = "private"
            reply = worker.cluster_read("jobs")
            argv = run.call_args.args[0]
            self.assertIn("-oProxyCommand=false", argv)
            self.assertIn("-oBatchMode=yes", argv)
            self.assertIn("renew", reply)
            self.assertNotIn("private", reply)

    @patch.object(worker, "HOST", "hpc")
    def test_native_job(self):
        first = {
            "calls": [
                {"function": {"name": "slurm_job", "arguments": {"job_id": "42"}}}
            ]
        }
        with (
            patch.object(
                worker, "generate", side_effect=[("", first), ("done", {"calls": []})]
            ) as gen,
            patch.object(worker, "cluster_read", return_value="COMPLETED") as read,
        ):
            self.assertEqual(worker.answer({"prompt": "job 42"}, worker.load()), "done")
            read.assert_called_once_with("job", job_id="42")
            self.assertEqual(
                gen.call_args.args[0]["messages"][-1]["content"], "COMPLETED"
            )

    @patch.object(worker, "HOST", "hpc")
    def test_service_ssh_config_error(self):
        with patch.object(worker.subprocess, "run") as run:
            run.return_value.returncode = 255
            run.return_value.stderr = "Bad owner or permissions on /etc/ssh/ssh_config.d/private-name.conf"
            reply = worker.cluster_read("cluster")
            self.assertIn("PrivateTmp", reply)
            self.assertNotIn("private-name", reply)

    @patch.object(worker, "HOST", "hpc")
    def test_timeout_and_limit(self):
        with patch.object(worker.subprocess, "run") as run:
            run.return_value.returncode = 0
            run.return_value.stdout = "job\n" * 40
            self.assertIn("truncated", worker.cluster_read("history"))
            run.side_effect = worker.subprocess.TimeoutExpired("ssh", 22)
            self.assertIn("timed out", worker.cluster_read("jobs"))

    @patch.object(worker, "HOST", "hpc")
    def test_live_array(self):
        with patch.object(worker.subprocess, "run") as run:
            run.return_value.returncode = 0
            run.return_value.stdout = "5156057_268|RUNNING|22:25:06|nica|None"
            result = worker.cluster_read("job", "5156057_268")
            self.assertIn("Partition", result)
            self.assertIn("nica", result)
            self.assertIn("squeue", run.call_args.args[0][-1])
            run.assert_called_once()

    @patch.object(worker, "HOST", "hpc")
    def test_finished_array(self):
        with patch.object(worker.subprocess, "run") as run:
            run.side_effect = [
                worker.subprocess.CompletedProcess([], 1, ""),
                worker.subprocess.CompletedProcess(
                    [], 0, "5156057_268|COMPLETED|23:10:00|0:0"
                ),
            ]
            result = worker.cluster_read("job", "5156057_268")
            self.assertIn("COMPLETED", result)
            query = run.call_args.args[0][-1]
            self.assertIn("sacct", query)
            self.assertIn("-j 5156057 ", query)
            self.assertIn("5156057_268", query)

    @patch.object(worker, "HOST", "hpc")
    def test_empty_accounting(self):
        with patch.object(worker.subprocess, "run") as run:
            run.return_value.returncode = 0
            run.return_value.stdout = ""
            for key in ("history", "failed"):
                self.assertIn("24 hours", worker.cluster_read(key))
            self.assertIn("unknown", worker.cluster_read("quota"))

    def test_approval_buttons(self):
        token = "e" * 32
        self.send(1, "/submit bmn run.sh run42")
        job = self.client.post("/poll").json()
        self.client.post("/result", json=dict(job, reply="Preview", approval=token))
        call = AsyncMock(return_value={"message_id": 55})
        asyncio.run(relay.publish(call, 7, 1, "Preview", None, None))
        buttons = call.await_args.kwargs["reply_markup"]["inline_keyboard"][0]
        decision = buttons[0]["callback_data"]
        self.assertEqual(decision, "/approve " + token)
        self.send(2, decision)
        for uid, user in [(3, 8), (4, 7)]:
            relay.ingest(
                {
                    "update_id": uid,
                    "callback_query": {
                        "data": decision,
                        "from": {"id": user},
                        "message": {"chat": {"type": "private", "id": 7}},
                    },
                },
                7,
            )
            result = self.client.post("/poll").json()
            self.assertEqual(result.get("prompt"), decision if user == 7 else None)

    def test_registration_routes(self):
        for i, prompt in enumerate(
            [
                "/addproject demo /tmp/demo",
                "/project demo",
                "/scripts demo",
                "/removeproject demo",
            ],
            1,
        ):
            self.send(i, prompt)
            job = self.client.post("/poll").json()
            self.assertEqual(job["prompt"], prompt)
            self.client.post("/result", json=dict(job, reply="ok"))

    @patch.object(worker, "HOST", "ncx")
    def test_running_count(self):
        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.object(
                worker, "ssh_args", return_value=["bash", "-c", 'bash -c "$1"']
            ),
            patch.dict(os.environ, PATH=tmp + ":" + os.environ["PATH"]),
        ):
            stub = Path(tmp) / "squeue"
            for body, expected in [
                ("printf 'RUNNING\\n%.0s' {1..289}; echo PENDING", "ncx: 289 "),
                ("exit 0", "ncx: 0 "),
                ("exit 1", "squeue failed"),
            ]:
                stub.write_text(
                    '#!/bin/bash\n[[ "$*" == "-h -r -u $(id -un) -t RUNNING -o %T" ]] || exit 2\n'
                    + body
                )
                stub.chmod(0o700)
                self.assertIn(expected, worker.answer({"prompt": "/n_jobs"}, {}))

    def test_build_log_document(self):
        self.send(1, "/buildlog bmn ornith-build.S982yGBD")
        self.assertEqual(self.client.post("/poll").json()["prompt"], "/buildlog bmn ornith-build.S982yGBD")
        base = "/document/" + "b"*32 + "/"
        filename = "ornith-build.S982yGBD.log"
        data = b"build error\n"
        for bad in (b"", b"\xff", b"data\x00", b"x" * (4 * 1024 * 1024 + 1)):
            self.assertIn(self.client.post(base + filename, content=bad).status_code, (400, 413))
        self.assertEqual(self.client.post(base + "other.log", content=data).status_code, 400)
        with patch.dict(os.environ, OWNER_ID="7", BOT_TOKEN="dummy"), patch(
            "relay.httpx.AsyncClient.post", new_callable=AsyncMock
        ) as send:
            send.return_value = relay.httpx.Response(200, json={"ok": True})
            for _ in range(2):
                self.assertTrue(self.client.post(base + filename, content=data).json()["accepted"])
            send.assert_awaited_once()
            self.assertEqual(send.call_args.kwargs["data"]["chat_id"], "7")
            self.assertEqual(send.call_args.kwargs["files"]["document"], (filename, data, "text/plain"))
            self.assertIn("Luv", send.call_args.kwargs["data"]["caption"])
            path = "/document/" + "a"*32 + "/ornith-submit.Abcde123.log"
            self.assertTrue(self.client.post(path, content=b"sbatch: error\n").json()["accepted"])
            self.assertIn("Slurm", send.call_args.kwargs["data"]["caption"])

    def test_log_upload_error_does_not_block_notice(self):
        with (patch.object(worker.production, "report_tick", autospec=True, side_effect=OSError),
              patch.object(worker.production, "chain_notify") as notify,
              patch.object(worker.time, "sleep", side_effect=StopIteration),
              self.assertRaises(StopIteration)):
            worker.deliver_reports()
        notify.assert_called_once_with(worker.cluster_notice)

    def test_lorry_export_delivery(self):
        import personal
        from test_personal import workbook
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(personal, "DB", root / "personal.db"))
        self.enterContext(patch.dict(os.environ, OWNER_ID="7", BOT_TOKEN="dummy"))
        send = self.enterContext(patch("relay.httpx.AsyncClient.post", new_callable=AsyncMock))
        send.return_value = relay.httpx.Response(200, json={"ok": True})
        with relay.closing(personal.database()) as con:
            personal.import_statement(con, workbook([["Date", "Description", "Amount"],
                                      ["2026-12-02", "Coffee", -3.25]]), "RUB", "bank")
        personal.backup_database()
        replies = []

        def forward(path, body):
            if isinstance(body, bytes):
                wrong = path.replace("lorry.xlsx", "lorry-2026-12.csv") if "xlsx" in path else path.replace("12.csv", "11.csv")
                self.assertIn(self.client.post(wrong, content=body).status_code, (400, 403))
                for _ in range(2):
                    result = self.client.post(path, content=body)
                    result.raise_for_status()
                return result.json()
            replies.append(body["reply"])
            return self.client.post(path, json=body).json()

        self.enterContext(patch.object(worker, "relay", forward))
        for uid, command, name in [(1, "/ledger", "lorry.xlsx"), (2, "/export 2026-12", "lorry-2026-12.csv")]:
            self.send(uid, command)
            worker.process(self.client.post("/poll").json())
            self.assertIn("Sent to this chat", replies[-1])
            self.assertEqual(send.await_count, uid)
            self.assertEqual(send.call_args.kwargs["data"]["chat_id"], "7")
            filename, content, mime = send.call_args.kwargs["files"]["document"]
            self.assertEqual((filename, content), (name, (root / name).read_bytes()))
            self.assertEqual(mime, personal.XLSX_MIME if uid == 1 else "text/csv")
        self.send(3, "/ledger")
        with patch.object(personal, "write_ledger", side_effect=OSError):
            worker.process(self.client.post("/poll").json())
        self.assertIn("failed", replies[-1])
        self.send(4, "/export 2026-12")
        with patch.object(personal, "EXPORT_LIMIT", 1):
            worker.process(self.client.post("/poll").json())
        self.assertIn("exceeds", replies[-1])
        self.assertEqual(send.await_count, 2)
        self.send(5, "/ledger")
        with patch.object(worker, "relay", side_effect=lambda path, body:
                          {"accepted": False} if isinstance(body, bytes) else forward(path, body)):
            worker.process(self.client.post("/poll").json())
        self.assertIn("delivery unconfirmed", replies[-1])

    def test_report_document(self):
        route = "/document/" + "a"*32 + "/report.pdf"
        data = b"%PDF-1.4 fake %%EOF"
        self.assertEqual(self.client.post(route, content=data, headers={"authorization":"bad"}).status_code, 401)
        self.assertEqual(self.client.post(route, content=b"bad").status_code, 400)
        with patch.dict(os.environ, OWNER_ID="7", BOT_TOKEN="dummy"), patch(
            "relay.httpx.AsyncClient.post", new_callable=AsyncMock
        ) as send:
            send.return_value = relay.httpx.Response(200, json={"ok": True})
            for _ in range(2):
                self.assertTrue(self.client.post(route, content=data).json()["accepted"])
            send.assert_awaited_once()
            self.assertEqual(send.call_args.kwargs["data"]["chat_id"], "7")
            self.assertEqual(send.call_args.kwargs["files"]["document"][1], data)

    @patch.object(worker, "HOST", "ncx")
    def test_monitor_delivery(self):
        self.send(1, "/monitor")
        job = self.client.post("/poll").json()
        ssh = ["ssh", "ncx"]
        running = {f"12_{i}": "RUNNING" for i in range(289)}
        running["99"] = "PENDING"

        def send(path, body):
            return self.client.post(path, json=body).json()

        with (
            patch.object(monitor, "DB", worker.FILE.with_suffix(".db")),
            patch.object(
                monitor,
                "snapshot",
                side_effect=[
                    running,
                    {"99": "PENDING"},
                    {},
                    OSError(),
                    {"45": "RUNNING"},
                ],
            ),
        ):
            self.assertIn("290", worker.answer(job, {}))
            for _ in range(3):
                monitor.tick(ssh, send)
            self.assertIn("ncx", monitor.command("/monitors", ssh))
            monitor.tick(ssh, send)
            self.assertEqual(monitor.command("/monitors", ssh), "No active monitors.")
            with relay.closing(relay.db()) as con:
                text = con.execute("SELECT reply FROM jobs WHERE id<0").fetchone()[0]
                self.assertIn("290", text)
                self.assertIn("unverified", text)

    def test_monitor_target(self):
        ssh = ["ssh", "ncx"]
        with (
            patch.object(monitor, "DB", worker.FILE.with_suffix(".db")),
            patch.object(
                monitor,
                "snapshot",
                return_value={
                    "123_4": "RUNNING",
                    "123_5": "PENDING",
                    "1234": "RUNNING",
                },
            ),
        ):
            self.assertIn("Monitoring 2", monitor.command("/monitor 123", ssh))
            self.assertIn("Monitoring 1", monitor.command("/monitor 123_4", ssh))
            self.assertIn("Already", monitor.command("/monitor 123", ssh))
            self.assertIn("No matching", monitor.command("/monitor 1", ssh))
            self.assertIn("Stopped 1", monitor.command("/unmonitor 123", ssh))
            self.assertIn("Stopped 1", monitor.command("/unmonitor all", ssh))

    def test_notify_retry(self):
        body = {"token": "b" * 32, "text": "done"}
        self.assertEqual(
            self.client.post(
                "/notify", json=body, headers={"Authorization": "bad"}
            ).status_code,
            401,
        )
        for _ in range(2):
            self.assertTrue(self.client.post("/notify", json=body).json()["accepted"])
        with relay.closing(relay.db()) as con:
            self.assertEqual(con.execute("SELECT count(*) FROM jobs").fetchone()[0], 1)
        self.assertEqual(self.client.get("/health").status_code, 200)

    def test_queue_frame(self):
        with patch.object(monitor.subprocess, "run") as run:
            run.return_value.stdout = "ORNITH_QUEUE\n"
            with self.assertRaises(ValueError):
                monitor.snapshot(["ssh", "ncx"])
            run.return_value.stdout = (
                "banner\nORNITH_QUEUE\n123_4|RUNNING\nORNITH_END\n"
            )
            self.assertEqual(monitor.snapshot(["ssh", "ncx"]), {"123_4": "RUNNING"})
