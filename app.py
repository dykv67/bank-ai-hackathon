import json
import time
from contextlib import asynccontextmanager
from enum import StrEnum
from pathlib import Path
from typing import Annotated, Literal
from uuid import uuid4

from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field, StringConstraints

from model.intent import load
from bank_client import Bank, BankError, display_document
from mock_api import EXECUTED_STATUS, PAYMENT_TYPE
from workflow import (conversation, decide, initialize, invalidate, make_snapshot,
                      save_preview, validate_context)

STATIC = Path(__file__).with_name("static")
ASK_SUPPLIER = "Как называется поставщик? Можно указать название или УНП."


@asynccontextmanager
async def lifespan(app):
    initialize()
    app.state.classifier = load()
    yield


app = FastAPI(title="Демо бизнес-банка", lifespan=lifespan)
app.mount("/static", StaticFiles(directory=STATIC), name="static")


@app.exception_handler(BankError)
async def unavailable(request, error):
    return JSONResponse({"detail": "Банковский mock API временно недоступен."}, status_code=503)


class Context(BaseModel):
    client_id: str = Field(pattern=r"^[a-z0-9-]{1,40}$")
    account: str


class Selection(BaseModel):
    client_id: str = Field(pattern=r"^[a-z0-9-]{1,40}$")
    account: str | None = None


class ChatRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    message: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]
    awaiting_supplier: bool = False
    context: Context | None = None
    version: str | None = None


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
    preview: dict | None = None
    version: str | None = None
    state: str | None = None
    document_id: str | None = None


class Intent(StrEnum):
    SEARCH = "search"
    REPEAT = "repeat"
    WHY = "why"
    CONFIRM = "confirm"
    CANCEL = "cancel"
    OTHER = "other"


def parse_intent(message):
    text = message.casefold().replace("ё", "е").strip(" .!")
    choices = {"да": Intent.CONFIRM, "подтвердить в симуляции": Intent.CONFIRM,
               "подтверждаю": Intent.CONFIRM, "нет": Intent.CANCEL, "отмена": Intent.CANCEL}
    if text in choices:
        return choices[text]
    if any(word in text.split() for word in ("не", "или")):
        return Intent.OTHER
    return Intent(app.state.classifier.predict(text))




@app.get("/", include_in_schema=False)
def home():
    return FileResponse(STATIC / "index.html")


@app.get("/api/workspace")
def workspace(request: Request, response: Response):
    with conversation(request, response) as (db, s):
        bank = Bank(db, s["client_id"], uuid4().hex)
        return {"clients": bank.call("GET", "", catalogue=True), "profile": bank.get(),
                "context": {"client_id": s["client_id"], "account": s["account"]}}


@app.post("/api/context")
def select_context(selection: Selection, request: Request, response: Response):
    with conversation(request, response) as (db, s):
        profile = Bank(db, selection.client_id, uuid4().hex).get()
        accounts = [a["number"] for a in profile["accounts"]]
        number = selection.account if selection.account is not None else accounts[0]
        if number not in accounts:
            raise HTTPException(422, "Счёт не принадлежит выбранному профилю.")
        result = {"profile": profile, "context": {"client_id": selection.client_id, "account": number}}
        if (s["client_id"], s["account"]) == (selection.client_id, number):
            return result
        pending = db.execute("""SELECT snapshot FROM drafts WHERE version=? AND session_id=?
            AND client_id=? AND state='pending' AND expires>?""",
            (s["version"], s["id"], selection.client_id, time.time())).fetchone()
        with db:
            invalidate(db, s)
            db.execute("UPDATE sessions SET client_id=?, account=? WHERE id=?", (selection.client_id, number, s["id"]))
        if pending:
            source = json.loads(pending["snapshot"])
            updated = db.execute("SELECT * FROM sessions WHERE id=?", (s["id"],)).fetchone()
            bank = Bank(db, selection.client_id, uuid4().hex)
            try:
                reply = lookup(bank, source["details"]["unp"], number, True)
            except (BankError, ValueError):
                reply = {"message": "Счёт изменён. Для сверки реквизитов запросите новый повтор."}
            if "snapshot" in reply:
                reply = save_preview(db, updated, bank, reply["snapshot"])
            elif "account_choice" in reply:
                with db:
                    db.execute("UPDATE sessions SET intent=?,explanation=? WHERE id=?",
                               (reply.pop("account_choice"), reply["message"], s["id"]))
            result["followup"] = reply
        return result


@app.get("/api/operations")
def operations(request: Request, response: Response, client_id: str, account: str):
    with conversation(request, response) as (db, s):
        validate_context(s, Context(client_id=client_id, account=account))
        docs = Bank(db, client_id, uuid4().hex).get("/operations", accountNumber=account)
        return [display_document(d) for d in docs]


