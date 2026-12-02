import os
import re
import secrets
from contextlib import asynccontextmanager, closing
from datetime import date, datetime, timedelta
from difflib import SequenceMatcher
from pathlib import Path
from uuid import uuid4
from zoneinfo import ZoneInfo

from fastapi import FastAPI, Header, HTTPException, Query, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from storage import connect
from calendar_utils import minsk_today
from security import HTTPGuard, IDENTIFIER, MAX_AMOUNT_MINOR, REQUEST_ID, WRITES, allowed_route, service_credentials

DEMO_CLIENT_ID = "demo"
DEFAULT_ACCOUNT = "DEMO-BYN-1001"
COMPACT_SEARCH_DAY = date(2026, 12, 1)
PAYMENT_TYPE = "PAYDOCBY"
EXECUTED_STATUS = 17041
STATUS = {10: "Черновик", 20: "Заполнен", 31: "Ожидает вторую подпись", 32: "Отклонён",
          17020: "Принят банком", 17041: "Исполнен"}
SIGN_RESULTS = {"accepted": 17020, "executed": 17041, "second_signature": 31, "rejected": 32}
FIXTURE = Path(__file__).with_name("mock_data.sql")


def initialize_bank(db, fixture=FIXTURE):
    if not db.execute("SELECT 1 FROM sqlite_master WHERE name='clients'").fetchone():
        # The fixture encloses schema and seed rows in a single transaction.
        with db:
            db.executescript(fixture.read_text(encoding="utf-8"))
    with db:
        columns = {row[1] for row in db.execute("PRAGMA table_info(documents)")}
        if "direction" not in columns:
            db.execute("ALTER TABLE documents ADD COLUMN direction TEXT NOT NULL DEFAULT 'out' CHECK(direction IN ('in','out'))")
        if "category" not in columns:
            db.execute("ALTER TABLE documents ADD COLUMN category TEXT")
        db.execute("""CREATE INDEX IF NOT EXISTS documents_account_date ON documents
                      (payer_account, COALESCE(executed_at,document_date), id)""")
        db.execute("""CREATE INDEX IF NOT EXISTS documents_executed_history ON documents
                      (payer_account, currency, status_id, executed_at, id)""")
        db.execute("""INSERT OR IGNORE INTO accounts(number,client_id,title,currency,balance_minor)
                      VALUES('DEMO-BYN-1003','demo','Малый остаток','BYN',15000)""")
        db.execute("""CREATE TABLE IF NOT EXISTS security_events(
            id INTEGER PRIMARY KEY,time TEXT DEFAULT CURRENT_TIMESTAMP,
            reason_code TEXT NOT NULL,http_code INTEGER NOT NULL)""")
        db.execute("""CREATE TABLE IF NOT EXISTS demo_control(
            id INTEGER PRIMARY KEY CHECK(id=1),fail_next_search INTEGER NOT NULL)""")
        db.execute("INSERT OR IGNORE INTO demo_control VALUES(1,0)")


@asynccontextmanager
async def lifespan(app):
    app.state.sign_status = SIGN_RESULTS[os.environ.get("MOCK_SIGN_RESULT", "executed")]
    app.state.credentials = service_credentials()
    with closing(connect("bank")) as db:
        initialize_bank(db)
        app.state.db = db
        yield


app = FastAPI(title="Локальный mock API", lifespan=lifespan, openapi_url=None, redirect_slashes=False)


def audit_denial(reason, status):
    with closing(connect("bank")) as db, db:
        db.execute("INSERT INTO security_events(reason_code,http_code) VALUES(?,?)", (reason, status))


@app.exception_handler(RequestValidationError)
async def invalid_request(request, error):
    audit_denial("invalid_parameters", 422)
    return JSONResponse({"detail": "Проверьте параметры запроса."}, status_code=422)


@app.get("/healthz")
async def health():
    return {"ok": True}


@app.middleware("http")
async def record_write(request: Request, call_next):
    path = request.scope["path"]
    if not path.startswith("/api/"):
        return await call_next(request)
    writer = request.method in WRITES
    expected = "Bearer " + request.app.state.credentials[writer]
    supplied = request.headers.get("Authorization", "")
    if not supplied.isascii() or not secrets.compare_digest(supplied, expected):
        audit_denial("invalid_service_credential", 403)
        return JSONResponse({"detail": "Требуется сервисный ключ с подходящими полномочиями."}, status_code=403)
    segments = path.removeprefix("/api/v1/clients").split("/")
    if ((path == "/api/v1/clients" and request.method != "GET") or
            (path != "/api/v1/clients" and (not path.startswith("/api/v1/clients/") or
            len(segments) < 2 or not IDENTIFIER.fullmatch(segments[1]) or
            not allowed_route(request.method, "/" + "/".join(segments[2:]) if len(segments) > 2 else "")))):
        audit_denial("bank_tool_not_allowed", 404)
        return JSONResponse({"detail": "Маршрут недоступен."}, status_code=404)
    if writer:
        request_id = request.headers.get("X-Request-ID", "")
        if not REQUEST_ID.fullmatch(request_id):
            audit_denial("invalid_request_id", 400)
            return JSONResponse({"detail": "Требуется X-Request-ID"}, status_code=400)
        db = request.app.state.db
        with db:
            db.execute("INSERT INTO write_calls(request_id,method,route) VALUES(?,?,?)",
                       (request_id, request.method, path))
    return await call_next(request)


