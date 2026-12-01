import json
import os
from http.client import HTTPException as TransportError
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen
from uuid import uuid4

from mock_api import SERVICE_TOKEN

MOCK_API_URL = os.environ.get("MOCK_API_URL", "http://127.0.0.1:8011").rstrip("/")


def display_document(doc):
    doc = dict(doc)
    if doc["status_id"] == 17020:
        doc["status"] = "Принят в симуляции"
        doc["note"] = "Документ принят. Исполнение пока не подтверждено."
    elif doc.get("reason"):
        doc["note"] = doc["reason"]
    return doc


class BankError(Exception):
    def __init__(self, message, lost_response=False, http_code=None):
        super().__init__(message)
        self.lost_response = lost_response
        self.http_code = http_code


class Bank:
    def __init__(self, db, client_id, run_id):
        self.db = db
        self.client_id = client_id
        self.run_id = run_id

    def call(self, method, route="", *, params=None, body=None, key=None, catalogue=False):
        path = "/api/v1/clients" if catalogue else f"/api/v1/clients/{self.client_id}{route}"
        url = MOCK_API_URL + path
        if params:
            url += "?" + urlencode(params)
        request_id = uuid4().hex
        headers = {"Authorization": f"Bearer {SERVICE_TOKEN}", "X-Request-ID": request_id}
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
        try:
            with urlopen(Request(url, data=data, headers=headers, method=method), timeout=4) as response:
                code = response.status
                result = json.load(response)
                outcome = "ok"
                if isinstance(result, dict) and "status_id" in result:
                    bank_status_id = result["status_id"]
                    outcome = result["status"]
                    document_id = result["id"]
                return result
        except (URLError, OSError, TransportError, ValueError) as error:
            if isinstance(error, HTTPError):
                code = error.code
            raise BankError(f"HTTP {code}" if code else "нет ответа",
                            lost_response=code is None, http_code=code) from error
        finally:
            # Keep route templates, never query strings, account numbers or payloads.
            template = route
            if route.startswith("/documents/"):
                template = "/documents/{id}" + ("/sign" if route.endswith("/sign") else "")
            if route.startswith("/created/"):
                template = "/created/{key}"
            with self.db:
                self.db.execute("""INSERT INTO events
                    (run_id,request_id,event,route,http_code,outcome,document_id,bank_status_id)
                    VALUES(?,?,?,?,?,?,?,?)""", (self.run_id, request_id, method,
                    "/clients" if catalogue else "/clients/{id}" + template,
                    code, outcome, document_id, bank_status_id))

    def get(self, route="", **params):
        return self.call("GET", route, params=params)
