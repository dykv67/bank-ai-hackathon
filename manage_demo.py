"""Administrative commands for the active BANK_DEMO_DIR."""
import argparse
from contextlib import closing
from datetime import datetime
from zoneinfo import ZoneInfo

from mock_api import EXECUTED_STATUS, initialize_bank
from storage import connect
from workflow import initialize, maintenance, set_write_pause, writes_paused


def execute_pending(bank):
    rows = bank.execute("""SELECT id,payer_account,currency,amount_minor FROM documents
                           WHERE status_id=17020 AND executed_at IS NULL AND direction='out'
                           AND id LIKE 'SIM-%'
                           ORDER BY rowid""").fetchall()
    executed = skipped = 0
    executed_at = datetime.now(ZoneInfo("Europe/Minsk")).replace(microsecond=0).isoformat()
    with bank:
        for document in rows:
            debited = bank.execute("""UPDATE accounts SET balance_minor=balance_minor-?
                WHERE number=? AND currency=? AND balance_minor>=?""",
                                   (document["amount_minor"], document["payer_account"],
                                    document["currency"], document["amount_minor"])).rowcount
            if debited != 1:
                skipped += 1
                continue
            bank.execute("UPDATE documents SET status_id=?, executed_at=? WHERE id=?",
                         (EXECUTED_STATUS, executed_at, document["id"]))
            executed += 1
    print(f"Исполнено документов: {executed}. Пропущено из-за остатка: {skipped}.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=["status", "pause", "resume", "cleanup", "fail-read",
                                            "execute-pending"])
    command = parser.parse_args().command
    if command == "execute-pending":
        with closing(connect("bank")) as bank:
            initialize_bank(bank)
            execute_pending(bank)
        return
    if command == "fail-read":
        with closing(connect("bank")) as bank:
            initialize_bank(bank)
            with bank:
                bank.execute("UPDATE demo_control SET fail_next_search=1 WHERE id=1")
        print("Следующий поиск исполненных платежей вернёт HTTP 500.")
        return
    initialize()
    with closing(connect("assistant")) as db:
        if command in {"pause", "resume"}:
            set_write_pause(db, command == "pause")
        elif command == "cleanup":
            maintenance(db)
        print("Банковская запись приостановлена." if writes_paused(db) else "Банковская запись разрешена после подтверждения.")


if __name__ == "__main__":
    main()
