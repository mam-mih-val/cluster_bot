"""Austin's bound log evidence and the production queue page offsets, without a cluster."""
from contextlib import closing
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import production
import reasoning
import worker


class AustinReads(unittest.TestCase):
    def setUp(self):
        self.base = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.root = self.base / "project"
        (self.root / "build").mkdir(parents=True)
        self.log = self.root / "build/ornith-build.12345678"
        config = self.base / "projects.json"
        config.write_text(json.dumps({"ncx-flo": {"host": "hpc", "directory": str(self.root)}}))
        self.enterContext(patch.multiple(production, DB=self.base / "db", CONFIG=config))
        self.enterContext(patch.multiple(worker, HOST="hpc", AUTH="key", FILE=self.base / "history.json"))
        # Receive the inert host alias as $0 and execute the same fixed command as the SSH target.
        self.enterContext(patch.object(worker, "ssh_args", return_value=["bash", "-c", 'exec bash -c "$1"']))

    def turn(self, text):
        turn = reasoning.Turn(text, "", supervisor_role="Austin")
        worker.austin_tools(turn, {})
        turn.configure()
        return turn

    def receipt(self, filename=None):
        production.remember_build(["hpc"], str(self.root), filename or self.log.name, "Build failed")

    def test_build_evidence_is_bound_read_only_and_omits_raw_text(self):
        self.receipt()
        self.log.write_text("TOKEN=secret\nprivate words: undefined reference to very_private_symbol\n")
        question = "Why did the ncx-flo build fail?"
        self.assertEqual(worker.route_voice("Austin, " + question), (None, "Austin, " + question))
        turn = self.turn(question)
        self.assertFalse(turn.attempted)
        self.assertIn("build_log", turn.tools)
        self.assertNotIn("current_flo", turn.context)
        self.assertFalse(turn.review)
        self.assertFalse(turn.remaining())
        with self.assertRaises(reasoning.InvalidDecision):
            reasoning.validate({"path": "/etc/passwd"}, turn.parameters.get("build_log", {}))
        value = turn.read("build_log", {"project":"ncx-flo"})
        self.assertEqual(value["project"], "ncx-flo")
        self.assertEqual(value["scan"], "error")
        self.assertIn("Linking failed", value["diagnostic_hint"])
        self.assertNotIn("private", str(value))
        self.assertNotIn("secret", str(value))
        self.assertNotIn(str(self.root), str(value))
        self.assertFalse(turn.remaining())
        with closing(production.report_database()) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM report_outbox").fetchone()[0], 0)

    @patch.multiple(worker, AGENT_DELEGATION=True, AGENT_SUPERVISION=True)
    def test_build_diagnosis_reaches_the_analyst_and_final_review(self):
        self.receipt()
        self.log.write_text("private details: disk quota exceeded\n")
        question = "Austin, why did the ncx-flo build fail?"
        stages = []
        answer = "The recorded build failed with a storage quota error."

        def model(system, data, schema, *, stage, think):
            stages.append(stage)
            self.assertNotIn("private details", str(data))
            if stage == "assistant":
                self.assertEqual(data["assignment"], "build_log")
                self.assertIn("quota", data["observations"]["R1"]["diagnostic_hint"])
            if stage == "answer":
                return answer
            if stage == "final":
                self.assertEqual(data["draft"], answer)
            step = dict(source="build_log", after="none", all_pages=False)
            return json.dumps({
                "intent": dict(choice="divide"),
                "goal": dict(goals=["Find the build error"],
                             scope=dict(intent="investigate", steps=[step], months=[])),
                "select": dict(tool="finish"),
                "bind": dict(project="ncx-flo"),
                "assistant": dict(finding="Quota error.", citations=["R1"], uncertainty=""),
                "verify": dict(verdict="complete", coverage={"G1": ["R1"]}, reason="Recorded failure."),
                "final": dict(ruling="approve", score=90, citations=["R1"], reason="Supported."),
            }[stage])

        with patch.object(worker, "personal_model", model):
            self.assertEqual(worker.agent_request("Austin", worker.intake.Request(question), 1), answer)
        self.assertEqual(stages.count("assistant"), 1)
        self.assertEqual(stages[-1], "final")

    def test_no_ambient_or_cross_project_log_access(self):
        for request in ("Why did job 42 fail?", "Do not investigate the ncx-flo build failure",
                        "Why did ../ncx-flo build fail?", "Explain build log for ncx-flo; id"):
            self.assertFalse(self.turn(request).attempted)
        self.log.write_text("arbitrary local log")
        with patch.object(production.subprocess, "run") as run:
            for filename, project in ((None, "ncx-flo"), ("../secret", "ncx-flo"), (self.log.name, "other")):
                if filename:
                    self.receipt(filename)
                turn = self.turn(f"Diagnose build failure for {project}")
                self.assertIsInstance(turn.read("build_log", {"project":project}), reasoning.Unavailable)
                self.assertFalse(turn.usable)
            run.assert_not_called()

    def test_build_links_and_clipped_logs_cannot_certify_a_result(self):
        self.receipt()
        other = self.base / "other"
        other.write_text("private")
        self.log.symlink_to(other)
        turn = self.turn("Investigate build failure for ncx-flo")
        self.assertIsInstance(turn.read("build_log", {"project":"ncx-flo"}), reasoning.Unavailable)
        self.log.unlink()
        self.log.write_bytes(b"x\n" * (production.LOG_LIMIT // 2 + 1))
        turn = self.turn("Почему упала сборка проекта ncx-flo?")
        self.assertTrue(turn.read("build_log", {"project":"ncx-flo"})["truncated"])
        self.assertFalse(turn.usable)

    def queue(self, count):
        program = self.base / "squeue"
        program.write_text("#!/bin/sh\nseq 1 " + str(count) + " | sed 's/$/|PENDING|0|cpu|Priority/'\n")
        program.chmod(0o700)
        with patch.dict(os.environ, PATH=str(self.base) + os.pathsep + os.environ["PATH"]):
            turn = self.turn("List all my jobs")
            turn.exhaustive_tools.add("jobs")
            turn.read_scope("jobs")
        return turn

    def test_121_jobs_and_bounded_overflow(self):
        for count in (10, 11, 30, 31, 121, 230, 231):
            with self.subTest(count=count):
                turn = self.queue(count)
                ids = [int(row[0]) for data in turn.observations.values() for row in data["rows"]]
                self.assertEqual(ids, list(range(1, min(count, 230)+1)))
                self.assertLessEqual(len(turn.observations), 12)
                self.assertEqual(bool(turn.remaining()), count > 230)

    def test_page_drift_or_clipped_column_leaves_gap(self):
        rows = "\n".join(f"{i}|RUNNING" for i in range(1, 12))
        with patch.object(worker, "cluster_read", side_effect=[rows, "12|RUNNING"]):
            turn = self.turn("List all jobs")
            turn.exhaustive_tools.add("jobs")
            turn.read_scope("jobs")
            self.assertIn("jobs", turn.failures)
            self.assertTrue(turn.remaining())
        output = subprocess.CompletedProcess([], 0, "42|PENDING|" + "x"*175)
        with patch.object(worker.subprocess, "run", return_value=output):
            turn = self.turn("List all jobs")
            turn.exhaustive_tools.add("jobs")
            turn.read_scope("jobs")
            self.assertFalse(turn.usable)