app.add_middleware(HTTPGuard, audit_denial=audit_denial, bank=True)


def one(db, sql, *params):
    row = db.execute(sql, params).fetchone()
    if row is None:
        raise HTTPException(404, "Запись не найдена")
    return dict(row)


def account(db, client_id, number):
    return one(db, "SELECT * FROM accounts WHERE client_id=? AND number=?", client_id, number)


def public_doc(row):
    data = dict(row)
    data.pop("create_key", None)
    data.pop("sign_key", None)
    data["status"] = STATUS.get(data["status_id"], "Статус не подтверждён")
    if data["status_id"] == 32:
        data["reason"] = "Отклонено правилом тестового банка."
    return data


def get_doc(db, client_id, doc_id):
    return one(db, """SELECT d.* FROM documents d JOIN accounts a ON a.number=d.payer_account
                      WHERE d.id=? AND a.client_id=?""", doc_id, client_id)


@app.get("/api/v1/clients")
async def clients(request: Request):
    return [dict(row) for row in request.app.state.db.execute("SELECT * FROM clients ORDER BY id")]


BASE = "/api/v1/clients/{client_id}"


@app.get(BASE)
async def profile(client_id: str, request: Request):
    db = request.app.state.db
    result = one(db, "SELECT * FROM clients WHERE id=?", client_id)
    result["accounts"] = [dict(row) for row in db.execute(
        "SELECT * FROM accounts WHERE client_id=? ORDER BY number", (client_id,))]
    return result


def normalize_name(name):
    words = re.findall(r"[^\W_]+", name.casefold().replace("ё", "е"))
    if len(words) > 1 and words[0] in {"ооо", "оао", "зао", "чуп", "уп", "ип"}:
        words = words[1:]
    return " ".join(words)


def similar_name(first, second):
    a, b = first.split(), second.split()
    if len(a) != len(b):
        return False
    endings = r"(?:ому|ему|ого|его|ыми|ими|ая|ый|ий|ом|ем|ой|ам|ям|а|у|е|ы|и|ю)$"
    for left, right in zip(a, b):
        if left == right:
            continue
        stem = re.sub(endings, "", left)
        if len(stem) >= 4 and stem == re.sub(endings, "", right):
            continue
        if min(len(left), len(right)) < 4 or SequenceMatcher(None, left, right).ratio() < .75:
            return False
    return True


@app.get(BASE + "/counterparties")
async def counterparties(client_id: str, request: Request, name: str = Query(min_length=1, max_length=200)):
    db = request.app.state.db
    one(db, "SELECT id FROM clients WHERE id=?", client_id)
    suppliers = [dict(r) for r in db.execute(
        "SELECT * FROM counterparties WHERE client_id=? ORDER BY name,unp", (client_id,))]
    query = normalize_name(name)
    if not query:
        return []
    exact = [r for r in suppliers if query in (normalize_name(r["name"]), r["unp"])]
    if exact:
        return [{**row, "match": "exact"} for row in exact]
    if query.isdecimal():
        return []
    partial = [r for r in suppliers if query in normalize_name(r["name"])]
    if partial:
        return [{**row, "match": "partial"} for row in partial]
    return [{**row, "match": "fuzzy"} for row in suppliers if similar_name(query, normalize_name(row["name"]))]


