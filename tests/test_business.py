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

    def test_scenario_targets_specific_event_and_compares_named_variants(self):
        client = browser()
        before = self.writes()
        def chat(message):
            return post(self.url, client, message=message)

        initial = chat("Что если потратить 200 рублей завтра?")["analysis"]
        self.assertEqual(len(initial["events"]), 1)
        added = chat("Добавь 300 рублей поступлений через неделю")["analysis"]
        self.assertEqual([event["amount_minor"] for event in added["events"]], [20000, 30000])
        self.assertIsNone(chat("Удали событие")["analysis"])
        question = chat("Добавь 500 рублей поступлений")
        self.assertIn("На какой день", question["message"])
        pending = chat("Через две недели")["analysis"]
        self.assertEqual(pending["events"][2]["amount_minor"], 50000)
        self.assertEqual(date.fromisoformat(pending["events"][2]["date"]), minsk_today() + timedelta(days=14))
        self.assertEqual(len(chat("Убери последнее поступление")["analysis"]["events"]), 2)
        moved = chat("Перенеси второе событие на три дня позже")["analysis"]
        self.assertEqual(date.fromisoformat(moved["events"][1]["date"]), minsk_today() + timedelta(days=10))
        self.assertEqual(chat("Сохрани сценарий как вложения")["analysis"]["comparison"][0]["title"], "вложения")
        removed = chat("Удали событие № 1")["analysis"]
        self.assertEqual([event["amount_minor"] for event in removed["events"]], [30000])
        self.assertEqual(chat("Вернись к базовому прогнозу")["analysis"]["events"], [])
        self.assertEqual(self.writes(), before)
        post(self.url, client, path="/api/context", client_id="studio")
        other = chat("Сравни варианты")["analysis"]
        self.assertEqual(other["comparison"], [])

    def test_moving_a_calculated_charge_shifts_only_its_date(self):
        today = date(2026, 12, 1)
        account = {"as_of": today.isoformat(), "balance_minor": 100000, "title": "Счёт",
                   "number": "DEMO-BYN-1", "currency": "BYN"}
        rows = [{"id": f"HISTORY-{n}", "day": today - timedelta(days=7 * n - 2),
                 "category": "Аренда", "supplier": "Плановая аренда", "counterparty_id": "fixture",
                 "direction": "out", "amount_minor": 10000} for n in (1, 2, 3)]
        old = today + timedelta(days=2)
        new = today + timedelta(days=5)
        move = {"source_date": old.isoformat(), "date": new.isoformat(), "source_ids": ["HISTORY-1"],
                "amount_minor": 10000, "direction": "out"}
        result = what_if(rows, account, date(2025, 12, 1), [move])
        points = {point["date"]: point["balance_minor"] for point in result["points"]}
        self.assertEqual(points[old.isoformat()], 100000)
        self.assertEqual(points[new.isoformat()], 90000)
        self.assertEqual(result["difference_minor"], 0)
        with self.assertRaises(ValueError):
            what_if(rows, account, date(2025, 12, 1), [move, move])

    def test_calendar_requires_choice_when_estimate_differs_from_last_payment(self):
        today = minsk_today()
        with closing(sqlite3.connect(self.folder / "bank.sqlite")) as db, db:
            for index, value in ((1, 24900), (2, 22000), (3, 23250)):
                day = (today - timedelta(days=7 * index - 1)).isoformat()
                db.execute("""INSERT INTO documents
                    (id,status_id,document_date,executed_at,payer_account,counterparty_id,supplier,unp,
                     recipient_account,amount_minor,currency,purpose,category)
                    SELECT ?,17041,?,? ,payer_account,counterparty_id,supplier,unp,recipient_account,
                           ?,currency,'Регулярное обслуживание','Контрольный прогноз'
                    FROM documents WHERE id='DEMO-PAY-002'""", (f"ESTIMATE-{index}", day, day + "T10:00:00", value))
        try:
            client = browser()
            before = self.writes()
            calendar = post(self.url, client, message="Автопилот")["analysis"]
            index, event = next((i, event) for i, event in enumerate(calendar["events"], 1)
                                if event["category"] == "Контрольный прогноз")
            self.assertEqual(event["amount_minor"], 23250)
            blocked = post(self.url, client, message=f"Подготовь оплату события № {index}")
            self.assertIsNone(blocked["preview"])
            self.assertIn("249,00", blocked["message"])
            chosen = post(self.url, client, message=f"По прогнозу событие № {index}")
            preview = chosen["preview"]
            self.assertIsNotNone(preview, chosen["message"])
            self.assertEqual(preview["details"]["amount_minor"], 23250)
            self.assertEqual(self.writes(), before)
            result = authorize_payment(self.url, client, preview["version"])
            self.assertEqual(result["state"], "complete")
            self.assertEqual(self.writes(), before + 3)
        finally:
            with closing(sqlite3.connect(self.folder / "bank.sqlite")) as db, db:
                db.execute("DELETE FROM documents WHERE id LIKE 'ESTIMATE-%'")
