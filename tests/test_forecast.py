import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from datetime import date
from http.cookiejar import CookieJar
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import HTTPCookieProcessor, Request, build_opener

from forecast import analyze, history
from generate_demo import generate
from service_support import DemoServices

DAY = date(2026, 12, 1)
END = date(2026, 12, 31)
START = date(2025, 12, 1)
ACCOUNT = "DEMO-BYN-1001"


def prepare_history(db):
    db.execute("DELETE FROM documents")
    db.execute("CREATE TABLE demo_dataset(as_of TEXT)")
    db.execute("INSERT INTO demo_dataset VALUES(?)", (DAY.isoformat(),))
    db.execute("UPDATE accounts SET balance_minor=200000 WHERE number=?", (ACCOUNT,))
    data = [
        ("w1", "2026-11-03", 10000, "sever", "Транспорт"),
        ("w2", "2026-11-10", 11000, "sever", "Транспорт"),
        ("w3", "2026-11-17", 10000, "sever", "Транспорт"),
        ("w4", "2026-11-24", 10500, "sever", "Транспорт"),
        ("w5a", "2026-12-01", 4000, "sever", "Транспорт"),
        ("w5b", "2026-12-01", 6000, "sever", "Транспорт"),
        ("m1", "2026-09-12", 50100, "sever-service", "Аренда"),
        ("m2", "2026-10-13", 52000, "sever-service", "Аренда"),
        ("m3", "2026-11-12", 51500, "sever-service", "Аренда"),
        ("one-time", "2026-10-19", 999900, "paper", "Ремонт"),
    ]

    def add(data, status=17041, direction="out", currency="BYN", account=ACCOUNT):
        ident, day, value, party, category = data
        db.execute("""INSERT INTO documents(id,status_id,document_date,executed_at,payer_account,counterparty_id,
                   supplier,unp,recipient_account,amount_minor,currency,purpose,direction,category)
                   SELECT ?,?,?,?,?,id,name,unp,recipient_account,?,?,?, ?,? FROM counterparties WHERE id=?""",
                   (ident, status, day, day + "T10:00:00", account, value, currency,
                    "Тест · " + category, direction, category, party))

    for row in data:
        add(row)
    for i, day in enumerate(("2026-09-11", "2026-10-11", "2026-11-11")):
        add((f"in-{i}", day, 500000, "paper", "Выручка"), direction="in")
        add((f"pending-{i}", day, 250000, "paper", "Налоги"), status=17020)
        add((f"foreign-{i}", day, 250000, "paper", "Налоги"), currency="USD")
    for i in range(110):
        add((f"in-page-{i}", "2026-11-01", 1000, "paper", "Выручка"), direction="in")
    add(("short", "2026-11-29", 1000, "paper", "ПО"), account="DEMO-BYN-1003")
    for i, day in enumerate(("2026-09-01", "2026-10-19", "2026-11-02")):
        # Distinct dates and unequal amounts cannot be reasonably attributed to a pattern.
        db.execute("""INSERT INTO documents(id,status_id,document_date,executed_at,payer_account,amount_minor,
                   currency,direction) VALUES (?,17041,?,?, 'DEMO-BYN-2001',?, 'BYN','in')""",
                   (f"studio-{i}", day, day + "T10:00:00", (i+1)*9900))


