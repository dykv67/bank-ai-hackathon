"""Payment authorization never trusts chat, ownership or client-provided flags."""
import json
import sqlite3
from contextlib import closing
from urllib.error import HTTPError
import unittest

from service_support import DemoServices, payment_authorization, verify_authorization
from test_stage32 import browser, post


class ConfirmationTest(DemoServices, unittest.TestCase):
    def setUp(self):
        self.http = browser()
        self.version = post(self.url, self.http, message="Повтори платёж Север Снаб")["preview"]["version"]

    def reject(self, client, authorization, status=409):
        with self.assertRaises(HTTPError) as caught:
            verify_authorization(self.url, client, authorization)
        with caught.exception as response:
            self.assertEqual(response.code, status)
            return json.load(response)["detail"]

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
