import json
import re
import time
from datetime import date
from contextlib import asynccontextmanager
from dataclasses import asdict, replace
from pathlib import Path
from typing import Annotated, Literal
from uuid import uuid4

from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field, StringConstraints

from model.intent import load
from model.requests import (EARLIER, FORECAST_WHY, SUPPORT, Intent, PaymentQuery, forecast_horizon,
                            forecast_period_reply, normalize, parse_message)
from forecast import MAX_HORIZON, analyze, history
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
    forecast: dict | None = None
    forecast_details: bool = False
    version: str | None = None
    state: str | None = None
    document_id: str | None = None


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
            db.execute("UPDATE sessions SET client_id=?, account=?, last_document_id=NULL WHERE id=?", (selection.client_id, number, s["id"]))
        if pending:
            source = json.loads(pending["snapshot"])
            updated = db.execute("SELECT * FROM sessions WHERE id=?", (s["id"],)).fetchone()
            bank = Bank(db, selection.client_id, uuid4().hex)
            try:
                reply = lookup(bank, PaymentQuery(document_id=source["source_id"]), number, True)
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
def operations(request: Request, response: Response, client_id: str, account: str,
               limit: Annotated[int | None, Field(ge=1, le=100)] = None,
               offset: Annotated[int, Field(ge=0)] = 0):
    with conversation(request, response) as (db, s):
        validate_context(s, Context(client_id=client_id, account=account))
        params = {"limit": limit, "offset": offset} if limit is not None else {}
        docs = Bank(db, client_id, uuid4().hex).get("/operations", accountNumber=account, **params)
        return [display_document(d) for d in docs]


def lookup(bank, query, number, repeat, approved_source=None):
    if query.document_id:
        try:
            document = bank.get(f"/documents/{query.document_id}")
        except BankError as error:
            if error.http_code != 404:
                raise
            return {"message": "Исходная операция больше не доступна. Укажите поставщика для нового поиска.",
                    "awaiting_supplier": True}
        if (document["doc_type"] != PAYMENT_TYPE or document["status_id"] != EXECUTED_STATUS
                or document.get("direction", "out") != "out"
                or (not repeat and document["payer_account"] != number) or not query.matches(document)):
            return {"message": "Исходная операция не соответствует запросу. Укажите поставщика для нового поиска.",
                    "awaiting_supplier": True}
        matches = bank.get("/counterparties", name=document["unp"])
        if len(matches) != 1 or matches[0]["id"] != document["counterparty_id"]:
            return {"message": "Реквизиты исходного получателя не удалось подтвердить."}
        supplier = matches[0]
    else:
        matches = bank.get("/counterparties", name=query.supplier)
        if not matches:
            return {"message": "Поставщик не найден. Проверьте название или укажите УНП.", "awaiting_supplier": True}
        if len(matches) > 1:
            options = "\n".join(f'{row["name"]} (УНП {row["unp"]})' for row in matches)
            return {"message": f"Есть несколько совпадений. Укажите полное название или УНП.\n{options}",
                    "awaiting_supplier": True}
        supplier = matches[0]
        if (repeat or query.repeat_after) and supplier.get("match") != "exact":
            return {"message": f'В справочнике близкое совпадение — {supplier["name"]} (УНП {supplier["unp"]}). '
                    "Введите точное название или УНП для подготовки повтора.", "awaiting_supplier": True}
        documents = bank.get("/documents", counterpartyId=supplier["id"],
                             **({} if repeat and not query.selected_only else {"accountNumber": number}), **query.filters(),
                             docType=PAYMENT_TYPE, statusId=EXECUTED_STATUS, limit=1)
        if not documents:
            scope = " с указанными параметрами" if query.filters() else ""
            return {"message": f'Для {supplier["name"]} нет исполненных платежей{scope}. Уточните поставщика, сумму или период.',
                    "awaiting_supplier": True}
        document = documents[0]

    if repeat:
        previous = document["payer_account"]
        if previous != number and approved_source != document["id"] + ":" + previous:
            return {"message": f'Исходный платёж был со счёта {previous}. Для повтора выбран счёт {number}. Для нового превью напишите «Использовать выбранный счёт».',
                    "account_choice": f'account:{document["id"]}:{previous}'}
        return {"snapshot": make_snapshot(document, supplier, bank.get(), number, previous)}

    executed_at = document["executed_at"]
    return {"message": "Нашёл исполненный платёж.", "payment": Payment(
        supplier=supplier["name"], date=(executed_at or document["document_date"])[:10],
        date_kind="execution" if executed_at else "document", amount_minor=document["amount_minor"],
        currency=document["currency"], purpose=document["purpose"], document_id=document["id"],
        source=f'Локальный mock API · {document["doc_type"]}')}


