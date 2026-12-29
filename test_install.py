import os
import subprocess
import tempfile
import unittest
from pathlib import Path


@unittest.skipIf(os.geteuid() == 0, "Worker installation requires a normal user")
class InstallTests(unittest.TestCase):
    def test_run_from_outside_checkout(self):
        script = Path("install-worker.sh").resolve()
        with tempfile.TemporaryDirectory() as home:
            root = Path(home)
            stub = root / "systemctl"
            stub.write_text('#!/bin/bash\necho "$@" >> "$HOME/calls"\n')
            stub.chmod(0o700)
            env = dict(os.environ, HOME=home, PATH=home + ":" + os.environ["PATH"])

            def install():
                return subprocess.run(["bash", script], cwd=home, env=env, capture_output=True)

            self.assertNotEqual(install().returncode, 0)
            self.assertFalse((root / "calls").exists())
            config = root / ".config/ornith/worker.env"
            original = "RELAY_URL=http://100.83.122.40:8765\nWORKER_TOKEN=" + "a"*64 + "\n"
            config.write_text(original)
            for _ in range(2):
                result = install()
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(config.read_text(), original)
            self.assertTrue((root / ".config/systemd/user/ornith.service").exists())
            for name in ("worker.py", "routing.py", "production.py", "monitor.py", "personal.py", "secretary.py", "lorry.py"):
                self.assertTrue((root / ".local/share/ornith" / name).exists())
            self.assertIn("--user restart ornith.service", (root / "calls").read_text())
