"""Start real HTTP services on ephemeral loopback ports on Windows and Linux."""
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from urllib.error import URLError
from urllib.request import urlopen


ROOT = Path(__file__).resolve().parents[1]
SERVER = """
import socket
import sys
from pathlib import Path

import uvicorn

with socket.socket() as sock:
    sock.bind(("127.0.0.1", 0))
    Path(sys.argv[2]).write_text(str(sock.getsockname()[1]), encoding="ascii")
    config = uvicorn.Config(sys.argv[1] + ":app", access_log=False)
    uvicorn.Server(config).run(sockets=[sock])
"""


def start_service(module, folder, env, cleanup):
    port_file = folder / (module + ".port")
    process = subprocess.Popen([sys.executable, "-B", "-c", SERVER, module, str(port_file)],
                               env=env, cwd=ROOT, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    def stop():
        if process.poll() is None:
            process.terminate()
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
            with urlopen(url + "/openapi.json", timeout=.5):
                return url
        except (FileNotFoundError, ValueError, URLError, TimeoutError):
            time.sleep(.05)
    raise RuntimeError(f"{module} failed to start")


class DemoServices:
    @classmethod
    def setUpClass(cls):
        temp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(temp.cleanup)
        cls.folder = Path(temp.name)
        env = dict(os.environ, BANK_DEMO_DIR=temp.name, MOCK_SIGN_RESULT="accepted")
        env["MOCK_API_URL"] = start_service("mock_api", cls.folder, env, cls.addClassCleanup)
        cls.url = start_service("app", cls.folder, env, cls.addClassCleanup)
