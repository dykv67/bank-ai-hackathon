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

from audit import Audit
from model.intent import VERSION as MODEL_VERSION, load
from model.requests import (EARLIER, FORECAST_WHY, SUPPORT, Intent, PaymentQuery, forecast_horizon,
                            forecast_period_reply, normalize, parse_message)
from forecast import MAX_HORIZON, analyze, history
from bank_client import Bank, BankError, display_document
from mock_api import EXECUTED_STATUS, PAYMENT_TYPE
from workflow import (conversation, decide, initialize, invalidate, make_snapshot,
                      save_preview, validate_context)

STATIC = Path(__file__).with_name("static")
ASK_SUPPLIER = "Как называется поставщик? Можно указать название или УНП."
EXPLANATION_QUERY = re.compile(
    r"^(?:а\s+)?(?:почему\b|(?:объясн|поясн|обосну)\w*\b|откуда\s+(?:эти|такие|данные|цифры)\b|"
    r"что\s+(?:ты\s+)?(?:(?:уже\s+)?сдела\w*|пошло\s+не\s+так)|"
    r"как\s+(?:ты\s+)?(?:это\s+)?рассчита\w*|какие\s+операци\w*\s+(?:ты\s+)?учит\w*)"
)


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
    explanation: dict | None = None
    explanation_details: bool = False


@app.get("/", include_in_schema=False)
def home():
    return FileResponse(STATIC / "index.html")


@app.get("/api/workspace")
def workspace(request: Request, response: Response):
    with conversation(request, response) as (db, s):
        bank = Bank(db, s["client_id"], uuid4().hex, Audit(db, s))
        return {"clients": bank.call("GET", "", catalogue=True), "profile": bank.get(),
                "context": {"client_id": s["client_id"], "account": s["account"]}}


@app.post("/api/context")
def select_context(selection: Selection, request: Request, response: Response):
    with conversation(request, response) as (db, s):
        transition = Audit(db, s)
        profile = Bank(db, selection.client_id, uuid4().hex, transition).get()
        accounts = [a["number"] for a in profile["accounts"]]
        number = selection.account if selection.account is not None else accounts[0]
        if number not in accounts:
            with db:
                transition.record("context_selection", state="blocked", reason="account_not_owned")
            raise HTTPException(422, "Счёт не принадлежит выбранному профилю.")
        result = {"profile": profile, "context": {"client_id": selection.client_id, "account": number}}
        if (s["client_id"], s["account"]) == (selection.client_id, number):
            return result
        pending = db.execute("""SELECT snapshot FROM drafts WHERE version=? AND session_id=?
            AND client_id=? AND state='pending' AND expires>?""",
            (s["version"], s["id"], selection.client_id, time.time())).fetchone()
        with db:
            transition.record("context_selection", state="completed", reason="context_changed")
            invalidate(db, s, transition, "context_changed")
            db.execute("UPDATE sessions SET client_id=?, account=?, last_document_id=NULL WHERE id=?", (selection.client_id, number, s["id"]))
        if pending:
            source = json.loads(pending["snapshot"])
            updated = db.execute("SELECT * FROM sessions WHERE id=?", (s["id"],)).fetchone()
            audit = Audit(db, updated)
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
               limit: Annotated[int | None, Field(ge=1, le=100)] = None,
               offset: Annotated[int, Field(ge=0)] = 0):
    with conversation(request, response) as (db, s):
        validate_context(s, Context(client_id=client_id, account=account))
        params = {"limit": limit, "offset": offset} if limit is not None else {}
        docs = Bank(db, client_id, uuid4().hex, Audit(db, s)).get("/operations", accountNumber=account, **params)
        return [display_document(d) for d in docs]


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
        if previous != number and approved_source != document["id"] + ":" + previous:
            audit.facts.update(source_account=previous, account=number)
            audit.settle("needs_clarification", "account_choice", "Подтвердите выбранный счёт для нового превью.")
            return {"message": f'Исходный платёж был со счёта {previous}. Для повтора выбран счёт {number}. Для нового превью напишите «Использовать выбранный счёт».',
                    "account_choice": f'account:{document["id"]}:{previous}'}
        snapshot = make_snapshot(document, supplier, bank.get(), number, previous)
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


def describe_new_request(db, s, audit, slots, error=None):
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
    audit.begin("new")
    if slots.amount_minor is not None:
        audit.facts["amount_minor"] = slots.amount_minor
    if slots.currency:
        audit.facts["currency"] = slots.currency
    if slots.supplier:
        audit.facts["recipient_entered"] = "Получатель указан. Справочник ещё не проверялся."
    if missing:
        audit.facts["missing"] = ", ".join(missing)
        audit.facts["clarification"] = "Для платёжного запроса нужны сумма, валюта и получатель."
        audit.settle("needs_clarification", "invalid_amount" if error else "missing_parameters", answer)
    else:
        audit.settle("blocked", "new_payment_unavailable", "Можно найти исполненный платёж и запросить повтор.")
    with db:
        invalidate(db, s, audit, "changed_intent")
        db.execute("UPDATE sessions SET intent=?,query=?,explanation=? WHERE id=?",
                   (Intent.NEW, json.dumps(asdict(slots)), answer, s["id"]))
    return {"message": answer, "awaiting_supplier": bool(missing == ["получателя"])}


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


