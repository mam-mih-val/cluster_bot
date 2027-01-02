"""Persistent memory, admission, search and role isolation using temporary worker state."""
from contextlib import closing
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

import conversation
import production
import reasoning
import worker
from test_delegation import named_routes, intent, finding, plan as investigation_plan, ruling


def checkpoint(question="Investigate Kalinka merge"):
    return dict(answer_checked=True, request=question, status="finish", verdict="complete", failed=[], outstanding=[],
                goals={"G1": "Find cause"}, coverage={"G1": ["R1"]},
                sources={"R1": {"tool": "jobs", "private": "raw evidence"}})


class Memory(unittest.TestCase):
    def setUp(self):
        self.route = self.enterContext(named_routes("Austin"))
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.path = root / "history.state.db"
        self.enterContext(patch.multiple(worker, FILE=root / "history.json", LIMIT=5, AGENT_SUPERVISION=True))
        self.enterContext(patch.object(production, "DB", root / "jobs.db"))
        self.model = self.enterContext(patch.object(worker, "personal_model", side_effect=AssertionError))
        self.send = self.enterContext(patch.object(worker, "relay", return_value={"accepted": True}))

    def command(self, uid, cmd):
        worker.process(dict(id=uid, lease="local", prompt=cmd))
        return self.send.call_args.args[1]["reply"]

    def save(self, uid, task=None, role="Austin", answer="Disk quota exceeded"):
        conversation.store(self.path, role, uid, {"investigation": task or checkpoint()}, answer=answer)

    def recall(self, query="Kalinka", role="Austin"):
        return conversation.recall(self.path, role, query)

    def test_opt_in_accepted_delivery_and_restart(self):
        self.save(1)
        self.assertEqual(self.recall(), {})
        self.command(2, "/memory Austin on")
        self.save(3)
        self.assertFalse(self.recall(role="Jane"))
        script = ("from pathlib import Path; import conversation,sys; "
                  "print(conversation.recall(Path(sys.argv[1]), 'Austin', 'Kalinka'))")
        result = subprocess.check_output([sys.executable, "-c", script, str(self.path)], text=True)
        self.assertIn("Disk quota", result)
        self.assertNotIn("raw evidence", result)
        self.assertFalse(self.recall("unrelated"))
        self.assertEqual(len(self.recall()["past_investigations"]), 1)

    def test_rejected_commands_and_rejected_results_do_not_persist(self):
        self.command(1, "/memory Austin on")
        self.send.return_value = {"accepted": False}
        self.command(2, "/memory Austin prefer terse")
        self.model.side_effect = [intent("divide"), investigation_plan("Find cause", "jobs"), '{}', finding(),
                                  '{"verdict":"complete","reason":"Checked","coverage":{"G1":["R1"]}}',
                                  "Disk quota.", ruling()]
        with patch.object(worker, "cluster_read", return_value="Report"):
            self.command(3, "Austin, investigate Kalinka delay")
        self.assertEqual(self.model.call_count, 7)
        self.assertEqual(self.recall(), {})
        self.assertFalse(worker.saved_investigation("Austin"))

    def test_only_complete_reviewed_episodes_and_no_duplicate_dispatch(self):
        self.command(1, "/memory Austin on")
        for uid, changes in enumerate([dict(answer_checked=False), dict(status="partial"), dict(verdict="partial"), dict(failed=["jobs"]),
                                       dict(coverage={"G1": ["R9"]}), dict(outstanding=["calendar"])], 2):
            self.save(uid, dict(checkpoint(), **changes))
        self.assertFalse(self.recall())
        self.save(8)
        self.save(8)
        self.save(7)
        self.assertEqual(len(self.recall()["past_investigations"]), 1)

    def test_preference_correction_forget_and_pause(self):
        self.command(1, "/memory Austin on")
        self.command(2, "/memory Austin prefer Use local time")
        self.command(3, "/memory Jane on")
        self.assertIn("No such", self.command(4, "/memory Jane forget 1"))
        self.assertIn("local time", self.command(5, "/memory Austin list"))
        self.command(6, "/memory Austin correct #1 Use UTC")
        self.assertEqual(self.recall(), {"owner_notes": ["Use UTC"]})
        self.command(7, "/memory Austin off")
        self.assertFalse(self.recall())
        self.save(8)
        self.command(9, "/memory Austin on")
        self.assertEqual(self.recall(), {"owner_notes": ["Use UTC"]})
        self.command(10, "/memory Austin forget 1")
        self.assertFalse(self.recall())
        self.model.assert_not_called()

    def test_expiry_correction_and_clear_watermark(self):
        self.command(1, "/memory Austin on")
        self.save(2)
        self.save(3)
        self.command(4, "/memory Austin correct 1 Kalinka needs more scratch space")
        self.assertFalse(self.recall("unrelated"))
        with patch.object(conversation.time, "time", return_value=10**10):
            self.assertEqual(self.recall(), {"owner_notes": ["Kalinka needs more scratch space"]})
        self.command(6, "/clear")
        self.save(5)
        self.command(7, "/memory Austin on")
        self.assertFalse(self.recall())
        self.assertFalse(worker.saved_investigation("Austin"))

    def test_history_disabled_and_finance_reset(self):
        self.command(1, "/memory Lorry on")
        self.command(2, "/memory Lorry prefer EUR")
        with patch.object(worker, "LIMIT", 0):
            self.assertIn("disabled", self.command(3, "/memory Lorry list"))
            worker.remember_read(dict(prompt="/lorry reset", voice="Lorry", id=4), {})
        self.command(5, "/memory Lorry on")
        self.assertEqual(self.recall(role="Lorry"), {})

    def test_bounds_pagination_and_literal_unicode_search(self):
        self.command(1, "/memory Austin on")
        for i in range(2, 105):
            self.save(i, checkpoint(f"Ошибка Kalinka {i}"))
        self.assertEqual(len(self.recall()["past_investigations"]), 2)
        self.assertIn("100 entries", self.command(105, "/memory Austin list"))
        self.assertIn("Ошибка Kalinka 5 ", self.command(106, "/memory Austin list 20"))
        self.assertIn("Ошибка", self.command(107, '/memory Austin search "ошибка" OR -not*'))
        self.command(108, "/memory Austin clear")
        self.assertFalse(self.recall())
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM memories").fetchone()[0], 0)

    def test_memory_hints_never_become_evidence(self):
        self.command(1, "/memory Austin on")
        self.command(2, "/memory Austin prefer Use UTC")
        self.model.side_effect = [intent("divide"), investigation_plan("Find cause", "jobs"), '{}', finding(),
                                  '{"verdict":"complete","reason":"Checked","coverage":{"G1":["R1"]}}',
                                  "Disk quota.", ruling()] * 2
        with patch.object(worker, "cluster_read", return_value="Evidence"):
            self.command(3, "Austin, investigate Kalinka delay")
            self.assertIn("Disk quota", str(self.recall()))
            self.command(4, "Austin, investigate Kalinka delay")
        goal, select, assistant, verify, answer, audit = [call.args[1] for call in self.model.call_args_list[-6:]]
        self.assertNotIn("saved_memory", assistant)
        self.assertNotIn("saved_memory", audit)
        self.assertIn("Disk quota", str(goal["saved_memory"]))
        self.assertNotIn("saved_memory", select)
        self.assertNotIn("saved_memory", verify)
        self.assertEqual(verify["observations"], {"R1": "Evidence"})
        self.assertEqual(answer["saved_memory"], {"owner_notes": ["Use UTC"]})

    def test_consultation_and_action_exclude_private_memory(self):
        for action in (True, False):
            turn = reasoning.Turn("Check", "")
            turn.register("jobs", "Jobs", lambda: "ok")
            if action:
                turn.actions["write"] = ("Write", Mock())
            else:
                turn.context["consultation"] = True
            self.model.side_effect = ['{"tool":"jobs"}', '{"tool":"finish"}', 'Checked.']
            worker.run_specialist(turn, think=False, recalled={"owner_notes": ["confidential"]})
            self.assertNotIn("confidential", str(self.model.call_args_list))

    def test_compaction_evicts_memory_before_evidence(self):
        data = dict(context={}, observations={"jobs": dict(rows=["x"*300]*3)},
                    saved_memory={"owner_notes": ["x"*2000]})
        packed = reasoning.compact("System", data, 1000)
        self.assertNotIn("saved_memory", packed)
        self.assertEqual(packed["observations"], data["observations"])
        self.assertIn("saved_memory", data)
