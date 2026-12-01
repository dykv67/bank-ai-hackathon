import json
import os
import re
from enum import StrEnum
from pathlib import Path
from typing import Annotated, Literal
from urllib.error import URLError
from urllib.parse import urlencode
from urllib.request import urlopen

from fastapi import FastAPI
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, StringConstraints

from mock_api import DEMO_CLIENT_ID, EXECUTED_STATUS, PAYMENT_TYPE

STATIC = Path(__file__).with_name("static")
MOCK_API_URL = os.environ.get("MOCK_API_URL", "http://127.0.0.1:8011").rstrip("/")
MOCK_CLIENT_PATH = f"/api/v1/clients/{DEMO_CLIENT_ID}"
ASK_SUPPLIER = "Как называется поставщик? Можно указать название или УНП."

app = FastAPI(title="Бизнес-ассистент")
app.mount("/static", StaticFiles(directory=STATIC), name="static")


class ChatRequest(BaseModel):
    message: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]
    awaiting_supplier: bool = False


class Payment(BaseModel):
    supplier: str
    date: str
    date_kind: Literal["execution", "document"]
    amount_minor: int
    currency: str
    purpose: str
    document_id: str
    source: str


class ChatReply(BaseModel):
    message: str
    awaiting_supplier: bool = False
    payment: Payment | None = None


class Intent(StrEnum):
    SEARCH_PAYMENT = "search_payment"
    SUPPLIER_NAME = "supplier_name"
    UNKNOWN = "unknown"


def mock_get(route: str, **params):
    url = f"{MOCK_API_URL}{MOCK_CLIENT_PATH}/{route}?{urlencode(params)}"
    with urlopen(url, timeout=3) as response:
        return json.load(response)


def parse_intent(request: ChatRequest) -> Intent:
    words = set(re.findall(r"[^\W_]+", request.message.casefold().replace("ё", "е")))
    if words & {"последний", "последнюю", "последняя"} and words & {
        "платеж", "оплату", "оплата", "перевод", "операцию",
    }:
        return Intent.SEARCH_PAYMENT
    return Intent.SUPPLIER_NAME if request.awaiting_supplier else Intent.UNKNOWN


@app.get("/", include_in_schema=False)
def home():
    return FileResponse(STATIC / "index.html")


@app.post("/api/chat")
def chat(request: ChatRequest) -> ChatReply:
    intent = parse_intent(request)
    if intent is Intent.SEARCH_PAYMENT:
        return ChatReply(message=ASK_SUPPLIER, awaiting_supplier=True)
    if intent is Intent.UNKNOWN:
        return ChatReply(message="Для поиска напишите «Найди последний платёж поставщику».")

    try:
        matches = mock_get("counterparties", name=request.message)
        if not matches:
            return ChatReply(
                message="Поставщик не найден. Проверьте название или укажите УНП.",
                awaiting_supplier=True,
            )
        if len(matches) > 1:
            options = "\n".join(f'{row["name"]} (УНП {row["unp"]})' for row in matches)
            return ChatReply(
                message=f"Есть несколько совпадений. Укажите полное название или УНП.\n{options}",
                awaiting_supplier=True,
            )

        supplier = matches[0]
        documents = mock_get(
            "documents",
            counterpartyId=supplier["id"],
            docType=PAYMENT_TYPE,
            statusId=EXECUTED_STATUS,
            limit=1,
        )
    except (URLError, TimeoutError, ValueError):
        return ChatReply(
            message="История платежей временно недоступна. Попробуйте отправить название ещё раз.",
            awaiting_supplier=True,
        )
    if not documents:
        return ChatReply(
            message=f'В демо-истории для {supplier["name"]} нет исполненных платежей. Можно указать другого поставщика.',
            awaiting_supplier=True,
        )

    document = documents[0]
    executed_at = document["executed_at"]
    return ChatReply(
        message="Нашёл последний исполненный платёж.",
        payment=Payment(
            supplier=supplier["name"],
            date=(executed_at or document["document_date"])[:10],
            date_kind="execution" if executed_at else "document",
            amount_minor=document["amount_minor"],
            currency=document["currency"],
            purpose=document["purpose"],
            document_id=document["id"],
            source=f'Локальный mock API · {document["doc_type"]}',
        ),
    )