def resolve_query(db, s, bank, intent, query, approved_source=None):
    if not (query.supplier or query.document_id):
        reply = {"message": ASK_SUPPLIER, "awaiting_supplier": True}
    else:
        try:
            reply = lookup(bank, query, s["account"], intent == Intent.REPEAT, approved_source)
        except BankError:
            reply = {"message": "История платежей временно недоступна. Попробуйте ещё раз.",
                     "awaiting_supplier": True}
        except ValueError as error:
            reply = {"message": str(error)}
    if "snapshot" in reply:
        return save_preview(db, s, bank, reply["snapshot"])

    payment = reply.get("payment")
    if payment and query.repeat_after:
        next_reply = resolve_query(db, s, bank, Intent.REPEAT, PaymentQuery(document_id=payment.document_id))
        return {**next_reply, "payment": payment}
    explanation = reply["message"]
    if payment:
        explanation = f'Источник — {payment.source} · {payment.document_id}. Банк вернул исполненный платёж по запросу.'
    pending = reply.pop("account_choice", None) or (intent if reply.get("awaiting_supplier") else None)
    if query.document_id and reply.get("awaiting_supplier"):
        query = replace(query, document_id=None)
    if payment:
        query = replace(query, supplier=payment.supplier, document_id=None, before_id=None)
    with db:
        db.execute("""UPDATE sessions SET intent=?,query=?,explanation=?,
            last_document_id=COALESCE(?,last_document_id) WHERE id=?""",
            (pending, json.dumps(asdict(query)) if pending or payment else None, explanation,
             payment.document_id if payment else None, s["id"]))
    return reply


FORECAST_MESSAGES = {
    "enough": "По оценке денег хватит на выявленные регулярные расходы.",
    "deficit": "По оценке денег может не хватить на выявленные регулярные расходы.",
    "exact": "По оценке после выявленных регулярных расходов остаток составит ровно ноль.",
    "no_history": "У выбранного счёта нет исполненных операций с датой исполнения за период истории.",
    "insufficient_history": "История выбранного счёта слишком короткая для численного прогноза.",
    "no_regular": "По этой истории регулярные расходы не выявлены.",
}


def resolve_forecast(db, s, bank, message):
    with db:
        invalidate(db, s)
    result = None
    outcome = "error"
    stage = "balance"
    try:
        account = bank.get("/account-balance", accountNumber=s["account"])
        if account["client_id"] != s["client_id"] or account["number"] != s["account"]:
            raise BankError("Банк вернул баланс другого счёта.")
        as_of = date.fromisoformat(account["as_of"])
        stage = "period"
        try:
            end = forecast_horizon(message, as_of)
            if not 1 <= (end - as_of).days <= MAX_HORIZON:
                raise ValueError("outside supported period")
        except (ValueError, OverflowError):
            answer = f"Укажите будущую дату после {as_of:%d.%m.%Y} в пределах года. Например, «через неделю»."
            outcome = "period_required"
        else:
            stage = "history"
            start, rows = history(bank, account)
            stage = "calculation"
            result = analyze(rows, account, start, end)
            outcome = result["status"]
            answer = FORECAST_MESSAGES[outcome]
    except (BankError, KeyError, TypeError, ValueError):
        explanations = {
            "balance": "Не удалось получить баланс и валюту выбранного счёта. Без них остаток рассчитать нельзя.",
            "history": "Не удалось получить историю исполненных операций. Без неё нельзя оценить будущие списания.",
            "calculation": "Полученных данных недостаточно для корректного расчёта остатка.",
        }
        answer = explanations.get(stage, "Не удалось проверить дату расчёта.") + " Повторите запрос позже."
    saved = json.dumps(result) if result is not None else s["forecast_result"]
    attempt = {"stage": stage, "outcome": outcome, "run_id": bank.run_id, "message": answer,
               "shown": result is not None}
    with db:
        db.execute("UPDATE sessions SET intent=?,forecast_result=?,forecast_attempt=?,explanation=? WHERE id=?",
                   (Intent.FORECAST, saved, json.dumps(attempt), answer, s["id"]))
        db.execute("INSERT INTO events(run_id,event,outcome) VALUES(?,?,?)",
                   (bank.run_id, "forecast", outcome))
    return {"message": answer, "forecast": result}