@app.get(BASE + "/documents")
async def documents(client_id: str, request: Request, counterpartyId: str, accountNumber: str | None = None,
                    docType: str = PAYMENT_TYPE, statusId: int = EXECUTED_STATUS,
                    limit: int = Query(20, ge=1, le=100), offset: int = Query(0, ge=0, le=10000),
                    amountMinor: int | None = Query(None, gt=0, le=MAX_AMOUNT_MINOR),
                    currency: str | None = None, dateFrom: date | None = None, dateTo: date | None = None,
                    beforeId: str | None = None):
    db = request.app.state.db
    with db:
        fail_once = db.execute("""UPDATE demo_control SET fail_next_search=0
                                WHERE id=1 AND fail_next_search=1""").rowcount
    if fail_once:
        audit_denial("simulated_read_failure", 500)
        raise HTTPException(500, "Ошибка чтения в симуляции.")
    if dateFrom is None and dateTo is None:
        calendar = db.execute("SELECT 1 FROM sqlite_master WHERE name='demo_dataset'").fetchone()
        dateTo = (date.fromisoformat(db.execute("SELECT as_of FROM demo_dataset").fetchone()[0])
                  if calendar else COMPACT_SEARCH_DAY)
        dateFrom = dateTo - timedelta(days=89)
    if dateFrom and dateTo and dateFrom > dateTo:
        raise HTTPException(422, "Некорректный диапазон дат")
    one(db, "SELECT id FROM clients WHERE id=?", client_id)
    sql = """SELECT d.* FROM documents d JOIN accounts a ON a.number=d.payer_account
        WHERE a.client_id=? AND counterparty_id=? AND doc_type=? AND status_id=?
        AND d.direction='out' AND (? IS NULL OR payer_account=?)"""
    params = [client_id, counterpartyId, docType, statusId, accountNumber, accountNumber]
    if beforeId:
        cursor = get_doc(db, client_id, beforeId)
        if (cursor["counterparty_id"] != counterpartyId or cursor["status_id"] != statusId
                or cursor["doc_type"] != docType or cursor["direction"] != "out"
                or (accountNumber and cursor["payer_account"] != accountNumber)):
            raise HTTPException(422, "Операция не соответствует поиску")
        sql += " AND (COALESCE(executed_at,document_date), id) < (?,?)"
        params.extend((cursor["executed_at"] or cursor["document_date"], beforeId))
    for clause, value in (("amount_minor=?", amountMinor), ("d.currency=?", currency),
                          ("substr(COALESCE(executed_at,document_date),1,10)>=?", dateFrom),
                          ("substr(COALESCE(executed_at,document_date),1,10)<=?", dateTo)):
        if value is not None:
            sql += " AND " + clause
            params.append(value.isoformat() if isinstance(value, date) else value)
    rows = db.execute(sql + " ORDER BY COALESCE(executed_at,document_date) DESC, id DESC LIMIT ? OFFSET ?",
                      (*params, limit, offset))
    return [public_doc(row) for row in rows]


@app.get(BASE + "/operations")
async def operations(client_id: str, request: Request, accountNumber: str,
                     limit: int = Query(100, ge=1, le=100), offset: int = Query(0, ge=0, le=10000)):
    db = request.app.state.db
    account(db, client_id, accountNumber)
    return [public_doc(row) for row in db.execute("""SELECT * FROM documents WHERE payer_account=?
        ORDER BY COALESCE(executed_at,document_date) DESC, rowid DESC LIMIT ? OFFSET ?""",
        (accountNumber, limit, offset))]


@app.get(BASE + "/account-balance")
async def account_balance(client_id: str, request: Request, accountNumber: str):
    db = request.app.state.db
    result = account(db, client_id, accountNumber)
    if db.execute("SELECT 1 FROM sqlite_master WHERE name='demo_dataset'").fetchone():
        result["as_of"] = db.execute("SELECT as_of FROM demo_dataset").fetchone()[0]
    else:
        result["as_of"] = minsk_today().isoformat()
    return result


@app.get(BASE + "/account-history")
async def account_history(client_id: str, request: Request, accountNumber: str,
                          dateFrom: date, dateTo: date, limit: int = Query(100, ge=1, le=100),
                          offset: int = Query(0, ge=0, le=10000)):
    db = request.app.state.db
    selected = account(db, client_id, accountNumber)
    if dateFrom > dateTo or dateTo == date.max or (dateTo - dateFrom).days > 366:
        raise HTTPException(422, "Некорректный диапазон дат")
    return [dict(row) for row in db.execute("""
        SELECT id, payer_account, currency, direction, status_id, executed_at, amount_minor,
               counterparty_id, supplier, category
        FROM documents WHERE payer_account=? AND currency=? AND status_id=? AND executed_at>=? AND executed_at<?
        ORDER BY executed_at, id LIMIT ? OFFSET ?""",
        (accountNumber, selected["currency"], EXECUTED_STATUS, dateFrom.isoformat(),
         (dateTo + timedelta(days=1)).isoformat(), limit, offset))]


class Create(BaseModel):
    model_config = ConfigDict(extra="forbid")
    payer_account: str = Field(min_length=1, max_length=80)


class Details(BaseModel):
    model_config = ConfigDict(extra="forbid")
    counterparty_id: str = Field(min_length=1, max_length=80)
    supplier: str = Field(min_length=1, max_length=200)
    unp: str = Field(pattern=r"^[0-9]{9}$")
    recipient_account: str = Field(min_length=1, max_length=80)
    payer_account: str = Field(min_length=1, max_length=80)
    amount_minor: int = Field(strict=True, gt=0, le=MAX_AMOUNT_MINOR)
    currency: str = Field(pattern=r"^(BYN|USD|EUR)$")
    purpose: str = Field(min_length=1, max_length=500)


