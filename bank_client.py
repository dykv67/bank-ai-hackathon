import json
import os
from time import monotonic
from http.client import HTTPException as TransportError
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener
from uuid import uuid4

from audit import Audit
from mock_api import STATUS
from security import IDENTIFIER, MAX_READ, WRITES, allowed_route, bank_origin, service_credentials

MOCK_API_URL = os.environ.get("MOCK_API_URL", "http://127.0.0.1:8011").rstrip("/")


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


urlopen = build_opener(ProxyHandler({}), NoRedirect()).open


def display_document(doc):
    doc = dict(doc)
    doc["status"] = STATUS.get(doc["status_id"], "Статус не подтверждён")
    doc.pop("reason", None)
    if doc["status_id"] == 17020:
        doc["status"] = "Принят в симуляции"
        doc["note"] = "Документ принят. Исполнение пока не подтверждено."
    elif doc["status_id"] == 17041:
        doc["note"] = "Документ исполнен. Сумма списана со счёта."
    elif doc["status_id"] == 32:
        doc["note"] = "Отклонено правилом тестового банка."
    return doc


class BankError(Exception):
    def __init__(self, message, lost_response=False, http_code=None):
        super().__init__(message)
        self.lost_response = lost_response
        self.http_code = http_code


class Bank:
    def __init__(self, db, client_id, run_id, audit=None):
        self.db = db
        self.client_id = client_id
        self.run_id = run_id
        self.audit = audit or Audit(db)

    def writer_allowed(self, method, route, body, key):
        approval = self.db.execute("""SELECT snapshot,document_id FROM drafts
            WHERE version=? AND client_id=? AND state='processing'
            AND EXISTS (SELECT 1 FROM events WHERE run_id=drafts.version AND event='confirm')""",
                                   (self.run_id, self.client_id)).fetchone()
        if not approval:
            return False
        details = json.loads(approval["snapshot"])["details"]
        if route == "/documents":
            return (method == "POST" and body == {"payer_account": details["payer_account"]}
                    and key == self.run_id + "-create")
        if not approval["document_id"]:
            return False
        expected = "/documents/" + approval["document_id"]
        if (method, route, body, key) == ("PATCH", expected, details, None):
            proof = "create"
        elif (method, route, body, key) == ("POST", expected + "/sign", None, self.run_id + "-sign"):
            proof = "verify_document"
        else:
            return False
        return self.db.execute("""SELECT 1 FROM events WHERE turn_id=? AND stage=? AND
            document_id=? AND state='completed' LIMIT 1""",
                               (self.audit.turn_id, proof, approval["document_id"])).fetchone() is not None

    def call(self, method, route="", *, params=None, body=None, key=None, catalogue=False):
        if not (IDENTIFIER.fullmatch(self.client_id) and (not catalogue or (method, route) == ("GET", ""))
                and allowed_route(method, route)):
            with self.db:
                self.audit.record("security", state="blocked", reason="bank_tool_not_allowed")
            raise BankError("Банковский инструмент недоступен.")
        if method in WRITES and (params or not self.writer_allowed(method, route, body, key)):
            with self.db:
                self.audit.record("security", state="blocked", reason="write_without_approval")
            raise BankError("Отсутствует серверное разрешение на запись.")
        path = "/api/v1/clients" if catalogue else f"/api/v1/clients/{self.client_id}{route}"
        url = bank_origin(MOCK_API_URL) + path
        if params:
            url += "?" + urlencode(params)
        request_id = uuid4().hex
        reader, writer = service_credentials()
        headers = {"Authorization": f"Bearer {writer if method in WRITES else reader}", "X-Request-ID": request_id}
        if key:
            headers["X-Idempotency-Key"] = key
        data = None
        if body is not None:
            data = json.dumps(body).encode()
            headers["Content-Type"] = "application/json"

        code = None
        outcome = "error"
        document_id = None
        bank_status_id = None
        state = "error"
        reason = "invalid_response"
        started = monotonic()
        try:
            with urlopen(Request(url, data=data, headers=headers, method=method), timeout=4) as response:
                code = response.status
                raw = response.read(MAX_READ + 1)
                if len(raw) > MAX_READ:
                    raise ValueError("bank response limit")
                result = json.loads(raw)
                outcome = "ok"
                if isinstance(result, dict) and "status_id" in result:
                    bank_status_id = result["status_id"] if type(result["status_id"]) is int else None
                    outcome = STATUS.get(bank_status_id, "unknown_status")
                    document_id = result.get("id")
                state, reason = "completed", None
                return result
        except (URLError, OSError, TransportError, ValueError) as error:
            if isinstance(error, HTTPError):
                code = error.code
                reason = "http_error"
                error.close()
            elif code is None:
                reason = "no_response"
                if method in {"POST", "PATCH"}:
                    state = "uncertain"
            raise BankError(f"HTTP {code}" if code else "нет ответа",
                            lost_response=code is None, http_code=code) from error
        finally:
            # Keep route templates, never query strings, account numbers or payloads.
            template = route
            stage = "clients" if catalogue else route.lstrip("/") or "profile"
            if route.startswith("/documents/"):
                template = "/documents/{id}" + ("/sign" if route.endswith("/sign") else "")
                stage = "sign" if route.endswith("/sign") else "fill" if method == "PATCH" else "document"
            if route.startswith("/created/"):
                template = "/created/{key}"
                stage = "created"
            if route == "/documents" and method == "POST":
                stage = "create"
            with self.db:
                self.audit.record(method, run_id=self.run_id, request_id=request_id,
                                  route="/clients" if catalogue else "/clients/{id}" + template,
                                  stage=stage, http_code=code, state=state, reason=reason,
                                  outcome=outcome, doc=document_id, status=bank_status_id,
                                  duration_ms=round((monotonic() - started) * 1000))

    def get(self, route="", **params):
        return self.call("GET", route, params=params)
