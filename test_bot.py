import os
import tempfile
import unittest
from unittest.mock import patch
from fastapi.testclient import TestClient
import relay
import worker


class TestBot(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        env = patch.dict(os.environ, QUEUE_DB=tmp.name+"/db", WORKER_TOKEN="a"*48,
                         RELAY_URL="http://testserver")
        env.start()
        self.addCleanup(env.stop)
        relay.initialize()
        self.client = TestClient(relay.app)
        self.client.headers["authorization"] = "Bearer "+"a"*48

    def send(self, i, text, user=7):
        relay.ingest({"update_id": i, "message": {"from":{"id":user},
            "chat":{"id":user, "type":"private"}, "text":text}}, 7)

    def test_chat(self):
        self.send(1, "hello")
        self.send(1, "duplicate")
        relay.initialize()
        job = self.client.post("/poll").json()
        self.assertEqual(job["prompt"], "hello")
        self.assertEqual(self.client.post("/poll").json(), {})
        def mock_post(url, data, token=None):
            if url.endswith("/api/chat"):
                self.assertEqual(data["messages"][-1]["content"], "hello")
                return {"message":{"content":"hi"}}
            return self.client.post("/result", json=data).json()
        with patch.object(worker, "post", mock_post):
            worker.process(job)
        with relay.closing(relay.db()) as con:
            self.assertEqual(con.execute("SELECT reply FROM jobs").fetchall(), [("hi",)])

    def test_auth_cancel(self):
        self.send(1, "other", 8)
        self.assertEqual(self.client.post("/poll").json(), {})
        self.send(2, "query")
        self.assertEqual(self.client.post("/poll", headers={"Authorization":"Bearer bad"}).status_code,401)
        job = self.client.post("/poll").json()
        self.send(3, "/cancel")
        self.assertFalse(self.client.post("/result",json=dict(job,reply="late")).json()["accepted"])

    def test_disconnect(self):
        self.send(1, "retry")
        job = self.client.post("/poll").json()
        with relay.closing(relay.db()) as con:
            con.execute("UPDATE jobs SET until_ts=0")
        retry = self.client.post("/poll").json()
        self.assertNotEqual(job["lease"], retry["lease"])
        self.assertFalse(self.client.post("/result",json=dict(job,reply="late")).json()["accepted"])

    def test_telegram_loop(self):
        import asyncio
        import httpx
        original = httpx.AsyncClient
        sent = []
        def telegram(request):
            import json
            body = json.loads(request.content)
            if request.url.path.endswith("/sendMessage"):
                sent.append(body)
                raise asyncio.CancelledError
            return httpx.Response(200,json={"result":[{"update_id":10, "message":{
                "chat":{"type":"private","id":7},"from":{"id":7},"text":"/status"}}]})
        def fake(**kwargs):
            return original(transport=httpx.MockTransport(telegram), **kwargs)
        with patch.dict(os.environ, OWNER_ID="7", BOT_TOKEN="fake"), patch.object(httpx,"AsyncClient",fake):
            with self.assertRaises(asyncio.CancelledError):
                asyncio.run(asyncio.wait_for(relay.telegram(), timeout=2))
        self.assertEqual(sent[0]["chat_id"],7)
        self.assertIn("offline",sent[0]["text"])
