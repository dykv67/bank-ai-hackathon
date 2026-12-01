import re
import sqlite3
from contextlib import asynccontextmanager, closing
from pathlib import Path
from typing import Annotated

from fastapi import FastAPI, HTTPException, Query, Request

DEMO_CLIENT_ID = "demo"
PAYMENT_TYPE = "PAYDOCBY"
EXECUTED_STATUS = 17041

FIXTURES = Path(__file__).with_name("mock_data.sql")


@asynccontextmanager
async def lifespan(app: FastAPI):
    with closing(sqlite3.connect(":memory:")) as db:
        db.row_factory = sqlite3.Row
        db.executescript(FIXTURES.read_text(encoding="utf-8"))
        app.state.db = db
        yield


app = FastAPI(title="Локальный mock API", lifespan=lifespan)


def demo_db(client_id: str, request: Request) -> sqlite3.Connection:
    if client_id != DEMO_CLIENT_ID:
        raise HTTPException(404, "Демо-клиент не найден")
    return request.app.state.db


def normalize_name(name: str) -> str:
    words = re.findall(r"[^\W_]+", name.casefold().replace("ё", "е"))
    if len(words) > 1 and words[0] in {"ооо", "оао", "зао", "чуп", "уп", "ип"}:
        words = words[1:]
    return " ".join(words)


@app.get("/api/v1/clients/{client_id}/counterparties")
async def counterparties(
    client_id: str, request: Request, name: Annotated[str, Query(min_length=1, max_length=200)]
):
    db = demo_db(client_id, request)
    suppliers = db.execute("SELECT id, name, unp FROM counterparties ORDER BY name, unp").fetchall()
    query = normalize_name(name)
    if not query:
        return []
    exact = [row for row in suppliers if query in (normalize_name(row["name"]), row["unp"])]
    if exact:
        return [dict(row) for row in exact]
    return [dict(row) for row in suppliers if query in normalize_name(row["name"])]


@app.get("/api/v1/clients/{client_id}/documents")
async def documents(
    client_id: str,
    request: Request,
    counterpartyId: Annotated[str, Query(min_length=1)],
    docType: str = PAYMENT_TYPE,
    statusId: int = EXECUTED_STATUS,
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
    offset: Annotated[int, Query(ge=0)] = 0,
):
    db = demo_db(client_id, request)
    rows = db.execute(
        """
        SELECT id, doc_type, status_id, document_date, executed_at,
               amount_minor, currency, purpose
        FROM documents
        WHERE counterparty_id = ? AND doc_type = ? AND status_id = ?
        ORDER BY COALESCE(executed_at, document_date) DESC, id DESC
        LIMIT ? OFFSET ?
        """,
        (counterpartyId, docType, statusId, limit, offset),
    )
    return [dict(row) for row in rows]
