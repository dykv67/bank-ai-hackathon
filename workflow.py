import json
import secrets
import time
from contextlib import closing, contextmanager
from decimal import Decimal
from threading import Lock
from uuid import uuid4

from fastapi import HTTPException

from audit import Audit, BANK_DISPLAY, DEFAULT_API_STEPS, migrate
import business
import confirmation
from bank_client import BankError, display_document
from mock_api import DEFAULT_ACCOUNT, DEMO_CLIENT_ID, EXECUTED_STATUS, PAYMENT_TYPE, Details
from security import IDENTIFIER, MAX_AMOUNT_MINOR, SESSION_SECONDS
from storage import connect

# One Uvicorn worker. Serialize turns within a session, including calls to the bank.
locks = [Lock() for _ in range(64)]
DETAIL_FIELDS = ("payer_account", "recipient_account", "counterparty_id", "supplier", "unp",
                 "purpose", "amount_minor", "currency")
STALE = "Это превью больше не действует. Запросите повтор платежа ещё раз."
WRITE_STOPPED = "Банковская запись приостановлена оператором. Поиск, прогноз и проверка статуса доступны."


def initialize():
    with closing(connect("assistant")) as db:
        db.executescript("""
        CREATE TABLE IF NOT EXISTS sessions(
            id TEXT PRIMARY KEY, client_id TEXT NOT NULL, account TEXT NOT NULL,
            intent TEXT, version TEXT, explanation TEXT);
        CREATE TABLE IF NOT EXISTS drafts(
            version TEXT PRIMARY KEY, session_id TEXT NOT NULL, client_id TEXT NOT NULL,
            account TEXT NOT NULL, snapshot TEXT NOT NULL, expires REAL NOT NULL,
            state TEXT NOT NULL, document_id TEXT, result TEXT);
        CREATE TABLE IF NOT EXISTS events(seq INTEGER PRIMARY KEY,
            time TEXT DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
            run_id TEXT NOT NULL, request_id TEXT, event TEXT NOT NULL, route TEXT,
            http_code INTEGER, outcome TEXT, document_id TEXT, bank_status_id INTEGER);
        CREATE TABLE IF NOT EXISTS planned_payment_claims(
            plan_key TEXT PRIMARY KEY, version TEXT UNIQUE NOT NULL REFERENCES drafts(version));
        CREATE TABLE IF NOT EXISTS control(id INTEGER PRIMARY KEY CHECK(id=1), writes_paused INTEGER NOT NULL);
        INSERT OR IGNORE INTO control VALUES(1,0);
        """)
        if "bank_status_id" not in {row["name"] for row in db.execute("PRAGMA table_info(events)")}:
            db.execute("ALTER TABLE events ADD COLUMN bank_status_id INTEGER")
        session_columns = {row["name"] for row in db.execute("PRAGMA table_info(sessions)")}
        for column in ("query", "last_document_id", "forecast_result", "forecast_attempt",
                       "audit_chain", "last_explanation", "successful_forecast_explanation", "scenario_state"):
            if column not in session_columns:
                db.execute(f"ALTER TABLE sessions ADD COLUMN {column} TEXT")
        if "expires" not in session_columns:
            db.execute("ALTER TABLE sessions ADD COLUMN expires REAL")
            db.execute("UPDATE sessions SET expires=? WHERE expires IS NULL", (time.time() + SESSION_SECONDS,))
        db.execute("CREATE INDEX IF NOT EXISTS sessions_expiry ON sessions(expires)")
        if "audit_chain" not in {row["name"] for row in db.execute("PRAGMA table_info(drafts)")}:
            db.execute("ALTER TABLE drafts ADD COLUMN audit_chain TEXT")
        confirmation.initialize(db)
        migrate(db)
        maintenance(db)


