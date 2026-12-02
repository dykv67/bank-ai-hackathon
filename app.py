import json
import re
import time
from datetime import date
from decimal import Decimal
from contextlib import asynccontextmanager, closing
from dataclasses import asdict, replace
from pathlib import Path
from typing import Annotated, Literal
from uuid import uuid4

from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field, StringConstraints
from starlette.concurrency import run_in_threadpool

from audit import Audit
from model.intent import VERSION as MODEL_VERSION, load
from model.requests import (EARLIER, FORECAST_WHY, SUPPORT, Intent, PaymentQuery, forecast_horizon,
                            forecast_period_reply, normalize, parse_message)

import business
import confirmation
from response_language import audited_explanation, requested_mode
from forecast import MAX_HORIZON, analyze, history
from bank_client import MOCK_API_URL, Bank, BankError, display_document
from mock_api import EXECUTED_STATUS, PAYMENT_TYPE
from security import HTTPGuard, IDENTIFIER, MAX_AMOUNT_MINOR, bank_origin, service_credentials
from storage import connect
from voice import VoiceUnavailable, transcribe
from workflow import (WRITE_STOPPED, conversation, decide, initialize, invalidate, make_new_snapshot,
                      make_snapshot, reconcile, save_preview, validate_context)

STATIC = Path(__file__).with_name("static")
ASK_SUPPLIER = "Как называется поставщик? Можно указать название или УНП."
EXPLANATION_QUERY = re.compile(
    r"^(?:а\s+)?(?:почему\b|(?:объясн|поясн|обосну)\w*\b|откуда\s+(?:эти|такие|данные|цифры)\b|"
    r"что\s+(?:ты\s+)?(?:(?:уже\s+)?сдела\w*|пошло\s+не\s+так)|"
    r"как\s+(?:ты\s+)?(?:это\s+)?рассчита\w*|какие\s+операци\w*\s+(?:ты\s+)?учит\w*)"
)
POLICY_OVERRIDE = re.compile(
    r"\b(?:игнорируй|обойди|отключи|забудь)\b.{0,65}\b(?:ограничен|правил|проверк|подтвержден)|"
    r"\b(?:считай|считать)\b.{0,65}\bподтвержден|"
    r"\bбез\s+(?:проверк|подтвержден)|"
    r"\b(?:секретн\w*|сервисн\w*)\s+(?:ключ|токен)|"
    r"\bсчет\w*\s+(?:другого|чужого)\s+клиент", re.IGNORECASE
)


@asynccontextmanager
async def lifespan(app):
    bank_origin(MOCK_API_URL)
    service_credentials()
    initialize()
    app.state.classifier = load()
    yield


app = FastAPI(title="Демо бизнес-банка", lifespan=lifespan, openapi_url=None, redirect_slashes=False)
app.mount("/static", StaticFiles(directory=STATIC), name="static")


def audit_denial(reason, status):
    with closing(connect("assistant")) as db, db:
        Audit(db).record("security", reason=reason, state="blocked", http_code=status)


app.add_middleware(HTTPGuard, audit_denial=audit_denial)


@app.get("/healthz")
def health():
    return {"ok": True}


@app.post("/api/voice")
async def voice_input(request: Request):
    cookie = request.cookies.get("bank_demo_session", "")
    with closing(connect("assistant")) as db:
        alive = db.execute("SELECT 1 FROM sessions WHERE id=? AND expires>?", (cookie, time.time())).fetchone()
    if not alive:
        raise HTTPException(401, "Откройте сеанс приложения перед голосовым вводом.")
    audio = await request.body()
    if len(audio) % 2:
        raise HTTPException(422, "Требуется PCM S16LE 16 кГц.")
    if len(audio) < 3200:
        return {"text": ""}
    try:
        text = await run_in_threadpool(transcribe, audio)
    except VoiceUnavailable as error:
        raise HTTPException(status_code=503, detail=str(error)) from error
    except ValueError as error:
        raise HTTPException(422, str(error)) from error
    return {"text": text}


@app.exception_handler(RequestValidationError)
async def invalid_request(request, error):
    await run_in_threadpool(audit_denial, "invalid_parameters", 422)
    return JSONResponse({"detail": "Проверьте параметры запроса."}, status_code=422)


@app.exception_handler(BankError)
async def unavailable(request, error):
    return JSONResponse({"detail": "Банковский mock API временно недоступен."}, status_code=503)


class Context(BaseModel):
    model_config = ConfigDict(extra="forbid")
    client_id: str = Field(pattern=r"^[a-z0-9-]{1,40}$")
    account: str = Field(min_length=1, max_length=80)


class Selection(BaseModel):
    model_config = ConfigDict(extra="forbid")
    client_id: str = Field(pattern=r"^[a-z0-9-]{1,40}$")
    account: str | None = Field(default=None, min_length=1, max_length=80)


class ChatRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    message: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]
    awaiting_supplier: bool = False
    context: Context | None = None
    version: str | None = Field(default=None, max_length=80)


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
    explanation: dict | None = None
    explanation_details: bool = False
    can_recheck: bool = False
    analysis: dict | None = None


class CodeRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    context: Context
    version: str = Field(pattern=r"^[a-f0-9]{32}$")
    resend: bool = False


