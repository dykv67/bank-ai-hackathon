"""Local service credentials, transport policy and bounded HTTP ingress."""
import ipaddress
import os
import re
import secrets
from asyncio import wait_for
from contextlib import closing
from functools import lru_cache
from time import monotonic
from urllib.parse import urlsplit

from fastapi.responses import JSONResponse
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import Headers

from storage import connect, data_directory

MAX_BODY = 8192
MAX_VOICE_BODY = 1024 * 1024
VOICE_PATH = "/api/voice"
MAX_READ = 1024 * 1024
MAX_AMOUNT_MINOR = 99_999_999_999_999
SESSION_SECONDS = 8 * 60 * 60
REQUEST_ID = re.compile(r"[a-f0-9]{32}")
IDENTIFIER = re.compile(r"[a-zA-Z0-9_-]{1,80}")
WRITES = frozenset({"POST", "PATCH"})
READ_ROUTES = frozenset({"", "/counterparties", "/documents", "/operations", "/account-balance", "/account-history"})
DOC_ROUTE = re.compile(r"/documents/[a-zA-Z0-9_-]{1,80}(/sign)?")
CREATE_LOOKUP = re.compile(r"/created/[a-f0-9]{32}-create")


def allowed_route(method, route):
    if method == "GET" and (route in READ_ROUTES or CREATE_LOOKUP.fullmatch(route)):
        return True
    if method == "POST" and route == "/documents":
        return True
    match = DOC_ROUTE.fullmatch(route)
    if not match:
        return False
    return method == "POST" if match[1] else method in {"GET", "PATCH"}


@lru_cache(maxsize=8)
def local_credentials(directory):
    with closing(connect("bank-service", directory)) as db, db:
        db.execute("""CREATE TABLE IF NOT EXISTS credentials(
            id INTEGER PRIMARY KEY CHECK(id=1),reader TEXT NOT NULL,writer TEXT NOT NULL)""")
        db.execute("INSERT OR IGNORE INTO credentials VALUES(1,?,?)",
                   (secrets.token_urlsafe(48), secrets.token_urlsafe(48)))
        return tuple(db.execute("SELECT reader,writer FROM credentials WHERE id=1").fetchone())


def service_credentials():
    return local_credentials(data_directory().resolve())


def loopback(host):
    return host in {"127.0.0.1", "::1"}


def bank_origin(value):
    invalid = "MOCK_API_URL должен быть HTTP или HTTPS адресом на 127.0.0.1 или [::1] с явным портом."
    try:
        url = urlsplit(value)
        if (url.scheme not in {"http", "https"} or not loopback(url.hostname) or not url.port
                or url.username is not None or url.password is not None
                or url.path not in ("", "/") or url.query or url.fragment):
            raise ValueError()
    except ValueError:
        raise ValueError(invalid) from None
    host = "[::1]" if url.hostname == "::1" else "127.0.0.1"
    return f"{url.scheme}://{host}:{url.port}"


def local_host(host):
    try:
        target = urlsplit("//" + host)
        if target.username or target.password or target.path or target.query or target.fragment:
            return False
        # Reject malformed ports before treating the rest as an authority.
        _ = target.port
        if target.hostname == "localhost":
            return True
        return local_address(target.hostname or "")
    except ValueError:
        return False