def maintenance(db):
    now = time.time()
    with db:
        db.execute("DELETE FROM payment_challenges WHERE expires<=?", (now - 86400,))
        db.execute("""UPDATE drafts SET state='expired' WHERE state='pending' AND
            (expires<=? OR session_id IN (SELECT id FROM sessions WHERE expires<=?))""", (now, now))
        db.execute("""UPDATE sessions SET intent=NULL,version=NULL,query=NULL,last_document_id=NULL,
            explanation=NULL,forecast_result=NULL,forecast_attempt=NULL,audit_chain=NULL,last_explanation=NULL,
            successful_forecast_explanation=NULL,scenario_state=NULL
            WHERE expires<=? AND (version IS NOT NULL OR intent IS NOT NULL OR last_explanation IS NOT NULL
                                  OR last_document_id IS NOT NULL OR scenario_state IS NOT NULL)""", (now,))
        # Preserve audit and decisions. Retire only unused, superseded preview payloads.
        db.execute("""UPDATE drafts SET snapshot='{}' WHERE state IN ('expired','stale','suspended')
            AND expires<? AND document_id IS NULL AND result IS NULL AND snapshot!='{}'""", (now - 86400,))


def writes_paused(db):
    return bool(db.execute("SELECT writes_paused FROM control WHERE id=1").fetchone()[0])


def set_write_pause(db, paused):
    with db:
        db.execute("UPDATE control SET writes_paused=? WHERE id=1", (int(paused),))
        if paused:
            db.execute("UPDATE drafts SET state='suspended' WHERE state='pending'")
        Audit(db).record("security", state="completed", reason="writes_paused" if paused else "writes_resumed")


def stopped_reply(audit):
    audit.check("preview_version", "blocked", "emergency_stop")
    audit.settle("blocked", "emergency_stop", "Дождитесь снятия блокировки и запросите новое превью.")
    return {"message": WRITE_STOPPED, "state": "blocked"}


@contextmanager
def conversation(request, response):
    cookie = request.cookies.get("bank_demo_session", "")
    with locks[hash(cookie) % len(locks)], closing(connect("assistant")) as db:
        s = db.execute("SELECT * FROM sessions WHERE id=?", (cookie,)).fetchone()
        if s and s["expires"] <= time.time():
            with db:
                audit = Audit(db, s)
                invalidate(db, s, audit, "session_expired")
                audit.record("security", state="blocked", reason="session_expired")
            confirmation.forget_invalid(db, s["id"])
            s = None
        if not s:
            sid = secrets.token_urlsafe(32)
            with db:
                db.execute("INSERT INTO sessions(id,client_id,account,expires) VALUES(?,?,?,?)",
                           (sid, DEMO_CLIENT_ID, DEFAULT_ACCOUNT, time.time() + SESSION_SECONDS))
            response.set_cookie("bank_demo_session", sid, httponly=True, samesite="strict",
                                secure=request.url.scheme == "https", max_age=SESSION_SECONDS)
            s = db.execute("SELECT * FROM sessions WHERE id=?", (sid,)).fetchone()
        try:
            yield db, s
        finally:
            confirmation.forget_invalid(db, s["id"])


def invalidate(db, s, audit=None, reason="new_request"):
    closed = db.execute("UPDATE drafts SET state='stale' WHERE session_id=? AND state='pending'", (s["id"],))
    if closed.rowcount and audit:
        audit.check("preview_invalidated", "blocked", reason, version=s["version"])
    db.execute("""UPDATE sessions SET intent=NULL,version=NULL,explanation=NULL,query=NULL,forecast_result=NULL,
                  forecast_attempt=NULL,audit_chain=NULL,last_explanation=NULL,successful_forecast_explanation=NULL
                  WHERE id=?""", (s["id"],))


def validate_context(db, s, context):
    if context and (context.client_id, context.account) != (s["client_id"], s["account"]):
        with db:
            Audit(db, s).record("security", state="blocked", reason="context_mismatch")
        raise HTTPException(409, "Выбранный профиль или счёт изменился. Обновите страницу.")


