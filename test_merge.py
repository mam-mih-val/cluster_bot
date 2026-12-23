import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import monitor
import production as prod


class MergeTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        self.out = root / "output/run"
        self.ssh = [str(root / "ssh"), "ncx"]
        for name, body in {
            "ssh": 'exec bash -c "$2"',
            "sbatch": 'cat > batch.sh; echo 123',
            "hadd": '[[ "$1 $2 $3" == "-j 4 -f" ]]; shift 3; while read -r file; do cat "$file"; done < "${2#@}" > "$1"',
        }.items():
            path = root / name
            path.write_text("#!/bin/bash\nset -e\n" + body)
            path.chmod(0o700)
        for i in ("1", "2"):
            (self.out / i).mkdir(parents=True)
            (self.out / i / "corr.root").write_text(i)
        (self.out / "qa.root").write_text("ignore")
        for ctx in (
            patch.dict(os.environ, PATH=str(root)+":"+os.environ["PATH"], HADD_SETUP=""),
            patch.object(prod, "CONFIG", root / "profiles"),
            patch.object(prod, "DB", root / "approvals"),
            patch.object(monitor, "DB", root / "watches"),
        ):
            ctx.start()
            self.addCleanup(ctx.stop)
        prod.CONFIG.write_text(json.dumps({"flo": {"host": "ncx", "directory": str(root)}}))

    def handle(self, text="/merge flo run corr.root"):
        return prod.handle(text, "ncx", self.ssh)

    def run_batch(self):
        import subprocess
        return subprocess.run(["bash", "batch.sh"], cwd=self.out, capture_output=True)

    def test_watch(self):
        notices = []

        def relay(route, data):
            notices.append(data)
            return {"accepted": True}

        with patch.object(monitor, "snapshot", side_effect=[
            {"42_1": "RUNNING", "42_2": "PENDING"}, {}, {}
        ]):
            monitor.command("/monitor 42 flo run corr.root", self.ssh)
            monitor.tick(self.ssh, relay)
            self.assertFalse(notices)
            monitor.tick(self.ssh, relay)
        self.assertFalse((self.out / "batch.sh").exists())
        approve = "/approve " + notices[0]["approval"]
        self.assertIn("123", self.handle(approve)[0])
        self.assertIn("Expired", self.handle(approve)[0])
        run = self.run_batch()
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertEqual((self.out / "CnSn.h16.root").read_text(), "12")
        preview, token = self.handle("/merge flo run fill")
        self.assertIn("OVERWRITE existing CnSn.h16.root", preview)
        (self.out / "CnSn.h16.root").write_text("new")
        with self.assertRaises(prod.PreflightError):
            self.handle("/approve " + token)

    def test_correlations(self):
        for i in ("1", "2"):
            (self.out / i / "correlations.root").write_text("data")
        dest = self.out / "run.root"
        dest.write_text("old")
        preview, token = self.handle("/merge flo run correlations")
        self.assertIn("OVERWRITE existing run.root", preview)
        self.handle("/approve " + token)
        self.assertEqual(dest.read_text(), "old")
        self.assertEqual(self.run_batch().returncode, 0)
        self.assertEqual(dest.read_text(), "datadata")

    def test_changes(self):
        _, token = self.handle()
        file = self.out / "1/corr.root"
        file.write_text("changed")
        with self.assertRaises(prod.PreflightError):
            self.handle("/approve " + token)
        self.assertFalse((self.out / "batch.sh").exists())
        _, token = self.handle()
        self.handle("/approve " + token)
        file.write_text("changed again")
        self.assertNotEqual(self.run_batch().returncode, 0)
        self.assertFalse((self.out / "CnSn.h16.root").exists())

    def test_unsafe(self):
        with self.assertRaises(prod.PreflightError):
            self.handle("/merge flo ../run corr.root")
        file = self.out / "2/corr.root"
        file.unlink()
        with self.assertRaises(prod.PreflightError):
            self.handle()
        file.symlink_to("../qa.root")
        with self.assertRaises(prod.PreflightError):
            self.handle()

    def test_recent_modes(self):
        home = self.out.parent
        with patch.dict(os.environ, HOME=str(home)):
            history = home / ".zsh_history"
            history.write_text(
                "hadd -j -f CnSn.h16.root */corr.root\n"
                ": 123:0;hadd -j 4 -f private.root */correlations.root\n"
                "hadd -j -f CnSn.h16.root */corr.root ; touch unexpected\n"
                "echo secret\n"
            )
            text, token = self.handle("/merge flo run")
            self.assertIsNone(token)
            self.assertIn("Output run.root\n/merge flo run correlations", text)
            self.assertLess(text.index("correlations"), text.index("fill"))
            self.assertNotIn("private", text)
            self.assertNotIn("secret", text)
            self.assertFalse((self.out / "batch.sh").exists())
            history.write_text("hadd -f old.root */correlations.root\n" + "pwd\n"*500)
            self.assertIn("No recognized", self.handle("/merge flo run")[0])
