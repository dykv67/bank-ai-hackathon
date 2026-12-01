import json
import secrets
import time
from contextlib import closing, contextmanager
from decimal import Decimal
from threading import Lock
from uuid import uuid4

from fastapi import HTTPException

from bank_client import BankError, display_document
from mock_api import DEFAULT_ACCOUNT, DEMO_CLIENT_ID, EXECUTED_STATUS, PAYMENT_TYPE
from storage import connect

# One Uvicorn worker. Serialize turns within a session, including calls to the bank.
locks = [Lock() for _ in range(64)]
DETAIL_FIELDS = ("payer_account", "recipient_account", "counterparty_id", "supplier", "unp",
                 "purpose", "amount_minor", "currency")
STALE = "Это превью больше не действует. Запросите повтор платежа ещё раз."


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
        """)
        if "bank_status_id" not in {row["name"] for row in db.execute("PRAGMA table_info(events)")}:
            db.execute("ALTER TABLE events ADD COLUMN bank_status_id INTEGER")
        session_columns = {row["name"] for row in db.execute("PRAGMA table_info(sessions)")}
        for column in ("query", "last_document_id", "forecast_result", "forecast_attempt"):
            if column not in session_columns:
                db.execute(f"ALTER TABLE sessions ADD COLUMN {column} TEXT")


@contextmanager
def conversation(request, response):
    cookie = request.cookies.get("bank_demo_session", "")
    with locks[hash(cookie) % len(locks)], closing(connect("assistant")) as db:
        s = db.execute("SELECT * FROM sessions WHERE id=?", (cookie,)).fetchone()
        if not s:
            sid = secrets.token_urlsafe(32)
            with db:
                db.execute("INSERT INTO sessions(id,client_id,account) VALUES(?,?,?)",
                           (sid, DEMO_CLIENT_ID, DEFAULT_ACCOUNT))
            response.set_cookie("bank_demo_session", sid, httponly=True, samesite="strict")
            s = db.execute("SELECT * FROM sessions WHERE id=?", (sid,)).fetchone()
        yield db, s


def invalidate(db, s):
    db.execute("UPDATE drafts SET state='stale' WHERE session_id=? AND state='pending'", (s["id"],))
    db.execute("""UPDATE sessions SET intent=NULL,version=NULL,explanation=NULL,query=NULL,forecast_result=NULL,
                  forecast_attempt=NULL
                  WHERE id=?""", (s["id"],))


def validate_context(s, context):
    if context and (context.client_id, context.account) != (s["client_id"], s["account"]):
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
            or type(document["amount_minor"]) is not int or document["amount_minor"] <= 0):
        raise ValueError("Реквизиты платежа расходятся с профилем или справочником. Проверьте исходную операцию.")
    details = {field: document[field] for field in DETAIL_FIELDS}
    details["payer_account"] = account_number
    return {"details": details, "source_account": document["payer_account"], "source_id": document["id"],
            "source_date": (document["executed_at"] or document["document_date"])[:10],
            "source": f'Локальный mock API · {document["doc_type"]} · {document["id"]}'}


def save_preview(db, s, bank, snapshot):
    version = bank.run_id
    explanation = f'Источник — {snapshot["source"]}. Счета сверены с профилем и справочником. Ожидаю подтверждения.'
    with db:
        invalidate(db, s)
        db.execute("""INSERT INTO drafts(version,session_id,client_id,account,snapshot,expires,state)
                      VALUES(?,?,?,?,?,?,'pending')""",
                   (version, s["id"], s["client_id"], s["account"], json.dumps(snapshot), time.time() + 600))
        db.execute("UPDATE sessions SET version=?,explanation=?,last_document_id=? WHERE id=?",
                   (version, explanation, snapshot["source_id"], s["id"]))
    return {"message": "Проверьте реквизиты повторного платежа.", "preview": {**snapshot, "version": version}}


def decision_event(db, version, action, source):
    db.execute("""INSERT INTO events(run_id,request_id,event,outcome,document_id)
                VALUES(?,?,?,?,?)""", (version, uuid4().hex, action, "recorded", source))


def finish(db, draft, state, message, explanation, doc_id=None):
    reply = {"message": message, "version": draft["version"], "state": state, "document_id": doc_id}
    with db:
        db.execute("UPDATE drafts SET state=?,result=?,document_id=? WHERE version=?",
                   (state, json.dumps(reply), doc_id, draft["version"]))
        db.execute("UPDATE sessions SET explanation=? WHERE id=? AND version=?",
                   (explanation, draft["session_id"], draft["version"]))
    return reply


def describe_confirmation(snapshot):
    details = snapshot["details"]
    units, cents = divmod(details["amount_minor"], 100)
    return (f'Исходный исполненный платёж — {snapshot["source"]}. '
            f'Вы подтвердили повтор на {units},{cents:02} {details["currency"]} для {details["supplier"]}, '
            f'со счёта {details["payer_account"]} на счёт {details["recipient_account"]}. '
            f'Назначение — {details["purpose"]}.')


def reconcile(db, bank, draft, snapshot, step, doc_id, lost_response=False):
    # A missing response does not imply a failed bank write. Resolve using reads only.
    try:
        doc = (bank.get(f"/documents/{doc_id}") if doc_id else
               bank.get(f'/created/{draft["version"]}-create'))
        doc = display_document(doc)
        doc_id = doc["id"]
        message = f'Шаг «{step}» прерван. Документ {doc_id}. Mock API сообщает статус «{doc["status"]}».'
        if doc.get("note"):
            message += " " + doc["note"]
        state = "stopped"
        if lost_response and doc["status_id"] in (10, 20):
            state = "uncertain"
            message += " Статус не подтверждён: ответ на запрос записи потерян."
    except BankError:
        message = f'Шаг «{step}» прерван. Статус не подтверждён.'
        state = "uncertain"
    return finish(db, draft, state, message, describe_confirmation(snapshot) + " " + message, doc_id)


def decide(db, s, bank, version, confirm):
    draft = db.execute("""SELECT * FROM drafts WHERE version=? AND session_id=? AND client_id=? AND account=?""",
                       (version, s["id"], s["client_id"], s["account"])).fetchone()
    if not draft or version != s["version"] or draft["state"] == "stale":
        return {"message": STALE, "state": "stale"}
    bank.run_id = version
    snapshot = json.loads(draft["snapshot"])
    if draft["state"] in {"processing", "uncertain"}:
        return reconcile(db, bank, draft, snapshot, "проверка результата", draft["document_id"], True)
    if draft["result"]:
        return json.loads(draft["result"])
    if draft["expires"] <= time.time():
        return finish(db, draft, "expired", STALE, "Срок подтверждения превью истёк.")
    if not confirm:
        with db:
            decision_event(db, version, "cancel", snapshot["source_id"])
            return finish(db, draft, "cancelled", "Повтор платежа отменён.",
                          f'Источник — {snapshot["source"]}. Вы отменили повтор. Вызовов записи не было.')

    details = snapshot["details"]
    try:
        doc = bank.get(f'/documents/{snapshot["source_id"]}')
        suppliers = bank.get("/counterparties", name=doc["unp"])
        profile = bank.get()
        if len(suppliers) != 1:
            raise ValueError("Реквизиты изменились.")
        revised = make_snapshot(doc, suppliers[0], profile, s["account"], snapshot.get("source_account", s["account"]))
        if revised != snapshot:
            bank.run_id = uuid4().hex
            reply = save_preview(db, s, bank, revised)
            reply["message"] = "Реквизиты изменились. Проверьте новое превью и подтвердите отдельно."
            return reply
    except BankError:
        message = "Не удалось проверить реквизиты и актуальный остаток. Повторите проверку позже."
        return finish(db, draft, "blocked", message, message)
    except (ValueError, KeyError, TypeError):
        return finish(db, draft, "blocked", "Не удалось подтвердить актуальность реквизитов. Запросите новое превью.",
                      "Сверка с источником или справочником не прошла. Повтор остановлен до создания документа.")

    payer = next(a for a in profile["accounts"] if a["number"] == s["account"])
    balance = payer.get("balance_minor")
    if type(balance) is not int:
        message = "Не удалось проверить остаток. Обновите данные счёта и запросите повтор."
        return finish(db, draft, "blocked", message, message)
    if balance < details["amount_minor"]:
        def amount(minor):
            return f"{Decimal(minor).scaleb(-2):.2f}".replace(".", ",") + " " + details["currency"]
        message = (f"Недостаточно средств. Платёж {amount(details['amount_minor'])}, "
                   f"остаток {amount(balance)}. Выберите другой счёт на главной или пополните баланс.")
        return finish(db, draft, "blocked", message, message)

    with db:
        claimed = db.execute("""UPDATE drafts SET state='processing'
            WHERE version=? AND state='pending' AND expires>?""", (version, time.time())).rowcount
        if not claimed:
            return {"message": STALE, "state": "stale"}
        decision_event(db, version, "confirm", snapshot["source_id"])
    # The confirmation and immutable snapshot are now durable before the first POST.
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
        if (canonical["id"] != doc_id or canonical["status_id"] != 20 or canonical["doc_type"] != PAYMENT_TYPE
                or any(canonical[k] != v for k, v in details.items())):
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
    return finish(db, draft, "complete", message, describe_confirmation(snapshot) + " " + message, doc_id)