def make_snapshot(document, supplier, profile, account_number, source_account=None):
    payer = next((a for a in profile["accounts"] if a["number"] == account_number), None)
    if (not payer or payer["client_id"] != profile["id"] or supplier["client_id"] != profile["id"]
            or document["status_id"] != EXECUTED_STATUS or document["doc_type"] != PAYMENT_TYPE
            or document.get("direction", "out") != "out"
            or document["payer_account"] != (source_account or account_number)
            or document["payer_account"] not in {a["number"] for a in profile["accounts"]}
            or not document["currency"] or document["currency"] != payer["currency"]
            or any(not isinstance(document.get(k), str) or not document[k].strip()
                   for k in DETAIL_FIELDS if k != "amount_minor")
            or (document["counterparty_id"], document["supplier"], document["unp"], document["recipient_account"])
            != (supplier["id"], supplier["name"], supplier["unp"], supplier["recipient_account"])
            or not IDENTIFIER.fullmatch(document["id"])
            or type(document["amount_minor"]) is not int or not 0 < document["amount_minor"] <= MAX_AMOUNT_MINOR
            or document["currency"] not in {"BYN", "USD", "EUR"}
            or len(document["purpose"]) > 500 or len(document["supplier"]) > 200):
        raise ValueError("Реквизиты платежа расходятся с профилем или справочником. Проверьте исходную операцию.")
    details = {field: document[field] for field in DETAIL_FIELDS}
    details["payer_account"] = account_number
    return {"details": details, "source_account": document["payer_account"], "source_id": document["id"],
            "source_date": (document["executed_at"] or document["document_date"])[:10],
            "source": f'Локальный mock API · {document["doc_type"]} · {document["id"]}'}


def make_new_snapshot(supplier, profile, client_id, account_number, amount, currency, purpose):
    payer = next((a for a in profile["accounts"] if a["number"] == account_number), None)
    if (profile["id"] != client_id or supplier["client_id"] != client_id or not payer
            or payer["client_id"] != client_id or payer["currency"] != currency
            or not purpose or not purpose.strip()):
        raise ValueError("Счёт и реквизиты не прошли проверку.")
    details = Details(payer_account=account_number, recipient_account=supplier["recipient_account"],
                      counterparty_id=supplier["id"], supplier=supplier["name"], unp=supplier["unp"],
                      amount_minor=amount, currency=currency, purpose=purpose).model_dump()
    return {"kind": "new", "details": details, "source_id": None, "source_date": None,
            "source_account": None, "source": "Локальный mock API · справочник контрагентов и профиль"}


def save_preview(db, s, bank, snapshot):
    version = uuid4().hex
    audit = bank.audit
    audit.preview_version = version
    explanation = f'Источник — {snapshot["source"]}. Счета сверены с профилем и справочником. Ожидаю подтверждения.'
    with db:
        invalidate(db, s, audit, "replaced")
        if writes_paused(db):
            return stopped_reply(audit)
        active = db.execute("""SELECT snapshot FROM drafts WHERE session_id=? AND client_id=? AND account=?
            AND state IN ('processing','uncertain')""", (s["id"], s["client_id"], s["account"]))
        if any(same_payment(json.loads(row["snapshot"]), snapshot) for row in active):
            audit.settle("blocked", "unconfirmed_write", "Проверьте статус уже начатой операции.")
            return {"message": "Результат предыдущей попытки по этому платежу не подтверждён. Проверьте статус.",
                    "state": "uncertain"}
        db.execute("""INSERT INTO drafts(version,session_id,client_id,account,snapshot,expires,state,audit_chain)
                      VALUES(?,?,?,?,?,?,'pending',?)""",
                   (version, s["id"], s["client_id"], s["account"], json.dumps(snapshot), time.time() + 600,
                    audit.chain_id))
        db.execute("UPDATE sessions SET version=?,explanation=?,last_document_id=? WHERE id=?",
                   (version, explanation, snapshot["source_id"], s["id"]))
        audit.check("preview_created", "awaiting_confirmation", doc=snapshot["source_id"])
    explain_snapshot(audit, snapshot)
    audit.facts["confirmation"] = ("Код привязан к этой версии, чтобы в банк попали проверенные вами реквизиты. "
                                   "Превью действует 10 минут.")
    audit.facts["pending_checks"] = "После подтверждения сервер заново проверит реквизиты, принадлежность счёта и остаток."
    audit.summary = explanation + " Запросов записи в банк не было."
    audit.settle("awaiting_confirmation", "confirmation_required", "Сверьте реквизиты, затем получите код или отмените.")
    message = "Проверьте реквизиты нового платежа." if snapshot.get("kind") == "new" else "Проверьте реквизиты повторного платежа."
    return {"message": message, "preview": {**snapshot, "version": version}}