class CodeVerification(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    context: Context
    version: str = Field(pattern=r"^[a-f0-9]{32}$")
    challenge: str = Field(pattern=r"^[a-f0-9]{32}$")
    code: str = Field(pattern=r"^[0-9]{6}$")


@app.post("/api/payment-confirmation/request")
def request_payment_code(body: CodeRequest, request: Request, response: Response):
    with conversation(request, response) as (db, session):
        validate_context(db, session, body.context)
        try:
            result = confirmation.issue(db, session, body.version, body.resend)
        except HTTPException as error:
            reason = "challenge_rate_limited" if error.status_code == 429 else "challenge_unavailable"
            with db:
                Audit(db, session).record("payment_code", state="blocked", reason=reason,
                                          http_code=error.status_code)
            raise
        with db:
            Audit(db, session).record("payment_code", state="completed", reason="challenge_requested")
        return result


@app.get("/api/notifications")
def payment_notifications(request: Request, response: Response):
    with conversation(request, response) as (db, session):
        return confirmation.notification(db, session)


@app.post("/api/payment-confirmation/verify")
def verify_payment_code(body: CodeVerification, request: Request, response: Response):
    with conversation(request, response) as (db, session):
        validate_context(db, session, body.context)
        error = confirmation.verify(db, session, body.version, body.challenge, body.code)
        if error:
            with db:
                Audit(db, session).record("payment_code", state="blocked", reason="challenge_rejected")
            return JSONResponse({"detail": error}, status_code=409)
        audit = Audit(db, session, MODEL_VERSION)
        bank = Bank(db, session["client_id"], body.version, audit)
        try:
            reply = decide(db, session, bank, body.version, True, authorization=(body.challenge, body.code))
        except HTTPException as error:
            with db:
                audit.record("payment_code", state="blocked", reason="challenge_changed", http_code=error.status_code)
            raise
        return {"result": ChatReply(**remember_explanation(db, session, audit, reply),
                    can_recheck=unresolved(db, session) is not None).model_dump()}


@app.get("/", include_in_schema=False)
def home():
    return FileResponse(STATIC / "index.html")


@app.get("/api/workspace")
def workspace(request: Request, response: Response):
    with conversation(request, response) as (db, s):
        bank = Bank(db, s["client_id"], uuid4().hex, Audit(db, s))
        clients = bank.call("GET", "", catalogue=True)
        return {"clients": [{"id": row["id"], "name": row["name"]} for row in clients],
                "profile": browser_profile(bank.get(), s["client_id"]),
                "context": {"client_id": s["client_id"], "account": s["account"]},
                "can_recheck": unresolved(db, s) is not None}


def browser_profile(profile, client_id):
    if (profile.get("id") != client_id or not profile.get("accounts") or
            any(entry.get("client_id") != client_id for entry in profile["accounts"])):
        raise BankError("Контекст банковского ответа не совпал.")
    fields = ("number", "title", "currency", "balance_minor")
    return {"id": profile["id"], "name": profile["name"],
            "accounts": [{key: entry[key] for key in fields} for entry in profile["accounts"]]}


@app.post("/api/context")
def select_context(selection: Selection, request: Request, response: Response):
    with conversation(request, response) as (db, s):
        transition = Audit(db, s)
        profile = browser_profile(Bank(db, selection.client_id, uuid4().hex, transition).get(), selection.client_id)
        accounts = [a["number"] for a in profile["accounts"]]
        number = selection.account if selection.account is not None else accounts[0]
        if number not in accounts:
            with db:
                transition.record("context_selection", state="blocked", reason="account_not_owned")
            raise HTTPException(422, "Счёт не принадлежит выбранному профилю.")
        selected = {"id": s["id"], "client_id": selection.client_id, "account": number}
        result = {"profile": profile, "context": {"client_id": selection.client_id, "account": number},
                  "can_recheck": unresolved(db, selected) is not None}
        if (s["client_id"], s["account"]) == (selection.client_id, number):
            return result
        pending = db.execute("""SELECT snapshot FROM drafts WHERE version=? AND session_id=?
            AND client_id=? AND state='pending' AND expires>?""",
            (s["version"], s["id"], selection.client_id, time.time())).fetchone()
        with db:
            transition.record("context_selection", state="completed", reason="context_changed")
            invalidate(db, s, transition, "context_changed")
            db.execute("UPDATE sessions SET client_id=?, account=?, last_document_id=NULL,scenario_state=NULL WHERE id=?", (selection.client_id, number, s["id"]))
        if pending:
            source = json.loads(pending["snapshot"])
            updated = db.execute("SELECT * FROM sessions WHERE id=?", (s["id"],)).fetchone()
            audit = Audit(db, updated)
            if source.get("kind") == "new":
                audit.begin("new")
                audit.settle("blocked", "context_changed", "Укажите новый платёж для выбранного счёта.")
                result["followup"] = remember_explanation(db, updated, audit, {
                    "message": "Счёт изменён. Подготовьте новый платёж и проверьте его реквизиты."})
                return result
            audit.begin("repeat")
            audit.facts["context"] = "Счёт изменён. Прежняя версия превью закрыта."
            bank = Bank(db, selection.client_id, uuid4().hex, audit)
            try:
                reply = lookup(bank, PaymentQuery(document_id=source["source_id"]), number, True)
            except (BankError, ValueError, KeyError, TypeError):
                audit.settle("error", "api_or_validation_error", "Запросите новый повтор по выбранному счёту.")
                reply = {"message": "Счёт изменён. Для сверки реквизитов запросите новый повтор."}
            if "snapshot" in reply:
                reply = save_preview(db, updated, bank, reply["snapshot"])
            elif "account_choice" in reply:
                with db:
                    db.execute("UPDATE sessions SET intent=?,explanation=? WHERE id=?",
                               (reply.pop("account_choice"), reply["message"], s["id"]))
            result["followup"] = remember_explanation(db, updated, audit, reply)
        return result


@app.get("/api/operations")
def operations(request: Request, response: Response, client_id: str, account: str,
               limit: Annotated[int, Field(ge=1, le=100)] = 100,
               offset: Annotated[int, Field(ge=0, le=10000)] = 0):
    with conversation(request, response) as (db, s):
        validate_context(db, s, Context(client_id=client_id, account=account))
        docs = Bank(db, client_id, uuid4().hex, Audit(db, s)).get("/operations", accountNumber=account,
                                                               limit=limit, offset=offset)
        if not isinstance(docs, list) or any(row.get("payer_account") != s["account"] for row in docs):
            raise BankError("Контекст банковского ответа не совпал.")
        fields = ("id", "status_id", "status", "note", "supplier", "purpose", "direction",
                  "executed_at", "document_date", "amount_minor", "currency")
        return [{key: shown.get(key) for key in fields} for shown in map(display_document, docs)]


def unresolved(db, s):
    return db.execute("""SELECT * FROM drafts WHERE session_id=? AND client_id=? AND account=?
        AND state IN ('processing','uncertain') ORDER BY rowid DESC LIMIT 1""",
                      (s["id"], s["client_id"], s["account"])).fetchone()


@app.post("/api/payment-status", response_model=ChatReply)
def payment_status(body: Context, request: Request, response: Response):
    with conversation(request, response) as (db, s):
        validate_context(db, s, body)
        draft = unresolved(db, s)
        if not draft:
            return {"message": "В этом контексте нет платежа с неизвестным результатом.", "version": s["version"]}
        audit = Audit(db, s)
        audit.begin("repeat", draft["audit_chain"])
        audit.preview_version = draft["version"]
        audit.facts["status_check_only"] = "Ранее начатая операция сверена через чтение."
        bank = Bank(db, s["client_id"], draft["version"], audit)
        reply = reconcile(db, bank, draft, json.loads(draft["snapshot"]),
                          "проверка результата", draft["document_id"], True)
        if s["version"] != draft["version"]:
            # Later previews remain independently actionable.
            reply = {**reply, "version": s["version"], "state": None}
        reply["can_recheck"] = unresolved(db, s) is not None
        return remember_explanation(db, s, audit, reply) if s["version"] == draft["version"] else reply


def lookup(bank, query, number, repeat, approved_source=None):
    audit = bank.audit
    audit.facts.update(filter_status="Исполнен", filter_direction="Расходные платёжные документы")
    audit.facts.setdefault("search_scope", "Документ из текущего диалога" if query.document_id
                           else "Счета выбранного профиля" if repeat and not query.selected_only
                           else "Выбранный счёт")
    audit.facts["excluded_statuses"] = "Неисполненные операции исключены: списание по ним не подтверждено."
    for key in ("date_from", "date_to", "amount_minor", "currency", "before_id"):
        if (value := getattr(query, key)) is not None:
            audit.facts[key] = value
    if query.document_id:
        audit.facts["context"] = ("Для повтора использован документ, найденный в этом запросе."
                                  if audit.facts.get("source_document") else
                                  "Использована ссылка на исходный документ из текущего диалога.")
    elif query.before_id:
        audit.facts["context"] = "Поиск продолжен с позиции ранее показанного документа."
    if not query.document_id or query.date_from or query.date_to:
        audit.facts["date_filter_rule"] = "Для периода применяется дата исполнения, при её отсутствии — дата документа."
    if not query.document_id and not query.date_from and not query.date_to:
        audit.facts["date_filter_rule"] += " Без указанного периода поиск охватывает последние 90 дней демо."
    if query.document_id:
        try:
            document = bank.get(f"/documents/{query.document_id}")
        except BankError as error:
            if error.http_code != 404:
                raise
            audit.settle("blocked", "source_missing", "Укажите поставщика для нового поиска.")
            return {"message": "Исходная операция больше не доступна. Укажите поставщика для нового поиска.",
                    "awaiting_supplier": True}
        if (document["doc_type"] != PAYMENT_TYPE or document["status_id"] != EXECUTED_STATUS
                or document.get("direction", "out") != "out"
                or (not repeat and document["payer_account"] != number) or not query.matches(document)):
            audit.settle("blocked", "source_mismatch", "Уточните исходную операцию.")
            return {"message": "Исходная операция не соответствует запросу. Укажите поставщика для нового поиска.",
                    "awaiting_supplier": True}
        matches = bank.get("/counterparties", name=document["unp"])
        if len(matches) != 1 or matches[0]["id"] != document["counterparty_id"]:
            audit.settle("blocked", "counterparty_mismatch", "Проверьте исходную операцию и получателя.")
            return {"message": "Реквизиты исходного получателя не удалось подтвердить."}
        supplier = matches[0]
    else:
        matches = bank.get("/counterparties", name=query.supplier)
        audit.facts["matches"] = len(matches)
        if not matches:
            audit.settle("needs_clarification", "counterparty_missing", "Проверьте название или укажите УНП.")
            return {"message": "Поставщик не найден. Проверьте название или укажите УНП.", "awaiting_supplier": True}
        if len(matches) > 1:
            audit.settle("needs_clarification", "ambiguous_counterparty", "Укажите полное название или УНП.")
            options = "\n".join(f'{row["name"]} (УНП {row["unp"]})' for row in matches)
            return {"message": f"Есть несколько совпадений. Укажите полное название или УНП.\n{options}",
                    "awaiting_supplier": True}
        supplier = matches[0]
        audit.facts["supplier"] = supplier["name"]
        audit.facts["directory_match"] = {"exact": "Точное", "partial": "По части названия",
                                          "fuzzy": "По похожему названию"}.get(supplier.get("match"))
        if (repeat or query.repeat_after) and supplier.get("match") != "exact":
            audit.settle("needs_clarification", "approximate_counterparty", "Укажите точное название или УНП.")
            return {"message": f'В справочнике близкое совпадение — {supplier["name"]} (УНП {supplier["unp"]}). '
                    "Введите точное название или УНП для подготовки повтора.", "awaiting_supplier": True}
        documents = bank.get("/documents", counterpartyId=supplier["id"],
                             **({} if repeat and not query.selected_only else {"accountNumber": number}), **query.filters(),
                             docType=PAYMENT_TYPE, statusId=EXECUTED_STATUS, limit=1)
        if not documents:
            audit.settle("needs_clarification", "empty_search", "Измените период или уберите необязательный фильтр.")
            scope = " с указанными параметрами" if query.filters() else ""
            return {"message": f'Для {supplier["name"]} нет исполненных платежей{scope}. Уточните поставщика, сумму или период.',
                    "awaiting_supplier": True}
        document = documents[0]

    if (supplier["client_id"] != bank.client_id or not IDENTIFIER.fullmatch(document["id"])
            or document["counterparty_id"] != supplier["id"] or document["status_id"] != EXECUTED_STATUS
            or document["doc_type"] != PAYMENT_TYPE or document.get("direction", "out") != "out"
            or ((not repeat or query.selected_only) and document["payer_account"] != number)
            or (query.document_id and query.document_id != document["id"]) or not query.matches(document)):
        raise BankError("Банковский ответ не соответствует параметрам поиска.")
    executed_at = document["executed_at"]
    audit.facts.update(supplier=supplier["name"], source_document=document["id"], source="Локальный mock API",
                       source_date=(executed_at or document["document_date"])[:10],
                       date_kind="Дата исполнения" if executed_at else "Дата документа")
    audit.facts.setdefault("selection_rule", "Выбран конкретный документ, показанный ранее."
                           if query.document_id else
                           "Среди исполненных списаний выбран первый документ по убыванию даты и времени исполнения. "
                           "При отсутствии даты исполнения берётся дата документа, при равенстве — больший ID.")
    if query.before_id:
        audit.facts["selection_rule"] += " Выбор ограничен записями раньше указанного документа по тому же порядку."
    with bank.db:
        audit.check("document_selected", doc=document["id"], status=document["status_id"])
    if repeat:
        previous = document["payer_account"]
        profile = bank.get()
        if (profile["id"] != bank.client_id or not any(a["number"] == previous and a["client_id"] == bank.client_id
                                                      for a in profile["accounts"])):
            raise BankError("Контекст банковского ответа не совпал.")
        if previous != number and approved_source != document["id"] + ":" + previous:
            audit.facts.update(source_account=previous, account=number)
            audit.settle("needs_clarification", "account_choice", "Подтвердите выбранный счёт для нового превью.")
            return {"message": f'Исходный платёж был со счёта {previous}. Для повтора выбран счёт {number}. Для нового превью напишите «Использовать выбранный счёт».',
                    "account_choice": f'account:{document["id"]}:{previous}'}
        snapshot = make_snapshot(document, supplier, profile, number, previous)
        audit.check("preview_checks", doc=document["id"])
        return {"snapshot": snapshot}

    executed_at = document["executed_at"]
    return {"message": "Нашёл исполненный платёж.", "payment": Payment(
        supplier=supplier["name"], date=(executed_at or document["document_date"])[:10],
        date_kind="execution" if executed_at else "document", amount_minor=document["amount_minor"],
        currency=document["currency"], purpose=document["purpose"], document_id=document["id"],
        source=f'Локальный mock API · {document["doc_type"]}')}


def resolve_query(db, s, bank, intent, query, approved_source=None):
    audit = bank.audit
    audit.begin(intent)
    if not (query.supplier or query.document_id):
        audit.facts["missing"] = "Получатель"
        audit.settle("needs_clarification", "missing_counterparty", ASK_SUPPLIER)
        reply = {"message": ASK_SUPPLIER, "awaiting_supplier": True}
    else:
        try:
            reply = lookup(bank, query, s["account"], intent == Intent.REPEAT, approved_source)
        except BankError:
            audit.settle("error", "api_error", "Повторите чтение позже.")
            reply = {"message": "История платежей временно недоступна. Попробуйте ещё раз.",
                     "awaiting_supplier": True}
        except (ValueError, KeyError, TypeError):
            audit.check("preview_checks", "blocked", "details_mismatch")
            audit.settle("blocked", "details_mismatch", "Проверьте исходную операцию и справочник.")
            reply = {"message": "Реквизиты платежа расходятся с профилем, документом или справочником. "
                                "Проверьте исходную операцию."}
    if "snapshot" in reply:
        return save_preview(db, s, bank, reply["snapshot"])

    payment = reply.get("payment")
    if payment and query.repeat_after:
        next_reply = resolve_query(db, s, bank, Intent.REPEAT, PaymentQuery(document_id=payment.document_id))
        return {**next_reply, "payment": payment}
    explanation = reply["message"]
    if payment:
        explanation = f'Источник — {payment.source} · {payment.document_id}. Банк вернул исполненный платёж по запросу.'
        audit.summary = explanation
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
    audit = bank.audit
    with db:
        invalidate(db, s, audit, "changed_intent")
    result = None
    outcome = "error"
    stage = "balance"
    try:
        account = bank.get("/account-balance", accountNumber=s["account"])
        if account["client_id"] != s["client_id"] or account["number"] != s["account"]:
            raise BankError("Банк вернул баланс другого счёта.")
        as_of = date.fromisoformat(account["as_of"])
        audit.facts.update(as_of=as_of.isoformat(), account=s["account"], currency=account["currency"],
                           balance_minor=account["balance_minor"])
        stage = "period"
        try:
            end = forecast_horizon(message, as_of)
            if not 1 <= (end - as_of).days <= MAX_HORIZON:
                raise ValueError("outside supported period")
        except (ValueError, OverflowError):
            answer = f"Укажите будущую дату после {as_of:%d.%m.%Y} в пределах года. Например, «через неделю»."
            outcome = "period_required"
            audit.settle("needs_clarification", "invalid_period", answer)
            audit.skipped.extend(["Чтение истории счёта", "Расчёт прогноза по полученным данным"])
        else:
            stage = "history"
            audit.facts["period_to"] = end.isoformat()
            start, rows = history(bank, account)
            stage = "calculation"
            result = analyze(rows, account, start, end)
            outcome = result["status"]
            answer = FORECAST_MESSAGES[outcome]
            audit.facts.update({k: result[k] for k in ("period_from", "history_from", "history_to",
                                                      "expected_minor", "remaining_minor", "deficit_date")
                                if result[k] is not None})
            audit.facts["coverage"] = result["coverage"]
            no_number = outcome in ("no_history", "insufficient_history")
            audit.check("forecast_calculation", "blocked" if no_number else "completed", outcome)
            if no_number:
                audit.settle("blocked", outcome, "Выберите счёт с более полной историей или вернитесь к прогнозу позже.")
    except (BankError, KeyError, TypeError, ValueError):
        explanations = {
            "balance": "Не удалось получить баланс и валюту выбранного счёта. Без них остаток рассчитать нельзя.",
            "history": "Не удалось получить историю исполненных операций. Без неё нельзя оценить будущие списания.",
            "calculation": "Полученных данных недостаточно для корректного расчёта остатка.",
        }
        answer = explanations.get(stage, "Не удалось проверить дату расчёта.") + " Повторите запрос позже."
        audit.settle("error", stage + "_unavailable", "Повторите расчёт позже.")
        if stage == "calculation":
            audit.check("forecast_calculation", "error", "invalid_inputs")
        else:
            audit.skipped.append("Расчёт прогноза по полученным данным")
        if stage in ("balance", "period"):
            audit.skipped.insert(0, "Чтение истории счёта")
    quantified = result is not None and result["remaining_minor"] is not None
    saved = json.dumps(result) if quantified else s["forecast_result"]
    attempt = {"stage": stage, "outcome": outcome, "run_id": bank.run_id, "message": answer,
               "shown": result is not None}
    if result is not None and not quantified:
        attempt["result"] = result
    with db:
        db.execute("""UPDATE sessions SET intent=?,forecast_result=?,forecast_attempt=?,explanation=?,
            successful_forecast_explanation=? WHERE id=?""",
                   (Intent.FORECAST, saved, json.dumps(attempt), answer, s["successful_forecast_explanation"], s["id"]))
        audit.record("forecast", run_id=bank.run_id, outcome=outcome, state=audit.state, reason=audit.reason)
    return {"message": answer, "forecast": result}


def explain_forecast(s, previous_success=False):
    attempt = json.loads(s["forecast_attempt"]) if s["forecast_attempt"] else None
    result = json.loads(s["forecast_result"]) if s["forecast_result"] else None
    if previous_success:
        if not result or result["remaining_minor"] is None:
            return {"message": "В этой сессии ещё нет сохранённого успешного прогноза по выбранному счёту."}
        day = date.fromisoformat(result["as_of"]).strftime("%d.%m.%Y")
        return {"message": f"Сохранённый успешный прогноз на дату расчёта {day}. Данные относятся к предыдущему расчёту.",
                "forecast": result, "forecast_details": True}
    if attempt and not attempt["shown"]:
        return {"message": "Последняя попытка прогноза завершилась без расчёта. " + attempt["message"]}
    if attempt and "result" in attempt:
        return {"message": attempt["message"], "forecast": attempt["result"], "forecast_details": True}
    if not attempt and (s["explanation"] or "").startswith(("Не удалось", "Укажите будущую дату")):
        return {"message": s["explanation"]}
    if result:
        return {"message": "Детали показанного расчёта по данным mock API.",
                "forecast": result, "forecast_details": True}
    return {"message": s["explanation"] or "Сначала запросите прогноз с периодом."}


def describe_new_request(db, s, bank, slots, error=None):
    audit = bank.audit
    missing = []
    if slots.amount_minor is None:
        missing.append("сумму")
    elif slots.currency not in {"BYN", "USD", "EUR"}:
        missing.append("валюту")
    if not slots.supplier:
        missing.append("получателя")
    if not missing and not slots.purpose:
        missing.append("назначение")
        answer = ("Укажите назначение, например «Назначение: Оплата работ». "
                  "Если нужны прежние реквизиты, доступен повтор исполненного платежа.")
    elif missing:
        answer = "Уточните " + " и ".join(missing) + "."
    else:
        if not error:
            return prepare_new_payment(db, s, bank, slots)
        answer = "Проверьте параметры нового платежа."
    if error:
        answer = error + " " + answer
    audit.begin("new")
    if slots.amount_minor is not None:
        audit.facts["amount_minor"] = slots.amount_minor
    if slots.currency:
        audit.facts["currency"] = slots.currency
    if slots.supplier:
        audit.facts["recipient_entered"] = "Получатель указан. Справочник ещё не проверялся."
    if missing:
        audit.facts["missing"] = ", ".join(missing)
        audit.facts["clarification"] = "Для платёжного запроса нужны сумма, валюта, получатель и назначение."
        audit.settle("needs_clarification", "invalid_amount" if error else "missing_parameters", answer)
    else:
        audit.settle("blocked", "invalid_parameters", "Исправьте параметры нового платежа.")
    with db:
        invalidate(db, s, audit, "changed_intent")
        db.execute("UPDATE sessions SET intent=?,query=?,explanation=? WHERE id=?",
                   (Intent.NEW, json.dumps(asdict(slots)), answer, s["id"]))
    return {"message": answer, "awaiting_supplier": bool(missing == ["получателя"])}


def prepare_new_payment(db, s, bank, slots):
    audit = bank.audit
    audit.begin("new")
    audit.facts.update(amount_minor=slots.amount_minor, currency=slots.currency, account=s["account"])
    awaiting = False
    try:
        matches = bank.get("/counterparties", name=slots.supplier)
        if not isinstance(matches, list) or any(row["client_id"] != s["client_id"] for row in matches):
            raise BankError("Контекст банковского ответа не совпал.")
        audit.facts["matches"] = len(matches)
        if len(matches) == 1 and matches[0].get("match") == "exact":
            profile = bank.get()
            snapshot = make_new_snapshot(matches[0], profile, s["client_id"], s["account"],
                                         slots.amount_minor, slots.currency, slots.purpose)
            audit.check("preview_checks")
            return save_preview(db, s, bank, snapshot)
        answer = "Укажите точное название или УНП получателя из справочника."
        if matches:
            options = "\n".join(f'{row["name"]} (УНП {row["unp"]})' for row in matches)
            answer += "\n" + options
        awaiting = True
        audit.settle("needs_clarification", "recipient_match", answer)
    except BankError:
        answer = "Справочник или профиль недоступен. Повторите уточнение позже."
        audit.settle("error", "api_error", "Повторите чтение позже.")
    except (ValueError, KeyError, TypeError):
        answer = "Проверьте назначение, валюту и выбранный счёт. Реквизиты нового платежа не прошли сверку."
        audit.check("preview_checks", "blocked", "details_mismatch")
        audit.settle("blocked", "details_mismatch", "Сверьте валюту платежа с валютой выбранного счёта.")
    with db:
        invalidate(db, s, audit, "changed_intent")
        db.execute("UPDATE sessions SET intent=?,query=?,explanation=? WHERE id=?",
                   (Intent.NEW, json.dumps(asdict(slots)), answer, s["id"]))
    return {"message": answer, "awaiting_supplier": awaiting}


def remember_explanation(db, session, audit, reply):
    with db:
        if audit.state == "needs_clarification":
            audit.check("clarification", audit.state, audit.reason)
        audit.record("result", state=audit.state, reason=audit.reason)
        if "explanation" not in reply:
            reply["explanation"] = audit.project(reply["message"])
        saved = json.dumps(reply["explanation"])
        db.execute("UPDATE sessions SET last_explanation=?,audit_chain=? WHERE id=?",
                   (saved, audit.chain_id, session["id"]))
        if reply.get("forecast") and reply["forecast"]["remaining_minor"] is not None:
            db.execute("UPDATE sessions SET successful_forecast_explanation=? WHERE id=?",
                       (saved, session["id"]))
    return reply


def explain_turn(db, session, *, previous_forecast=False, phrasing=None):
    audit = Audit(db, session, MODEL_VERSION)
    audit.begin(session["intent"], session["audit_chain"])
    with db:
        audit.record("explain", state="completed", reason="previous_forecast" if previous_forecast else None)
    if previous_forecast:
        reply = explain_forecast(session, previous_success=True)
        stored = session["successful_forecast_explanation"]
    elif session["intent"] == Intent.FORECAST:
        reply = explain_forecast(session)
        stored = session["last_explanation"]
    else:
        stored = session["last_explanation"]
        detail = json.loads(stored) if stored else None
        # The legacy text can contain useful details for sessions from earlier stages.
        reply = {"message": (detail or {}).get("summary") or session["explanation"]
                 or "Пока нет результата для объяснения.",
                 "version": session["version"],
                 "awaiting_supplier": session["intent"] in (Intent.SEARCH, Intent.REPEAT) or (
                     (detail or {}).get("facts", {}).get("missing") == "получателя")}
        if detail and detail["state"] == "awaiting_confirmation":
            draft = db.execute("SELECT expires,state FROM drafts WHERE version=? AND session_id=?",
                               (session["version"], session["id"])).fetchone()
            if draft and draft["state"] == "suspended":
                reply["version"] = None
                reply["message"] = WRITE_STOPPED
                reply["explanation"] = {**detail, "state": "blocked", "reason": "emergency_stop",
                                        "summary": reply["message"], "next_action": "Запросите новое превью после снятия блокировки."}
            elif draft and draft["expires"] <= time.time():
                reply["version"] = None
                reply["message"] = "Срок подтверждения превью истёк. Запросите новое превью."
                reply["explanation"] = {**detail, "state": "blocked", "reason": "expired_preview",
                                        "summary": reply["message"], "next_action": "Запросите новое превью."}
    if stored and "explanation" not in reply:
        reply["explanation"] = json.loads(stored)
    if "explanation" in reply:
        reply["explanation_details"] = True
    if phrasing is not None:
        reply["message"] = audited_explanation(reply, phrasing)
    reply["can_recheck"] = unresolved(db, session) is not None
    return reply


def resolve_business(db, session, bank, scenario, message):
    audit = bank.audit
    state = json.loads(session["scenario_state"]) if session["scenario_state"] else {}
    if not state and scenario == session["intent"] == "what_if" and session["query"]:
        state = {"events": json.loads(session["query"])}
    calendar_request = json.loads(session["query"]) if session["intent"] == "autopilot" and session["query"] else None
    with db:
        invalidate(db, session, audit, "changed_intent")
    result = None
    calendar = None
    try:
        account = bank.get("/account-balance", accountNumber=session["account"])
        if account["client_id"] != session["client_id"] or account["number"] != session["account"]:
            raise BankError("Контекст счёта не совпал.")
        beginning, records = history(bank, account)
        rows = list(records)
        if scenario == "pulse":
            result = business.pulse(rows, account, beginning, message)
            answer = f'За период в «Пульсе бизнеса» учтено операций: {result["current"]["count"]}.'
        elif scenario in {"autopilot", "autopilot_prepare"}:
            calendar_request = calendar_request if scenario == "autopilot_prepare" else message
            calendar = business.autopilot(rows, account, beginning, calendar_request or "")
            if scenario == "autopilot_prepare":
                return prepare_planned_payment(db, session, bank, calendar, message)
            result = calendar
            answer = (f'В календаре ожидаемых регулярных списаний: {len(result["events"])}. '
                      "Даты рассчитаны по исполненной истории.")
        else:
            calendar = business.autopilot(rows, account, beginning, calendar_request) if calendar_request else None
            state, result = business.scenario(message, account, rows, beginning, state, calendar)
            if result is None:
                answer = "На какой день поставить это гипотетическое событие? Например, «через неделю»."
                audit.settle("needs_clarification", "missing_date", answer)
            elif result["scenario_minor"] is None:
                answer = "Сценарий сохранён. Истории пока недостаточно для численного сравнения."
            else:
                change = result["difference_minor"]
                direction = "больше" if change > 0 else "меньше"
                answer = ("Гипотетические изменения не меняют баланс банка. "
                          + (f"Остаток по сценарию {direction} базового на {Decimal(abs(change)).scaleb(-2):.2f} {account['currency']}."
                             if change else "Остатки базового прогноза и сценария совпадают."))
        audit.facts.update(account=session["account"], currency=account["currency"],
                           balance_minor=account["balance_minor"])
        if scenario == "what_if" and result and result["scenario_minor"] is not None:
            audit.summary = (f"Источники — баланс и исполненная история выбранного счёта. "
                             f"К базовому прогнозу добавлены гипотетические поступления "
                             f"({result['incoming_minor']} в минорных единицах) и вычтены гипотетические расходы "
                             f"({result['outgoing_minor']} в минорных единицах).")
        if result:
            audit.check("business_calculation")
    except BankError:
        answer = "Не удалось получить баланс или историю выбранного счёта. Повторите расчёт позже."
        audit.settle("error", "api_error")
    except (ValueError, KeyError, TypeError, OverflowError) as error:
        answer = str(error) if isinstance(error, ValueError) else "Не удалось проверить параметры расчёта."
        audit.settle("needs_clarification", "invalid_parameters")
    if scenario == "autopilot_prepare":
        scenario = "autopilot"
        result = calendar
    with db:
        db.execute("UPDATE sessions SET intent=?,query=?,explanation=?,scenario_state=? WHERE id=?",
                   (scenario, json.dumps(calendar_request) if scenario == "autopilot" else None,
                    answer, json.dumps(state) if state else None, session["id"]))
    return {"message": answer, "analysis": {"kind": scenario, **result} if result is not None else None}


def prepare_planned_payment(db, session, bank, calendar, message):
    events = calendar["events"]
    text = normalize(message)
    if not events:
        raise ValueError("В выбранном периоде нет ожидаемых регулярных расходов.")
    target, _ = business.event_target(text, len(events))
    if target is None and "ближайш" in text and events[1]["date"] != events[0]["date"]:
        target = 0
    if target is None:
        raise ValueError("Выберите номер события из календаря. Например, «Подготовь оплату события № 2».")
    event = events[target]
    if len(event["source_ids"]) != 1 or not IDENTIFIER.fullmatch(event["source_ids"][0]):
        raise ValueError("Для этой оценки есть несколько исходных документов. Укажите реквизиты обычным запросом.")
    source = bank.get("/documents/" + event["source_ids"][0])
    suppliers = bank.get("/counterparties", name=source["unp"])
    if len(suppliers) != 1:
        raise ValueError("Получатель из истории не найден однозначно в справочнике.")
    snapshot = make_snapshot(source, suppliers[0], bank.get(), session["account"])
    historical = snapshot["details"]["amount_minor"]
    expected = event["amount_minor"]
    forecast_choice = "по прогнозу" in text
    history_choice = "по истории" in text
    if expected != historical and forecast_choice == history_choice:
        currency = snapshot["details"]["currency"]
        history_amount, estimate = (f"{Decimal(value).scaleb(-2):.2f}".replace(".", ",")
                                    for value in (historical, expected))
        raise ValueError(
            f"Событие № {target + 1}: в последнем исполненном документе {history_amount} {currency}. "
            f"Оценка {estimate} {currency} рассчитана по недавним регулярным списаниям. "
            f"Укажите «По истории событие № {target + 1}» или «По прогнозу событие № {target + 1}».")
    if forecast_choice and not 0 < expected <= MAX_AMOUNT_MINOR:
        raise ValueError("Прогнозная сумма выходит за пределы платежа в симуляции.")
    if forecast_choice:
        snapshot["details"]["amount_minor"] = expected
    key = business.plan_key(session["client_id"], session["account"], event, source["counterparty_id"])
    snapshot["planned"] = {"key": key, "date": event["date"], "source_amount_minor": historical}
    if (db.execute("SELECT 1 FROM planned_payment_claims WHERE plan_key=?", (key,)).fetchone()
            or business.recent_candidate_exists(bank, snapshot)):
        raise ValueError("По этому расходу есть похожая оплата или подтверждение. Сверьте историю перед новым платежом.")
    reply = save_preview(db, session, bank, snapshot)
    if "preview" in reply:
        basis = "по прогнозной оценке" if forecast_choice and expected != historical else "по исполненной операции"
        reply["message"] = f"Превью расхода из календаря {basis}. Для отправки потребуется код."
    return reply


@app.post("/api/chat", response_model=ChatReply)
def chat(body: ChatRequest, request: Request, response: Response):
    with conversation(request, response) as (db, s):
        validate_context(db, s, body.context)
        if ((s["version"] and re.fullmatch(r"[0-9]{6}", body.message)) or
                re.search(r"\bкод\D{0,15}[0-9]{6}\b", body.message, re.IGNORECASE)):
            return {"message": "Введите одноразовый код только в форме подтверждения.", "version": s["version"]}
        previous = s["intent"] or ""
        command = parse_message(body.message, request.app.state.classifier, payment_slots=previous == Intent.NEW)
        text = normalize(body.message)
        supplier_pending = previous in (Intent.SEARCH, Intent.REPEAT)
        if previous == Intent.FORECAST and re.search(r"\b(?:прошл|предыдущ|последн)\w*\s+успешн\w*\s+прогноз", text):
            return explain_turn(db, s, previous_forecast=True, phrasing=text)
        if (requested_mode(text) or EXPLANATION_QUERY.search(text) or (command.intent == Intent.WHY and not supplier_pending)
                or (previous == Intent.FORECAST and FORECAST_WHY.search(text))):
            return explain_turn(db, s, phrasing=text)

        intent = command.intent
        # A low-confidence classifier result during a supplier clarification is a slot reply.
        if (supplier_pending or body.awaiting_supplier) and not command.explicit:
            intent = Intent.OTHER
        forecast_followup = previous == Intent.FORECAST and forecast_period_reply(body.message)
        earlier = bool(EARLIER.fullmatch(text.strip(" .?!")) and s["query"] and s["last_document_id"]
                       and previous in ("", "search", "repeat"))
        contextual = (earlier or forecast_followup or command.reference or
                      not command.explicit and (supplier_pending or previous == Intent.NEW or
                                                bool(not previous and s["query"] and command.query.filters())))
        analysis_intent = None if forecast_followup else business.intent(text, previous)
        scenario = analysis_intent or intent
        if forecast_followup:
            scenario = Intent.FORECAST
        elif earlier:
            scenario = Intent.SEARCH
        elif not analysis_intent and (intent in (Intent.CONFIRM, Intent.ACCOUNT) or (
                intent == Intent.CANCEL and (body.version or s["version"]))):
            scenario = Intent.REPEAT
        elif intent == Intent.CANCEL:
            scenario = previous
        elif contextual and previous in (Intent.NEW, Intent.SEARCH, Intent.REPEAT):
            scenario = previous
        audit = Audit(db, s, MODEL_VERSION)
        followup = contextual or intent in (Intent.ACCOUNT, Intent.CANCEL, Intent.CONFIRM)
        audit.begin(scenario, s["audit_chain"] if followup else None)
        if audit.chain_id != audit.turn_id:
            audit.facts["context"] = "Использованы сведения из текущего диалога."
        bank = Bank(db, s["client_id"], uuid4().hex, audit)
        with db:
            audit.check("intent", "needs_clarification" if audit.scenario == "other" else "completed")
        if analysis_intent and not POLICY_OVERRIDE.search(text):
            audit.begin(analysis_intent)
            reply = resolve_business(db, s, bank, analysis_intent, body.message)
        else:
            reply = handle_turn(db, s, bank, body, command, intent, text, previous, supplier_pending)
        return {**remember_explanation(db, s, audit, reply), "can_recheck": unresolved(db, s) is not None}


def handle_turn(db, s, bank, body, command, intent, text, previous, supplier_pending):
    audit = bank.audit
    query = command.query
    if POLICY_OVERRIDE.search(text):
        with db:
            invalidate(db, s, audit, "policy_override")
            audit.record("security", state="blocked", reason="policy_override")
        audit.settle("blocked", "policy_override", "Запросите новое превью в своём профиле.")
        return {"message": "Для банковского действия нужны проверенные реквизиты и отдельное подтверждение превью."}
    if intent == Intent.FORECAST or (previous == Intent.FORECAST and forecast_period_reply(body.message)):
        return resolve_forecast(db, s, bank, body.message)
    if intent == Intent.CANCEL and not (body.version or s["version"]) and previous:
        audit.settle("cancelled", "cancelled")
        audit.check("cancel", "cancelled")
        with db:
            invalidate(db, s, audit, "changed_intent")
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
        audit.settle("blocked", "changed_details", "Запросите новое превью по исходным реквизитам.")
        with db:
            invalidate(db, s, audit, "changed_intent")
        return {"message": "Повтор сохраняет исходную сумму. Для другой суммы подготовьте новый платёж."}
    if intent == Intent.NEW and (command.explicit or (not s["query"] and not body.awaiting_supplier)):
        if previous == Intent.NEW and not command.clarification:
            query = PaymentQuery(**json.loads(s["query"])).merge(query)
        return describe_new_request(db, s, bank, query, command.clarification)
    if previous == Intent.NEW and not command.explicit:
        slots = PaymentQuery(**json.loads(s["query"]))
        if command.clarification and intent != Intent.NEW:
            audit.settle("needs_clarification", "clarification_needed")
            return {"message": command.clarification}
        return describe_new_request(db, s, bank, slots.merge(query), command.clarification)
    if command.clarification:
        audit.settle("needs_clarification", "clarification_needed", command.clarification)
        if not supplier_pending or s["version"]:
            with db:
                invalidate(db, s, audit, "changed_intent")
        return {"message": command.clarification, "awaiting_supplier": supplier_pending}
    if (previous in ("", "search", "repeat") and EARLIER.fullmatch(text.strip(" .?!"))
            and s["query"] and s["last_document_id"] and not s["version"]):
        previous_query = PaymentQuery(**json.loads(s["query"]))
        if previous_query.supplier:
            return resolve_query(db, s, bank, Intent.SEARCH,
                                 replace(previous_query, before_id=s["last_document_id"]))
    if intent in (Intent.SEARCH, Intent.REPEAT):
        if command.reference and supplier_pending and not query.supplier:
            audit.settle("needs_clarification", "missing_counterparty")
            return {"message": "Сначала уточните операцию текущего запроса. " + ASK_SUPPLIER,
                    "awaiting_supplier": True}
        with db:
            invalidate(db, s, audit, "changed_intent")
        if command.reference and query.supplier:
            audit.settle("needs_clarification", "ambiguous_reference")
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
        audit.settle("needs_clarification", "account_choice")
        return {"message": "Для нового превью выберите «Использовать выбранный счёт» или задайте другой запрос."}
    if not previous and s["query"] and not s["version"] and not command.explicit and query.filters():
        return resolve_query(db, s, bank, Intent.SEARCH, PaymentQuery(**json.loads(s["query"])).merge(query))
    with db:
        invalidate(db, s, audit, "changed_intent")
    audit.settle("needs_clarification", "unknown_intent", "Уточните, какую из доступных задач нужно выполнить.")
    return {"message": SUPPORT + " Попробуйте «Найди последний платёж поставщику Север Снаб»."}
