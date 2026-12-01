import json
import os
import unittest
from urllib.request import Request, urlopen

CHAT_URL = os.environ.get("CHAT_URL", "http://127.0.0.1:3000").rstrip("/")


def send(message: str, previous_reply: dict | None = None) -> dict:
    request = Request(
        f"{CHAT_URL}/api/chat",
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


class PaymentSearchTest(unittest.TestCase):
    def setUp(self):
        self.clarification = send("Найди последний платёж поставщику")
        self.assertIn("Как называется поставщик?", self.clarification["message"])
        self.assertTrue(self.clarification["awaiting_supplier"])
        self.assertIsNone(self.clarification["payment"])

    def test_selects_latest_by_execution_date_and_skips_pending(self):
        result = send("ООО «Север Снаб»", self.clarification)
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
        ambiguous = send("Север", self.clarification)
        self.assertTrue(ambiguous["awaiting_supplier"])
        self.assertIsNone(ambiguous["payment"])
        self.assertIn("Север Снаб", ambiguous["message"])
        self.assertIn("Север Сервис", ambiguous["message"])
        payment = send("000000102", ambiguous)["payment"]
        self.assertEqual(payment["document_id"], "DEMO-PAY-004")
        self.assertEqual(payment["date"], "2026-11-23")
        self.assertEqual(payment["date_kind"], "document")

    def test_distinguishes_unknown_supplier_from_empty_history(self):
        missing = send("Несуществующее название", self.clarification)
        self.assertIn("Поставщик не найден", missing["message"])
        self.assertTrue(missing["awaiting_supplier"])
        self.assertIsNone(missing["payment"])

        empty = send("Бумажный склад", missing)
        self.assertIn("нет исполненных платежей", empty["message"])
        self.assertTrue(empty["awaiting_supplier"])
        self.assertIsNone(empty["payment"])
