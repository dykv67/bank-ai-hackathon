"""Exercise both real HTTP services using isolated, disposable SQLite files."""
import json
import os
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from http.cookiejar import CookieJar
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import HTTPCookieProcessor, Request, build_opener, urlopen

ROOT = Path(__file__).resolve().parents[1]


def start_service(module, env, cleanup):
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        fd = sock.fileno()
        process = subprocess.Popen(
            [sys.executable, "-B", "-m", "uvicorn", module + ":app", "--fd", str(fd), "--no-access-log"],
            pass_fds=(fd,), env=env, cwd=ROOT, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    def stop():
        process.terminate()
        process.wait(timeout=10)
    cleanup(stop)
    url = f"http://127.0.0.1:{port}"
    for _ in range(100):
        if process.poll() is not None:
            raise RuntimeError(f"{module} exited with {process.returncode}")
        try:
            with urlopen(url + "/openapi.json", timeout=.5):
                return url
        except (URLError, TimeoutError):
            time.sleep(.05)
    raise RuntimeError(f"{module} failed to start")


class RepeatPaymentTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        temp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(temp.cleanup)
        cls.folder = Path(temp.name)
        env = dict(os.environ, BANK_DEMO_DIR=temp.name, MOCK_SIGN_RESULT="accepted")
        env["MOCK_API_URL"] = start_service("mock_api", env, cls.addClassCleanup)
        cls.url = start_service("app", env, cls.addClassCleanup)

    def setUp(self):
        self.jar = CookieJar()
        self.browser = build_opener(HTTPCookieProcessor(self.jar))
        self.baseline = self.count_writes()
        self.documents_before = self.count_docs()

    def sql(self, name, statement, params=()):
        with closing(sqlite3.connect(self.folder / (name + ".sqlite"))) as db, db:
            return db.execute(statement, params).fetchall()

    def count_writes(self):
        return self.sql("bank", "SELECT COUNT(*) FROM write_calls")[0][0]

    def count_docs(self):
        return self.sql("bank", "SELECT COUNT(*) FROM documents")[0][0]

    def post(self, path, body, browser=None):
        request = Request(self.url + path, json.dumps(body).encode(), {"Content-Type": "application/json"})
        with (browser or self.browser).open(request, timeout=10) as response:
            return json.load(response)

    def chat(self, message, version=None, browser=None):
        return self.post("/api/chat", {"message": message, "version": version}, browser)

    def preview(self):
        self.assertTrue(self.chat("Повтори последний платёж поставщику")["awaiting_supplier"])
        preview = self.chat("Север Снаб")["preview"]
        self.assertEqual(preview["details"]["amount_minor"], 248050)
        self.assertEqual(preview["details"]["currency"], "BYN")
        self.assertEqual(preview["source_id"], "DEMO-PAY-002")
        self.assertEqual(self.count_writes(), self.baseline)
        return preview["version"]

    def test_unseen_free_request_uses_mock_history(self):
        # This phrase is absent from the model's training, calibration and evaluation sets.
        self.assertTrue(self.chat("Прошу повторно оплатить поставщику по прошлому переводу")["awaiting_supplier"])
        preview = self.chat("Север Снаб")["preview"]
        self.assertEqual(preview["source_id"], "DEMO-PAY-002")
        self.assertEqual(self.count_writes(), self.baseline)

    def test_wait_cancel_and_confirm_without_preview_do_not_write(self):
        self.assertEqual(self.chat("да")["state"], "stale")
        version = self.preview()
        self.assertIn("Ожидаю", self.chat("Почему?")["message"])
        self.assertEqual(self.chat("Отмена", version)["state"], "cancelled")
        self.assertEqual(self.chat("Подтвердить в симуляции", version)["state"], "cancelled")
        self.assertIn("отменили", self.chat("Почему?")["message"])
        self.assertEqual(self.count_writes(), self.baseline)
        self.assertEqual(self.count_docs(), self.documents_before)

    def test_replaced_changed_and_expired_previews_are_blocked(self):
        old = self.preview()
        current = self.preview()
        self.assertNotEqual(old, current)
        self.assertEqual(self.chat("да", old)["state"], "stale")
        self.chat("поменяй сумму", current)
        self.assertEqual(self.chat("да", current)["state"], "stale")
        expired = self.preview()
        self.sql("assistant", "UPDATE drafts SET expires=0 WHERE version=?", (expired,))
        self.assertEqual(self.chat("да", expired)["state"], "expired")
        self.assertEqual(self.count_writes(), self.baseline)

    def test_session_and_context_binding(self):
        version = self.preview()
        stranger = build_opener(HTTPCookieProcessor(CookieJar()))
        self.assertEqual(self.chat("да", version, stranger)["state"], "stale")
        selection = self.post("/api/context", {"client_id": "demo", "account": "DEMO-BYN-1002"})
        self.assertIn("Использовать выбранный счёт", selection["followup"]["message"])
        self.assertEqual(self.chat("да", version)["state"], "stale")
        revised = self.chat("Использовать выбранный счёт")["preview"]
        self.assertNotEqual(revised["version"], version)
        self.assertEqual(revised["details"]["payer_account"], "DEMO-BYN-1002")
        self.chat("Повтори последний платёж поставщику")
        self.assertIn("Использовать выбранный счёт", self.chat("Север Снаб")["message"])
        with self.assertRaises(HTTPError) as error:
            self.post("/api/context", {"client_id": "studio", "account": "DEMO-BYN-1001"})
        self.assertEqual(error.exception.code, 422)
        self.post("/api/context", {"client_id": "studio"})
        self.chat("Повтори последний платёж поставщику")
        self.assertIn("Поставщик не найден", self.chat("Север Снаб")["message"])
        self.assertEqual(self.count_writes(), self.baseline)

    def test_changed_directory_blocks_writes(self):
        version = self.preview()
        self.sql("bank", "UPDATE counterparties SET recipient_account='DEMO-CHANGED' WHERE id='sever'")
        try:
            self.assertEqual(self.chat("да", version)["state"], "blocked")
            self.assertEqual(self.count_writes(), self.baseline)
        finally:
            self.sql("bank", "UPDATE counterparties SET recipient_account='DEMO-BYN-4101' WHERE id='sever'")

    def test_concurrent_confirmation_creates_one_document(self):
        version = self.preview()
        cookie = next(iter(self.jar))
        def confirm(_):
            browser = build_opener()
            browser.addheaders = [("Cookie", f"{cookie.name}={cookie.value}")]
            return self.chat("да", version, browser)
        with ThreadPoolExecutor(2) as pool:
            first, second = pool.map(confirm, range(2))
        self.assertEqual(first, second)
        self.assertEqual(first["state"], "complete")
        self.assertEqual(self.chat("да", version), first)
        self.assertEqual(self.count_docs(), self.documents_before + 1)
        self.assertEqual(self.count_writes(), self.baseline + 3)
        doc_id = first["document_id"]
        saved = self.sql("bank", """SELECT status_id,amount_minor,payer_account,recipient_account
                                    FROM documents WHERE id=?""", (doc_id,))
        self.assertEqual(saved, [(17020, 248050, "DEMO-BYN-1001", "DEMO-BYN-4101")])
        events = self.sql("assistant", "SELECT event FROM events WHERE run_id=? ORDER BY seq", (version,))
        i = events.index(("confirm",))
        self.assertEqual(events[i:], [("confirm",), ("POST",), ("PATCH",), ("GET",), ("POST",)])
        sign = self.sql("assistant", """SELECT document_id,bank_status_id,outcome FROM events
                        WHERE run_id=? AND route LIKE '%/sign'""", (version,))
        self.assertEqual(sign, [(doc_id, 17020, "Принят банком")])
        with self.browser.open(self.url + "/api/operations?client_id=demo&account=DEMO-BYN-1001") as resp:
            operations = json.load(resp)
        accepted = next(d for d in operations if d["id"] == doc_id)
        self.assertEqual(accepted["status"], "Принят в симуляции")
        self.assertIn("Исполнение пока не подтверждено", accepted["note"])
        reason = self.chat("Почему?")["message"]
        for item in ["DEMO-PAY-002", "подтвердили", "2480,50 BYN", doc_id, "Принят в симуляции"]:
            self.assertIn(item, reason)

    def test_insufficient_balance_and_account_clarification(self):
        self.post("/api/context", {"client_id": "demo", "account": "DEMO-BYN-1003"})
        self.chat("Повтори последний платёж поставщику")
        question = self.chat("Север Снаб")
        self.assertIn("DEMO-BYN-1001", question["message"])
        self.assertIsNone(question["preview"])
        self.assertEqual(self.chat("да")["state"], "stale")
        preview = self.chat("Использовать выбранный счёт")["preview"]
        self.assertEqual(preview["details"]["payer_account"], "DEMO-BYN-1003")
        response = self.chat("да", preview["version"])
        for part in ["Недостаточно средств", "2480,50 BYN", "150,00 BYN"]:
            self.assertIn(part, response["message"])
        self.assertEqual(self.count_writes(), self.baseline)

    def test_updated_source_requires_a_new_confirmation(self):
        version = self.preview()
        self.sql("bank", "UPDATE documents SET amount_minor=11111 WHERE id='DEMO-PAY-002'")
        try:
            revised = self.chat("да", version)["preview"]
            self.assertNotEqual(version, revised["version"])
            self.assertEqual(revised["details"]["amount_minor"], 11111)
            self.assertEqual(self.chat("да", version)["state"], "stale")
            self.assertEqual(self.count_writes(), self.baseline)
            reply = self.chat("да", revised["version"])
            self.assertIn("Принят в симуляции", reply["message"])
            self.assertIn("Исполнение пока не подтверждено", self.chat("Почему?")["message"])
        finally:
            self.sql("bank", "UPDATE documents SET amount_minor=248050 WHERE id='DEMO-PAY-002'")

    def test_patch_failure_stops_before_sign(self):
        version = self.preview()
        self.sql("bank", """CREATE TRIGGER reject_fill BEFORE UPDATE OF purpose ON documents
                            BEGIN SELECT RAISE(ABORT,'simulated fill failure'); END""")
        try:
            reply = self.chat("да", version)
            self.assertEqual(reply["state"], "stopped")
            self.assertIn("Черновик", reply["message"])
            self.assertIn("заполнение", self.chat("Почему?")["message"])
            self.assertEqual(self.chat("да", version), reply)
            self.assertEqual(self.count_docs(), self.documents_before + 1)
            calls = self.sql("bank", "SELECT method FROM write_calls ORDER BY seq LIMIT -1 OFFSET ?", (self.baseline,))
            self.assertEqual(calls, [("POST",), ("PATCH",)])
        finally:
            self.sql("bank", "DROP TRIGGER reject_fill")

    def test_interrupted_attempt_reconciles_using_reads_only(self):
        version = self.preview()
        # A previous process recorded confirmation and stopped before the write response.
        self.sql("assistant", "UPDATE drafts SET state='processing' WHERE version=?", (version,))
        for _ in range(2):
            reply = self.chat("да", version)
            self.assertEqual(reply["state"], "uncertain")
            self.assertIn("Статус не подтверждён", reply["message"])
        self.assertEqual(self.count_writes(), self.baseline)
        self.assertEqual(self.count_docs(), self.documents_before)

    def test_chat_and_operations_use_status_returned_by_bank(self):
        version = self.preview()
        self.sql("bank", """CREATE TRIGGER reject_signed AFTER UPDATE OF sign_key ON documents
            BEGIN UPDATE documents SET status_id=32 WHERE id=NEW.id; END""")
        try:
            reply = self.chat("да", version)
            self.assertIn("Отклонён", reply["message"])
            self.assertIn("Отклонён", self.chat("Почему?")["message"])
            with self.browser.open(self.url + "/api/operations?client_id=demo&account=DEMO-BYN-1001") as resp:
                docs = json.load(resp)
            saved = next(d for d in docs if d["id"] == reply["document_id"])
            self.assertEqual(saved["status"], "Отклонён")
        finally:
            self.sql("bank", "DROP TRIGGER reject_signed")

    def test_mismatch_in_canonical_fields_stops_before_sign(self):
        version = self.preview()
        self.sql("bank", """CREATE TRIGGER alter_details AFTER UPDATE OF status_id ON documents
            WHEN NEW.status_id=20 BEGIN UPDATE documents SET purpose='Несовпадение' WHERE id=NEW.id; END""")
        try:
            reply = self.chat("да", version)
            self.assertEqual(reply["state"], "stopped")
            self.assertIn("сверка", reply["message"])
            self.assertEqual(self.count_writes(), self.baseline + 2)
        finally:
            self.sql("bank", "DROP TRIGGER alter_details")
