import sqlite3
import tempfile
import unittest
from contextlib import closing
from datetime import date
from pathlib import Path

from generate_demo import generate
from mock_api import initialize_bank

AS_OF = date(2026, 12, 1)


def snapshot(directory):
    with closing(sqlite3.connect(directory / "bank.sqlite")) as db:
        return db.execute("SELECT id,amount_minor,document_date FROM documents ORDER BY id").fetchall()


class DemoDataTest(unittest.TestCase):
    def test_seed_dates_constraints_and_idempotence(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            first, same, other = (root / x for x in ("first", "same", "other"))
            self.assertEqual(generate(first, 314159, AS_OF, 1200),
                             {"clients": 7, "accounts": 17, "counterparties": 52, "documents": 1200})
            generate(same, 314159, AS_OF, 1200)
            generate(other, 271828, AS_OF, 1200)
            original = snapshot(first)
            self.assertEqual(original, snapshot(same))
            self.assertNotEqual(original, snapshot(other))
            with closing(sqlite3.connect(first / "bank.sqlite")) as db, db:
                self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(), [])
                self.assertEqual(db.execute("""SELECT count(*) FROM documents d JOIN accounts a ON d.payer_account=a.number
                    JOIN counterparties c ON c.id=d.counterparty_id WHERE a.client_id<>c.client_id OR a.currency<>d.currency
                    OR d.amount_minor<=0 OR d.document_date<'2025-12-01' OR d.document_date>'2026-12-01'
                    OR d.executed_at<d.document_date OR substr(d.executed_at,1,10)>'2026-12-01'
                    OR (d.status_id<>17041 AND d.executed_at IS NOT NULL)""").fetchone()[0], 0)
                self.assertEqual(db.execute("SELECT count(DISTINCT id) FROM documents").fetchone()[0], 1200)
                self.assertEqual(db.execute("SELECT count(DISTINCT unp),count(DISTINCT recipient_account) FROM counterparties")
                                 .fetchone(), (52, 52))
                self.assertEqual({x[0] for x in db.execute("SELECT DISTINCT currency FROM accounts")}, {"BYN","USD","EUR"})
                self.assertEqual({x[0] for x in db.execute("SELECT DISTINCT direction FROM documents")}, {"out","in"})
                db.execute("UPDATE documents SET amount_minor=77 WHERE id='DEMO-GEN-00001'")
                db.execute("INSERT INTO documents(id,status_id,document_date,payer_account) VALUES('USER-DEMO',10,'2026-12-01','DEMO-BYN-1001')")
            self.assertEqual(generate(first, 314159, AS_OF, 1200)["documents"], 1201)
            with self.assertRaises(ValueError):
                generate(first, 314160, AS_OF, 1200)
            with closing(sqlite3.connect(first / "bank.sqlite")) as db:
                initialize_bank(db)
                self.assertEqual(db.execute("SELECT amount_minor FROM documents WHERE id='DEMO-GEN-00001'").fetchone()[0], 77)
                self.assertEqual(db.execute("SELECT count(*) FROM documents WHERE id='USER-DEMO'").fetchone()[0], 1)

    def test_existing_compact_database_is_preserved(self):
        with tempfile.TemporaryDirectory() as folder:
            directory = Path(folder)
            with closing(sqlite3.connect(directory / "bank.sqlite")) as db:
                initialize_bank(db)
            before = (directory / "bank.sqlite").read_bytes()
            with self.assertRaises(ValueError):
                generate(directory, 314159, AS_OF, 1200)
            self.assertEqual((directory / "bank.sqlite").read_bytes(), before)
