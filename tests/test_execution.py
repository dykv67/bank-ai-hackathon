"""Confirm that the simulation can execute a signed payment and debit exactly once."""
import json
import os
import sqlite3
import unittest
from contextlib import closing
from http.cookiejar import CookieJar
from urllib.error import URLError
from unittest.mock import patch
from urllib.request import HTTPCookieProcessor, Request, build_opener

from audit import Audit
from bank_client import Bank, urlopen
import confirmation
from service_support import authorize_payment, DemoServices
from storage import connect
from workflow import decide


class ExecutedPaymentTest(DemoServices, unittest.TestCase):
    sign_result = "executed"

    def setUp(self):
        self.browser = build_opener(HTTPCookieProcessor(CookieJar()))
        self.balance = self.sql("SELECT balance_minor FROM accounts WHERE number='DEMO-BYN-1001'")[0][0]

    def sql(self, statement, params=()):
        with closing(sqlite3.connect(self.folder / "bank.sqlite")) as db, db:
            return db.execute(statement, params).fetchall()

    def post(self, path, body):
        request = Request(self.url + path, json.dumps(body).encode(), {"Content-Type": "application/json"})
        with self.browser.open(request, timeout=10) as response:
            return json.load(response)

    def chat(self, message, version=None):
        return self.post("/api/chat", {"message": message, "version": version})

    def test_sign_executes_and_debits_once(self):
        self.assertTrue(self.chat("Повтори последний платёж поставщику")["awaiting_supplier"])
        preview = self.chat("Север Снаб")["preview"]
        self.assertEqual(preview["details"]["amount_minor"], 248050)

        reply = authorize_payment(self.url, self.browser, preview["version"])
        self.assertEqual(reply["state"], "complete")
        self.assertIn("Исполнен", reply["message"])
        self.assertIn("списана", reply["message"])

        document = self.sql("""SELECT status_id, executed_at, amount_minor, payer_account
                               FROM documents WHERE id=?""", (reply["document_id"],))[0]
        self.assertEqual(document[0], 17041)
        self.assertIsNotNone(document[1])
        self.assertEqual(self.sql("SELECT balance_minor FROM accounts WHERE number='DEMO-BYN-1001'")[0][0],
                         self.balance - 248050)

        with self.browser.open(self.url + "/api/workspace", timeout=10) as response:
            workspace = json.load(response)
        account = next(a for a in workspace["profile"]["accounts"] if a["number"] == "DEMO-BYN-1001")
        self.assertEqual(account["balance_minor"], self.balance - 248050)

        repeated = self.chat("да", preview["version"])
        self.assertEqual(repeated, reply)
        self.assertEqual(self.sql("SELECT balance_minor FROM accounts WHERE number='DEMO-BYN-1001'")[0][0],
                         self.balance - 248050)


    def test_lost_sign_response_reconciles_real_debit_without_second_write(self):
        preview = self.chat("Повтори платёж Север Снаб")["preview"]
        amount = preview["details"]["amount_minor"]
        version = preview["version"]
        before = self.sql("SELECT count(*) FROM write_calls")[0][0]

        def drop_signed_response(request, **options):
            response = urlopen(request, **options)
            if request.method == "POST" and request.full_url.endswith("/sign"):
                response.close()
                raise URLError("Simulated response loss after real bank commit")
            return response

        with patch.dict(os.environ, BANK_DEMO_DIR=str(self.folder)), closing(connect("assistant")) as db:
            session = db.execute("SELECT * FROM sessions WHERE version=?", (version,)).fetchone()
            issued = confirmation.issue(db, session, version, False)
            code = confirmation.notification(db, session)["notification"]["code"]
            bank = Bank(db, session["client_id"], version, Audit(db, session))
            with patch("bank_client.MOCK_API_URL", self.service_env["MOCK_API_URL"]), patch(
                    "bank_client.urlopen", side_effect=drop_signed_response):
                result = decide(db, session, bank, version, True, authorization=(issued["challenge"], code))
        self.assertIn("Исполнен", result["message"])
        self.assertEqual(self.sql("SELECT status_id FROM documents WHERE id=?", (result["document_id"],)), [(17041,)])
        self.assertEqual(self.sql("SELECT balance_minor FROM accounts WHERE number='DEMO-BYN-1001'"),
                         [(self.balance - amount,)])
        self.chat("да", version)
        self.assertEqual(self.sql("SELECT count(*) FROM write_calls"), [(before + 3,)])


if __name__ == "__main__":
    unittest.main()
