"""Payment authorization never trusts chat, ownership or client-provided flags."""
import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from urllib.error import HTTPError
import unittest

from service_support import DemoServices, payment_authorization, start_service, verify_authorization
from test_stage32 import bank_writes, browser, post


class ConfirmationFixture(DemoServices):
    def setUp(self):
        self.http = browser()
        self.version = post(self.url, self.http, message="Повтори платёж Север Снаб")["preview"]["version"]

    def reject(self, client, authorization, status=409):
        with self.assertRaises(HTTPError) as caught:
            verify_authorization(self.url, client, authorization)
        with caught.exception as response:
            self.assertEqual(response.code, status)
            return json.load(response)["detail"]

class ConfirmationTest(ConfirmationFixture, unittest.TestCase):
    def test_scoped_delivery_wrong_code_and_replay(self):
        answer = post(self.url, self.http, message="да", version=self.version)
        self.assertIn("одноразовый код", answer["message"])
        grant = payment_authorization(self.url, self.http, self.version)
        stranger = browser()
        with stranger.open(self.url + "/api/notifications", timeout=10) as response:
            self.assertIsNone(json.load(response)["notification"])
        self.reject(stranger, grant)
        wrong = "000000" if grant["code"] != "000000" else "000001"
        self.assertIn("Неверный код", self.reject(self.http, {**grant, "code": wrong}))
        completed = verify_authorization(self.url, self.http, grant)
        self.assertEqual(completed["state"], "complete")
        self.reject(self.http, grant)
        with self.http.open(self.url + "/api/notifications", timeout=10) as response:
            self.assertIsNone(json.load(response)["notification"])

    def test_five_attempts_lock_challenge(self):
        grant = payment_authorization(self.url, self.http, self.version)
        wrong = "000000" if grant["code"] != "000000" else "000001"
        for _ in range(5):
            detail = self.reject(self.http, {**grant, "code": wrong})
        self.assertIn("Лимит попыток", detail)
        self.reject(self.http, grant)
        with self.http.open(self.url + "/api/notifications", timeout=10) as response:
            self.assertIsNone(json.load(response)["notification"])

    def test_cancel_invalidates_challenge(self):
        grant = payment_authorization(self.url, self.http, self.version)
        self.assertEqual(post(self.url, self.http, message="Отмена", version=self.version)["state"], "cancelled")
        self.reject(self.http, grant)

    def test_expired_code_is_neither_visible_nor_accepted(self):
        grant = payment_authorization(self.url, self.http, self.version)
        with closing(sqlite3.connect(self.folder / "assistant.sqlite")) as db, db:
            db.execute("UPDATE payment_challenges SET expires=0 WHERE version=?", (self.version,))
        self.reject(self.http, grant)
        with self.http.open(self.url + "/api/notifications", timeout=10) as response:
            self.assertIsNone(json.load(response)["notification"])

    def test_resend_rotates_challenge_and_retains_attempt_count(self):
        original = payment_authorization(self.url, self.http, self.version)
        wrong = "000000" if original["code"] != "000000" else "000001"
        self.reject(self.http, {**original, "code": wrong})
        body = {"context": original["context"], "version": self.version, "resend": True}
        endpoint = "/api/payment-confirmation/request"
        early = post(self.url, self.http, path=endpoint, **body)
        self.assertEqual(early["challenge"], original["challenge"])
        with closing(sqlite3.connect(self.folder / "assistant.sqlite")) as db, db:
            db.execute("UPDATE payment_challenges SET issued=0 WHERE version=?", (self.version,))
        changed = post(self.url, self.http, path=endpoint, **body)
        self.assertNotEqual(changed["challenge"], original["challenge"])
        self.reject(self.http, original)
        with closing(sqlite3.connect(self.folder / "assistant.sqlite")) as db:
            self.assertEqual(db.execute("SELECT failed,issues FROM payment_challenges WHERE version=?",
                                        (self.version,)).fetchone(), (1, 2))


