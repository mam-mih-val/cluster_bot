import base64
from contextlib import closing
from datetime import datetime
import io
import httpx
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch, Mock

from fastapi.testclient import TestClient
import personal
import secretary
import worker
import relay


def workbook(rows):
    import openpyxl
    book = openpyxl.Workbook()
    for row in rows:
        book.active.append(row)
    data = io.BytesIO()
    book.save(data)
    return data.getvalue()


class Assistants(unittest.TestCase):
    def setUp(self):
        tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(personal, "DB", tmp/"db"))
        self.enterContext(patch.dict(os.environ, PERSONAL_TZ="UTC", QUEUE_DB=str(tmp/"queue"), WORKER_TOKEN="secret"))
        self.con = self.enterContext(closing(personal.database()))
        self.rows = [["Date", "Description", "Amount"], [datetime(2026,12,1), "Salary", 1200],
                     ["02.12.2026", "Coffee", "-3,25"], ["02.12.2026", "Coffee", "-3,25"],
                     ["2026-12-01", "Internal transfer", -100], ["2027-01-01", "rent", -500]]

    def run_cmd(self, text):
        return secretary.handle(self.con, text.split(), 42)

    def test_ledger(self):
        self.run_cmd("/budget 2026-12 USD 5")
        data = workbook(self.rows)
        report = personal.import_statement(self.con, data, "USD", "bank")
        self.assertIn("Net 1,193.50", report)
        self.assertIn("Over budget by 1.50", report)
        self.assertIn("cap dining at 5.00", report)
        self.assertIn("decorative flourish", report)
        self.assertIn("Skipped 5", personal.import_statement(self.con, data, "USD", "bank"))
        self.assertIn("Net 0.00", self.run_cmd("/month 2026-12 EUR"))
        self.run_cmd("/category 2 transfer")
        self.assertIn("Remaining 1.75", self.run_cmd("/month 2026-12 USD"))

    def test_invalid_sheet_is_atomic(self):
        with self.assertRaises(personal.InputError):
            personal.import_statement(self.con, workbook(self.rows + [["2026-12-01","invalid","=1+1"]]), "USD", "bank")
        self.assertEqual(self.con.execute("SELECT count(*) FROM entries").fetchone()[0], 0)

    def test_debit_credit(self):
        data = workbook([["Дата", "Описание", "Приход", "Расход"],["01.01.2027","Кафе", None, "100,50"]])
        self.assertIn("Dining 100.50", personal.import_statement(self.con, data, "RUB", "bank"))

    def test_owner_upload(self):
        self.upload("xlsx", workbook(self.rows), "1,193.50")

    def test_pdf_upload(self):
        data = statement_pdf([[["Date","Description","Amount"],["2026-12-02","Coffee","-3.25"]]])
        self.upload("pdf", data, "Net -3.25")

    def upload(self, extension, data, expected):
        relay.initialize()
        def send(uid, owner):
            relay.ingest({"update_id":uid, "message":{"chat":{"type":"private","id":owner},
                         "from":{"id":owner}, "document":{"file_name":f"bank.{extension}","file_id":"file"},
                         "caption":"/statement USD bank"}}, 7)
        send(1, 9)
        send(2, 7)
        client = TestClient(relay.app, headers={"Authorization":"Bearer secret"})
        job = client.post("/poll").json()
        self.assertEqual(job["id"], 2)
        self.assertEqual(client.post("/statement", json={"id":2,"lease":"wrong"}).status_code, 404)
        def telegram(request):
            if request.url.path.endswith("/getFile"):
                return httpx.Response(200, json={"result":{"file_path":f"documents/file_1.{extension}"}})
            self.assertEqual(request.url.path, f"/file/bottest/documents/file_1.{extension}")
            return httpx.Response(200, content=data)
        def post(path, payload):
            response = client.post(path, json=payload)
            response.raise_for_status()
            return response.json()
        fake = httpx.AsyncClient(transport=httpx.MockTransport(telegram))
        with (patch.object(worker, "relay", post), patch.object(worker, "answer") as model,
              patch.dict(os.environ, BOT_TOKEN="test"), patch.object(relay.httpx, "AsyncClient", return_value=fake)):
            worker.process(job)
            model.assert_not_called()
        with closing(relay.db()) as con:
            reply, attachment = con.execute("SELECT reply,attachment FROM jobs WHERE id=2").fetchone()
        self.assertIsNone(attachment)
        self.assertIn(expected, reply)

    def test_mail_requires_consent(self):
        mail = {"payload":{"headers":[{"name":"Subject","value":"Send draft"}],
                "mimeType":"text/plain","body":{"data":base64.urlsafe_b64encode(b"Due 2099-03-04 12:30").decode()}}}
        with patch.object(secretary, "api", side_effect=[{"messages":[{"id":"a"}]},mail,{"messages":[{"id":"a"}]}]) as api:
            self.assertIn("2099-03-04 12:30", self.run_cmd("/mail"))
            self.assertIn("suggestions: 0", self.run_cmd("/mail"))
            self.assertFalse(any(len(c.args) == 3 for c in api.call_args_list))
        with patch.object(secretary, "api") as api:
            self.assertIn("Scheduled", self.run_cmd("/schedule 1"))
            self.assertIn("Already", self.run_cmd("/schedule 1"))
            self.assertEqual(api.call_count, 1)
            self.assertNotIn("attendees",api.call_args.args[2])

    def test_reminders(self):
        self.run_cmd("/task 2099-03-04 10:00 Send draft")
        now = secretary.stamp("2099-03-04 09:55")
        post = Mock(return_value={"accepted":True})
        with patch.object(secretary,"meetings",return_value=[("meeting",now+60,None,"Meeting")]):
            for _ in range(2):
                secretary.remind(self.con,post,now)
                secretary.calendar_reminders(self.con,post,now)
        self.assertEqual(post.call_count,2)
        self.run_cmd("/done 1")
        secretary.remind(self.con,post,now+600)
        self.assertEqual(post.call_count,2)

    def test_email_dates(self):
        self.assertIsNone(secretary.suggested_time("From 2099-01-01 to 2099-02-01"))
        self.assertIsNone(secretary.suggested_time("Deadline 2099-02-01 10:00 UTC"))
        self.assertEqual(secretary.suggested_time("Due January 15, 2099 at 2 PM"),
                         secretary.stamp("2099-01-15 14:00"))

    def test_moved_event(self):
        self.run_cmd("/task 2099-03-04 10:00 Draft")
        with patch.object(secretary, "api"):
            self.run_cmd("/schedule 1")
        event = self.con.execute("SELECT event FROM tasks").fetchone()[0]
        post = Mock(return_value={"accepted":True})
        now = secretary.stamp("2099-03-04 10:00")
        secretary.remind(self.con, post, now)
        post.assert_not_called()
        with patch.object(secretary, "meetings", return_value=[(event, now+3600, None, "Draft")]):
            secretary.calendar_reminders(self.con, post, now)
        self.assertIn("11:00",post.call_args.args[1]["text"])
        self.assertTrue(post.call_args.args[1]["text"].startswith("Jane · "))

    def test_pdf_multiple_pages(self):
        raw = statement_pdf([
            [["Date","Description","Amount","Balance"],
             ["2026-12-01","Salary","1,200.00","1,201.00"]],
            [["Date","Description","Amount","Balance"],
             ["02.12.2026","Coffee shop","($3.25)","1,197.75"]]])
        report = personal.import_statement(self.con, raw, "USD", "bank")
        self.assertIn("Net 1,196.75", report)
        self.assertIn("Dining 3.25", report)
        self.assertIn("Skipped 2", personal.import_statement(self.con, raw, "USD", "bank"))

    def test_pdf_split_amounts(self):
        raw = statement_pdf([[["Date","Description","Debit","Credit","Balance"],
                              ["2026-12-01","Salary","","100.00","100.00"],
                              ["2026-12-02","Coffee","3.25","","96.75"]]])
        self.assertIn("Net 96.75",personal.import_statement(self.con, raw, "USD", "bank"))

    def test_pdf_rollback(self):
        for bad in ("", "??", "EUR 5.00", "2.50 3.00"):
            raw = statement_pdf([[["Date","Description","Amount"],
                                  ["2026-12-01","Salary","100.00"],
                                  ["2026-12-02","Coffee",bad]]])
            with self.assertRaises(personal.InputError):
                personal.import_statement(self.con, raw, "USD", "bank")
            self.assertEqual(self.con.execute("SELECT count(*) FROM entries").fetchone()[0],0)
        for raw in (statement_pdf([[]]), b"%PDF-malformed"):
            with self.assertRaises(personal.InputError):
                personal.import_statement(self.con, raw, "USD", "bank")


def statement_pdf(pages):
    from reportlab.pdfgen.canvas import Canvas
    stream = io.BytesIO()
    pdf = Canvas(stream, pagesize=(565,250))
    for rows in pages:
        for i, row in enumerate(rows):
            for col, value in enumerate(row):
                draw = pdf.drawString if col < 2 else pdf.drawRightString
                draw([20,120,330,420,535][col], 210-i*24, value)
        pdf.showPage()
    pdf.save()
    return stream.getvalue()