def lookup(bank, name, number, repeat, approved_source=None):
    matches = bank.get("/counterparties", name=name)
    if not matches:
        return {"message": "Поставщик не найден. Проверьте название или укажите УНП.", "awaiting_supplier": True}
    if len(matches) > 1:
        options = "\n".join(f'{row["name"]} (УНП {row["unp"]})' for row in matches)
        return {"message": f"Есть несколько совпадений. Укажите полное название или УНП.\n{options}",
                "awaiting_supplier": True}
    supplier = matches[0]
    documents = bank.get("/documents", counterpartyId=supplier["id"],
                         **({} if repeat else {"accountNumber": number}),
                         docType=PAYMENT_TYPE, statusId=EXECUTED_STATUS, limit=1)
    if not documents:
        return {"message": f'В демо-истории этого счёта для {supplier["name"]} нет исполненных платежей. Можно указать другого поставщика.',
                "awaiting_supplier": True}
    document = documents[0]
    if repeat:
        previous = document["payer_account"]
        if previous != number and approved_source != document["id"] + ":" + previous:
            return {"message": f'Последний платёж был со счёта {previous}. Для повтора выбран счёт {number}. Для нового превью напишите «Использовать выбранный счёт».',
                    "account_choice": f'account:{supplier["unp"]}:{document["id"]}:{previous}'}
        snapshot = make_snapshot(document, supplier, bank.get(), number, previous)
        return {"snapshot": snapshot}

    executed_at = document["executed_at"]
    return {"message": "Нашёл последний исполненный платёж.", "payment": Payment(
        supplier=supplier["name"], date=(executed_at or document["document_date"])[:10],
        date_kind="execution" if executed_at else "document", amount_minor=document["amount_minor"],
        currency=document["currency"], purpose=document["purpose"], document_id=document["id"],
        source=f'Локальный mock API · {document["doc_type"]}')}


@app.post("/api/chat", response_model=ChatReply)
def chat(body: ChatRequest, request: Request, response: Response):
    with conversation(request, response) as (db, s):
        validate_context(s, body.context)
        bank = Bank(db, s["client_id"], uuid4().hex)
        intent = parse_intent(body.message)
        starters = {"найди последний платёж поставщику", "повтори последний платёж поставщику"}
        if ((s["intent"] or s["version"] or body.awaiting_supplier) and
                body.message.casefold() not in starters and intent in (Intent.SEARCH, Intent.REPEAT)):
            # A supplier name can contain words learned by the intent model.
            intent = Intent.OTHER
        if intent == Intent.WHY:
            return {"message": s["explanation"] or "Пока нет результата для объяснения.",
                    "version": s["version"], "awaiting_supplier": bool(s["intent"])}
        if intent in (Intent.CONFIRM, Intent.CANCEL):
            return decide(db, s, bank, body.version, intent == Intent.CONFIRM)
        if intent in (Intent.REPEAT, Intent.SEARCH):
            with db:
                invalidate(db, s)
                db.execute("UPDATE sessions SET intent=?,explanation=? WHERE id=?",
                           (intent, "Название или УНП нужны для поиска поставщика в справочнике.", s["id"]))
            return {"message": ASK_SUPPLIER, "awaiting_supplier": True}

        # Stage-one callers can carry the clarification flag without cookies for read-only search.
        if not s["intent"] and not (body.awaiting_supplier and not s["version"]):
            with db:
                invalidate(db, s)
            return {"message": "Можно найти или повторить последний платёж поставщику. Для повтора запросите превью заново."}
        try:
            if (s["intent"] or "").startswith("account:") and body.message.casefold() == "использовать выбранный счёт":
                _, unp, source = s["intent"].split(":", 2)
                reply = lookup(bank, unp, s["account"], True, source)
            else:
                reply = lookup(bank, body.message, s["account"], bool(s["intent"] and s["intent"] != Intent.SEARCH))
        except BankError:
            reply = {"message": "История платежей временно недоступна. Попробуйте отправить название ещё раз.",
                     "awaiting_supplier": True}
        except ValueError as error:
            reply = {"message": str(error)}
        if "snapshot" in reply:
            return save_preview(db, s, bank, reply["snapshot"])
        explanation = reply["message"]
        if "payment" in reply:
            p = reply["payment"]
            explanation = f'Источник — {p.source} · {p.document_id}. Это последний исполненный платёж выбранного счёта.'
        with db:
            db.execute("UPDATE sessions SET intent=?,explanation=? WHERE id=?",
                       (reply.get("account_choice") or (s["intent"] if reply.get("awaiting_supplier") else None), explanation, s["id"]))
        return reply