def same_payment(first, second):
    if first["source_id"] is not None:
        return first["source_id"] == second["source_id"]
    return second["source_id"] is None and first["details"] == second["details"]


def explain_snapshot(audit, snapshot):
    details = snapshot["details"]
    audit.facts.update(source_document=snapshot["source_id"], source=snapshot["source"],
                       supplier=details["supplier"], purpose=details["purpose"], account=details["payer_account"],
                       amount_minor=details["amount_minor"], currency=details["currency"])


def finish(db, bank, draft, state, message, explanation, doc_id=None, *, status=None, reason=None):
    audit = bank.audit
    states = {"complete": "completed", "stopped": "error", "uncertain": "uncertain",
              "cancelled": "cancelled", "expired": "blocked", "blocked": "blocked"}
    outcome = states[state]
    if status == 32:
        outcome, reason = "blocked", "bank_rejected"
    elif status == 31 and state == "complete":
        outcome, reason = "awaiting_signature", "second_signature_required"
    elif status == 17020 and state == "complete":
        outcome = "bank_accepted"
    elif status not in (17020, EXECUTED_STATUS) and state == "complete":
        outcome, reason = "uncertain", "unknown_bank_status"
    next_action = {
        "uncertain": "Проверьте статус документа. Повторное создание может привести к дублю.",
        "stopped": "Проверьте фактический статус документа в «Операциях» перед новым запросом.",
        "expired": "Запросите новое превью и отдельно проверьте реквизиты.",
        "blocked": message,
    }.get(state)
    if outcome == "awaiting_signature":
        next_action = "Проверьте статус в «Операциях». Для документа требуется дополнительная подпись."
    elif reason == "bank_rejected":
        next_action = "Посмотрите статус и причину отказа в «Операциях»."
    audit.settle(outcome, reason, next_action)
    if doc_id:
        audit.facts["document_id"] = doc_id
    if status in BANK_DISPLAY:
        audit.facts.update(bank_status=BANK_DISPLAY[status], bank_status_id=status)
    if state in {"complete", "stopped", "uncertain"}:
        audit.check("bank_result", outcome, reason, doc_id, status)
    if state in {"blocked", "expired", "cancelled", "stopped"}:
        executed = {row["stage"] for row in db.execute("SELECT stage FROM events WHERE turn_id=?", (audit.turn_id,))}
        audit.skipped.extend(DEFAULT_API_STEPS[step] for step in ("create", "fill", "sign") if step not in executed)
    reply = {"message": message, "version": draft["version"], "state": state, "document_id": doc_id,
             "explanation": audit.project(explanation)}
    with db:
        db.execute("UPDATE drafts SET state=?,result=?,document_id=? WHERE version=?",
                   (state, json.dumps(reply), doc_id, draft["version"]))
        db.execute("UPDATE sessions SET explanation=? WHERE id=? AND version=?",
                   (explanation, draft["session_id"], draft["version"]))
    return reply


def describe_confirmation(snapshot):
    details = snapshot["details"]
    units, cents = divmod(details["amount_minor"], 100)
    is_new = snapshot.get("kind") == "new"
    source = "Источник реквизитов" if is_new else "Исходный исполненный платёж"
    operation = "платёж" if is_new else "повтор"
    return (f'{source} — {snapshot["source"]}. '
            f'Вы подтвердили {operation} на {units},{cents:02} {details["currency"]} для {details["supplier"]}, '
            f'со счёта {details["payer_account"]} на счёт {details["recipient_account"]}. '
            f'Назначение — {details["purpose"]}.')


