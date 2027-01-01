import unittest
import json
import tempfile
from pathlib import Path
from unittest.mock import patch

import worker
import production
from test_delegation import lookup, ruling


def decision(tool, summary=""):
    return json.dumps(dict(tool=tool, summary=summary))


class IsolatedWorker(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(worker, "FILE", root / "history.json"))
        self.enterContext(patch.object(worker.personal, "DB", root / "personal.db"))
        self.enterContext(patch.object(production, "DB", root / "cluster.db"))


class Voices(IsolatedWorker):
    def test_direct_requests(self):
        cases = {
            "So, lorry, tell me what are my spendings?": ("Lorry", "tell me what are my spendings?"),
            "/budget": ("Lorry", "budget"),
            "/budget 2026-12 RUB 500": ("Lorry", "/budget 2026-12 RUB 500"),
            "/jane check the emails please": ("Jane", "/mail"),
            "Jane, could you check my inbox?": ("Jane", "/mail"),
            "/jobs": ("Austin", "/jobs"),
            "Austin, show my jobs": ("Austin", "/jobs"),
            "/jane What's on my calendar?": ("Jane", "/agenda"),
            "Jane, show my tasks": ("Jane", "/tasks"),
            "Lorry, show my spending for 2026-12 USD": ("Lorry", "/month 2026-12 USD"),
            "/entries 2026-12 EUR": ("Lorry", "/entries 2026-12 EUR"),
            "hello": (None, "hello"),
        }
        for prompt, expected in cases.items():
            self.assertEqual(worker.route_voice(prompt), expected)
        self.assertEqual(worker.route_voice("Austin, /approve something"), ("Austin", ""))

    def test_approval(self):
        prompt = "Austin, update the ncx-flo project from git"
        with (patch.object(worker, "AUTH", "key"),
              patch.object(worker, "relay", return_value={"accepted":True}) as relay,
              patch.object(production,"handle",return_value=("HEAD abc123\nApprove?", "token")) as handle):
            worker.process({"id":1, "lease":"x", "prompt":prompt})
            self.assertEqual(production.normalize(handle.call_args.args[0]), "/pull ncx-flo")
            result = relay.call_args.args[1]
            self.assertEqual(result["reply"], "Austin · HEAD abc123\nApprove?")
            self.assertEqual(result["approval"], "token")
        self.assertEqual(worker.signed("Austin", "x"*4000), "x"*4000)

    def test_named_chat(self):
        for name in worker.VOICES:
            data = {"pairs":[["private","history"]], "think":False}
            with (patch.object(worker,"load",return_value=data),
                  patch.object(worker,"save"), patch.object(worker,"generate",
                      return_value=("Hi", {"calls":[]})) as gen,
                  patch.object(worker,"relay",return_value={"accepted":True}) as relay):
                worker.process({"id":1,"lease":"x","prompt":name + ", hello"})
                payload = gen.call_args.args[0]
                self.assertIn(name, payload["messages"][0]["content"])
                self.assertEqual(len(payload["messages"]), 2)
                self.assertEqual(data["pairs"], [["private","history"]])
                if name != "Austin":
                    self.assertNotIn("tools",payload)
                self.assertEqual(relay.call_args.args[1]["reply"], name + " · Hi")

    def test_plain_english(self):
        cases = {
            "Hey Austin, what’s new?": ("Austin", "/jobs"),
            "Austin how many jobs are running?": ("Austin", "/n_jobs"),
            "Ask Austin to check job #123_2": ("Austin", "/job 123_2"),
            "Who is Austin?": (None, "Who is Austin?"),
            "Show my jobs, Austin!": ("Austin", "/jobs"),
            "Good morning Jane! Could you show my calendar tomorrow?": ("Jane", "/agenda tomorrow"),
            "Can you ask Jane to check my emails please?": ("Jane", "/mail"),
            "Jane, don't check my inbox": ("Jane", "don't check my inbox"),
            "Hello Lorry! Please list my accounts": ("Lorry", "/accounts"),
            "How much did I spend in 2026-12 RUB?": ("Lorry", "/month 2026-12 RUB"),
            "What's my budget?": ("Lorry", "What's my budget?"),
            "What's on my agenda today?": ("Jane", "/agenda today"),
            "Could you show my tasks?": ("Jane", "/tasks"),
            "Show my jobs": ("Austin", "/jobs"),
            "Ask Austin to /approve abc": ("Austin", ""),
            "Hey Jane, show my jobs": ("Jane", "show my jobs"),
            "Hey Lorry, /lorry reset": ("Lorry", ""),
        }
        for text, target in cases.items():
            with self.subTest(text=text):
                self.assertEqual(worker.route_voice(text), target)

    def test_austin_greeting_interprets_jobs(self):
        choice = json.dumps(dict(json.loads(lookup("n_jobs", "Two running.")), tool="finish"))
        with (patch.object(worker, "personal_model", side_effect=[choice, ruling("R1", "R2")]) as model,
              patch.object(worker, "save"),
              patch.object(worker, "cluster_read", return_value="2 running") as read,
              patch.object(worker, "generate", side_effect=AssertionError),
              patch.object(worker, "relay", return_value={"accepted": True}) as send):
            worker.process({"id":1, "lease":"x", "prompt":"Hey Austin, what’s new?"})
            read.assert_called_once_with("n_jobs")
            self.assertEqual(model.call_args_list[0].args[1]["observations"]["n_jobs"], "2 running")
            self.assertEqual(send.call_args.args[1]["reply"], "Austin · Two running.")

    def test_jane_agenda_scope(self):
        with (patch.dict(worker.os.environ, PERSONAL_TZ="UTC"),
              patch.object(worker.secretary.time, "time", return_value=12*3600),
              patch.object(worker.secretary, "meetings", return_value=[]) as meetings):
            for scope, start, length in (("today", 12, 12), ("tomorrow", 24, 24), ("week", 12, 84)):
                worker.secretary.handle(None, ["/agenda", scope], 1)
                meetings.assert_called_with(start*3600, length*3600)

    def test_tool_inventory_without_ollama(self):
        with patch.object(worker, "personal_model", side_effect=AssertionError):
            for voice, keyword in [("Jane", "calendar"), ("Austin", "Slurm"), ("Lorry", "budget")]:
                prompt = f"Hey {voice}, what tools do you have?"
                result = worker.agent_request(prompt, *worker.route_voice(prompt), 1)
                self.assertIn(keyword, result)
                self.assertIn(keyword, worker.messages("help", [], voice)[0]["content"])

    def test_combined_requests(self):
        with (patch.object(worker, "personal_model", return_value=decision("finish", "One live, one failed.")) as model,
              patch.object(worker, "cluster_read", side_effect=["live", "failed"]) as read,
              patch.object(worker, "relay", return_value={"accepted":True}) as send):
            worker.process({"id":1,"lease":"x","prompt":"Austin, please show my jobs and please show failed jobs"})
            self.assertEqual([c.args[0] for c in read.call_args_list], ["jobs", "failed"])
            self.assertEqual(model.call_args.args[1]["observations"], {"jobs": "live", "failed": "failed"})
            self.assertIn("live", send.call_args.args[1]["reply"])
            self.assertIn("failed", send.call_args.args[1]["reply"])

    @patch.object(worker, "AGENT_SUPERVISION", False)
    def test_named_selection_is_scoped_and_validated(self):
        for bad in (lookup("jobs"), decision("/approve x"), decision("mail_review"),
                    decision(["tasks"]), "not json", '{"tool":"tasks","summary":"","command":"x"}'):
            with patch.object(worker, "personal_model", return_value=bad), patch.object(worker.secretary, "handle") as read:
                self.assertIn("invalid", worker.agent_request("Jane, what is due?", "Jane", "what is due?", 1))
                read.assert_not_called()
        with (patch.object(worker, "personal_model", side_effect=[
                decision("tasks"), "{}", decision("tomorrow"), decision("finish", "Finish before standup.")]) as model,
              patch.object(worker.secretary, "handle", side_effect=["deadline", "standup"]) as handle,
              patch.object(worker, "relay", return_value={"accepted":True}) as send):
            worker.process({"id":1,"lease":"x","prompt":"Jane, get my deadlines plus tomorrow’s appointments"})
            self.assertNotIn("jobs", model.call_args_list[0].args[1]["tools"])
            self.assertEqual(model.call_args_list[2].args[1]["observations"], {"tasks": "deadline"})
            self.assertEqual(model.call_args.args[1]["observations"]["tomorrow"], "standup")
            self.assertEqual([c.args[1] for c in handle.call_args_list], [["/tasks"], ["/agenda","tomorrow"]])
            self.assertIn("standup", send.call_args.args[1]["reply"])

    def test_lorry_tool_selection(self):
        with (patch.object(worker, "personal_model", side_effect=[lookup("accounts"), decision("finish", "ledger accounts"), ruling()]),
              patch.object(worker.personal, "accountant", return_value="ledger accounts") as handle,
              patch.object(worker.secretary, "handle", side_effect=AssertionError("Jane received finance request")),
              patch.object(worker, "relay", return_value={"accepted":True}) as send):
            worker.process({"id":1,"lease":"x","prompt":"Lorry, which ledgers are on file?"})
            self.assertEqual(handle.call_args.args[1], ["/accounts"])
            self.assertEqual(send.call_args.args[1]["reply"], "Lorry · ledger accounts")

    def test_named_chat_budgets_the_actual_generation_limit(self):
        with (patch.object(worker, "AGENT_CONTEXT_SIZE", 16384),
              patch.object(worker, "AGENT_MAX_TOKENS", 2048),
              patch.object(worker, "PERSONAL_THINKING", True),
              patch.object(worker, "generate", return_value=("hi", {"calls": []})) as generate):
            worker.answer({"prompt": "x"*6000, "voice": "Jane"}, {"think": False, "pairs": []})
            options = generate.call_args.args[0]["options"]
            self.assertEqual((options["num_ctx"], options["num_predict"]), (16384, 2048))
            self.assertIsNone(worker.messages("x"*14500, [], "Jane"))

    def test_thinking_for_personal_agents_in_fast_mode(self):
        import json
        with (patch.object(worker, "PERSONAL_THINKING", True), patch.object(worker, "AUSTIN_THINKING", True),
              patch.object(worker, "URL", "http://localhost:11434"),
              patch.object(worker, "MODEL", "local"),
              patch.object(worker.urllib.request, "build_opener") as opener,
              patch.object(worker, "generate", return_value=("hi", {"calls":[]})) as gen):
            client = opener.return_value
            client.open.return_value.__enter__.return_value.read.return_value = (
                b'{"message":{"content":"result","thinking":"private"}}')
            self.assertEqual(worker.personal_model("classify", {}, True), "result")
            payload = json.loads(client.open.call_args.args[0].data)
            self.assertTrue(payload["think"])
            self.assertEqual(payload["format"], "json")
            for name in ("Jane", "Lorry", "Austin"):
                worker.answer({"prompt":"hello", "voice":name}, {"think":False, "pairs":[]})
                self.assertEqual(gen.call_args.args[0]["think"], True)
                worker.agent_request(name + ", show me updates", name, "show me updates", 1)
                # Tool selection is fast even when the final reply uses thinking.
                self.assertFalse(json.loads(client.open.call_args.args[0].data)["think"])