class ChallengeLifecycleTest(ConfirmationFixture, unittest.TestCase):
    def test_account_and_client_switch_remove_delivery_and_authorization(self):
        before = bank_writes(self.folder)
        for selection in ({"client_id": "demo", "account": "DEMO-BYN-1002"},
                          {"client_id": "studio", "account": "DEMO-BYN-2001"}):
            with self.subTest(selection=selection):
                client = browser()
                preview = post(self.url, client, message="Повтори платёж Север Снаб")["preview"]
                grant = payment_authorization(self.url, client, preview["version"])
                post(self.url, client, path="/api/context", **selection)
                with client.open(self.url + "/api/notifications", timeout=10) as response:
                    self.assertIsNone(json.load(response)["notification"])
                self.reject(client, grant)
        self.assertEqual(bank_writes(self.folder), before)

    def test_failed_issuance_leaves_no_delivery(self):
        endpoint = "/api/payment-confirmation/request"
        context = {"client_id": "demo", "account": "DEMO-BYN-1001"}
        before = bank_writes(self.folder)
        with closing(sqlite3.connect(self.folder / "assistant.sqlite")) as db, db:
            db.execute("""CREATE TRIGGER reject_test_issue BEFORE INSERT ON payment_code_issues
                BEGIN SELECT RAISE(ABORT, 'fixture failure'); END""")
        try:
            with self.assertRaises(HTTPError) as caught:
                post(self.url, self.http, path=endpoint, context=context, version=self.version)
            with caught.exception as response:
                self.assertEqual(response.code, 500)
            with self.http.open(self.url + "/api/notifications", timeout=10) as response:
                self.assertIsNone(json.load(response)["notification"])
            with closing(sqlite3.connect(self.folder / "assistant.sqlite")) as db:
                self.assertIsNone(db.execute("SELECT 1 FROM payment_challenges WHERE version=?",
                                             (self.version,)).fetchone())
        finally:
            with closing(sqlite3.connect(self.folder / "assistant.sqlite")) as db, db:
                db.execute("DROP TRIGGER reject_test_issue")
        payment_authorization(self.url, self.http, self.version)
        self.assertEqual(bank_writes(self.folder), before)


    def test_restart_rejects_old_code_and_enforces_cooldown(self):
        grant = payment_authorization(self.url, self.http, self.version)
        before = bank_writes(self.folder)
        (self.folder / "app.port").unlink()
        cold = start_service("app", self.folder, self.service_env, self.addCleanup)
        with self.http.open(cold + "/api/notifications", timeout=10) as response:
            self.assertIsNone(json.load(response)["notification"])
        with self.assertRaises(HTTPError) as caught:
            verify_authorization(cold, self.http, grant)
        caught.exception.close()
        self.assertEqual(caught.exception.code, 409)
        endpoint = "/api/payment-confirmation/request"
        body = {"context": grant["context"], "version": self.version, "resend": True}
        with self.assertRaises(HTTPError) as caught:
            post(cold, self.http, path=endpoint, **body)
        caught.exception.close()
        self.assertEqual(caught.exception.code, 409)
        with closing(sqlite3.connect(self.folder / "assistant.sqlite")) as db, db:
            stored = db.execute("SELECT digest FROM payment_challenges WHERE version=?", (self.version,)).fetchone()[0]
            self.assertEqual(len(stored), 64)
            self.assertNotEqual(stored, grant["code"])
            db.execute("UPDATE payment_challenges SET issued=0 WHERE version=?", (self.version,))
        fresh = post(cold, self.http, path=endpoint, **body)
        self.assertNotEqual(fresh["challenge"], grant["challenge"])
        self.assertEqual(bank_writes(self.folder), before)


class ConcurrentPaymentTest(DemoServices, unittest.TestCase):
    sign_result = "executed"

    def test_racing_payments_cannot_debit_more_than_available(self):
        account = "DEMO-BYN-1001"
        with closing(sqlite3.connect(self.folder / "bank.sqlite")) as db, db:
            db.execute("UPDATE accounts SET balance_minor=300000 WHERE number=?", (account,))
        requests = []
        for _ in range(2):
            client = browser()
            preview = post(self.url, client, message="Повтори платёж Север Снаб")["preview"]
            requests.append((client, payment_authorization(self.url, client, preview["version"])))
        self.assertEqual(bank_writes(self.folder), 0)

        def pay(pair):
            return verify_authorization(self.url, *pair)

        with ThreadPoolExecutor(max_workers=2) as pool:
            outcomes = list(pool.map(pay, requests))
        with closing(sqlite3.connect(self.folder / "bank.sqlite")) as db:
            self.assertEqual(db.execute("SELECT balance_minor FROM accounts WHERE number=?",
                                        (account,)).fetchone()[0], 51950)
            self.assertEqual(db.execute("SELECT count(*) FROM documents WHERE create_key IS NOT NULL AND status_id=17041"
                                        ).fetchone()[0], 1)
        self.assertEqual(sum("Исполнен" in result["message"] for result in outcomes), 1)
        self.assertIn(bank_writes(self.folder), (3, 6))
