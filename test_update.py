"""Exercise the timer payload against local Git and fake service managers."""

import os
import subprocess
import tempfile
import unittest
from pathlib import Path


@unittest.skipIf(os.geteuid() == 0, "updater refuses root")
class UpdateTest(unittest.TestCase):
    def test_update(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            remote = base / "source"
            repo = base / "cluster_bot"
            env = dict(
                os.environ,
                HOME=tmp,
                XDG_STATE_HOME=str(base / "state"),
                PATH=tmp + ":" + os.environ["PATH"],
            )

            def run(*cmd, cwd=remote, check=True):
                return subprocess.run(
                    cmd,
                    cwd=cwd,
                    env=env,
                    check=check,
                    capture_output=True,
                    text=True,
                    timeout=20,
                )

            def commit():
                run("git", "add", ".")
                run(
                    "git",
                    "-c",
                    "user.name=Tester",
                    "-c",
                    "user.email=test@example.org",
                    "commit",
                    "-qm",
                    "update",
                )

            remote.mkdir()
            run("git", "init", "-qb", "work")
            for module in ["worker.py", "routing.py", "monitor.py", "production.py", "personal.py", "secretary.py", "lorry.py", "providers.py", "worker-modules.txt", "planning.py", "reasoning.py", "investigation.py", "agents.py", "update.sh"]:
                (remote / module).write_bytes(Path(module).read_bytes())
            (remote / ".gitignore").write_text(".env\n__pycache__/\n")
            commit()
            run("git", "clone", str(remote), str(repo))
            (repo / ".env").write_text("KEEP=1")
            (base / "systemctl").write_text(
                '#!/bin/bash\necho "$@" >> "$HOME/services"\nif [[ -f $HOME/fail ]]; then exit 1; fi\n'
            )
            (base / "docker").write_text('#!/bin/bash\necho "$@" >> "$HOME/services"\n')
            for name in ("systemctl", "docker"):
                (base / name).chmod(0o700)
            (base / "sleep").symlink_to("/bin/true")

            def deploy(role):
                return run("bash", "update.sh", role, cwd=repo, check=False)

            self.assertEqual(deploy("worker").returncode, 0)
            dest = base / ".local/share/ornith/worker.py"
            old = dest.read_bytes()
            (remote / "extra.py").write_text("# new worker module")
            with (remote / "worker-modules.txt").open("a") as manifest:
                manifest.write("extra.py\n")
            (remote / "worker.py").write_bytes(old + b"\n# updated\n")
            commit()
            (base / "fail").touch()
            self.assertNotEqual(deploy("worker").returncode, 0)
            self.assertEqual(dest.read_bytes(), old)
            (base / "fail").unlink()
            self.assertEqual(deploy("worker").returncode, 0)
            self.assertEqual(dest.read_bytes(), (remote / "worker.py").read_bytes())
            self.assertTrue(dest.with_name("extra.py").exists())
            self.assertEqual(deploy("vps").returncode, 0)
            log = (base / "services").read_text()
            self.assertIn("compose build relay", log)
            self.assertEqual(deploy("vps").returncode, 0)
            self.assertEqual(log, (base / "services").read_text())
            self.assertEqual((repo / ".env").read_text(), "KEEP=1")
            (repo / "worker.py").write_text("# local")
            self.assertNotEqual(deploy("worker").returncode, 0)