class ForecastHTTPTest(DemoServices, unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        with closing(sqlite3.connect(cls.folder / "bank.sqlite")) as db, db:
            prepare_history(db)

    def setUp(self):
        self.http = build_opener(HTTPCookieProcessor(CookieJar()))
        self.addCleanup(self.reset_balance)

    def reset_balance(self):
        self.sql("UPDATE accounts SET balance_minor=200000 WHERE number=?", (ACCOUNT,))

    def sql(self, query, params=()):
        with closing(sqlite3.connect(self.folder / "bank.sqlite")) as db, db:
            return db.execute(query, params).fetchall()

    def post(self, url, data):
        with self.http.open(Request(self.url + url, json.dumps(data).encode(), {"Content-Type": "application/json"}),
                            timeout=5) as response:
            return json.load(response)

    def chat(self, message, **data):
        return self.post("/api/chat", {"message": message, **data})

    def test_exact_projection_and_paginated_evidence(self):
        response = self.chat("Хватит ли денег до конца месяца?")["forecast"]
        self.assertEqual((response["as_of"], response["period_from"], response["period_to"]),
                         ("2026-12-01", "2026-12-02", "2026-12-31"))
        self.assertEqual((response["expected_minor"], response["remaining_minor"], response["status"]),
                         (91500, 108500, "enough"))
        series = {row["cadence"]: row for row in response["regular"]}
        self.assertEqual(series["monthly"]["projected_dates"], ["2026-12-12"])
        self.assertEqual(series["weekly"]["projected_dates"], ["2026-12-08", "2026-12-15", "2026-12-22", "2026-12-29"])
        self.assertEqual(series["weekly"]["observations"][-1]["document_ids"], ["w5a", "w5b"])
        self.assertEqual(response["points"], [
            {"date": "2026-12-01", "balance_minor": 200000},
            {"date": "2026-12-08", "expense_minor": 10000, "balance_minor": 190000},
            {"date": "2026-12-12", "expense_minor": 51500, "balance_minor": 138500},
            {"date": "2026-12-15", "expense_minor": 10000, "balance_minor": 128500},
            {"date": "2026-12-22", "expense_minor": 10000, "balance_minor": 118500},
            {"date": "2026-12-29", "expense_minor": 10000, "balance_minor": 108500},
        ])
        self.assertEqual(self.sql("SELECT count(*) FROM write_calls"), [(0,)])
        with closing(sqlite3.connect(self.folder / "assistant.sqlite")) as assistant:
            self.assertGreaterEqual(assistant.execute("SELECT count(*) FROM events WHERE route LIKE '%account-history'")
                                    .fetchone()[0], 2)

    def test_deficit_and_zero_balance_projection(self):
        for balance, status, remaining, day in ((91500, "exact", 0, None),
                                                  (15000, "deficit", -76500, "2026-12-12")):
            with self.subTest(balance=balance):
                self.sql("UPDATE accounts SET balance_minor=? WHERE number=?", (balance, ACCOUNT))
                result = self.chat("Какой у меня прогноз расходов?")["forecast"]
                self.assertEqual((result["status"], result["remaining_minor"], result["deficit_date"]),
                                 (status, remaining, day))

    def test_missing_short_and_irregular_history_scoped_to_account(self):
        for client, account, expected in (("demo", "DEMO-BYN-1002", "no_history"),
                                           ("demo", "DEMO-BYN-1003", "insufficient_history"),
                                           ("studio", "DEMO-BYN-2001", "no_regular")):
            self.post("/api/context", {"client_id": client, "account": account})
            self.assertIn("Пока нет", self.chat("Почему?")["message"])
            forecast = self.chat("Какие регулярные расходы у меня есть?")["forecast"]
            self.assertEqual((forecast["status"], forecast["account_number"]), (expected, account))
            self.assertEqual(forecast["regular"], [])
        with self.assertRaises(HTTPError) as error:
            self.post("/api/context", {"client_id": "studio", "account": ACCOUNT})
        self.assertEqual(error.exception.code, 422)

    def test_period_followups_and_explanation_are_bound_to_displayed_snapshot(self):
        self.assertIsNone(self.chat("Хватит средств до 27.11.2026?")["forecast"])
        first = self.chat("Через неделю")["forecast"]
        self.assertEqual(first["period_to"], "2026-12-08")
        second = self.chat("А если посмотреть на следующий месяц?")["forecast"]
        self.assertEqual(second["period_to"], "2027-01-31")
        self.sql("UPDATE accounts SET balance_minor=7300 WHERE number=?", (ACCOUNT,))
        for why in ("Почему?", "Как ты это посчитал?", "Какие операции ты учитывал?", "Откуда эти цифры?"):
            self.assertEqual(self.chat(why)["forecast"], second)

    def test_api_failure_and_pending_payment_invalidation(self):
        preview = self.chat("Повтори платёж Север Снаб")["preview"]
        self.assertTrue(preview)
        self.sql("ALTER TABLE documents RENAME TO documents_offline")
        try:
            self.assertIn("Не удалось получить", self.chat("Что мне предстоит оплатить?")["message"])
        finally:
            self.sql("ALTER TABLE documents_offline RENAME TO documents")
        self.assertEqual(self.chat("да", version=preview["version"])["state"], "stale")
        self.assertEqual(self.sql("SELECT count(*) FROM write_calls"), [(0,)])

    def test_error_after_success_explains_latest_attempt_instead_of_old_card(self):
        success = self.chat("Хватит ли денег до конца месяца?")["forecast"]
        self.sql("ALTER TABLE documents RENAME TO documents_offline")
        try:
            failed = self.chat("А на следующей неделе?")
            self.assertIsNone(failed["forecast"])
            self.assertIn("историю исполненных операций", failed["message"])
            why = self.chat("Почему?")
            self.assertIsNone(why["forecast"])
            self.assertIn("Без неё нельзя оценить", why["message"])
            past = self.chat("Покажи предыдущий успешный прогноз")
            self.assertEqual(past["forecast"], success)
            self.assertIn("01.12.2026", past["message"])
        finally:
            self.sql("ALTER TABLE documents_offline RENAME TO documents")
        self.post("/api/context", {"client_id": "studio", "account": "DEMO-BYN-2001"})
        self.assertIsNone(self.chat("Почему?")["forecast"])
        self.assertEqual(self.sql("SELECT count(*) FROM write_calls"), [(0,)])

    def test_invalid_period_after_success_explains_the_period_error(self):
        month = self.chat("Хватит ли денег до конца месяца?")["forecast"]
        week = self.chat("А на следующей неделе?")["forecast"]
        self.assertEqual(week["period_to"], "2026-12-13")
        self.assertNotEqual(month, week)
        self.assertEqual(self.chat("Почему?")["forecast"], week)
        for phrase in ("Хватит ли денег до 31.02.2027?", "Покажи прогноз до 31.02.2027"):
            with self.subTest(phrase=phrase):
                failed = self.chat(phrase)
                self.assertIsNone(failed["forecast"])
                self.assertIn("Укажите будущую дату", failed["message"])
                why = self.chat("Как ты это посчитал?")
                self.assertIsNone(why["forecast"])
                self.assertIn("Укажите будущую дату", why["message"])


class ForecastGeneratorTest(unittest.TestCase):
    def test_two_independent_populations_and_quarterly_schedule(self):
        for seed in (314159, 271828):
            with self.subTest(seed=seed), tempfile.TemporaryDirectory() as folder:
                dest = Path(folder)
                generate(dest, seed, DAY, 1200)
                with closing(sqlite3.connect(dest / "bank.sqlite")) as db:
                    db.row_factory = sqlite3.Row
                    account = dict(db.execute("SELECT * FROM accounts WHERE number=?", (ACCOUNT,)).fetchone())
                    account["as_of"] = DAY.isoformat()
                    rows = [{**row, "day": date.fromisoformat(row["executed_at"][:10])}
                            for row in db.execute("""SELECT * FROM documents WHERE payer_account=?
                                AND currency='BYN' AND status_id=17041 AND executed_at IS NOT NULL""", (ACCOUNT,))]
                result = analyze(rows, account, START, END)
                self.assertEqual(result["status"], "enough")
                self.assertIn("quarterly", {series["cadence"] for series in result["regular"]})
                self.assertIn("weekly", {series["cadence"] for series in result["regular"]})
                self.assertIn("monthly", {series["cadence"] for series in result["regular"]})

    def test_no_double_count_and_validation_across_pages(self):
        account = {"number": ACCOUNT, "currency": "BYN", "as_of": DAY.isoformat()}
        operation = {"id": "test", "payer_account": ACCOUNT, "currency": "BYN",
                     "status_id": 17041, "executed_at": "2026-11-15T10:00:00", "amount_minor": 1250}

        class Bank:
            def get(self, route, **params):
                return [operation]*100 if params["offset"] == 0 else [operation]

        _, rows = history(Bank(), account)
        self.assertEqual(len(list(rows)), 1)
