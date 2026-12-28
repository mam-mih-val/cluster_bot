import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

import manual_update
import relay


class ManualUpdates(unittest.TestCase):
    def setUp(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.dict(os.environ, QUEUE_DB=tmp + "/db", WORKER_TOKEN="secret",
                                    XDG_STATE_HOME=tmp))
        self.state = Path(tmp) / "ornith"
        self.state.mkdir()
        relay.initialize()
        self.client = TestClient(relay.app, headers={"authorization": "Bearer secret"})
        self.owner = {"from": {"id": 7}, "chat": {"id": 7, "type": "private"}}

    def send(self, text):
        relay.ingest({"update_id": 1, "message": dict(self.owner, text=text)}, 7)
        with relay.closing(relay.db()) as con:
            return con.execute("SELECT approval FROM jobs WHERE id=1").fetchone()[0]

    def decide(self, token, decision="approve"):
        relay.ingest({"update_id": 2, "callback_query": {
            "from": self.owner["from"], "message": self.owner,
            "data": f"/{decision} {token}"}}, 7)

    def post(self, role, action, data=None):
        response = self.client.post(f"/bot-update/{role}/{action}", json=data or {})
        response.raise_for_status()
        return response.json()

    def test_both(self):
        token = self.send("/updatebot")
        self.assertFalse(self.post("vps", "claim"))
        self.decide(token)
        for role in ("pc", "vps"):
            claim = self.post(role, "claim")
            self.assertTrue(claim["token"])
            self.assertFalse(self.post(role, "claim"))
            for _ in range(2):
                self.post(role, "finish", dict(claim, revision="a"*40))
        with relay.closing(relay.db()) as con:
            self.assertEqual(con.execute("SELECT count(*) FROM notices").fetchone()[0], 2)

    def test_reject(self):
        self.decide(self.send("/updatebot both"), "reject")
        self.assertFalse(self.post("pc", "claim"))
        self.assertFalse(self.post("vps", "claim"))

    def test_vps_service(self):
        self.decide(self.send("/updatebot vps"))
        self.assertFalse(self.post("pc", "claim"))
        (self.state / "vps.revision").write_text("b"*40)
        with (patch.object(manual_update, "post", self.post),
              patch.object(manual_update.subprocess, "run") as start,
              patch.object(manual_update.subprocess, "check_output", return_value="b"*40)):
            manual_update.check("vps")
            start.assert_called_once_with(["systemctl", "--user", "start", "ornith-update@vps.service"], check=True)
        with relay.closing(relay.db()) as con:
            self.assertEqual(con.execute("SELECT status FROM bot_updates").fetchone()[0], "installed " + "b"*12)

    def test_worker_failure(self):
        import production
        self.decide(self.send("/updatebot pc"))
        with (patch.object(production, "DB", self.state / "approvals.db"),
              patch.object(manual_update, "post", self.post),
              patch.object(manual_update.subprocess, "run", side_effect=OSError)):
            manual_update.check("worker")
        with relay.closing(relay.db()) as con:
            self.assertEqual(con.execute("SELECT status FROM bot_updates").fetchone()[0], "failed")
