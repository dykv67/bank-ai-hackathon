import os
import sqlite3
from pathlib import Path


def data_directory():
    return Path(os.environ.get("BANK_DEMO_DIR", Path(__file__).parent / "local-data"))


def connect(name: str, folder=None) -> sqlite3.Connection:
    folder = folder if folder is not None else data_directory()
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    file = folder / f"{name}.sqlite"
    # Set permissions at creation. Existing files retain their operator-configured ACLs.
    if not file.exists():
        try:
            fd = os.open(file, os.O_CREAT | os.O_EXCL | os.O_RDWR, 0o600)
        except FileExistsError:
            pass  # Another connection created it between the check and open.
        else:
            os.close(fd)
    db = sqlite3.connect(file, timeout=10)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA foreign_keys=ON")
    return db
