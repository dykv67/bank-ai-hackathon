import io
import json
import os
import sqlite3
import tempfile
import unittest
from contextlib import ExitStack, closing
from datetime import date
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError, URLError
from urllib.request import urlopen

from audit import Audit
from bank_client import Bank, BankError
from generate_demo import generate
from service_support import authorize_payment, DemoServices, cleanup_temporary, start_service
from storage import connect
from test_forecast import prepare_history
from test_stage32 import browser, post
from workflow import decide, initialize
import confirmation


def sql(folder, database, statement, params=()):
    with closing(sqlite3.connect(folder / (database + ".sqlite"))) as db, db:
        return db.execute(statement, params).fetchall()


class ExplanationHTTPTest(DemoServices, unittest.TestCase):
    def setUp(self):
        self.http = browser()
        self.before = self.writes()

    def chat(self, message, version=None, client=None):
        return post(self.url, client or self.http, message=message, version=version)

    def bank_sql(self, statement, params=()):
        return sql(self.folder, "bank", statement, params)

    def events(self, statement, params=()):
        return sql(self.folder, "assistant", statement, params)

    def writes(self):
        return self.bank_sql("SELECT count(*) FROM write_calls")[0][0]

    def preview(self):
        return self.chat("Повтори платёж Север Снаб")

    def calls(self, explanation):
        return [(s["method"], s["http_code"]) for s in explanation["steps"] if "method" in s]

    def test_search_filters_sort_order_and_previous_document(self):
        result = self.chat("Найди последний платёж Север Снаб")
        explanation = result["explanation"]
        self.assertEqual(self.calls(explanation), [("GET", 200), ("GET", 200)])
        self.assertEqual(explanation["facts"]["source_document"], "DEMO-PAY-002")
        self.assertEqual(explanation["facts"]["filter_status"], "Исполнен")
        self.assertEqual(explanation["facts"]["date_kind"], "Дата исполнения")
        self.assertIn("по убыванию", explanation["facts"]["selection_rule"])
        self.assertEqual(self.chat("Почему ты выбрал этот платёж?")["explanation"], explanation)
        older = self.chat("А предыдущий?")["explanation"]
        self.assertEqual(older["facts"]["before_id"], "DEMO-PAY-002")
        self.assertEqual(older["facts"]["source_document"], "DEMO-PAY-001")
        filtered = self.chat("За 19.11.2026")["explanation"]
        self.assertEqual(filtered["facts"]["date_from"], "2026-11-19")
        self.assertEqual(filtered["facts"]["date_to"], "2026-11-19")
        fallback = self.chat("Найди платёж по УНП 000000102")["explanation"]
        self.assertEqual(fallback["facts"]["date_kind"], "Дата документа")
        self.assertEqual(self.writes(), self.before)

    def test_directory_ambiguity_and_empty_search_have_distinct_calls(self):
        ambiguous = self.chat("Найди платёж Север")["explanation"]
        self.assertEqual((ambiguous["state"], ambiguous["reason"], ambiguous["facts"]["matches"]),
                         ("needs_clarification", "ambiguous_counterparty", 2))
        self.assertEqual(self.calls(ambiguous), [("GET", 200)])
        self.assertEqual(self.chat("Что пошло не так?")["explanation"], ambiguous)
        empty = self.chat("Найди платёж «Бумажный склад» за ноябрь 2026")["explanation"]
        self.assertEqual(empty["reason"], "empty_search")
        self.assertEqual(empty["facts"]["date_from"], "2026-11-01")
        self.assertEqual(empty["facts"]["date_to"], "2026-11-30")
        self.assertEqual(self.calls(empty), [("GET", 200), ("GET", 200)])
        self.assertNotIn("source_document", empty["facts"])
        self.assertEqual(self.writes(), self.before)

    def test_missing_and_invalid_payment_slots(self):
        incomplete = self.chat("Переведи денег")["explanation"]
        self.assertEqual((incomplete["reason"], incomplete["facts"]["missing"]),
                         ("missing_parameters", "сумму, получателя"))
        self.assertEqual(self.calls(incomplete), [])
        negative = self.chat("Переведи минус 100 рублей")["explanation"]
        self.assertEqual(negative["reason"], "invalid_amount")
        self.assertNotIn("amount_minor", negative["facts"])
        self.assertEqual(self.chat("Почему ты не можешь выполнить операцию?")["explanation"], negative)
        next_step = self.chat("500 BYN")["explanation"]
        self.assertEqual(next_step["facts"]["amount_minor"], 50000)
        self.assertEqual(next_step["facts"]["missing"], "получателя")
        self.assertEqual(self.writes(), self.before)

    def test_preview_help_stays_read_only_and_preserves_version(self):
        prepared = self.preview()
        version = prepared["preview"]["version"]
        explanation = prepared["explanation"]
        self.assertEqual(explanation["state"], "awaiting_confirmation")
        self.assertEqual(explanation["facts"]["source_document"], prepared["preview"]["source_id"])
        self.assertEqual(explanation["facts"]["amount_minor"], prepared["preview"]["details"]["amount_minor"])
        self.assertEqual(explanation["write_requests"], 0)
        self.assertEqual(self.calls(explanation), [("GET", 200)] * 3)
        self.assertFalse(any(s["label"] == "Проверка достаточности остатка" for s in explanation["steps"]))
        for question in ("Что ты уже сделал?", "Почему требуется подтверждение?", "Откуда эти данные?"):
            reply = self.chat(question, version)
            self.assertEqual(reply["explanation"], explanation)
            self.assertEqual(reply["version"], version)
        self.assertEqual(self.writes(), self.before)
        self.assertEqual(self.events("SELECT state FROM drafts WHERE version=?", (version,)), [("pending",)])

    def test_confirmed_trace_matches_audit_and_bank(self):
        version = self.preview()["preview"]["version"]
        reply = authorize_payment(self.url, self.http, version)
        explanation = reply["explanation"]
        doc = reply["document_id"]
        self.assertEqual(self.calls(explanation), [("GET", 200)] * 3 + [
            ("POST", 201), ("PATCH", 200), ("GET", 200), ("POST", 200)])
        self.assertEqual(explanation["write_requests"], 3)
        self.assertEqual((explanation["facts"]["bank_status_id"], explanation["facts"]["document_id"]), (17020, doc))
        self.assertEqual(self.bank_sql("SELECT status_id FROM documents WHERE id=?", (doc,)), [(17020,)])
        self.assertEqual(self.writes(), self.before + 3)
        chain = self.events("SELECT audit_chain FROM drafts WHERE version=?", (version,))[0][0]
        self.assertNotEqual(chain, version)
        confirmation = self.events("SELECT seq,turn_id FROM events WHERE chain_id=? AND event='confirm' "
                                   "AND preview_version=?", (chain, version))
        self.assertEqual(len(confirmation), 1)
        seq, turn = confirmation[0]
        actual = self.events("SELECT event,http_code FROM events WHERE turn_id=? AND route IS NOT NULL ORDER BY seq",
                             (turn,))
        self.assertEqual(actual, self.calls(explanation))
        self.assertEqual(self.events("SELECT event FROM events WHERE turn_id=? AND seq>? AND route IS NOT NULL",
                                     (turn, seq)), [("POST",), ("PATCH",), ("GET",), ("POST",)])
        self.assertEqual(self.chat("да", version), reply)
        self.assertEqual(self.chat("Почему?")["explanation"], explanation)
        self.assertEqual(self.writes(), self.before + 3)

    def test_cancel_stale_and_expiry_explain_without_bank_calls(self):
        version = self.preview()["preview"]["version"]
        cancelled = self.chat("Отмена", version)["explanation"]
        self.assertEqual(cancelled["state"], "cancelled")
        self.assertEqual(self.calls(cancelled), [])
        self.assertEqual(self.chat("Почему?")["explanation"], cancelled)
        active = self.preview()["preview"]["version"]
        stale = self.chat("да", version)["explanation"]
        self.assertEqual(stale["reason"], "stale_preview")
        self.assertEqual(self.calls(stale), [])
        self.events("UPDATE drafts SET expires=0 WHERE version=?", (active,))
        expired = self.chat("да", active)["explanation"]
        self.assertEqual(expired["reason"], "expired_preview")
        self.assertEqual(self.calls(expired), [])
        self.assertEqual(self.writes(), self.before)

    def test_changed_details_requires_new_version_and_leaves_prior_trace(self):
        version = self.preview()["preview"]["version"]
        self.bank_sql("UPDATE documents SET amount_minor=11111 WHERE id='DEMO-PAY-002'")
        self.addCleanup(self.bank_sql, "UPDATE documents SET amount_minor=248050 WHERE id='DEMO-PAY-002'")
        response = authorize_payment(self.url, self.http, version)
        self.assertNotEqual(response["preview"]["version"], version)
        self.assertEqual(response["explanation"]["reason"], "changed_details")
        self.assertEqual(response["explanation"]["facts"]["amount_minor"], 11111)
        self.assertEqual(response["explanation"]["write_requests"], 0)
        invalidation = self.events("SELECT state,reason_code FROM events WHERE preview_version=? "
                                   "AND event='preview_invalidated'", (version,))
        self.assertEqual(invalidation, [("blocked", "replaced")])
        self.assertEqual(self.writes(), self.before)

    def test_insufficient_balance_reports_arithmetic_before_first_write(self):
        post(self.url, self.http, "/api/context", client_id="demo", account="DEMO-BYN-1003")
        self.preview()
        version = self.chat("Использовать выбранный счёт")["preview"]["version"]
        details = authorize_payment(self.url, self.http, version)["explanation"]
        self.assertEqual(details["reason"], "insufficient_balance")
        self.assertEqual(tuple(details["facts"][k] for k in ("amount_minor", "balance_minor", "shortfall_minor")),
                         (248050, 15000, 233050))
        self.assertEqual(self.calls(details), [("GET", 200)] * 3)
        self.assertEqual(sum(s["state"] == "skipped" for s in details["steps"]), 3)
        self.assertEqual(self.writes(), self.before)

    def test_http_500_in_search_and_in_fill_are_distinct(self):
        self.bank_sql("ALTER TABLE documents RENAME TO documents_offline")
        try:
            error = self.chat("Найди платёж Север Снаб")["explanation"]
            self.assertEqual(self.calls(error), [("GET", 200), ("GET", 500)])
            self.assertEqual(error["steps"][-1]["state"], "error")
            self.assertEqual(self.chat("Что пошло не так?")["explanation"], error)
        finally:
            self.bank_sql("ALTER TABLE documents_offline RENAME TO documents")
        version = self.preview()["preview"]["version"]
        self.bank_sql("""CREATE TRIGGER audit_fill BEFORE UPDATE OF purpose ON documents
                       BEGIN SELECT RAISE(ABORT,'raw-private-error'); END""")
        self.addCleanup(self.bank_sql, "DROP TRIGGER audit_fill")
        error = authorize_payment(self.url, self.http, version)["explanation"]
        self.assertEqual(self.calls(error)[-3:], [("POST", 201), ("PATCH", 500), ("GET", 200)])
        sign = next(s for s in error["steps"] if s["label"] == "Запрос на имитацию подписания")
        self.assertEqual(sign["state"], "skipped")
        self.assertEqual(self.writes(), self.before + 2)
        self.assertNotIn("raw-private-error", json.dumps(error))
        self.assertEqual(self.chat("Что пошло не так?")["explanation"], error)

    def test_uncertain_write_recovery_only_uses_reads(self):
        version = self.preview()["preview"]["version"]
        self.events("UPDATE drafts SET state='processing' WHERE version=?", (version,))
        reply = self.chat("да", version)
        detail = reply["explanation"]
        self.assertEqual((reply["state"], detail["reason"]), ("uncertain", "unconfirmed_write"))
        self.assertEqual(self.calls(detail), [("GET", 404)])
        self.assertEqual(self.chat("Почему?")["explanation"], detail)
        self.assertEqual(self.writes(), self.before)

    def test_lost_create_response_uses_the_recorded_key_and_never_resends(self):
        version = self.preview()["preview"]["version"]
        port = (self.folder / "mock_api.port").read_text(encoding="ascii")

        def drop_create_response(request, **options):
            response = urlopen(request, **options)
            if request.method == "POST" and request.full_url.endswith("/documents"):
                response.close()
                raise URLError("Dropped response in test")
            return response

        with patch.dict(os.environ, BANK_DEMO_DIR=str(self.folder)), closing(connect("assistant")) as db:
            session = db.execute("SELECT * FROM sessions WHERE version=?", (version,)).fetchone()
            issue = confirmation.issue(db, session, version, False)
            code = confirmation.notification(db, session)["notification"]["code"]
            bank = Bank(db, session["client_id"], "test-run", Audit(db, session))
            with patch("bank_client.MOCK_API_URL", f"http://127.0.0.1:{port}"), patch(
                    "bank_client.urlopen", side_effect=drop_create_response):
                reply = decide(db, session, bank, version, True, authorization=(issue["challenge"], code))

        detail = reply["explanation"]
        self.assertEqual((reply["state"], detail["reason"]), ("uncertain", "unconfirmed_write"))
        self.assertEqual(self.calls(detail)[-2:], [("POST", None), ("GET", 200)])
        self.assertEqual(detail["write_requests"], 1)
        self.assertEqual(self.bank_sql("SELECT status_id FROM documents WHERE id=?", (reply["document_id"],)), [(10,)])
        self.assertEqual(self.writes(), self.before + 1)
        recheck = self.chat("да", version)["explanation"]
        self.assertEqual(self.calls(recheck), [("GET", 200)])
        self.assertEqual(self.writes(), self.before + 1)

    def test_scope_and_minimal_audit_data(self):
        self.bank_sql("UPDATE documents SET purpose=? WHERE id='DEMO-PAY-002'",
                      ("<em>demonstration-purpose</em>",))
        self.addCleanup(self.bank_sql, "UPDATE documents SET purpose=? WHERE id='DEMO-PAY-002'",
                        ("Оплата партии упаковки по счёту № 42",))
        result = self.preview()
        self.assertEqual(result["explanation"]["facts"]["purpose"], "<em>demonstration-purpose</em>")
        self.assertIsNone(self.chat("Почему?", client=browser())["explanation"])
        post(self.url, self.http, "/api/context", client_id="studio")
        self.assertIsNone(self.chat("Почему?")["explanation"])
        self.chat("Найди платёж «private-transcript-marker»")
        journal = str(self.events("SELECT * FROM events"))
        self.assertNotIn("demonstration-purpose", journal)
        self.assertNotIn("private-transcript-marker", journal)
        self.assertNotIn("DEMO-BYN-1001", journal)
        for session_id, in self.events("SELECT id FROM sessions"):
            self.assertNotIn(session_id, journal)
        self.assertEqual(self.writes(), self.before)