def reconcile(db, bank, draft, snapshot, step, doc_id, lost_response=False):
    # A missing response does not imply a failed bank write. Resolve using reads only.
    status = None
    try:
        doc = (bank.get(f"/documents/{doc_id}") if doc_id else
               bank.get(f'/created/{draft["version"]}-create'))
        if (doc["payer_account"] != draft["account"] or not IDENTIFIER.fullmatch(doc["id"])
                or (doc_id and doc["id"] != doc_id)):
            raise BankError("Контекст банковского документа не совпал.")
        doc = display_document(doc)
        doc_id = doc["id"]
        status = doc["status_id"]
        message = f'Шаг «{step}» прерван. Документ {doc_id}. Mock API сообщает статус «{doc["status"]}».'
        if doc.get("note"):
            message += " " + doc["note"]
        state = "stopped"
        if lost_response and doc["status_id"] in (10, 20):
            state = "uncertain"
            message += " Статус не подтверждён: ответ на запрос записи потерян."
    except (BankError, KeyError, TypeError):
        message = f'Шаг «{step}» прерван. Статус не подтверждён.'
        state = "uncertain"
    confirmed = db.execute("SELECT 1 FROM events WHERE run_id=? AND event='confirm' LIMIT 1",
                           (draft["version"],)).fetchone()
    explanation = describe_confirmation(snapshot) if confirmed else "Проверен результат ранее начатой попытки."
    return finish(db, bank, draft, state, message, explanation + " " + message, doc_id,
                  status=status, reason="unconfirmed_write" if state == "uncertain" else "chain_stopped")


def cancel_closed(draft, audit):
    sent = draft["state"] in {"processing", "uncertain", "complete", "stopped"}
    reason = "cancellation_after_submission" if sent else "no_pending_preview"
    next_action = "Сверьте состояние в «Операциях» или через проверку статуса." if sent else None
    document = draft["document_id"]
    audit.check("cancel", "blocked", reason, doc=document)
    audit.settle("blocked", reason, next_action)
    if sent:
        previous = json.loads(draft["result"]) if draft["result"] else {}
        status = (previous.get("explanation") or {}).get("facts", {}).get("bank_status_id")
        if status == 17020:
            message = "Документ ранее принят в симуляции."
        elif draft["state"] in {"processing", "uncertain"}:
            message = "Платёж уже передан на обработку."
        else:
            message = "Документ уже обработан."
        message += " Текущий запрос отмены не изменил его состояние."
    else:
        message = "Активного превью для отмены нет."
    if document:
        audit.facts["document_id"] = document
        message += f" Документ {document}."
    return {"message": message, "state": "cancel_unavailable", "version": draft["version"],
            "document_id": document}


