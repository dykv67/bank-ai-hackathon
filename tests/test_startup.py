import os
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from mock_api import FIXTURE, initialize_bank
from model.intent import load
from storage import connect


class StartupTest(unittest.TestCase):
    def test_restart_after_failed_fixture_import(self):
        with tempfile.TemporaryDirectory() as folder, patch.dict(os.environ, BANK_DEMO_DIR=folder):
            bad_fixture = Path(folder) / "bad.sql"
            good_sql = FIXTURE.read_text(encoding="utf-8")
            bad_fixture.write_text(good_sql.replace("COMMIT;", "SELECT * FROM missing_table;\nCOMMIT;"),
                                   encoding="utf-8")
            with closing(connect("bank")) as db:
                with self.assertRaises(sqlite3.OperationalError):
                    initialize_bank(db, bad_fixture)
                self.assertEqual(db.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall(), [])

            with closing(connect("bank")) as db:
                initialize_bank(db)
                self.assertEqual(db.execute("SELECT name FROM clients WHERE id='demo'").fetchone()[0],
                                 "ИП Анна Левина")
                with db:
                    db.execute("UPDATE accounts SET balance_minor=500 WHERE number='DEMO-BYN-1001'")
                initialize_bank(db)
                self.assertEqual(db.execute("SELECT balance_minor FROM accounts WHERE number='DEMO-BYN-1001'")
                                 .fetchone()[0], 500)

    def test_old_non_utf8_model_cache_is_retrained(self):
        with tempfile.TemporaryDirectory() as folder:
            cache = Path(folder) / "intent.json"
            cache.write_bytes('{"text":"платёж"}'.encode("cp1251"))
            with patch("model.intent.ARTIFACT", cache):
                self.assertEqual(load().predict("Повтори последний платёж поставщику"), "repeat")