class ForecastExplanationTest(DemoServices, unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        with closing(sqlite3.connect(cls.folder / "bank.sqlite")) as db, db:
            prepare_history(db)

    def test_calculated_coverage_pages_and_latest_failure(self):
        client = browser()
        def chat(message):
            return post(self.url, client, message=message)

        initial = chat("Хватит ли денег до конца месяца?")
        detail = initial["explanation"]
        self.assertEqual(detail["facts"]["balance_minor"], 200000)
        self.assertEqual(detail["facts"]["expected_minor"], 91500)
        self.assertEqual(detail["facts"]["remaining_minor"], 108500)
        self.assertEqual(detail["facts"]["coverage"], {
            "executed": 123, "incoming": 113, "unattributed_outgoing": 0,
            "eligible_expenses": 10, "used_expenses": 9, "expenses_outside_series": 1})
        history = next(s for s in detail["steps"] if s["label"] == "Чтение страницы истории счёта")
        self.assertEqual(history["count"], 2)
        self.assertEqual(chat("Какие операции ты учитывал?")["forecast"], initial["forecast"])
        wrong = chat("Покажи прогноз до 31.02.2027")
        self.assertEqual(wrong["explanation"]["reason"], "invalid_period")
        self.assertEqual(chat("Почему?")["explanation"], wrong["explanation"])
        self.assertEqual(chat("Покажи предыдущий успешный прогноз")["explanation"], detail)
        post(self.url, client, "/api/context", client_id="demo", account="DEMO-BYN-1003")
        self.assertIsNone(chat("Почему?")["explanation"])
        short = chat("Хватит ли денег до конца месяца?")
        self.assertEqual(short["explanation"]["reason"], "insufficient_history")
        self.assertIsNone(short["forecast"]["remaining_minor"])
        self.assertEqual(sql(self.folder, "bank", "SELECT count(*) FROM write_calls"), [(0,)])

    def test_explanation_on_extended_demo(self):
        with ExitStack() as cleanup:
            temp = tempfile.TemporaryDirectory()
            cleanup.callback(cleanup_temporary, temp)
            folder = Path(temp.name)
            generate(folder, 8271, date(2026, 12, 1), 1200)
            env = dict(os.environ, BANK_DEMO_DIR=str(folder))
            env["MOCK_API_URL"] = start_service("mock_api", folder, env, cleanup.callback)
            url = start_service("app", folder, env, cleanup.callback)
            client = browser()
            result = post(url, client, message="Хватит ли денег до конца месяца?")
            self.assertTrue(result["forecast"]["regular"])
            proof = result["explanation"]
            self.assertEqual(proof["write_requests"], 0)
            self.assertEqual(proof["facts"]["remaining_minor"],
                             proof["facts"]["balance_minor"] - proof["facts"]["expected_minor"])
            self.assertEqual(sql(folder, "bank", "SELECT count(*) FROM write_calls"), [(0,)])

    def test_missing_history_does_not_replace_last_numerical_forecast(self):
        client = browser()
        original = post(self.url, client, message="Хватит ли денег до конца месяца?")
        sql(self.folder, "bank", "ALTER TABLE documents RENAME TO documents_offline")
        try:
            sql(self.folder, "bank", "CREATE VIEW documents AS SELECT * FROM documents_offline WHERE 0")
            try:
                latest = post(self.url, client, message="Покажи прогноз через неделю")
                self.assertEqual(latest["forecast"]["status"], "no_history")
                why = post(self.url, client, message="Почему?")
                self.assertEqual(why["forecast"], latest["forecast"])
                self.assertEqual(why["explanation"], latest["explanation"])
                previous = post(self.url, client, message="Покажи предыдущий успешный прогноз")
                self.assertEqual(previous["forecast"], original["forecast"])
                self.assertEqual(previous["explanation"], original["explanation"])
            finally:
                sql(self.folder, "bank", "DROP VIEW documents")
        finally:
            sql(self.folder, "bank", "ALTER TABLE documents_offline RENAME TO documents")


class AuditStorageTest(unittest.TestCase):
    def test_migrations_keep_legacy_records_and_failed_http_payload_out_of_audit(self):
        with tempfile.TemporaryDirectory() as name, patch.dict(os.environ, BANK_DEMO_DIR=name):
            folder = Path(name)
            with closing(sqlite3.connect(folder / "assistant.sqlite")) as db, db:
                db.executescript("""
                    CREATE TABLE sessions(id TEXT PRIMARY KEY, client_id TEXT, account TEXT,
                        intent TEXT, version TEXT, explanation TEXT);
                    INSERT INTO sessions VALUES('old-session','demo','old-account',NULL,NULL,'old explanation');
                    CREATE TABLE drafts(version TEXT PRIMARY KEY, session_id TEXT, client_id TEXT,
                        account TEXT, snapshot TEXT, expires REAL, state TEXT, document_id TEXT, result TEXT);
                    INSERT INTO drafts VALUES('old-version','old-session','demo','old-account','{}',0,'cancelled',NULL,NULL);
                    CREATE TABLE events(seq INTEGER PRIMARY KEY,time TEXT DEFAULT 'old',
                        run_id TEXT NOT NULL,request_id TEXT,event TEXT NOT NULL,route TEXT,
                        http_code INTEGER,outcome TEXT,document_id TEXT);
                    INSERT INTO events(run_id,event) VALUES('legacy-run','confirm');
                """)
            initialize()
            initialize()
            self.assertEqual(sql(folder, "assistant", "SELECT run_id,event FROM events"), [("legacy-run", "confirm")])
            self.assertEqual(sql(folder, "assistant", "SELECT state FROM drafts"), [("cancelled",)])
            with closing(connect("assistant")) as db:
                session = db.execute("SELECT * FROM sessions").fetchone()
                audit = Audit(db, session, 3)
                failure = HTTPError("http://mock/private-query", 500, "private-reason", {},
                                    io.BytesIO(b"private-secret"))
                with patch("bank_client.urlopen", side_effect=failure):
                    with self.assertRaisesRegex(BankError, "^HTTP 500$"):
                        Bank(db, "demo", "test-run", audit).get("/counterparties", name="private-name")
                projection = json.dumps(audit.project("Не удалось прочитать справочник."), ensure_ascii=False)
            events = str(sql(folder, "assistant", "SELECT * FROM events"))
            for private in ("private-", "old-account", "old-session"):
                self.assertNotIn(private, events + projection)
            self.assertEqual(sql(folder, "assistant", "SELECT http_code FROM events WHERE event='GET'"), [(500,)])
