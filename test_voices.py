import unittest
from unittest.mock import patch

import worker
import production


class Voices(unittest.TestCase):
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