def explain_turn(db, session, *, previous_forecast=False):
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
            draft = db.execute("SELECT expires FROM drafts WHERE version=? AND session_id=?",
                               (session["version"], session["id"])).fetchone()
            if draft and draft["expires"] <= time.time():
                reply["version"] = None
                reply["message"] = "Срок подтверждения превью истёк. Запросите новое превью."
                reply["explanation"] = {**detail, "state": "blocked", "reason": "expired_preview",
                                        "summary": reply["message"], "next_action": "Запросите новое превью."}
    if stored and "explanation" not in reply:
        reply["explanation"] = json.loads(stored)
    if "explanation" in reply:
        reply["explanation_details"] = True
    return reply


@app.post("/api/chat", response_model=ChatReply)
def chat(body: ChatRequest, request: Request, response: Response):
    with conversation(request, response) as (db, s):
        validate_context(s, body.context)
        previous = s["intent"] or ""
        command = parse_message(body.message, request.app.state.classifier, payment_slots=previous == Intent.NEW)
        text = normalize(body.message)
        supplier_pending = previous in (Intent.SEARCH, Intent.REPEAT)
        if previous == Intent.FORECAST and re.search(r"\b(?:прошл|предыдущ|последн)\w*\s+успешн\w*\s+прогноз", text):
            return explain_turn(db, s, previous_forecast=True)
        if (EXPLANATION_QUERY.search(text) or (command.intent == Intent.WHY and not supplier_pending)
                or (previous == Intent.FORECAST and FORECAST_WHY.search(text))):
            return explain_turn(db, s)

        intent = command.intent
        # A low-confidence classifier result during a supplier clarification is a slot reply.
        if (supplier_pending or body.awaiting_supplier) and not command.explicit:
            intent = Intent.OTHER
        forecast_followup = previous == Intent.FORECAST and forecast_period_reply(body.message)
        earlier = bool(EARLIER.fullmatch(text.strip(" .?!")) and s["query"] and s["last_document_id"])
        contextual = (earlier or forecast_followup or command.reference or
                      not command.explicit and (supplier_pending or previous == Intent.NEW or
                                                bool(s["query"] and command.query.filters())))
        scenario = intent
        if forecast_followup:
            scenario = Intent.FORECAST
        elif earlier:
            scenario = Intent.SEARCH
        elif intent in (Intent.CONFIRM, Intent.ACCOUNT) or (
                intent == Intent.CANCEL and (body.version or s["version"])):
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
        reply = handle_turn(db, s, bank, body, command, intent, text, previous, supplier_pending)
        return remember_explanation(db, s, audit, reply)


def handle_turn(db, s, bank, body, command, intent, text, previous, supplier_pending):
    audit = bank.audit
    query = command.query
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
        return {"message": "Повтор сохраняет исходную сумму. Для поиска по сумме явно укажите, что нужен поиск."}
    if intent == Intent.NEW and (command.explicit or (not s["query"] and not body.awaiting_supplier)):
        if previous == Intent.NEW and not command.clarification:
            query = PaymentQuery(**json.loads(s["query"])).merge(query)
        return describe_new_request(db, s, audit, query, command.clarification)
    if previous == Intent.NEW and not command.explicit:
        slots = PaymentQuery(**json.loads(s["query"]))
        if command.clarification and intent != Intent.NEW:
            audit.settle("needs_clarification", "clarification_needed")
            return {"message": command.clarification}
        return describe_new_request(db, s, audit, slots.merge(query), command.clarification)
    if command.clarification:
        audit.settle("needs_clarification", "clarification_needed", command.clarification)
        if not supplier_pending or s["version"]:
            with db:
                invalidate(db, s, audit, "changed_intent")
        return {"message": command.clarification, "awaiting_supplier": supplier_pending}
    if EARLIER.fullmatch(text.strip(" .?!")) and s["query"] and s["last_document_id"] and not s["version"]:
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
    if s["query"] and not s["version"] and not command.explicit and query.filters():
        return resolve_query(db, s, bank, Intent.SEARCH, PaymentQuery(**json.loads(s["query"])).merge(query))
    with db:
        invalidate(db, s, audit, "changed_intent")
    audit.settle("needs_clarification", "unknown_intent", "Уточните, какую из доступных задач нужно выполнить.")
    return {"message": SUPPORT + " Попробуйте «Найди последний платёж поставщику Север Снаб»."}