@app.post(BASE + "/documents", status_code=201)
async def create(client_id: str, body: Create, request: Request, response: Response,
                 x_idempotency_key: str = Header(pattern=r"^[a-f0-9]{32}-create$")):
    db = request.app.state.db
    account(db, client_id, body.payer_account)
    previous = db.execute("SELECT * FROM documents WHERE create_key=?", (x_idempotency_key,)).fetchone()
    if previous:
        if previous["payer_account"] != body.payer_account:
            raise HTTPException(409)
        response.headers["Location"] = f'/api/v1/clients/{client_id}/documents/{previous["id"]}'
        return public_doc(previous)
    doc_id = f"SIM-{uuid4().hex[:16]}"
    with db:
        db.execute("""INSERT INTO documents(id, status_id, document_date, payer_account, create_key)
            VALUES(?,10,?,?,?)""", (doc_id, datetime.now(ZoneInfo("Europe/Minsk")).isoformat(timespec="seconds"),
                                    body.payer_account, x_idempotency_key))
    response.headers["Location"] = f"/api/v1/clients/{client_id}/documents/{doc_id}"
    return public_doc(get_doc(db, client_id, doc_id))


@app.get(BASE + "/created/{key}")
async def by_create_key(client_id: str, key: str, request: Request):
    db = request.app.state.db
    row = one(db, "SELECT id FROM documents WHERE create_key=?", key)
    return public_doc(get_doc(db, client_id, row["id"]))


@app.get(BASE + "/documents/{doc_id}")
async def document(client_id: str, doc_id: str, request: Request):
    return public_doc(get_doc(request.app.state.db, client_id, doc_id))


@app.patch(BASE + "/documents/{doc_id}")
async def fill(client_id: str, doc_id: str, body: Details, request: Request):
    db = request.app.state.db
    doc = get_doc(db, client_id, doc_id)
    payer = account(db, client_id, body.payer_account)
    supplier = one(db, "SELECT * FROM counterparties WHERE id=? AND client_id=?", body.counterparty_id, client_id)
    if (doc["status_id"] != 10 or body.payer_account != doc["payer_account"] or body.currency != payer["currency"]
            or (body.supplier, body.unp, body.recipient_account) !=
            (supplier["name"], supplier["unp"], supplier["recipient_account"])):
        raise HTTPException(409, "Конфликт реквизитов или статуса")
    with db:
        db.execute("""UPDATE documents SET status_id=20, counterparty_id=?, supplier=?, unp=?,
            recipient_account=?, amount_minor=?, currency=?, purpose=? WHERE id=?""",
            (body.counterparty_id, body.supplier, body.unp, body.recipient_account, body.amount_minor,
             body.currency, body.purpose, doc_id))
    return public_doc(get_doc(db, client_id, doc_id))


@app.post(BASE + "/documents/{doc_id}/sign")
async def sign(client_id: str, doc_id: str, request: Request,
               x_idempotency_key: str = Header(pattern=r"^[a-f0-9]{32}-sign$")):
    db = request.app.state.db
    doc = get_doc(db, client_id, doc_id)
    if doc["sign_key"] == x_idempotency_key:
        return public_doc(doc)
    if doc["status_id"] != 20:
        raise HTTPException(409)
    status = request.app.state.sign_status
    if status == EXECUTED_STATUS:
        account = db.execute("SELECT balance_minor FROM accounts WHERE number=? AND currency=?",
                             (doc["payer_account"], doc["currency"])).fetchone()
        if not account or account["balance_minor"] < doc["amount_minor"]:
            raise HTTPException(409, "Недостаточно средств для исполнения в симуляции")
        executed_at = datetime.now(ZoneInfo("Europe/Minsk")).replace(microsecond=0).isoformat()
        with db:
            debited = db.execute("""UPDATE accounts SET balance_minor=balance_minor-?
                WHERE number=? AND currency=? AND balance_minor>=?""",
                                 (doc["amount_minor"], doc["payer_account"], doc["currency"],
                                  doc["amount_minor"])).rowcount
            if debited != 1:
                raise HTTPException(409, "Недостаточно средств для исполнения в симуляции")
            db.execute("""UPDATE documents SET status_id=?, sign_key=?, executed_at=?
                WHERE id=?""", (status, x_idempotency_key, executed_at, doc_id))
    else:
        with db:
            db.execute("UPDATE documents SET status_id=?, sign_key=? WHERE id=?",
                       (status, x_idempotency_key, doc_id))
    return public_doc(get_doc(db, client_id, doc_id))
