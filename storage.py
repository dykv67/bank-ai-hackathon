import os
import sqlite3
from pathlib import Path


def connect(name: str) -> sqlite3.Connection:
    folder = Path(os.environ.get("BANK_DEMO_DIR", Path(__file__).parent / "local-data"))
    folder.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(folder / f"{name}.sqlite", timeout=10)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA foreign_keys=ON")
    return db
