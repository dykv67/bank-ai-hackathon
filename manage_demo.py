"""Administrative commands for the active BANK_DEMO_DIR."""
import argparse
from contextlib import closing
from mock_api import initialize_bank
from storage import connect
from workflow import initialize, maintenance, set_write_pause, writes_paused


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=["status", "pause", "resume", "cleanup", "fail-read",
                                            "execute-pending"])
    command = parser.parse_args().command
    if command == "execute-pending":
        parser.error("Принятые документы сохраняют статус. Для исполнения создайте новое подтверждённое превью.")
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