LOCAL_IPV4 = tuple(ipaddress.ip_network(block) for block in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16"))
LOCAL_IPV6 = ipaddress.ip_network("fc00::/7")
SECURITY_HEADERS = (
    (b"x-content-type-options", b"nosniff"),
    (b"referrer-policy", b"no-referrer"),
    (b"x-frame-options", b"DENY"),
    (b"permissions-policy", b"camera=(), microphone=(self), geolocation=()"),
    (b"content-security-policy", b"default-src 'self'; connect-src 'self'; object-src 'none'; "
     b"base-uri 'none'; frame-ancestors 'none'; form-action 'self'"),
)


def local_address(value):
    try:
        address = ipaddress.ip_address(value)
    except ValueError:
        return False
    if address.version == 4:
        return address.is_loopback or any(address in network for network in LOCAL_IPV4)
    if address.ipv4_mapped:
        return local_address(str(address.ipv4_mapped))
    return address.is_loopback or address in LOCAL_IPV6


class HTTPGuard:
    def __init__(self, app, *, audit_denial, bank=False):
        self.app, self.audit_denial, self.bank = app, audit_denial, bank
        self.limit = int(os.environ.get("BANK_API_RATE" if bank else "BANK_REQUEST_RATE", "600" if bank else "240"))
        if self.limit < 1:
            raise ValueError("Лимит HTTP-запросов должен быть положительным.")
        self.minute = None
        self.counts = {}

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        headers = Headers(scope=scope)
        path, method = scope["path"], scope["method"]
        peer = (scope.get("client") or ("", 0))[0]
        api = path.startswith("/api/")

        async def secured_send(message):
            if message["type"] == "http.response.start":
                message["headers"] = [*message.get("headers", ()), *SECURITY_HEADERS]
                if api or self.bank:
                    message["headers"].append((b"cache-control", b"no-store"))
            await send(message)

        async def reject(status, reason, message):
            await run_in_threadpool(self.audit_denial, reason, status)
            response = JSONResponse({"detail": message}, status_code=status)
            await response(scope, receive, secured_send)

        host = headers.get("host", "")
        if not local_host(host) or not (loopback(peer) if self.bank else local_address(peer)):
            return await reject(403, "host_or_peer", "Доступ разрешён из доверенного локального контура.")
        if api:
            origin = headers.get("origin")
            if headers.get("sec-fetch-site") == "cross-site" or (origin and origin != scope["scheme"] + "://" + host):
                return await reject(403, "cross_origin", "Запрос отклонён политикой источника.")
            minute = int(monotonic() // 60)
            if minute != self.minute:
                self.minute, self.counts = minute, {}
            bucket = peer if len(self.counts) < 256 or peer in self.counts else ""
            count = self.counts.get(bucket, 0)
            if count >= self.limit:
                # Coalesce repeated denials for the same client and window.
                if count == self.limit:
                    self.counts[bucket] = count + 1
                    await run_in_threadpool(self.audit_denial, "rate_limit", 429)
                return await JSONResponse({"detail": "Слишком много запросов. Повторите позже."},
                                          status_code=429, headers={"Retry-After": "60"})(scope, receive, secured_send)
            self.counts[bucket] = count + 1
        if api and method in WRITES:
            voice = path == VOICE_PATH
            limit = MAX_VOICE_BODY if voice else MAX_BODY
            raw_length = headers.get("content-length")
            if raw_length is not None and (not raw_length.isascii() or not raw_length.isdecimal() or
                                           len(raw_length) > len(str(limit)) or int(raw_length) > limit):
                return await reject(413, "body_limit", "Запрос превышает допустимый размер.")
            body = bytearray()
            deadline = monotonic() + (10 if voice else 5)
            try:
                while True:
                    message = await wait_for(receive(), max(0, deadline - monotonic()))
                    if message["type"] == "http.disconnect":
                        return
                    body.extend(message.get("body", b""))
                    if len(body) > limit:
                        return await reject(413, "body_limit", "Запрос превышает допустимый размер.")
                    if not message.get("more_body"):
                        break
            except TimeoutError:
                return await reject(408, "body_timeout", "Не удалось получить тело запроса вовремя.")
            media_type = headers.get("content-type", "").split(";", 1)[0].strip().lower()
            expected = "application/octet-stream" if voice else "application/json"
            if body and media_type != expected:
                return await reject(415, "media_type",
                                    "Требуется аудиозапись в формате PCM." if voice else "Ожидается JSON-запрос.")

            delivered = False
            async def read_bounded_body():
                nonlocal delivered
                if delivered:
                    return await receive()
                delivered = True
                return {"type": "http.request", "body": bytes(body), "more_body": False}

            return await self.app(scope, read_bounded_body, secured_send)
        return await self.app(scope, receive, secured_send)