def explain_forecast(s, previous_success=False):
    attempt = json.loads(s["forecast_attempt"]) if s["forecast_attempt"] else None
    result = json.loads(s["forecast_result"]) if s["forecast_result"] else None
    if previous_success:
        if not result:
            return {"message": "В этой сессии ещё нет сохранённого успешного прогноза по выбранному счёту."}
        day = date.fromisoformat(result["as_of"]).strftime("%d.%m.%Y")
        return {"message": f"Сохранённый успешный прогноз на дату расчёта {day}. Данные относятся к предыдущему расчёту.",
                "forecast": result, "forecast_details": True}
    if attempt and not attempt["shown"]:
        return {"message": "Последняя попытка прогноза завершилась без расчёта. " + attempt["message"]}
    if not attempt and (s["explanation"] or "").startswith(("Не удалось", "Укажите будущую дату")):
        return {"message": s["explanation"]}
    if result:
        return {"message": "Детали показанного расчёта по данным mock API.",
                "forecast": result, "forecast_details": True}
    return {"message": s["explanation"] or "Сначала запросите прогноз с периодом."}


def describe_new_request(db, s, slots, error=None):
    missing = []
    if slots.amount_minor is None:
        missing.append("сумму")
    elif not slots.currency:
        missing.append("валюту")
    if not slots.supplier:
        missing.append("получателя")
    if missing:
        answer = "Уточните " + " и ".join(missing) + "."
    else:
        answer = ("Сумма и получатель указаны. В демо доступен повтор исполненного платежа. "
                  "Могу найти предыдущий платёж этому получателю, если хотите использовать его реквизиты.")
    if error:
        answer = error + " " + answer
    with db:
        invalidate(db, s)
        db.execute("UPDATE sessions SET intent=?,query=?,explanation=? WHERE id=?",
                   (Intent.NEW, json.dumps(asdict(slots)), answer, s["id"]))
    return {"message": answer, "awaiting_supplier": bool(missing == ["получателя"])}


