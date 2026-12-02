"""Start real HTTP services on ephemeral loopback ports on Windows and Linux."""
import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from urllib.error import URLError
from urllib.request import Request, urlopen


ROOT = Path(__file__).resolve().parents[1]
SERVER = """
import importlib
import socket
import sys
import traceback
from pathlib import Path
from threading import Thread

import uvicorn

module = sys.argv[1]
try:
    application = importlib.import_module(module).app
except Exception as error:
    print(f"{module} import {type(error).__name__}", file=sys.stderr, flush=True)
    sys.exit(1)

async def diagnosed(scope, receive, send):
    try:
        await application(scope, receive, send)
    except Exception as error:
        # Never output exception messages, request metadata, source lines or locals.
        frames = traceback.extract_tb(error.__traceback__)
        location = " > ".join(f"{Path(frame.filename).name}:{frame.lineno}:{frame.name}"
                              for frame in frames[-12:])
        code = getattr(error, "sqlite_errorcode", None) or getattr(error, "winerror", None)
        print(f"{module} {scope['type']} {type(error).__name__} code={code} {location}",
              file=sys.stderr, flush=True)
        raise

with socket.socket() as sock:
    sock.bind(("127.0.0.1", 0))
    Path(sys.argv[2]).write_text(str(sock.getsockname()[1]), encoding="ascii")
    config = uvicorn.Config(diagnosed, access_log=False, proxy_headers=False, log_level="critical")
    server = uvicorn.Server(config)

    def request_shutdown():
        sys.stdin.buffer.read(1)
        server.should_exit = True

    Thread(target=request_shutdown, daemon=True).start()
    server.run(sockets=[sock])
"""


def start_service(module, folder, env, cleanup):
    port_file = folder / (module + ".port")
    diagnostics = env.get("BANK_TEST_DIAGNOSTICS")
    if diagnostics:
        log_dir = Path(diagnostics)
        log_dir.mkdir(parents=True, exist_ok=True)
        # Named independently so parallel test invocations cannot truncate diagnostics.
        with tempfile.NamedTemporaryFile(prefix=module + "-", suffix=".log",
                                         dir=log_dir, delete=False) as log:
            process = subprocess.Popen([sys.executable, "-B", "-c", SERVER, module, str(port_file)],
                                       env=env, cwd=ROOT, stdin=subprocess.PIPE,
                                       stdout=subprocess.DEVNULL, stderr=log)
    else:
        process = subprocess.Popen([sys.executable, "-B", "-c", SERVER, module, str(port_file)],
                                   env=env, cwd=ROOT, stdin=subprocess.PIPE,
                                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    def stop():
        # EOF requests graceful shutdown and closes the mock's SQLite connection.
        process.stdin.close()
        try:
            process.wait(timeout=10)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=10)

    cleanup(stop)
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline:
        if process.poll() is not None:
            raise RuntimeError(f"{module} exited with {process.returncode}")
        try:
            port = int(port_file.read_text(encoding="ascii"))
            url = f"http://127.0.0.1:{port}"
            with urlopen(url + "/healthz", timeout=.5):
                return url
        except (FileNotFoundError, ValueError, URLError, TimeoutError):
            time.sleep(.05)
    raise RuntimeError(f"{module} failed to start")


class DemoServices:
    @classmethod
    def setUpClass(cls):
        temp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cleanup_temporary, temp)
        cls.folder = Path(temp.name)
        env = dict(os.environ, BANK_DEMO_DIR=temp.name,
                   MOCK_SIGN_RESULT=getattr(cls, "sign_result", "accepted"))
        env["MOCK_API_URL"] = start_service("mock_api", cls.folder, env, cls.addClassCleanup)
        cls.service_env = env
        cls.url = start_service("app", cls.folder, env, cls.addClassCleanup)


def cleanup_temporary(folder):
    for attempt in range(5):
        try:
            folder.cleanup()
            return
        except PermissionError as error:
            if getattr(error, "winerror", None) != 32 or attempt == 4:
                raise
            time.sleep(.1 * (attempt + 1))

def payment_authorization(url, browser, version):
    with browser.open(url + "/api/workspace", timeout=10) as response:
        context = json.load(response)["context"]
    request = Request(url + "/api/payment-confirmation/request",
                      json.dumps({"context": context, "version": version}).encode(),
                      {"Content-Type": "application/json"})
    with browser.open(request, timeout=10) as response:
        challenge = json.load(response)["challenge"]
    with browser.open(url + "/api/notifications", timeout=10) as response:
        code = json.load(response)["notification"]["code"]
    return {"context": context, "version": version, "challenge": challenge, "code": code}


def verify_authorization(url, browser, authorization):
    request = Request(url + "/api/payment-confirmation/verify", json.dumps(authorization).encode(),
                      {"Content-Type": "application/json"})
    with browser.open(request, timeout=10) as response:
        return json.load(response)["result"]


def authorize_payment(url, browser, version):
    return verify_authorization(url, browser, payment_authorization(url, browser, version))
