import json
import sqlite3
import unittest
from contextlib import closing
from datetime import date
from http.cookiejar import CookieJar
from urllib.request import HTTPCookieProcessor, Request, build_opener

from model.intent import train
from model.requests import Intent, parse_message
from service_support import authorize_payment, DemoServices


class ParserTest(unittest.TestCase):
    def test_extracts_period_amount_and_supplier_together(self):
        classifier = train()
        actual = parse_message(
            "Глянь свежий перевод на 1 250,00 BYN для ООО «Север Снаб» за прошлый месяц",
            classifier, today=date(2026, 12, 1),
        )
        self.assertEqual(actual.intent, Intent.SEARCH)
        self.assertEqual(actual.query.supplier, "север снаб")
        self.assertEqual(actual.query.filters(),
                         {"amountMinor": 125000, "currency": "BYN", "dateFrom": "2026-11-01", "dateTo": "2026-11-30"})

    def test_bad_amount_and_inverted_period_prompt_clarification(self):
        classifier = train()
        for message in (
            "найди платёж Север Снаб на -100 BYN",
            "найди платёж Север Снаб с 20.11.2026 по 18.11.2026",
        ):
            with self.subTest(message=message):
                self.assertIsNotNone(parse_message(message, classifier).clarification)


class NaturalLanguageChatTest(DemoServices, unittest.TestCase):
    def setUp(self):
        self.browser = build_opener(HTTPCookieProcessor(CookieJar()))
        self.before = self.writes()

    def writes(self):
        with closing(sqlite3.connect(self.folder / "bank.sqlite")) as db:
            return db.execute("SELECT COUNT(*) FROM write_calls").fetchone()[0]

    def chat(self, message, version=None, browser=None):
        data = json.dumps({"message": message, "version": version}, ensure_ascii=False).encode("utf-8")
        request = Request(self.url + "/api/chat", data=data, headers={"Content-Type": "application/json"})
        with (browser or self.browser).open(request, timeout=5) as response:
            return json.load(response)

    def test_direct_and_colloquial_queries_skip_supplier_clarification(self):
        for message in (
            "Найди последний платёж поставщику Север Снаб",
            "найди ласт платеж поставщику север снаб",
            "Поищи крайнюю оплату контрагенту Северу Снабу",
            "нади последнии платеш север снап",
            "Покажи перевод по УНП 000000101",
        ):
            with self.subTest(message=message):
                reply = self.chat(message)
                self.assertFalse(reply["awaiting_supplier"], reply)
                self.assertEqual(reply["payment"]["document_id"], "DEMO-PAY-002")
        self.assertEqual(self.writes(), self.before)

    def test_period_and_amount_filter_executed_history(self):
        by_range = self.chat("Покажи перевод по УНП 000000101 с 1 по 19 ноября 2026")
        self.assertEqual(by_range["payment"]["document_id"], "DEMO-PAY-001")
        by_amount = self.chat("Глянь перевод компании «Север Снаб» на сумму 1250 за ноябрь 2026")
        self.assertEqual(by_amount["payment"]["amount_minor"], 125000)
        pending = self.chat("Покажи платёж поставщику Север Снаб за 25.11.2026")
        self.assertIn("нет исполненных платежей", pending["message"])
        self.assertIsNone(pending["payment"])

    def test_followup_changes_period_without_reentering_supplier(self):
        first = self.chat("Найди последний платёж Север Снаб")
        self.assertEqual(first["payment"]["document_id"], "DEMO-PAY-002")
        older = self.chat("А за 19.11.2026?")
        self.assertEqual(older["payment"]["document_id"], "DEMO-PAY-001")
        self.assertEqual(self.writes(), self.before)

    def test_slot_replies_keep_filters_and_disambiguate_by_unp(self):
        self.assertTrue(self.chat("Найди платёж на 315 BYN")["awaiting_supplier"])
        self.assertTrue(self.chat("за ноябрь 2026")["awaiting_supplier"])
        choice = self.chat("Север")
        self.assertIn("несколько совпадений", choice["message"])
        result = self.chat("УНП: 000000102")
        self.assertEqual(result["payment"]["document_id"], "DEMO-PAY-004")

    def test_reference_repeats_exact_older_result_with_new_version(self):
        no_context = self.chat("повтори этот платёж")
        self.assertIn("ещё нет найденного платежа", no_context["message"])
        self.chat("Найди платёж Север Снаб за 19.11.2026")
        preview = self.chat("повтори этот платёж")["preview"]
        self.assertEqual(preview["details"]["amount_minor"], 125000)
        self.assertEqual(preview["source_id"], "DEMO-PAY-001")
        self.assertIn("DEMO-PAY-001", self.chat("Почему?")["message"])
        other_session = build_opener(HTTPCookieProcessor(CookieJar()))
        self.assertEqual(self.chat("да", preview["version"], other_session)["state"], "stale")
        self.assertEqual(self.writes(), self.before)
        result = authorize_payment(self.url, self.browser, preview["version"])
        self.assertEqual(result["state"], "complete")
        self.assertEqual(self.writes(), self.before + 3)

    def test_intent_switch_and_ambiguous_decision_invalidate_old_preview(self):
        self.assertTrue(self.chat("Скопируй прошлый платёж для отправки")["awaiting_supplier"])
        search = self.chat("Нет, лучше глянь предыдущую оплату Север Снаб")
        self.assertEqual(search["payment"]["document_id"], "DEMO-PAY-002")
        self.assertIsNone(search["preview"])
        first = self.chat("Повтори этот платёж")["preview"]
        self.chat("не повторяй, а покажи платёж Север Сервис")
        self.assertEqual(self.chat("да", first["version"])["state"], "stale")
        second = self.chat("Повтори эту операцию")["preview"]
        self.assertEqual(second["source_id"], "DEMO-PAY-004")
        self.assertIsNone(self.chat("да, но на 100 BYN", second["version"])["preview"])
        self.assertEqual(self.chat("да", second["version"])["state"], "stale")
        self.assertEqual(self.writes(), self.before)

    def test_unsupported_request_and_edits_do_not_create_payments(self):
        self.assertIn("Доступны поиск", self.chat("Сделай прогноз курса валют")["message"])
        draft = self.chat("Продублируй предыдущую оплату Север Снаб")["preview"]
        edited = self.chat("Измени сумму на 100 рублей")
        self.assertIn("по его реквизитам", edited["message"])
        self.assertIsNone(edited["preview"])
        self.assertEqual(self.chat("да", draft["version"])["state"], "stale")
        self.assertEqual(self.writes(), self.before)