@app.post("/api/chat", response_model=ChatReply)
def chat(body: ChatRequest, request: Request, response: Response):
    with conversation(request, response) as (db, s):
        validate_context(s, body.context)
        bank = Bank(db, s["client_id"], uuid4().hex)
        previous = s["intent"] or ""
        command = parse_message(body.message, request.app.state.classifier, payment_slots=previous == Intent.NEW)
        intent, query = command.intent, command.query
        supplier_pending = previous in (Intent.SEARCH, Intent.REPEAT)
        text = normalize(body.message)
        if previous == Intent.FORECAST:
            if re.search(r"\b(?:прошл|предыдущ|последн)\w*\s+успешн\w*\s+прогноз", text):
                return explain_forecast(s, previous_success=True)
            if intent == Intent.WHY or FORECAST_WHY.search(text):
                return explain_forecast(s)
        if intent == Intent.FORECAST or (previous == Intent.FORECAST and forecast_period_reply(body.message)):
            return resolve_forecast(db, s, bank, body.message)
        # A low-confidence classifier result during a supplier clarification is a slot reply.
        if (supplier_pending or body.awaiting_supplier) and not command.explicit:
            intent = Intent.OTHER
        if intent == Intent.WHY:
            return {"message": s["explanation"] or "Пока нет результата для объяснения.",
                    "version": s["version"], "awaiting_supplier": supplier_pending}
        if intent == Intent.CANCEL and not (body.version or s["version"]) and previous:
            with db:
                invalidate(db, s)
            return {"message": "Запрос отменён."}
        if intent == Intent.CONFIRM and command.explicit:
            return decide(db, s, bank, body.version, True)
        if intent == Intent.CANCEL:
            return decide(db, s, bank, body.version or s["version"], False)
        if intent == Intent.ACCOUNT and previous.startswith("account:"):
            # Prior versions stored the UNP before the source document ID.
            source, payer = previous.split(":")[-2:]
            return resolve_query(db, s, bank, Intent.REPEAT, PaymentQuery(document_id=source),
                                 approved_source=f"{source}:{payer}")
        if s["version"] and query.amount_minor is not None and not command.explicit:
            with db:
                invalidate(db, s)
            return {"message": "Повтор сохраняет исходную сумму. Для поиска по сумме явно укажите, что нужен поиск."}
        if intent == Intent.NEW and (command.explicit or (not s["query"] and not body.awaiting_supplier)):
            if previous == Intent.NEW and not command.clarification:
                query = PaymentQuery(**json.loads(s["query"])).merge(query)
            return describe_new_request(db, s, query, command.clarification)
        if previous == Intent.NEW and not command.explicit:
            slots = PaymentQuery(**json.loads(s["query"]))
            if command.clarification and intent != Intent.NEW:
                return {"message": command.clarification}
            return describe_new_request(db, s, slots.merge(query), command.clarification)
        if command.clarification:
            if not supplier_pending or s["version"]:
                with db:
                    invalidate(db, s)
            return {"message": command.clarification, "awaiting_supplier": supplier_pending}
        if EARLIER.fullmatch(text.strip(" .?!")) and s["query"] and s["last_document_id"] and not s["version"]:
            previous_query = PaymentQuery(**json.loads(s["query"]))
            if previous_query.supplier:
                return resolve_query(db, s, bank, Intent.SEARCH,
                                     replace(previous_query, before_id=s["last_document_id"]))
        if intent in (Intent.SEARCH, Intent.REPEAT):
            if command.reference and supplier_pending and not query.supplier:
                return {"message": "Сначала уточните операцию текущего запроса. " + ASK_SUPPLIER,
                        "awaiting_supplier": True}
            with db:
                invalidate(db, s)
            if command.reference and query.supplier:
                return {"message": "Уточните, хотите ли вы использовать найденный платёж или найти операцию другого поставщика."}
            if command.reference and not query.supplier:
                if not s["last_document_id"]:
                    reply = resolve_query(db, s, bank, intent, query)
                    return {**reply, "message": "В этой сессии ещё нет найденного платежа. " + ASK_SUPPLIER}
                query = replace(query, document_id=s["last_document_id"])
            return resolve_query(db, s, bank, intent, query)
        # Legacy callers can send the clarification flag without cookies for read-only search.
        if supplier_pending or (body.awaiting_supplier and not (s["version"] or previous)):
            pending = PaymentQuery(**json.loads(s["query"])) if s["query"] else PaymentQuery()
            return resolve_query(db, s, bank, Intent(previous) if supplier_pending else Intent.SEARCH,
                                 pending.merge(query))
        if previous.startswith("account:"):
            return {"message": "Для нового превью выберите «Использовать выбранный счёт» или задайте другой запрос."}
        if s["query"] and not s["version"] and not command.explicit and query.filters():
            return resolve_query(db, s, bank, Intent.SEARCH, PaymentQuery(**json.loads(s["query"])).merge(query))
        with db:
            invalidate(db, s)
        return {"message": SUPPORT + " Попробуйте «Найди последний платёж поставщику Север Снаб»."}