def decide(db, s, bank, version, confirm, *, authorization=None):
    audit = bank.audit
    draft = db.execute("""SELECT * FROM drafts WHERE version=? AND session_id=? AND client_id=? AND account=?""",
                       (version, s["id"], s["client_id"], s["account"])).fetchone()
    audit.begin("repeat", draft["audit_chain"] if draft else s["audit_chain"])
    if not draft or version != s["version"] or draft["state"] == "stale":
        audit.check("preview_version", "blocked", "stale_preview", version=draft["version"] if draft else None)
        audit.settle("blocked", "stale_preview", "Запросите актуальное превью. Записи по этому запросу не было.")
        return {"message": STALE, "state": "stale"}
    if draft["state"] == "suspended":
        audit.preview_version = version
        return stopped_reply(audit)
    bank.run_id = version
    audit.preview_version = version
    snapshot = json.loads(draft["snapshot"])
    is_new = snapshot.get("kind") == "new"
    if is_new:
        audit.begin("new")
    explain_snapshot(audit, snapshot)
    audit.facts["selection_rule"] = ("Реквизиты сверены со справочником и профилем при подготовке версии." if is_new
                                     else "Реквизиты взяты из исходного документа, сохранённого в показанной версии.")
    if not confirm and draft["state"] != "pending":
        return cancel_closed(draft, audit)
    if draft["state"] in {"processing", "uncertain"}:
        with db:
            audit.check("preview_version")
        audit.facts["status_check_only"] = "В этом запросе проверен результат уже начатой попытки через чтение."
        return reconcile(db, bank, draft, snapshot, "проверка результата", draft["document_id"], True)
    if draft["result"]:
        audit.check("preview_version", "skipped", "decision_already_recorded")
        audit.settle("skipped", "decision_already_recorded")
        return json.loads(draft["result"])
    if draft["expires"] <= time.time():
        audit.check("preview_version", "blocked", "expired_preview")
        return finish(db, bank, draft, "expired", STALE, "Срок подтверждения превью истёк.", reason="expired_preview")
    with db:
        audit.check("preview_version")
    if not confirm:
        with db:
            audit.record("cancel", run_id=version, stage="cancel", state="cancelled", outcome="recorded",
                         doc=snapshot["source_id"])
            return finish(db, bank, draft, "cancelled", "Платёж отменён." if is_new else "Повтор платежа отменён.",
                          f'Источник — {snapshot["source"]}. Вы отменили операцию. Вызовов записи не было.')

    if writes_paused(db):
        return stopped_reply(audit)
    if authorization is None:
        audit.settle("awaiting_confirmation", "challenge_required")
        return {"message": "Для подтверждения нужен одноразовый код. Откройте форму в актуальной версии приложения.",
                "version": version}
    audit.facts["decision_received"] = "Пользователь подтвердил показанную версию. Перед записью требуется сверка."
    details = snapshot["details"]
    try:
        doc = None if is_new else bank.get(f'/documents/{snapshot["source_id"]}')
        suppliers = bank.get("/counterparties", name=details["unp"] if is_new else doc["unp"])
        profile = bank.get()
        if len(suppliers) != 1:
            raise ValueError("Реквизиты изменились.")
        if is_new:
            revised = make_new_snapshot(suppliers[0], profile, s["client_id"], s["account"],
                                        details["amount_minor"], details["currency"], details["purpose"])
        else:
            revised = make_snapshot(doc, suppliers[0], profile, s["account"], snapshot.get("source_account", s["account"]))
        if planned := snapshot.get("planned"):
            original = planned.get("source_amount_minor", details["amount_minor"])
            if revised["details"]["amount_minor"] != original:
                raise ValueError("Сумма исходного платежа изменилась.")
            revised["details"]["amount_minor"] = details["amount_minor"]
            if revised != {key: value for key, value in snapshot.items() if key != "planned"}:
                raise ValueError("Реквизиты планового платежа изменились.")
            if business.recent_candidate_exists(bank, snapshot):
                return finish(db, bank, draft, "blocked", "Похожий платёж уже найден. Проверьте историю.",
                              "Повторная оплата из календаря заблокирована.", reason="possible_duplicate")
            revised["planned"] = planned
        if revised != snapshot:
            audit.check("revalidate", "blocked", "changed_details", doc=snapshot["source_id"])
            reply = save_preview(db, s, bank, revised)
            if "preview" not in reply:
                return reply
            audit.facts.pop("decision_received")
            audit.settle("awaiting_confirmation", "changed_details", "Проверьте изменения и подтвердите новую версию.")
            reply["message"] = "Реквизиты изменились. Проверьте новое превью и подтвердите отдельно."
            audit.summary = reply["message"] + " " + audit.summary
            return reply
    except BankError:
        audit.check("revalidate", "blocked", "api_error")
        message = "Не удалось проверить реквизиты и актуальный остаток. Повторите проверку позже."
        return finish(db, bank, draft, "blocked", message, message, reason="api_error")
    except (ValueError, KeyError, TypeError):
        audit.check("revalidate", "blocked", "changed_details")
        return finish(db, bank, draft, "blocked", "Не удалось подтвердить актуальность реквизитов. Запросите новое превью.",
                      "Сверка с источником или справочником не прошла. Повтор остановлен до создания документа.",
                      reason="changed_details")
    audit.check("revalidate", doc=snapshot["source_id"])

    payer = next(a for a in profile["accounts"] if a["number"] == s["account"])
    balance = payer.get("balance_minor")
    if type(balance) is not int:
        audit.check("balance_check", "blocked", "balance_unavailable")
        message = "Не удалось проверить остаток. Обновите данные счёта и запросите повтор."
        return finish(db, bank, draft, "blocked", message, message, reason="balance_unavailable")
    audit.facts["balance_minor"] = balance
    if balance < details["amount_minor"]:
        shortfall = details["amount_minor"] - balance
        audit.facts["shortfall_minor"] = shortfall
        audit.check("balance_check", "blocked", "insufficient_balance")
        def amount(minor):
            return f"{Decimal(minor).scaleb(-2):.2f}".replace(".", ",") + " " + details["currency"]
        message = (f"Недостаточно средств. Платёж {amount(details['amount_minor'])}, "
                   f"остаток {amount(balance)}, не хватает {amount(shortfall)}. "
                   "Выберите другой счёт на главной или пополните баланс.")
        return finish(db, bank, draft, "blocked", message, message, reason="insufficient_balance")
    audit.check("balance_check")

    with db:
        if not db.in_transaction:
            db.execute("BEGIN IMMEDIATE")
        confirmation.consume(db, draft, s, *authorization)
        claimed = db.execute("""UPDATE drafts SET state='processing'
            WHERE version=? AND state='pending' AND expires>?
            AND EXISTS (SELECT 1 FROM sessions WHERE id=? AND expires>?)
            AND EXISTS (SELECT 1 FROM control WHERE id=1 AND writes_paused=0)""",
                             (version, time.time(), s["id"], time.time())).rowcount
        if not claimed:
            db.rollback()
            if writes_paused(db):
                return stopped_reply(audit)
            audit.check("preview_version", "blocked", "stale_preview")
            audit.settle("blocked", "stale_preview", "Запросите новое превью.")
            return {"message": STALE, "state": "stale"}
        if planned:
            inserted = db.execute("INSERT OR IGNORE INTO planned_payment_claims VALUES(?,?)",
                                  (planned["key"], version)).rowcount
            if not inserted:
                return finish(db, bank, draft, "blocked", "Этот расход уже подтверждён из календаря.",
                              "Для этого события уже была начата банковская операция.", reason="possible_duplicate")
        audit.record("confirm", run_id=version, stage="confirm", state="completed", outcome="recorded",
                     doc=snapshot["source_id"])
    # The confirmation and immutable snapshot are now durable before the first POST.
    confirmation.forget_invalid(db, s["id"])
    doc_id = None
    step = "создание"
    try:
        created = bank.call("POST", "/documents", body={"payer_account": details["payer_account"]},
                            key=version + "-create")
        doc_id = created["id"]
        with db:
            db.execute("UPDATE drafts SET document_id=? WHERE version=?", (doc_id, version))
        if created["status_id"] != 10 or created["payer_account"] != details["payer_account"]:
            raise ValueError("unexpected draft")
        route = f"/documents/{doc_id}"
        step = "заполнение"
        bank.call("PATCH", route, body=details)
        step = "сверка"
        canonical = bank.get(route)
        matches = (canonical["id"] == doc_id and canonical["status_id"] == 20
                   and canonical["doc_type"] == PAYMENT_TYPE and all(canonical[k] == v for k, v in details.items()))
        with db:
            audit.check("verify_document", "completed" if matches else "blocked",
                        None if matches else "document_mismatch", doc=doc_id)
        if not matches:
            raise ValueError("document mismatch")
        step = "имитация подписания"
        signed = bank.call("POST", route + "/sign", key=version + "-sign")
        if signed["id"] != doc_id or any(signed[k] != v for k, v in details.items()):
            raise ValueError("document mismatch")
        signed = display_document(signed)
        message = f'Документ {doc_id}. Статус mock API — «{signed["status"]}» ({signed["status_id"]}).'
        if signed.get("note"):
            message += " " + signed["note"]
    except (BankError, ValueError, KeyError, TypeError) as error:
        return reconcile(db, bank, draft, snapshot, step, doc_id,
                         isinstance(error, BankError) and error.lost_response)
    return finish(db, bank, draft, "complete", message, describe_confirmation(snapshot) + " " + message, doc_id,
                  status=signed["status_id"])
