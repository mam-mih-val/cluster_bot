import unittest
from contextlib import ExitStack
import json
import tempfile
from pathlib import Path
from unittest.mock import Mock, patch

import worker
import relay
import production
from test_delegation import intent, lead, scripted


class IsolatedWorker(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(worker, "FILE", root / "history.json"))
        self.enterContext(patch.object(worker.personal, "DB", root / "personal.db"))
        self.enterContext(patch.object(production, "DB", root / "cluster.db"))


class Voices(IsolatedWorker):
    def test_direct_requests(self):
        for prompt, expected in {
            "/budget": ("Lorry", "/budget"),
            "/budget 2026-12 RUB 500": ("Lorry", "/budget 2026-12 RUB 500"),
            "/jobs": ("Austin", "/jobs"),
            "/entries 2026-12 EUR": ("Lorry", "/entries 2026-12 EUR"),
            "hello": (None, "hello"),
        }.items():
            self.assertEqual(worker.route_voice(prompt), expected)

    def test_every_wording_offers_the_identical_catalog_to_luv(self):
        messages = (
            "Jane", "Lorry, /approve something", "Austin, /lorry reset", "Lorry, hello",
            "What were my spendings on gas in the previous months?", "команда Джейн",
            "Luv, ask Jane to speak with Austin and Lorry", "Jane and Lorry, compare totals",
            "I pay 34000 RUB each month for rent", "RUB", "🤡", "cancel", "resume",
            "123_4", "What time is it?", "morning briefing", "health lorry", r"\lorry reset",
            "Lorry, forget me", "Please build demo", "Austin, don't update demo",
            "/Jane is Lorry busy?", "/austin check demo", "/luv ask Lorry", "Check my email",
            "Show all jobs", "Lorry, 2 is shopping flexible", "transport is essential",
        )
        with patch.object(worker, "personal_model", return_value='{"source":"clarify"}') as model:
            for index, text in enumerate(messages):
                with self.subTest(text=text):
                    self.assertEqual(worker.route_voice(text), (None, text))
                    self.assertIsNone(relay.parallel_target(text))
                    self.assertIsNone(worker.routing.fast_read(text))
                    job = dict(id=index, prompt=text, chat_hint="Austin", pending="/build", voice="Jane")
                    answer = worker.coordinate_request(job, text, None, {}, None)
                    self.assertIn("Which records", answer)
                    self.assertEqual(model.call_count, index+1)
                    _, data, schema = model.call_args.args
                    self.assertEqual(model.call_args.kwargs["stage"], "route")
                    self.assertEqual(data["request"], text)
                    self.assertEqual(data["pending"], "/build")
                    self.assertEqual(schema, model.call_args_list[0].args[2])
                    self.assertTrue(set(worker.luv.TEAMS) <= set(data["sources"]))
                    self.assertTrue(set(worker.luv.SPECIALISTS) <= set(data["sources"]))

    def test_model_alone_selects_the_service_even_with_a_name_or_followup(self):
        with patch.object(worker, "personal_model") as model, patch.object(worker, "route_voice", side_effect=AssertionError):
            for source, role in worker.luv.SPECIALISTS.items():
                model.return_value = json.dumps(dict(source=source))
                text = "Jane, ask Austin about Lorry"
                job = dict(id=12, lease="fake", prompt=text, chat_hint="Lorry", pending="/forecast",
                           route="cluster_preview", voice="Austin", independent=True)
                with patch.object(worker, "publish_result", side_effect=AssertionError):
                    dispatch = Mock(return_value=None)
                    worker.process(job, dispatch=dispatch)
                assigned, original = dispatch.call_args.args
                self.assertEqual((assigned["voice"], assigned["route"]), (role, source))
                self.assertEqual((assigned["prompt"], original), (text, text))
                self.assertTrue(assigned["read_only"])
                self.assertNotIn("independent", assigned)

    def test_invalid_routes_cannot_execute_or_fall_back_to_chat(self):
        with (patch.object(worker, "personal_model") as model,
              patch.object(worker, "generate", side_effect=AssertionError),
              patch.object(production, "execute_action", side_effect=AssertionError),
              patch.object(worker.personal, "database", side_effect=AssertionError),
              patch.object(worker, "relay", return_value={"accepted":True}) as send):
            for reply in ("", "Austin", '{"source":"/approve token"}', '{"source":"team"}',
                          '{"source":"cluster_projects","command":"/pull demo"}', '{"source":[]}'):
                model.return_value = reply
                worker.process(dict(id=1, lease="x", prompt="Lorry, reset all entries"))
                self.assertIn("No records checked", send.call_args.args[1]["reply"])

    def test_malformed_slash_commands_are_inert(self):
        for text in ("/unknown", "/clear ", "/report demo out rm bad", "/job 123 please", "/tasks 0", "/clear now", "/lorry /clear",
                     "/approve deadbeef", "/jobs\n/clear", "/pull  demo", "/build ../project",
                     "/health Lorry!", "/task Monday 09:00 notes", "/merge demo run file.root extra",
                     "/schedule 12 preview tomorrow at 11:00", "/plan 50 RUB housing monthly extra",
                     "/monitor stop all now", "/category 1 groceries?", "/memory Austin on please"):
            with self.subTest(text=text), patch.object(worker, "personal_model", side_effect=AssertionError):
                job = dict(id=1, prompt=text)
                self.assertIn("malformed", worker.coordinate_request(job, text, None, {}, None))
                self.assertIsNone(job["voice"])

    def test_typed_preview_can_only_offer_supported_operations(self):
        prompts = (
            ("Please pull demo", dict(operation="pull",project="demo"), "/pull demo"),
            ("Build demo", dict(operation="build",project="demo"), "/build demo"),
            ("Resume demo run1", dict(operation="resume",project="demo",run="run1"), "/flo demo run1 resume"),
            ("Can you start demo for run1?", dict(operation="run",project="demo",run="run1"), "/flo demo run1 auto"),
            ("Merge those again", dict(operation="remerge"), "/flo remerge"),
            ("Submit demo run.sh into out", dict(operation="submit",project="demo",script="run.sh",output="out"),
             "/submit demo run.sh out"),
        )
        with (patch.object(worker, "personal_model") as model,
              patch.object(production, "profiles", return_value={"demo":{}}),
              patch.object(production, "execute_action", return_value=("Approve?", "a"*32)) as preview,
              patch.object(worker, "relay", return_value={"accepted":True}) as send):
            for text, decision, command in prompts:
                model.side_effect = ['{"source":"cluster_preview"}',json.dumps(decision)]
                worker.process(dict(prompt=text,id=1,lease="x"))
                self.assertEqual(preview.call_args.args[0], command)
                self.assertEqual(send.call_args.args[1]["approval"], "a"*32)
            self.assertEqual(preview.call_count, len(prompts))
            preview.reset_mock()
            for bad in (dict(operation="approve"), dict(operation="pull",project="other"),
                        dict(operation="build",project="../demo"), dict(operation="run",script="/clear"),
                        dict(operation="pull",project="demo",command="/jobs")):
                model.side_effect = ['{"source":"cluster_preview"}',json.dumps(bad)]
                worker.process(dict(prompt="Build demo",id=2,lease="x"))
                self.assertFalse(send.call_args.args[1]["approval"])
            preview.assert_not_called()

    def test_capabilities_are_an_explicit_model_selection(self):
        for voice, keyword in [("Jane","calendar"),("Austin","Slurm"),("Lorry","budget")]:
            prompt = f"Hey {voice}, what tools do you have?"
            with patch.object(worker, "personal_model", return_value=json.dumps(dict(source="capabilities:"+voice))):
                result = worker.coordinate_request(dict(id=1), prompt, None, {}, None)
                self.assertIn(keyword, result)
                self.assertIn(keyword, worker.messages("help", [], voice)[0]["content"])

    def test_combined_requests(self):
        with (patch.object(worker, "personal_model", side_effect=scripted("jobs", "failed")) as model,
              patch.object(worker, "cluster_read", side_effect=["live", "failed"]) as read,
              patch.object(worker, "relay", return_value={"accepted":True}) as send):
            worker.process({"id":1,"lease":"x","prompt":"Austin, please show my jobs and please show failed jobs"})
            self.assertEqual([c.args[0] for c in read.call_args_list], ["jobs", "failed"])
            self.assertEqual(model.call_args.args[1]["observations"], {"R1": "live", "R2": "failed"})
            self.assertIn("live", send.call_args.args[1]["reply"])
            self.assertIn("failed", send.call_args.args[1]["reply"])

    def test_jane_cannot_select_ungranted_tools(self):
        with (patch.object(worker, "personal_model", side_effect=[
                '{"source":"mail_calendar_tasks"}', '{"access":"tasks"}', "", ""]) as model,
              patch.object(worker.secretary, "handle", side_effect=AssertionError),
              patch.object(worker, "relay", return_value={"accepted":True})):
            worker.process(dict(id=1,lease="x",prompt="Jane, just check my tasks"))
            self.assertEqual(set(model.call_args_list[2].args[1]["sources"]), {"tasks"})

    def test_specialist_plan_alone_selects_reads_for_the_same_question(self):
        # Vary the plan, holding the owner's exact words and permissions constant.
        for role, text, choices in [
            ("Austin", "Austin, please check my jobs.", ("jobs", "n_jobs")),
            ("Jane", "Jane, check my calendar today.", ("today", "calendar")),
            ("Lorry", "Lorry, please check the budget.", ("budget", "plan")),
        ]:
            for choice in (*choices, "clarify", "invalid"):
                with self.subTest(role=role, choice=choice), ExitStack() as stack:
                    model = stack.enter_context(patch.object(worker, "personal_model"))
                    model.return_value = '{"access":"calendar"}'
                    turn = worker.prepare_turn(role, worker.intake.Request(text), 1, {}, stack)
                    reads = []
                    for name, (desc, _) in turn.tools.items():
                        def read(tool=name, **inputs):
                            reads.append(tool)
                            return "Checked."
                        turn.tools[name] = (desc, read)
                    decide = scripted(choice, role=role, answer="Checked.")

                    def respond(system, data, schema, **options):
                        if options["stage"] in ("intent", "goal"):
                            self.assertFalse(reads)
                            self.assertEqual(data["question"], text)
                            self.assertTrue(set(choices) <= data["sources"].keys())
                            if choice == "clarify":
                                return intent("clarify_source") if role == "Lorry" else lead(intent="clarify")
                            if choice == "invalid":
                                return intent("/clear") if role == "Lorry" else lead("/clear")
                        return decide(system, data, schema, **options)

                    model.side_effect = respond
                    _, status = worker.run_specialist(turn, think=False)
                    self.assertEqual(reads, [choice] if choice in choices else [])
                    expected = "invalid" if role == "Lorry" and choice == "invalid" else "clarify"
                    self.assertEqual(status, "finish" if choice in choices else expected)

    def test_lorry_tool_selection(self):
        with (patch.object(worker, "personal_model", side_effect=scripted("accounts",role="Lorry")),
              patch.object(worker.personal, "account_list", return_value="ledger accounts") as handle,
              patch.object(worker.secretary, "handle", side_effect=AssertionError("Jane received finance request")),
              patch.object(worker, "relay", return_value={"accepted":True}) as send):
            worker.process({"id":1,"lease":"x","prompt":"Lorry, which ledgers are on file?"})
            handle.assert_called_once()
            self.assertEqual(send.call_args.args[1]["reply"], "Luv · ledger accounts")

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
                with patch.object(worker.intake, "jane_scope",return_value=worker.routing.JaneRequest({"tasks"})):
                    worker.agent_request(name, worker.intake.Request(name + ", show me updates"), 1)
                payload = json.loads(client.open.call_args.args[0].data)
                self.assertEqual(payload["think"], name != "Lorry")
                self.assertIn("choice" if name == "Lorry" else "goals", payload["format"]["properties"])

    def test_missing_run_needs_a_new_model_decision_and_approval(self):
        with (patch.object(worker, "HOST", "ncx"), patch.object(worker, "AUTH", "key"),
              patch.object(production, "profiles", return_value={"ncx-flo":{"host":"ncx"}}),
              patch.object(worker, "personal_model", side_effect=[
                  '{"source":"cluster_preview"}', '{"operation":"run","project":"flo-ncx"}',
                  '{"source":"cluster_preview"}', '{"operation":"run","project":"ncx-flo","run":"run42"}']),
              patch.object(production, "handle", return_value=("Approve?", "token")) as handle,
              patch.object(worker, "relay", return_value={"accepted":True}) as send):
            worker.process({"id":1,"lease":"x","prompt":"Austin, please run flo auto for flo-ncx"})
            result = send.call_args.args[1]
            self.assertEqual(result["follow"], "Austin /flo ncx-flo auto")
            worker.process({"id":2,"lease":"y","prompt":"/flo flo-ncx run42 auto"})
            self.assertIn("/flo ncx-flo run42 auto", send.call_args.args[1]["reply"])
            handle.assert_not_called()
            worker.process(dict(id=3,lease="z",prompt="run42",chat_hint="Austin",pending="/flo ncx-flo auto"))
            self.assertEqual(handle.call_args.args[0], "/flo ncx-flo run42 auto")
            self.assertEqual(send.call_args.args[1]["approval"], "token")
