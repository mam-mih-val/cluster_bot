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
if [[ {stage} == correlations ]]; then test -s "$FLO_CALIB_FILE"; fi
echo task > "$out/{file}"
""")
        scripts = {
            "build/flo": "true",
            "sbatch": """if [[ $2 == --array=1-2 ]]; then
  for i in 1 2; do SLURM_ARRAY_TASK_ID=$i bash "$3" "$4"; done
else
  [[ $2 == --cpus-per-task=32 ]]
  bash
fi
echo 123""",
            "hadd": '[[ "$1 $2" == "-j 32" ]] && cat $(cat "${4#@}") > "$3"',
            "process": """test -s "$1" && test -s "$2"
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

    def test_pipeline(self):
        self.stage("fill")
        marker = self.root / "output/run/fill/2/.done"
        marker.unlink()
        with self.assertRaisesRegex(prod.PreflightError, "Incomplete"):
            self.stage("calibrate")
        marker.touch()
        for action in ("calibrate", "correlations", "merge", "report"):
            self.stage(action)
        sent = []
        prod.report_tick(lambda url, data: sent.append((url, data)) or {"accepted": True})
        self.assertTrue(sent[0][0].endswith("/report.pdf"))
        self.assertTrue(sent[0][1].startswith(b"%PDF-"))
        with self.assertRaisesRegex(prod.PreflightError, "already exists"):
            self.stage("fill")

    def test_changed_list(self):
        _, token = self.request("/flo flo run fill")
        (self.root / "lists/b").write_text("changed")
        with self.assertRaisesRegex(prod.PreflightError, "changed"):
            self.request("/approve " + token)
        self.assertFalse((self.root / "output").exists())
