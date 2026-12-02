import sqlite3
import unittest
from contextlib import closing
from datetime import date, timedelta

from business import what_if
from calendar_utils import minsk_today
from service_support import DemoServices, authorize_payment
from test_stage32 import browser, post


class BusinessTest(DemoServices, unittest.TestCase):
    def writes(self):
        with closing(sqlite3.connect(self.folder / "bank.sqlite")) as db:
            return db.execute("SELECT COUNT(*) FROM write_calls").fetchone()[0]

    def test_calendar_prepares_preview_and_rejects_duplicate_from_another_session(self):
        before = self.writes()
        today = minsk_today()
        with closing(sqlite3.connect(self.folder / "bank.sqlite")) as db, db:
            for index in (1, 2, 3):
                day = (today - timedelta(days=7 * index + 1)).isoformat()
                db.execute("""INSERT INTO documents
                    (id,status_id,document_date,executed_at,payer_account,counterparty_id,supplier,unp,
                     recipient_account,amount_minor,currency,purpose,category)
                    SELECT ?,17041,?,? ,payer_account,counterparty_id,supplier,unp,recipient_account,
                           23000,currency,'Проектная аренда','Тестовый календарь'
                    FROM documents WHERE id='DEMO-PAY-002'""", (f"PLAN-{index}", day, day + "T10:00:00"))
        first, second = browser(), browser()
        versions = []
        for client in (first, second):
            result = post(self.url, client, message="Автопилот")["analysis"]
            self.assertTrue(result["events"])
            reply = post(self.url, client, message="Подготовь ближайшую оплату")
            self.assertTrue(reply["preview"], reply["message"])
            versions.append(reply["preview"]["version"])
        self.assertEqual(self.writes(), before)
        self.assertEqual(authorize_payment(self.url, first, versions[0])["state"], "complete")
        self.assertEqual(authorize_payment(self.url, second, versions[1])["state"], "blocked")
        self.assertEqual(self.writes(), before + 3)

    def test_chat_analytics_do_not_call_bank_writes(self):
        before = self.writes()
        client = browser()
        pulse = post(self.url, client, message="Как вообще дела у моего бизнеса?")["analysis"]
        self.assertEqual(pulse["kind"], "pulse")
        self.assertEqual(pulse["current"]["net_minor"],
                         pulse["current"]["incoming_minor"] - pulse["current"]["outgoing_minor"])
        baseline = post(self.url, client, message="А если я завтра куплю оборудование за пять тысяч?")["analysis"]
        self.assertEqual(baseline["events"][0]["amount_minor"], 500000)
        edit = post(self.url, client, message="Нет, давай лучше за три тысячи")["analysis"]
        self.assertEqual(edit["events"][0]["amount_minor"], 300000)
        addition = post(self.url, client, message="Добавь ещё две тысячи поступлений через неделю")["analysis"]
        self.assertEqual([event["direction"] for event in addition["events"]], ["out", "in"])
        calendar = post(self.url, client, message="Какие расходы меня ждут в ближайшие две недели?")["analysis"]
        self.assertEqual(calendar["kind"], "autopilot")
        self.assertEqual(self.writes(), before)

    def test_what_if_arithmetic_and_timeline(self):
        account = {"as_of": "2026-12-01", "balance_minor": 1240000, "title": "Счёт",
                   "number": "DEMO-BYN-1", "currency": "BYN"}
        rows = [{"day": date(2026, 11, day), "direction": "in", "amount_minor": 100}
                for day in (1, 15, 30)]
        event = {"date": "2026-12-02", "amount_minor": 800000, "direction": "out"}
        result = what_if(rows, account, date(2025, 12, 1), [event])
        self.assertEqual(result["baseline_minor"], 1240000)
        self.assertEqual(result["scenario_minor"], 440000)
        self.assertEqual(result["points"][-1]["date"], result["period_to"])
