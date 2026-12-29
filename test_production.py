import json
import os
import subprocess
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import production as prod


class ProductionTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        base = Path(tmp.name)
        self.repo = base / "project"
        self.repo.mkdir()
        self.script = self.repo / "batch/run.sh"
        self.script.parent.mkdir()
        self.script.write_text(
            "#!/bin/bash\n#SBATCH -a 1-289\n##SBATCH -w ignored\necho done\n"
        )
        self.out = self.repo / "output/run42"
        self.out.mkdir(parents=True)
        (self.repo / ".gitignore").write_text("/output/\n")
        self.git("init", "-q", "-b", "main")
        self.git("add", ".")
        self.git("commit", "-qm", "initial")
        self.log = base / "args"
        stub = base / "sbatch"
        stub.write_text(
            f'#!/bin/sh\ncat "$2" > {self.log}.script\necho "$1 ${{2##*/}} $3" >> {self.log}\necho 12345\n'
        )
        stub.chmod(0o700)
        cfg = base / "projects.json"
        cfg.write_text(
            json.dumps({"bmn": {"host": "hpc", "directory": str(self.repo)}})
        )
        self.enterContext(patch.object(prod, "CONFIG", cfg))
        self.enterContext(patch.object(prod, "DB", base / "db"))
        self.enterContext(
            patch.dict(os.environ, PATH=str(base) + ":" + os.environ["PATH"])
        )
        self.submit = "/submit bmn run.sh run42"

    def git(self, *args):
        return subprocess.check_output(
            ["git", "-c", "user.name=Test", "-c", "user.email=test@example.org", *args],
            cwd=self.repo,
            text=True,
        ).strip()

    def request(self, prompt):
        return prod.handle(prompt, "hpc", ["bash", "-c"])

    def test_new_output(self):
        self.out.rmdir()
        _, token = self.request(self.submit)
        self.assertFalse(self.out.exists())
        self.assertIn("Submitted job", self.request("/approve " + token)[0])
        self.assertTrue(self.out.is_dir())

    def test_submit_once(self):
        (self.out / "other.root").write_bytes(b"input")
        text, token = self.request(self.submit)
        self.assertIn("1-289", text)
        self.assertNotIn("ignored", text)
        self.assertFalse(self.log.exists())
        for _ in range(2):
            self.request("/approve " + token)
        self.assertEqual(self.log.read_text(), "--parsable run.sh run42\n")
        with self.assertRaises(prod.PreflightError):
            self.request(self.submit)

    def test_blocked(self):
        (self.out / "268").mkdir()
        with self.assertRaisesRegex(prod.PreflightError, "Existing"):
            self.request(self.submit)
        for prompt in (
            "/submit bmn ../run.sh out",
            "/submit bmn run.sh ../oops",
            "/submit bmn *.sh out",
        ):
            self.assertIsNone(self.request(prompt)[1])

    def test_changed(self):
        _, token = self.request(self.submit)
        self.script.write_text("changed")
        self.git("commit", "-qam", "changed")
        self.assertIn("unconfirmed", self.request("/approve " + token)[0])
        self.assertFalse(self.log.exists())

    def test_reject_expire(self):
        _, token = self.request(self.submit)
        self.request("/reject " + token)
        self.request("/approve " + token)
        with patch.object(prod.time, "time", return_value=1):
            _, token = self.request(self.submit)
        self.request("/approve " + token)
        self.assertFalse(self.log.exists())

    @unittest.skipUnless(shutil.which("cmake"), "requires cmake")
    def test_build(self):
        (self.repo / "CMakeLists.txt").write_text(
            "cmake_minimum_required(VERSION 3.15)\nproject(test NONE)\n"
            "add_custom_target(marker ALL COMMAND ${CMAKE_COMMAND} -E touch built)\n"
        )
        subprocess.run(["cmake", "-S", ".", "-B", "build"], cwd=self.repo,
                       check=True, capture_output=True)
        text, token = self.request("/build bmn")
        self.assertIn("cmake --build build -- -j4", text)
        marker = self.repo / "build/built"
        self.assertFalse(marker.exists())
        self.assertIn("Build succeeded", self.request("/approve " + token)[0])
        self.assertTrue(marker.exists())
        _, token = self.request("/build bmn")
        marker.unlink()
        self.git("commit", "--allow-empty", "-qm", "new head")
        self.assertIn("unconfirmed", self.request("/approve " + token)[0])
        self.assertFalse(marker.exists())

    def test_buildlog_read_and_redaction(self):
        log = self.repo / "build/ornith-build.S982yGBD"
        log.parent.mkdir()
        log.write_bytes(b"token=private\nhttps://user:private@host/path\n" +
                        b"x\n" * (prod.LOG_LIMIT // 2) +
                        b"\xff\x1b[31mld: undefined reference to foo\x1b[0m\n")
        reply, token = self.request("/buildlog bmn " + log.name)
        self.assertIsNone(token)
        self.assertIn("Linking failed", reply)
        self.assertIn("First and last", reply)
        sent = []
        prod.report_tick(lambda _, data: sent.append(data) or {"accepted": True})
        self.assertIn(b"middle of build log omitted", sent[0])
        self.assertIn(b"undefined reference", sent[0])
        self.assertNotIn(b"private", sent[0])
        self.assertNotIn(b"\x1b", sent[0])

    def test_latest_buildlog_before_upgrade(self):
        build = self.repo / "build"
        build.mkdir()
        older = build / "ornith-build.zzzzzzzz"
        older.write_text("old\n")
        os.utime(older, (1, 1))
        latest = build / "ornith-build.Abcde123"
        latest.write_text("[100%] Built target flo\n")
        (build / "ornith-build.secret12").symlink_to(self.script)
        (build / "ornith-build.bad.name").write_text("private\n")
        reply, _ = self.request("Did BMN build successfully?")
        self.assertIn(latest.name, reply)
        self.assertIn("appears successful", reply)
        sent = []
        prod.report_tick(lambda url, data: sent.append(data) or {"accepted": True})
        self.assertEqual(sent, [b"[100%] Built target flo\n"])

    def test_buildlog_path_limits(self):
        command = "/buildlog bmn "
        with patch.object(prod.subprocess, "run") as run:
            for bad in ("../ornith-build.S982yGBD", "CMakeCache.txt", "ornith-build.S982yGBD;id"):
                with self.assertRaises(prod.PreflightError):
                    self.request(command + bad)
            run.assert_not_called()
        log = self.repo / "build/ornith-build.S982yGBD"
        log.parent.mkdir()
        log.symlink_to(self.script)
        self.assertIn("Could not read", self.request(command + log.name)[0])
        prod.report_tick(lambda *_: self.fail("Unexpected attachment"))

    def test_build_timeout_with_partial_log(self):
        log = self.repo / "build/ornith-build.S982yGBD"
        log.parent.mkdir()
        log.write_text("Disk quota exceeded\n")
        real_run = subprocess.run
        def timeout(args, **kwargs):
            if kwargs["timeout"] == 540:
                raise subprocess.TimeoutExpired(args, 540, output=b"build/ornith-build.S982yGBD\n")
            return real_run(args, **kwargs)
        profile = prod.settings(prod.profiles(), "bmn", "hpc", "")
        with patch.object(prod.subprocess, "run", side_effect=timeout):
            reply = prod.query(["bash", "-c"], profile, "build", "", "snapshot")
        self.assertIn("Status unknown", reply)
        self.assertIn("storage quota", reply)

    def test_pull_collision(self):
        upstream = self.repo.parent / "upstream"
        self.git("clone", "-q", str(self.repo), str(upstream))
        self.git("remote", "add", "origin", str(upstream))
        (upstream / "data").write_text("remote")
        self.git("-C", str(upstream), "add", "data")
        self.git("-C", str(upstream), "commit", "-qm", "update")
        (self.repo / "data").write_text("local")
        _, token = self.request("/pull bmn")
        with self.assertRaisesRegex(prod.PreflightError, "Fast-forward refused"):
            self.request("/approve " + token)
        self.assertEqual((self.repo / "data").read_text(), "local")

    def test_pull_preflight_causes(self):
        with self.assertRaisesRegex(prod.PreflightError, "No Git remote"):
            self.request("/pull bmn")
        upstream = self.repo.parent / "upstream"
        self.git("clone", "-q", str(self.repo), str(upstream))
        self.git("remote", "add", "origin", str(upstream))
        self.git("checkout", "-qb", "unpublished")
        with self.assertRaisesRegex(prod.PreflightError, "no branch matching unpublished"):
            self.request("/pull bmn")
        self.git("checkout", "-q", "--detach")
        with self.assertRaisesRegex(prod.PreflightError, "HEAD is detached"):
            self.request("/pull bmn")

    def test_git_remote_error_does_not_relay_credentials(self):
        for error, expected in (
            ("could not read Username", "authentication failed"),
            ("Permission denied (publickey)", "authentication failed"),
            ("Could not resolve host", "hostname"),
            ("Host key verification failed", "host key"),
            ("connection timed out", "could not connect"),
            ("other", "non-interactive Git"),
        ):
            response = subprocess.CompletedProcess([], 27, "", error + " https://user:private@example.com")
            with patch.object(prod.subprocess, "run", return_value=response):
                with self.assertRaisesRegex(prod.PreflightError, expected) as raised:
                    self.request("/pull bmn")
            self.assertNotIn("private", str(raised.exception))

    def test_pull(self):
        (self.repo / "notes").write_text("keep")
        upstream = self.repo.parent / "upstream"
        self.git("clone", "-q", str(self.repo), str(upstream))
        self.git("remote", "add", "origin", str(upstream))
        self.git("-C", str(upstream), "commit", "--allow-empty", "-qm", "update")
        old = self.git("rev-parse", "HEAD")
        _, token = self.request("/pull bmn")
        self.assertEqual(self.git("rev-parse", "HEAD"), old)
        self.request("/approve " + token)
        self.assertEqual(
            self.git("rev-parse", "HEAD"),
            self.git("-C", str(upstream), "rev-parse", "HEAD"),
        )

        self.assertEqual((self.repo / "notes").read_text(), "keep")

    def test_registration(self):
        prod.CONFIG.unlink()
        text, token = self.request(
            f"Register a project called bmn located at {self.repo} on my cluster."
        )
        self.assertIn("1 batch", text)
        self.assertFalse(prod.CONFIG.exists())
        self.request("/approve " + token)
        self.assertEqual(
            prod.profiles(), {"bmn": {"host": "hpc", "directory": str(self.repo)}}
        )
        self.assertEqual(prod.CONFIG.stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.request("/scripts bmn")[0], "run.sh")
        self.assertIn(str(self.repo), self.request("/project bmn")[0])
        self.assertIsNone(self.request(f"/addproject bmn {self.repo}")[1])

    def test_remove_offline(self):
        _, token = self.request("/removeproject bmn")
        self.request("/reject " + token)
        self.assertIn("bmn", prod.profiles())
        _, token = self.request("/removeproject bmn")
        with patch.object(prod.subprocess, "run") as run:
            self.request("/approve " + token)
            run.assert_not_called()
        self.assertEqual(prod.profiles(), {})
        self.assertTrue(self.script.exists())

    def test_add_recheck(self):
        _, token = self.request(f"/addproject second {self.repo}")
        self.git("commit", "--allow-empty", "-qm", "changed")
        self.assertIn("changed", self.request("/approve " + token)[0])
        self.assertNotIn("second", prod.profiles())
        _, token = self.request(f"/addproject second {self.repo}")
        self.request("/approve " + token)
        self.assertEqual(set(prod.profiles()), {"second", "bmn"})

    def test_invalid_projects(self):
        for path in (
            "../relative",
            "/tmp/../bad",
            "/tmp/a;date",
            str(self.repo / "batch"),
        ):
            with self.assertRaises(prod.PreflightError):
                self.request("/addproject test " + path)
        prod.CONFIG.write_text("{")
        with self.assertRaises(prod.PreflightError):
            self.request("/removeproject bmn")
        self.assertEqual(prod.CONFIG.read_text(), "{")

    def test_generated_scripts(self):
        batch = self.script.parent
        generated = batch / "run_fill.sh"
        generated.write_text("#!/bin/bash\n#SBATCH -a 1-10\necho generated\n")
        (batch / "run_correlations.sh").write_text("#!/bin/bash\n")
        (self.repo / ".git/info/exclude").write_text("batch/run_correlations.sh\n")
        (batch / "link.sh").symlink_to(generated)
        listing, _ = self.request("/scripts bmn")
        self.assertIn("run_correlations.sh [untracked]", listing)
        self.assertIn("run_fill.sh [untracked]", listing)
        self.assertNotIn("link.sh", listing)
        cmd = "/submit bmn run_fill.sh run42"
        preview, token = self.request(cmd)
        self.assertIn("Untracked script", preview)
        self.assertIn("1-10", preview)
        generated.write_text("#!/bin/bash\necho regenerated\n")
        self.request("/approve " + token)
        self.assertFalse(self.log.exists())
        _, token = self.request(cmd)
        self.request("/approve " + token)
        self.assertEqual(self.log.read_text(), "--parsable run_fill.sh run42\n")
        self.assertEqual(
            Path(str(self.log) + ".script").read_text(), generated.read_text()
        )

    def test_login_banner(self):
        (self.script.parent / "run_fill.sh").write_text("echo test")
        ssh = ["bash", "-c", 'echo Welcome; bash -c "$1"; echo Goodbye', "test"]
        head, scripts = prod.inspect_project(ssh, str(self.repo))
        self.assertEqual(head, self.git("rev-parse", "HEAD"))
        self.assertIn("run_fill.sh [untracked]", scripts)

    def test_inspection_errors(self):
        for code, reason in [
            (255, "SSH failed"),
            (41, "Cannot enter"),
            (45, "Git HEAD"),
            (46, "Cannot list"),
        ]:
            with (
                patch.object(
                    subprocess,
                    "run",
                    return_value=subprocess.CompletedProcess([], code, "", "private"),
                ),
                self.assertRaisesRegex(prod.PreflightError, reason),
            ):
                prod.inspect_project(["ssh", "hpc"], str(self.repo))

    def test_monitor_formats(self):
        for raw in (
            "<p>Unhealthy nodes: ncx113, ncx111</p>",
            '{"unhealthy_nodes":["ncx111","ncx113"]}',
            "<pre>#SBATCH --exclude=ncx111,ncx113</pre>",
        ):
            self.assertEqual(prod.parse_monitor(raw), ["ncx111", "ncx113"])
        self.assertEqual(prod.parse_monitor("Unhealthy nodes: none"), [])
        for raw in (
            "login",
            "Unhealthy nodes: ncx111;id",
            "Unhealthy nodes: ncx111\nUnhealthy nodes: ncx222",
        ):
            with self.assertRaises(prod.PreflightError):
                prod.parse_monitor(raw)

    def test_unhealthy_fetch(self):
        with patch.object(
            subprocess,
            "run",
            return_value=subprocess.CompletedProcess([], 0, b'["ncx111"]'),
        ):
            text, _ = prod.handle("/unhealthy", "ncx", ["ssh", "ncx"])
            self.assertIn("ncx111", text)
            with self.assertRaises(prod.PreflightError):
                self.request("/unhealthy")

    def test_exclusion_args(self):
        stub = self.log.parent / "sbatch"
        stub.write_text(f'#!/bin/sh\necho "$2 $4" > {self.log}\necho 12345\n')
        self.script.write_text("#!/bin/bash\n#SBATCH -x ncx112\n")
        self.git("commit", "-qam", "exclude")
        with patch.object(prod, "unhealthy", return_value=["ncx111"]) as fetch:
            preview, token = self.request(self.submit + " --exclude-unhealthy")
            self.assertIn("--exclude=ncx111,ncx112", preview)
            self.assertFalse(self.log.exists())
            self.request("/approve " + token)
            self.assertEqual(fetch.call_count, 2)
            self.assertEqual(
                self.log.read_text().strip(), "--exclude=ncx111,ncx112 run42"
            )

    def test_health_change(self):
        with patch.object(prod, "unhealthy", side_effect=[[], ["ncx111"]]):
            _, token = self.request(self.submit + " --exclude-unhealthy")
            self.assertIn("changed", self.request("/approve " + token)[0])
        self.assertFalse(self.log.exists())

    def test_monitor_failure(self):
        with (
            patch.object(
                prod, "unhealthy", side_effect=prod.PreflightError("unavailable")
            ),
            self.assertRaises(prod.PreflightError),
        ):
            self.request(self.submit + " --exclude-unhealthy")
        self.assertFalse(self.log.exists())

    def test_hostlist_download(self):
        for raw in (
            "ncx[111-112,115]",
            "ncx111\nncx112\nncx115\n",
            "ncx111, ncx112, ncx115",
        ):
            self.assertEqual(prod.parse_monitor(raw), ["ncx111", "ncx112", "ncx115"])
        for raw in (
            "ncx[111-000]",
            "ncx[000-999]",
            "ncx111,invalid",
            "",
            '<button aria-label="Download the unhealthy hostlist"></button>',
        ):
            with self.assertRaises(prod.PreflightError):
                prod.parse_monitor(raw)

    def test_listbad_response(self):
        sample = '["ncx113","ncx123","ncx143","ncx159","ncx187"]'
        self.assertEqual(
            prod.exclusions([], prod.parse_monitor(sample)),
            "ncx113,ncx123,ncx143,ncx159,ncx187",
        )
        self.assertEqual(prod.parse_monitor("[]"), [])
        for invalid in ('["ncx113", null]', '{"error":"unavailable"}', '["ncx113"'):
            with self.assertRaises(prod.PreflightError):
                prod.parse_monitor(invalid)

    @patch.dict(os.environ, NCX_HOST="ncx", NCX_HOSTLIST_URL="")
    def test_default_endpoint(self):
        sample = b'["ncx113","ncx123","ncx143","ncx159","ncx187"]'
        with patch.object(subprocess, "run") as run:
            run.return_value = subprocess.CompletedProcess([], 0, sample)
            self.assertEqual(prod.unhealthy(["ssh", "ncx"]), json.loads(sample))
            self.assertTrue(
                run.call_args.args[0][-1].endswith(
                    "https://bmn.jinr.int/cluster_inspector/api/v1/run_list/listbad"
                )
            )
            run.return_value.stdout = b"[]"
            self.assertEqual(prod.unhealthy(["ssh", "ncx"]), [])
            run.return_value.stdout = b"<html>Login</html>"
            with self.assertRaises(prod.PreflightError):
                prod.unhealthy(["ssh", "ncx"])

    def test_english_pull_preview(self):
        upstream = self.repo.parent / "upstream"
        self.git("clone", "-q", str(self.repo), str(upstream))
        self.git("remote", "add", "origin", str(upstream))
        self.git("-C", str(upstream), "commit", "--allow-empty", "-qm", "update")
        prod.CONFIG.write_text(json.dumps({"ncx_flo": prod.profiles()["bmn"]}))
        old = self.git("rev-parse", "HEAD")
        text = "Update the ncx-flo project on the cluster from git"
        self.assertEqual(prod.normalize(text), "/pull ncx-flo")
        reply, token = self.request(text)
        self.assertIn("Fast-forward", reply)
        self.assertTrue(token)
        self.assertEqual(old, self.git("rev-parse", "HEAD"))
        self.request("/approve " + token)
        self.assertNotEqual(old, self.git("rev-parse", "HEAD"))

    def test_english_requests(self):
        self.assertEqual(prod.normalize("Please rebuild the bmn project."), "/build bmn")
        for prompt in ("Read the latest build log for ncx-flo", "Did ncx-flo build successfully?",
                       "Did the build for ncx-flo succeed?"):
            self.assertEqual(prod.normalize(prompt), "/buildlog ncx-flo")
        self.assertEqual(prod.normalize("Start the full pipeline for bmn as run43 from run42"),
                         "/flo bmn run43 auto from run42")
        for prompt in ("Don't update bmn", "Update bmn and delete files", "How do I pull bmn?"):
            self.assertEqual(prod.normalize(prompt), prompt)
