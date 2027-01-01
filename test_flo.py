import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import production as prod


class FloTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = self.root = Path(tmp.name)
        for d in ("build", "batch", "lists", "calib/geometry"):
            (root / d).mkdir(parents=True)
        for f in ("lists/a", "lists/b", "model", "efficiency", "calib/geometry/full_geometry.root"):
            (root / f).write_text("data")
        for stage, file in (("fill", "calib.root"), ("correlations", "correlations.root")):
            (root / f"batch/run_{stage}.sh").write_text(f"""#!/bin/bash
set -eu
project='{root}'
out=$project/output/$1/$SLURM_ARRAY_TASK_ID
mkdir -p "$out"
test -d "$FLO_LIST_DIR"
if [[ {stage} == correlations ]]; then test -s "$FLO_CALIB_FILE"; [[ $FLO_CALIB_FILE == */CnSn.h16.root ]]; fi
echo task > "$out/{file}"
""")
        scripts = {
            "build/flo": "true",
            "sbatch": """if [[ $2 == --array=1-2 ]]; then
  for i in 1 2; do SLURM_ARRAY_TASK_ID=$i bash "$3" "$4"; done
else
  exit 42
fi
echo 123""",
            "hadd": '[[ "$1 $2" == "-j 32" ]] && cat $(cat "${4#@}") > "$3"',
            "process": """run=$(basename "$(dirname "$1")")
[[ $1 == "$PWD/output/$run/$run.root" && -s $1 && -s $2 ]]
mkdir "$3"
echo '%PDF-1.4 %%EOF' > "$3/report.pdf" """,
        }
        for file, body in scripts.items():
            (root / file).write_text("#!/bin/bash\nset -eu\n" + body + "\n")
            (root / file).chmod(0o700)
        config = root / "projects.json"
        config.write_text(json.dumps({"flo": dict(host="test", directory=str(root),
            lists=str(root/"lists"), model=str(root/"model"), efficiency=str(root/"efficiency"), setup="")}))
        for cmd in ("init -q", "add batch", "-c user.name=test -c user.email=test@example.org commit -qm init"):
            subprocess.run(["git", *cmd.split()], cwd=root, check=True)
        self.enterContext(patch.multiple(prod, CONFIG=config, DB=root/"db"))
        self.enterContext(patch.dict(os.environ, PATH=str(root)+":"+os.environ["PATH"]))

    def request(self, command):
        return prod.handle(command, "test", ["bash", "-c", 'bash -c "$1"', "test"])

    def stage(self, action):
        _, token = self.request("/flo flo run " + action)
        return self.request("/approve " + token)[0]

    def test_failed_calibration_status_only_inspects_files(self):
        self.stage("fill")
        work = self.root / "output/run"
        body = json.dumps({"config": ["test", str(self.root)]})
        with prod.chain_db() as con:
            con.execute("INSERT INTO chains VALUES('flo','run',?,'failed','calibrate · SSH connection lost.')",
                        (body,))
        def status():
            text, token = self.request("/flo flo run status")
            self.assertIsNone(token)
            self.assertIn("failed", text)
            return text
        self.assertIn("/flo flo run calibrate", status())
        self.assertFalse(list(work.glob("calibrate.*.log")))
        (work / ".calibrate.temp").mkdir()
        self.assertIn("Temporary files", status())
        output = work / "CnSn.h16.root"
        output.touch()
        self.assertIn("empty", status())
        output.write_text("original")
        self.assertIn("Do not repeat calibration", status())
        self.assertEqual(output.read_text(), "original")
        with patch.object(prod.subprocess, "run", return_value=subprocess.CompletedProcess([], 255)):
            self.assertIn("Could not verify", status())
        with prod.chain_db() as con:
            con.execute("UPDATE chains SET body='{}'")
        with patch.object(prod.subprocess, "run", side_effect=AssertionError):
            self.assertIn("Cannot confirm", status())

    def test_missing_paths(self):
        config = json.loads(prod.CONFIG.read_text())
        del config["flo"]["model"]
        prod.CONFIG.write_text(json.dumps(config))
        with self.assertRaisesRegex(prod.PreflightError, "invalid for flo: model.*projects.json"):
            prod.flo_config(["test"], "flo", "fill")

    def test_pipeline(self):
        self.stage("fill")
        marker = self.root / "output/run/fill/2/.done"
        marker.unlink()
        with self.assertRaisesRegex(prod.PreflightError, "Incomplete"):
            self.stage("calibrate")
        marker.touch()
        for action in ("calibrate", "correlations", "merge", "report"):
            with patch.object(prod.subprocess, "run", wraps=subprocess.run) as run:
                reply = self.stage(action)
            if action in ("calibrate", "merge"):
                self.assertEqual(run.call_args.kwargs["timeout"], 1800)
                self.assertIn("Merge complete", reply)
        work = self.root / "output/run"
        for name in ("CnSn.h16.root", "run.root", "report.run.pdf"):
            self.assertGreater((work / name).stat().st_size, 0)
        sent = []
        prod.report_tick(lambda url, data: sent.append((url, data)) or {"accepted": True})
        self.assertTrue(sent[0][0].endswith("/report.run.pdf"))
        self.assertTrue(sent[0][1].startswith(b"%PDF-"))
        with self.assertRaisesRegex(prod.PreflightError, "already exists"):
            self.stage("fill")

    def test_merge_failure_and_retry(self):
        self.stage("fill")
        hadd = self.root / "hadd"
        original = hadd.read_text()
        hadd.write_text('#!/bin/bash\necho partial > "$3"\nexit 1\n')
        with self.assertRaisesRegex(prod.PreflightError, "Merge failed"):
            self.stage("calibrate")
        self.assertFalse((self.root / "output/run/CnSn.h16.root").exists())
        hadd.write_text(original)
        self.stage("calibrate")
        with self.assertRaisesRegex(prod.PreflightError, "already exists"):
            self.stage("calibrate")

    def test_changed_list(self):
        _, token = self.request("/flo flo run fill")
        (self.root / "lists/b").write_text("changed")
        with self.assertRaisesRegex(prod.PreflightError, "changed"):
            self.request("/approve " + token)
        self.assertFalse((self.root / "output").exists())

    ssh = ["bash", "-c", 'bash -c "$1"', "test"]

    def automation_setup(self):
        root = self.root
        (root / "build/CMakeCache.txt").write_text(f"CMAKE_HOME_DIRECTORY:INTERNAL={root}\n")
        for binary, script in {
            "cmake": '[[ "$*" == "--build build -- -j4" ]] && touch rebuilt',
            "sacct": 'cat accounting',
        }.items():
            path = root / binary
            path.write_text("#!/bin/bash\ncd " + str(root) + "\n" + script + "\n")
            path.chmod(0o700)
        (root / "accounting").write_text("123_1|COMPLETED|0:0\n123_2|COMPLETED|0:0\n")
        subprocess.run(["git", "clone", "-q", ".", "upstream"], cwd=root, check=True)
        subprocess.run(["git", "remote", "add", "origin", str(root/"upstream")], cwd=root, check=True)
        subprocess.run(["git", "-c", "user.name=test", "-c", "user.email=test@example.org",
                        "commit", "--allow-empty", "-qm", "new"], cwd=root/"upstream", check=True)

    def automate(self, run, mode=""):
        preview, token = self.request(f"/flo flo {run} auto {mode}".rstrip())
        self.assertIn("cmake --build build -- -j4", preview)
        self.assertIn("Queued", self.request("/approve " + token)[0])

    def tick_until(self, run, state):
        for _ in range(14):
            prod.chain_tick(self.ssh)
            status = self.request(f"/flo flo {run} status")[0]
            if f" · {state} · " in status:
                return status
        self.fail(status)

    def test_build_changes_tracked_script(self):
        self.automation_setup()
        with (self.root / "cmake").open("a") as script:
            script.write('echo "# generated" >> batch/run_fill.sh\n')
        self.automate("dirty")
        status = self.tick_until("dirty", "failed")
        self.assertIn("Tracked changes", status)
        self.assertIn("batch/run_fill.sh", status)
        self.assertFalse((self.root / "output/dirty").exists())

    def test_preview_output_symlink(self):
        self.automation_setup()
        (self.root / "output").symlink_to(self.root / "batch")
        with self.assertRaisesRegex(prod.PreflightError, "output directory is a symlink"):
            self.request("/flo flo first auto")

    def test_auto(self):
        self.automation_setup()
        self.automate("first")
        self.tick_until("first", "complete")
        self.assertTrue((self.root / "rebuilt").exists())
        self.assertTrue((self.root / "output/first/report.first.pdf").exists())
        for mode in ("from", "from-fill", "only"):
            self.automate(mode, mode + " first")
            self.tick_until(mode, "complete")
            work = self.root / "output" / mode
            self.assertTrue((work / (mode + ".root")).exists())
            self.assertEqual((work / "report").exists(), mode != "only")
            self.assertEqual((work / "fill").exists(), mode == "from-fill")

    def test_waiting_run_recovers_and_tracks_delivery(self):
        self.automation_setup()
        self.automate("first")
        self.tick_until("first", "waiting")
        (self.root / "accounting").write_text("123_1|COMPLETED|0:0\n")
        queue = self.root / "squeue"
        queue.write_text("#!/bin/bash\necho 123\n")
        queue.chmod(0o700)
        self.assertEqual(prod.chain_tick(self.ssh), 60)
        marker = self.root / "output/first/fill/2/.done"
        marker.unlink()
        queue.write_text("#!/bin/bash\nexit 0\n")
        for _ in range(5):
            self.assertEqual(prod.chain_tick(self.ssh), 60)
        self.assertIn("missing marker or output for task 2", prod.focused_run()[3])
        self.assertFalse((self.root / "output/first/CnSn.h16.root").exists())
        marker.touch()
        status = self.tick_until("first", "complete")
        self.assertIn("Verified queue and task outputs", status)
        self.assertIn("PDF queued", status)
        prod.report_tick(lambda *_: {"accepted":False})
        self.assertIn("retrying", prod.focused_run()[-1])
        prod.report_tick(lambda *_: {"accepted":True})
        self.assertIn("Telegram accepted", self.request("/flo flo first status")[0])
        _, token = self.request("/flo flo first resend")
        self.assertIn("Queued", self.request("/approve " + token)[0])
        self.assertIn("PDF queued", prod.focused_run()[-1])

    def test_array_without_array_option(self):
        with patch.object(prod.subprocess, "run", side_effect=[
                subprocess.CompletedProcess([], 1, ""),
                subprocess.CompletedProcess([], 0, "123_1|COMPLETED|0:0\n")]) as run:
            self.assertEqual(prod.array_failures(self.ssh, "123", 1), [])
            self.assertNotIn("--array", run.call_args.args[0][-1])

    def test_auto_accounting(self):
        self.automation_setup()
        self.automate("first")
        self.tick_until("first", "waiting")
        (self.root / "accounting").write_text("123_1|COMPLETED|0:0\n")
        self.assertEqual(prod.chain_tick(self.ssh), 60)
        (self.root / "accounting").write_text("123_1|FAILED|1:0\n123_2|FAILED|1:0\n")
        self.assertIn("FAILED", self.tick_until("first", "failed"))
        self.assertFalse((self.root / "output/first/CnSn.h16.root").exists())

    def test_auto_build_diagnosis(self):
        self.automation_setup()
        (self.root / "cmake").write_text(
            "#!/bin/bash\n"
            "echo \"/cvmfs/gcc10-opt/bin/cmake: /lib64/libstdc++.so.6: version 'GLIBCXX_3.4.26' not found\" >&2\n"
            "echo 'gmake: *** [cmake_check_build_system] Error 1' >&2\nexit 1\n")
        self.automate("first")
        status = self.tick_until("first", "failed")
        self.assertIn("libstdc++.so.6 is too old", status)
        self.assertIn("GLIBCXX_3.4.26", status)
        self.assertFalse((self.root / "output/first").exists())
        notices = []
        prod.chain_notify(lambda _, body: notices.append(body["text"]) or {"accepted": True})
        self.assertIn("Load the matching GCC", notices[0])
        sent = []
        prod.report_tick(lambda url, data: sent.append((url, data)) or {"accepted": True})
        self.assertRegex(sent[0][0], r"/ornith-build\.[A-Za-z0-9]{8}\.log$")
        self.assertIn(b"cmake_check_build_system", sent[0][1])
        prod.report_tick(lambda *_: self.fail("Duplicate build log"))

    def test_auto_checks_errors_even_when_cmake_returns_zero(self):
        self.automation_setup()
        (self.root / "cmake").write_text(
            "#!/bin/bash\n"
            "printf '%600000s\\n' ' '\n"
            "echo 'source.cpp:42: error: missing symbol' >&2\n"
            "printf '%600000s\\n' ' '\n"
            "echo '[100%] Built target another_target'\n")
        self.automate("first")
        status = self.tick_until("first", "failed")
        self.assertIn("CMake returned 0", status)
        self.assertIn("outside the readable excerpts", status)
        self.assertFalse((self.root / "output/first").exists())
        self.assertIn("failure", self.request("/buildlog flo")[0])

    def test_build_exit_status_overrides_partial_completion(self):
        self.automation_setup()
        (self.root / "cmake").write_text("#!/bin/bash\necho '[100%] Built target partial'\nexit 2\n")
        self.automate("first")
        self.assertIn("Build failed", self.tick_until("first", "failed"))
        self.assertIn("Build failed", self.request("/buildlog flo")[0])
        self.assertFalse((self.root / "output/first").exists())

    def test_auto_missing_setup_is_not_an_origin_error(self):
        self.automation_setup()
        config = prod.profiles()
        config["flo"]["setup"] = str(self.root / "missing.sh")
        prod.CONFIG.write_text(json.dumps(config))
        with self.assertRaisesRegex(prod.PreflightError, "unreadable setup file.*missing.sh"):
            self.request("/flo flo first auto")
        self.assertFalse((self.root / "rebuilt").exists())
        self.assertIn("No automation recorded", self.request("/flo flo first status")[0])

    def test_sbatch_failure_preserves_successful_build_and_slurm_error(self):
        self.automation_setup()
        (self.root / "cmake").write_text("#!/bin/bash\necho '[100%] Built target flo'\n")
        (self.root / "sbatch").write_text(
            "#!/bin/bash\necho 'token=private' >&2\necho 'sbatch: error: Invalid job array specification' >&2\nexit 1\n")
        self.automate("first")
        status = self.tick_until("first", "failed")
        self.assertIn("Build succeeded", status)
        self.assertIn("Invalid job array", status)
        self.assertNotIn("private", status)
        self.assertNotIn("process.log", status)
        self.assertIn("ornith-submit.", status)
        newer = self.root / "build/ornith-build.xxxxxxxx"
        newer.write_text("different build")
        os.utime(newer, (2000000000, 2000000000))
        reply, _ = self.request("/buildlog flo")
        self.assertIn("Build succeeded", reply)
        self.assertIn("completion message", reply)
        self.assertNotIn(newer.name, reply)
        sent = []
        for _ in range(2):
            prod.report_tick(lambda url, data: sent.append((url, data)) or {"accepted": True})
        self.assertIn("/ornith-submit.", sent[0][0])
        self.assertIn(b"Invalid job array", sent[0][1])
        self.assertNotIn(b"private", sent[0][1])
        self.assertEqual(sent[1][1], b"[100%] Built target flo\n")

    def test_fill_setup_scope_and_errors(self):
        setup = self.root / "setup.sh"
        config = prod.profiles()
        config["flo"]["setup"] = str(setup)
        prod.CONFIG.write_text(json.dumps(config))
        setup.write_text("echo private >&2\nfalse\n")
        with self.assertRaisesRegex(prod.PreflightError, "Environment setup failed before fill"):
            self.stage("fill")
        self.assertFalse((self.root / "output/run").exists())
        setup.write_text("n=77\nscript=wrong\nroot=wrong\nstage=wrong\n")
        self.assertIn("Submitted fill job 123", self.stage("fill"))

    def test_build_setup_failure_and_recovery(self):
        self.automation_setup()
        setup = self.root / "setup.sh"
        config = prod.profiles()
        config["flo"]["setup"] = str(setup)
        prod.CONFIG.write_text(json.dumps(config))
        setup.write_text("echo private\nfalse\n")
        _, token = self.request("/build flo")
        failure, _ = self.request("/approve " + token)
        self.assertIn("CMake did not run", failure)
        self.assertFalse((self.root / "rebuilt").exists())
        sent = []
        prod.report_tick(lambda _, data: sent.append(data) or {"accepted": True})
        self.assertNotIn(b"private", sent[0])
        setup.write_text("export TOOLCHAIN=loaded\n")
        (self.root / "cmake").write_text('#!/bin/bash\n[[ $TOOLCHAIN == loaded ]]\n')
        _, token = self.request("/build flo")
        self.assertIn("Build succeeded", self.request("/approve " + token)[0])
        prod.report_tick(lambda *_: self.fail("Successful build sent a log"))

    def test_auto_stop(self):
        self.automation_setup()
        self.automate("first")
        self.tick_until("first", "waiting")
        self.assertIn("Stopped", self.request("/flo flo first stop")[0])
        prod.chain_tick(self.ssh)
        self.assertIn("stopped", self.request("/flo flo first status")[0])

    def test_interrupted_write_is_not_replayed(self):
        self.automation_setup()
        self.automate("first")
        with prod.closing(prod.chain_db()) as con:
            con.execute("UPDATE chains SET state='running'")
        self.assertIn("Interrupted", self.tick_until("first", "failed"))
        self.assertFalse((self.root / "rebuilt").exists())

    def test_changed_automation_inputs(self):
        self.automation_setup()
        _, token = self.request("/flo flo first auto")
        (self.root / "lists/a").write_text("different")
        with self.assertRaisesRegex(prod.PreflightError, "changed"):
            self.request("/approve " + token)

    def test_partial_array_excludes_even_existing_files(self):
        self.automation_setup()
        (self.root / "accounting").write_text("123_1|COMPLETED|0:0\n123_2|FAILED|1:0\n")
        self.automate("partial")
        status = self.tick_until("partial", "complete")
        self.assertIn("fill tasks [2]", status)
        self.assertIn("correlations tasks [2]", status)
        work = self.root / "output/partial"
        for name in ("CnSn.h16.root", "partial.root"):
            self.assertEqual((work / name).read_text(), "task\n")
        self.assertTrue((work / "report.partial.pdf").exists())

    def test_array_failure_limit(self):
        rows = ["123_1|FAILED|1:0", "123_2|TIMEOUT|0:0", "123_3|COMPLETED|0:0"]
        with patch.object(prod.subprocess, "run") as run:
            run.return_value.returncode = 0
            run.return_value.stdout = "\n".join(rows)
            self.assertEqual(prod.array_failures(self.ssh, "123", 3), [1, 2])
            self.assertIsNone(prod.array_failures(self.ssh, "123", 4))
            run.return_value.stdout += "\n123_4|FAILED|1:0"
            with self.assertRaisesRegex(prod.PreflightError, "3/4"):
                prod.array_failures(self.ssh, "123", 4)

    def ready_at(self, stage):
        self.automation_setup()
        self.automate("first")
        for _ in range(12):
            row = prod.focused_run()
            if row[2] == "ready" and json.loads(row[4])["steps"][0] == stage:
                return
            prod.chain_tick(self.ssh)
        self.fail(row[3])

    def lose_reply(self, stage, timeout=True):
        """Let the remote command succeed but lose its stdout on the way back."""
        real = subprocess.run
        def lost(command, **kwargs):
            result = real(command, **kwargs)
            if kwargs.get("timeout") == 1800 or (stage in ("fill", "correlations") and result.stdout == b"123\n"):
                self.assertEqual(result.returncode, 0)
                if timeout:
                    raise subprocess.TimeoutExpired(command, kwargs["timeout"])
                return subprocess.CompletedProcess(command, 255, b"", b"")
            return result
        with patch.object(prod.subprocess, "run", side_effect=lost):
            self.assertEqual(prod.chain_tick(self.ssh), 15)
        self.assertIn("Retry 1/2", prod.focused_run()[3])

    def fake_rootls(self, code=0):
        path = self.root / "rootls"
        path.write_text(f'#!/bin/bash\ntest -s "$1" || exit 1\nexit {code}\n')
        path.chmod(0o700)

    def test_remerge_from_failed_focus(self):
        self.ready_at("calibrate")
        work = self.root / "output/first"
        original = work / "CnSn.h16.root"
        original.write_text("previous calibration")
        self.tick_until("first", "failed")
        preview, token = self.request("/flo remerge")
        self.assertIn("flo/first", preview)
        self.assertIn("first-remerge", preview)
        self.assertIn("sbatch correlations", preview)
        self.assertNotIn("sbatch fill", preview)
        new = work.with_name("first-remerge")
        self.assertFalse(new.exists())
        self.assertIn("Queued", self.request("/approve " + token)[0])
        self.tick_until("first-remerge", "complete")
        self.assertEqual(original.read_text(), "previous calibration")
        self.assertEqual((new / "CnSn.h16.root").read_text(), "task\ntask\n")
        self.assertTrue((new / "report.first-remerge.pdf").exists())
        with self.assertRaisesRegex(prod.PreflightError, "No failed"):
            self.request("/flo remerge")

    def test_remerge_requires_completed_fill(self):
        self.ready_at("fill")
        with prod.closing(prod.chain_db()) as con:
            con.execute("UPDATE chains SET state='failed'")
        with self.assertRaisesRegex(prod.PreflightError, "complete fill"):
            self.request("/flo remerge")

    def test_resume_legacy_published_calibration(self):
        self.ready_at("calibrate")
        self.lose_reply("calibrate")
        work = self.root / "output/first"
        calibration = work / "CnSn.h16.root"
        original = calibration.stat().st_ino
        data = json.loads(prod.focused_run()[4])
        data.pop("recover")
        data.pop("ssh_retries")
        with prod.closing(prod.chain_db()) as con:
            con.execute("UPDATE chains SET state='failed',body=?,detail='calibrate · SSH connection lost.'",
                        (json.dumps(data),))
        self.fake_rootls()
        preview, token = self.request("/flo flo first resume")
        self.assertIn("rootls", preview)
        self.assertIn("calibrate → correlations → merge → report", preview)
        self.assertEqual(prod.focused_run()[2], "failed")
        self.assertIn("Resuming", self.request("/approve " + token)[0])
        self.assertIn("already handled", self.request("/approve " + token)[0])
        self.tick_until("first", "complete")
        self.assertEqual(calibration.stat().st_ino, original)
        self.assertEqual(len(list(work.glob("calibrate.*.log"))), 1)

    def test_retry_lost_submission_uses_job_receipt(self):
        self.ready_at("fill")
        self.lose_reply("fill", timeout=False)
        (self.root / "sbatch").write_text("#!/bin/bash\nexit 99\n")
        self.assertEqual(prod.chain_tick(self.ssh), 60)
        self.assertEqual(prod.focused_run()[2], "waiting")
        self.assertEqual(json.loads(prod.focused_run()[4])["job"], "123")

    def test_missing_submission_receipt_stops(self):
        self.ready_at("correlations")
        self.lose_reply("correlations")
        (self.root / "output/first/correlations/.ornith-job").unlink()
        prod.chain_tick(self.ssh)
        self.assertIn("Submission uncertain", prod.focused_run()[3])
        self.assertEqual(prod.focused_run()[2], "failed")

    def test_retry_published_root_requires_validation(self):
        self.ready_at("calibrate")
        self.lose_reply("calibrate")
        self.fake_rootls(1)
        prod.chain_tick(self.ssh)
        self.assertEqual(prod.focused_run()[2], "failed")
        self.assertIn("rootls", prod.focused_run()[3])
        self.assertFalse((self.root / "output/first/correlations").exists())

    def interrupted_seed(self):
        self.automation_setup()
        self.automate("first")
        self.tick_until("first", "complete")
        self.automate("second", "from-fill first")
        prod.chain_tick(self.ssh)
        prod.chain_tick(self.ssh)
        self.assertEqual(json.loads(prod.focused_run()[4])["steps"][0], "seed")
        self.lose_reply("seed")
        self.assertIn("execution (1800s limit)", prod.focused_run()[3])
        return self.root / "output/second/fill"

    def test_resume_legacy_partial_seed(self):
        fill = self.interrupted_seed()
        original = (fill / "1/calib.root").stat().st_ino
        (fill / "2/.done").unlink()
        partial = fill / "2/calib.root"
        partial.write_bytes(b"ta")
        with patch.object(prod.subprocess, "run", side_effect=subprocess.TimeoutExpired("ssh", 60)):
            prod.chain_tick(self.ssh)
            prod.chain_tick(self.ssh)
        self.assertEqual(prod.focused_run()[2], "failed")
        preview, token = self.request("/flo flo second resume")
        self.assertIn("finish interrupted copies", preview)
        self.assertEqual(partial.read_bytes(), b"ta")
        self.request("/approve " + token)
        with patch.object(prod.subprocess, "run", wraps=subprocess.run) as calls:
            prod.chain_tick(self.ssh)
            self.assertEqual([c.kwargs["timeout"] for c in calls.call_args_list], [300, 1800])
        self.assertEqual((fill / "1/calib.root").stat().st_ino, original)
        self.assertEqual(partial.read_bytes(), b"task\n")
        self.assertEqual((fill / "2/calib.root.~1~").read_bytes(), b"ta")
        self.assertTrue((fill / "2/.done").exists())
        self.tick_until("second", "complete")

    def test_retry_seed_missing_task(self):
        fill = self.interrupted_seed()
        (fill / "2").rename(fill.parent / "saved")
        self.tick_until("second", "complete")
        self.assertEqual((fill / "2/calib.root").read_bytes(), b"task\n")

    def test_retry_seed_rejects_bad_completed_copy(self):
        fill = self.interrupted_seed()
        target = fill / "1/calib.root"
        target.write_bytes(b"ta")
        prod.chain_tick(self.ssh)
        self.assertEqual(prod.focused_run()[2], "failed")
        self.assertIn("differs", prod.focused_run()[3])
        self.assertEqual(target.read_bytes(), b"ta")

    def test_retry_seed_rejects_symlink(self):
        fill = self.interrupted_seed()
        (fill / "2").rename(fill.parent / "saved")
        (fill / "2").symlink_to(fill.parent / "saved")
        prod.chain_tick(self.ssh)
        self.assertEqual(prod.focused_run()[2], "failed")
        self.assertIn("Incomplete stage", prod.focused_run()[3])

    def test_retry_budget_and_explicit_resume(self):
        self.ready_at("calibrate")
        with patch.object(prod.subprocess, "run", side_effect=subprocess.TimeoutExpired("ssh", 60)):
            self.assertEqual(prod.chain_tick(self.ssh), 15)
            self.assertEqual(prod.chain_tick(self.ssh), 60)
            prod.chain_tick(self.ssh)
        self.assertEqual(prod.focused_run()[2], "failed")
        self.assertIn("retries exhausted", prod.focused_run()[3])
        _, token = self.request("/flo flo first resume")
        self.request("/approve " + token)
        self.tick_until("first", "complete")

    def test_resume_rejects_changed_input_before_approval(self):
        self.ready_at("calibrate")
        with patch.object(prod, "flo_handle", side_effect=prod.PreflightError("Merge failed")):
            prod.chain_tick(self.ssh)
        self.assertEqual(prod.focused_run()[2], "failed")
        _, token = self.request("/flo flo first resume")
        (self.root / "output/first/fill/1/calib.root").write_text("changed data")
        with self.assertRaisesRegex(prod.PreflightError, "changed"):
            self.request("/approve " + token)
        self.assertEqual(prod.focused_run()[2], "failed")
        self.assertFalse((self.root / "output/first/CnSn.h16.root").exists())

    def test_locked_checkout_cannot_overlap_retry(self):
        import fcntl
        self.ready_at("build")
        fd = os.open(self.root, os.O_RDONLY)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            self.assertEqual(prod.chain_tick(self.ssh), 15)
            self.assertFalse((self.root / "rebuilt").exists())
        finally:
            os.close(fd)
        prod.chain_tick(self.ssh)
        self.assertTrue((self.root / "rebuilt").exists())
