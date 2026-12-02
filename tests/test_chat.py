import json
import os
import unittest
from urllib.request import Request, urlopen

from service_support import DemoServices


def send(url: str, message: str, previous_reply: dict | None = None) -> dict:
    request = Request(
        f"{url}/api/chat",
        data=json.dumps(
            {
                "message": message,
                "awaiting_supplier": bool(previous_reply and previous_reply["awaiting_supplier"]),
            }
        ).encode(),
        headers={"Content-Type": "application/json"},
    )
    with urlopen(request, timeout=5) as response:
        return json.load(response)


class PaymentSearchTest(DemoServices, unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if url := os.environ.get("CHAT_URL"):
            cls.url = url.rstrip("/")
        else:
            super().setUpClass()

    def send(self, message, previous_reply=None):
        return send(self.url, message, previous_reply)

    def setUp(self):
        self.clarification = self.send("Найди последний платёж поставщику")
        self.assertIn("Как называется поставщик?", self.clarification["message"])
        self.assertTrue(self.clarification["awaiting_supplier"])
        self.assertIsNone(self.clarification["payment"])

    def test_selects_latest_by_execution_date_and_skips_pending(self):
        result = self.send("ООО «Север Снаб»", self.clarification)
        self.assertFalse(result["awaiting_supplier"])
        self.assertEqual(
            result["payment"],
            {
                "supplier": "ООО «Север Снаб»",
                "date": "2026-11-20",
                "date_kind": "execution",
                "amount_minor": 248050,
                "currency": "BYN",
                "purpose": "Оплата партии упаковки по счёту № 42",
                "document_id": "DEMO-PAY-002",
                "source": "Локальный mock API · PAYDOCBY",
            },
        )

    def test_disambiguates_supplier_and_marks_document_date_fallback(self):
        ambiguous = self.send("Север", self.clarification)
        self.assertTrue(ambiguous["awaiting_supplier"])
        self.assertIsNone(ambiguous["payment"])
        self.assertIn("Север Снаб", ambiguous["message"])
        self.assertIn("Север Сервис", ambiguous["message"])
        payment = self.send("000000102", ambiguous)["payment"]
        self.assertEqual(payment["document_id"], "DEMO-PAY-004")
        self.assertEqual(payment["date"], "2026-11-23")
        self.assertEqual(payment["date_kind"], "document")

    def test_distinguishes_unknown_supplier_from_empty_history(self):
        missing = self.send("Несуществующее название", self.clarification)
        self.assertIn("Поставщик не найден", missing["message"])
        self.assertTrue(missing["awaiting_supplier"])
        self.assertIsNone(missing["payment"])

        empty = self.send("Бумажный склад", missing)
        self.assertIn("нет исполненных платежей", empty["message"])
        self.assertTrue(empty["awaiting_supplier"])
        self.assertIsNone(empty["payment"])