class AgentRouting(IsolatedWorker):
    def test_oi_and_news(self):
        import tempfile
        from pathlib import Path
        from contextlib import closing
        from subprocess import CompletedProcess
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(production, "DB", root / "chains.db"))
        with closing(production.chain_db()) as db:
            db.execute("INSERT INTO chains VALUES(?,?,?,?,?)", ("ncx-flo", "run42",
                       '{"job":"321","count":4,"config":["ncx"]}', "waiting", "fill job 321"))
        rows = "321_1|COMPLETED|0:0\n321_1|COMPLETED|0:0\n321_2|RUNNING|0:0\n321_3|FAILED|1:0\n"
        with (patch.object(worker, "HOST", "ncx"), patch.object(worker, "AUTH", "key"),
              patch.object(worker.subprocess, "run", return_value=CompletedProcess([], 0, rows)),
              patch.object(worker, "cluster_read", return_value="live queue"),
              patch.object(worker, "personal_model", return_value=""),
              patch.object(worker, "relay", return_value={"accepted":True}) as send):
            self.assertIn("run42", worker.messages("explain", [], "Austin")[0]["content"])
            self.assertNotIn("run42", worker.messages("explain", [], "Jane")[0]["content"])
            self.assertEqual(worker.route_voice("Is it done?"), ("Austin", "/flo status"))
            with patch.object(worker, "personal_model", return_value='{"tools":[]}') as selector:
                worker.agent_request("Austin, why is this waiting?", "Austin", "why is this waiting?", 1)
                self.assertEqual(selector.call_args.args[1]["context"]["current_flo"]["last_array"], "321")
            for text in ["Oi Austin, what’s the progress?", "Austin, what’s new?", "What’s the status of flo task?", "/flo status"]:
                worker.process({"id":1,"lease":"x","prompt":text})
                reply = send.call_args.args[1]["reply"]
                self.assertIn("ncx-flo/run42", reply)
                self.assertIn("1/4 succeeded", reply)
                self.assertIn("1 not yet reported", reply)
                self.assertIn("1 failed", reply)
                if "new" in text:
                    self.assertIn("live queue", reply)

    def test_unaddressed_dispatch(self):
        with (patch.object(worker,"personal_model",side_effect=['{"agent":"Austin"}', lookup("jobs"), "{}", decision("finish", "live queue"), ruling()]),
              patch.object(worker,"cluster_read",return_value="live queue") as read,
              patch.object(worker,"relay",return_value={"accepted":True}) as send):
            worker.process({"id":1,"lease":"x","prompt":"Anything still waiting for a compute node?"})
            read.assert_called_once_with("jobs", page=1)
            self.assertEqual(send.call_args.args[1]["reply"], "Austin · live queue")
        for name, tool in (("Jane","tasks"), ("Lorry","accounts")):
            handler = (worker.secretary, "handle") if name == "Jane" else (worker.personal, "accountant")
            with (patch.object(worker, "personal_model", side_effect=['{"agent":"'+name+'"}',lookup(tool), *(["{}"] if name == "Jane" else []), decision("finish", "data"), ruling()]),
                  patch.object(*handler, return_value="data"),
                  patch.object(worker,"relay",return_value={"accepted":True}) as send):
                worker.process({"id":1,"lease":"x","prompt":"Which items have I got on file?"})
                self.assertEqual(send.call_args.args[1]["reply"], name + " · data")

    def test_selector_cannot_emit_commands(self):
        for raw in ["", "[]", '{"agent":"Jane","command":"/schedule 1"}', '{"agent":"/approve"}']:
            with patch.object(worker, "personal_model", return_value=raw):
                self.assertIsNone(worker.choose_agent("anything due?"))

    def test_remerge_flo_preview(self):
        text = "merger one more time and resume from the correlation step"
        for request in (text, "merge again and continue at correlations", "re-merge then restart from correlations"):
            self.assertEqual(worker.route_voice("Hey, Austin, " + request), ("Austin", "/flo remerge"))
        for request in ("do not " + text, text + " and delete the old files", "merge again"):
            self.assertNotEqual(worker.route_voice("Austin, " + request)[1], "/flo remerge")
        with (patch.object(worker, "AUTH", "key"),
              patch.object(worker, "personal_model", side_effect=AssertionError),
              patch.object(production, "remerge_preview", return_value=("Approve?", "token")) as preview,
              patch.object(worker, "relay", return_value={"accepted": True}) as send):
            worker.process({"id": 1, "lease": "x", "prompt": "Hey, Austin, " + text})
            preview.assert_called_once()
            self.assertEqual(send.call_args.args[1]["approval"], "token")

    def test_resume_flo_direct_preview(self):
        self.assertEqual(worker.route_voice("Austin, resume flo ncx-flo jam2.md2.2026.12.31"),
                         ("Austin", "/flo ncx-flo jam2.md2.2026.12.31 resume"))

    def test_flo_direct_preview(self):
        self.assertEqual(worker.route_voice("Austin, run flo for ncx-flo jam2.md2.2026.12.31"),
                         ("Austin", "/flo ncx-flo jam2.md2.2026.12.31 auto"))

    def test_missing_run_and_reversed_project(self):
        import relay
        with (patch.object(worker, "HOST", "ncx"), patch.object(worker, "AUTH", "key"),
              patch.object(production, "profiles", return_value={"ncx-flo":{"host":"ncx"}}),
              patch.object(worker, "personal_model", side_effect=AssertionError),
              patch.object(production, "handle", return_value=("Approve?", "token")) as handle,
              patch.object(worker, "relay", return_value={"accepted":True}) as send):
            worker.process({"id":1,"lease":"x","prompt":"Austin, please run flo auto for flo-ncx"})
            result = send.call_args.args[1]
            self.assertEqual(result["follow"], "Austin /flo ncx-flo auto")
            self.assertIn("ncx-flo", result["reply"])
            worker.process({"id":2,"lease":"y","prompt":"/flo flo-ncx run42 auto"})
            self.assertIn("/flo ncx-flo run42 auto", send.call_args.args[1]["reply"])
            handle.assert_not_called()
            command = relay.continue_question("Austin", "/flo ncx-flo auto", "run42")
            worker.process({"id":3,"lease":"z","prompt":command})
            self.assertEqual(handle.call_args.args[0], "/flo ncx-flo run42 auto")
            self.assertEqual(send.call_args.args[1]["approval"], "token")
