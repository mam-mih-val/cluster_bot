import json
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import Mock, patch

import personal
import providers
from test_personal import workbook


class ProviderTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(personal, "DB", root / "personal.db"))
        self.con = self.enterContext(closing(personal.database()))

    def upload(self, labels, account="main", scan=None):
        raw = workbook([["Date", "Description", "Amount"]] +
                       [["2026-01-02", label, -123.45] for label in labels])
        return personal.import_statement(self.con, raw, "RUB", account, scan=scan)

    def cmd(self, text, ask=None):
        return personal.accountant(self.con, text.split(), None,
                                   scan=lambda con, scope: providers.scan(con, ask, None, scope))

    def model(self, prompt, items, schema):
        self.assertLessEqual(len(items), providers.BATCH)
        self.assertNotIn("12345", json.dumps(items))
        self.assertNotIn("main", json.dumps(items))
        return json.dumps({"results": [
            dict(id=r["id"], provider="sunflower", category="dining", confident=True)
            for r in items]})

    def test_resumable_whole_ledger(self):
        labels = ["Sunflower outlet" + chr(i+97) + chr(j+97) for i in range(5) for j in range(10)]
        self.upload(labels + [labels[0], "Dixy", "Internal transfer"])
        self.upload([labels[0], "Yandex Go"], "second")
        progress = Mock(side_effect=[True, False])
        self.assertIn("stopped", providers.scan(self.con, self.model, progress))
        self.assertEqual(self.con.execute("SELECT count(*) FROM provider_cache").fetchone()[0], 8)
        with closing(personal.database()) as other:
            model = Mock(side_effect=self.model)
            self.assertIn("52 purchases", providers.scan(other, model, None))
            self.assertEqual(model.call_count, 13)
        unused = Mock()
        self.cmd("/classify", unused)
        unused.assert_not_called()
        self.cmd("/ledger")
        path = personal.DB.with_name("providers.json")
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(len(json.loads(path.read_text())), 52)
        self.assertNotIn("123.45", path.read_text())
        personal.reset_books(self.con, 99)
        self.cmd("/ledger")
        self.assertEqual(json.loads(path.read_text()), [])

    def test_group_answer_and_protections(self):
        def unsure(prompt, items, schema):
            return self.model(prompt, items, schema).replace("true", "false")
        reply = self.upload(["Sunflower North", "Sunflower South", "Dixy"],
                            scan=lambda con, scope: providers.scan(con, unsure, None, scope))
        self.assertIn("2 charges totaling", reply)
        self.upload(["Sunflower North"], "other")
        self.assertIn("Updated 2 charges", self.cmd("/classify 2 groceries"))
        self.upload(["Sunflower South ref 123456"])
        self.assertEqual([r[0] for r in self.con.execute("SELECT category FROM entries ORDER BY id")],
                         ["groceries", "groceries", "groceries", "other", "groceries"])

    def test_bad_response_and_disagreement(self):
        self.upload(["Sunflower North", "Sunflower South", "Dixy"])
        self.cmd("/category 2 health")
        self.assertIn("Retry /classify", self.cmd("/classify", Mock(return_value="{}")))
        def disagree(prompt, items, schema):
            self.assertEqual(len(items), 1)
            result = self.model(prompt, items, schema)
            return result.replace("dining", "shopping") if "provider" in items[0] else result
        self.cmd("/classify", disagree)
        self.assertEqual([r[0] for r in self.con.execute("SELECT category FROM entries ORDER BY id")],
                         ["other", "health", "groceries"])

    def test_isolate_invalid_vendor_and_resume(self):
        self.upload(["Sunflower North", "Sunflower South", "Sunflower West"])

        def partial(prompt, items, schema):
            if any("south" in item["name"] for item in items):
                return '{"results":[]}'
            return self.model(prompt, items, schema)

        report = self.cmd("/classify", partial)
        self.assertIn("2 purchases classified by Ollama", report)
        self.assertIn("Retry /classify", report)
        self.assertIn("1 purchases classified by Ollama", self.cmd("/classify", self.model))

    def test_invalid_reply_diagnostic(self):
        self.upload(["Sunflower North"])
        issue = Mock()
        providers.scan(self.con, Mock(return_value="{}"), None, on_issue=issue)
        issue.assert_called_once_with("invalid_vendor_reply")

    def test_timeout_diagnostic(self):
        import worker
        self.upload(["Sunflower North"])
        with (patch.object(worker, "relay", return_value={"accepted": True}),
              patch.object(worker, "URL", "http://localhost:7777"),
              patch.object(worker, "MODEL", "local"),
              patch.object(worker.urllib.request, "build_opener") as client):
            client.return_value.open.side_effect = TimeoutError()
            report = worker.scan_vendors({"id": 1, "lease": "a"}, self.con, None)
            self.assertIn("Ollama timed out", report)
            client.return_value.open.assert_called_once()
            request = client.return_value.open.call_args.args[0]
            self.assertFalse(json.loads(request.data)["think"])
