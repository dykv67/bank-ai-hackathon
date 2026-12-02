import unittest
from datetime import date

from model.requests import forecast_horizon, forecast_period_reply
from service_support import DemoServices
from test_stage32 import bank_writes, browser, post


class CalendarLanguageTest(unittest.TestCase):
    def test_spoken_dates_use_injected_day(self):
        today = date(2026, 12, 2)
        for text, expected in {
            "к пятнице": date(2026, 12, 4),
            "до пятнадцатого числа": date(2026, 12, 15),
            "до пятого мая": date(2027, 5, 5),
            "до 02.01": date(2027, 1, 2),
            "через полторы недели": date(2026, 12, 13),
            "до конца квартала": date(2026, 12, 31),
            "в конце февраля": date(2027, 2, 28),
            "до двадцать девятого февраля": date(2028, 2, 29),
        }.items():
            with self.subTest(text=text):
                self.assertEqual(forecast_horizon(text, today), expected)
                self.assertTrue(forecast_period_reply(text))

    def test_impossible_date_is_rejected(self):
        with self.assertRaises(ValueError):
            forecast_horizon("до 31 апреля", date(2026, 12, 2))


class AnalyticalLanguageTest(DemoServices, unittest.TestCase):
    def test_analytical_context_and_negations_leave_ledger_untouched(self):
        client = browser()
        before = bank_writes(self.folder)
        phrases = [
            ("Сколько будет денег, если дополнительно потрачу 130 рублей завтра?", "what_if"),
            ("Нет, давай за сто рублей", "what_if"),
            ("Покажи график плановых платежей", "autopilot"),
            ("Повтори платёж Север Снаб", None),
        ]
        for message, intent in phrases:
            reply = post(self.url, client, message=message)
            analysis = reply["analysis"]
            self.assertEqual(analysis["kind"] if analysis else None, intent, reply["message"])
        grant = reply["preview"]["version"]
        declined = post(self.url, client, message="Не переводи деньги по договору", version=grant)
        self.assertIsNone(declined["document_id"])
        self.assertEqual(bank_writes(self.folder), before)

    def test_old_search_cursor_does_not_parse_analytical_state_as_payment(self):
        client = browser()
        self.assertIsNotNone(post(self.url, client, message="Найди платёж Север Снаб")["payment"])
        self.assertIsNotNone(post(self.url, client, message="Что если потратить 130 рублей завтра?")["analysis"])
        reply = post(self.url, client, message="А предыдущий")
        self.assertIsNone(reply["payment"])
        self.assertIsNone(reply["preview"])
