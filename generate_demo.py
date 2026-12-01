"""Build a standalone fictional bank from rules and a seeded PRNG."""
import argparse
import json
import random
import sqlite3
import tempfile
from contextlib import closing
from datetime import date, timedelta
from pathlib import Path

from calendar_utils import minsk_today, shift_month
from mock_api import initialize_bank

SCENARIOS = (
    ("demo", "Интернет-магазин", "Люменыш", 100_000),
    ("studio", "Студия дизайна", "Мятокуб", 80_000),
    ("cafe-demo", "Демо-ИП «Бодрозёрн» · кофейня", "Бодрозёрн", 110_000),
    ("wear-demo", "Демо-ИП «Стежолёт» · магазин одежды", "Стежолёт", 140_000),
    ("repair-demo", "Демо-ИП «Гаечкин Спутник» · сервисный центр", "Гаечкоспут", 85_000),
    ("factory-demo", "Демо-ИП «Ламелёт» · мастерская", "Ламелёт", 160_000),
    ("services-demo", "Демо-ИП «Часосбор» · бюро услуг", "Часосбор", 65_000),
)

PARTNERS = ("Склад", "Склад-Сервис", "Квадрат", "Магистраль", "Сигнал", "Контур", "Клиент")
CATEGORIES = ("Закупки", "Сырьё", "Аренда", "Транспорт", "Связь", "ПО", "Реклама",
              "Коммунальные услуги", "Налоги", "Бухгалтерия", "Комиссия", "Подрядчики", "Внеплановые расходы")


def populate(db, seed, as_of, target):
    rng = random.Random(seed)
    start = shift_month(as_of, -12)
    span = (as_of - start).days
    docs = []
    counterparties = []
    active = []
    empty_secondaries = {"demo", "studio", "repair-demo"}
    currency_by_extra = ("USD", "EUR", "USD", "EUR", "USD", "EUR", "BYN")
    # Keep compact demo IDs and amount expectations. Shift their historical dates for this dataset.
    shift = (as_of - date(2026, 12, 1)).days
    db.execute("""UPDATE documents SET document_date=date(document_date,?),
                  executed_at=CASE WHEN executed_at IS NULL THEN NULL ELSE
                  replace(datetime(executed_at,?), ' ', 'T') END""", (f"{shift} days", f"{shift} days"))
    for i, (client, title, brand, base) in enumerate(SCENARIOS, 1):
        main = {1: "DEMO-BYN-1001", 2: "DEMO-BYN-2001"}.get(i, f"DEMO-BYN-G{i:02}-01")
        if i >= 3:
            balance = 15_000 if i == 3 else (0 if i == 4 else base * 7)
            db.execute("INSERT INTO clients VALUES(?,?)", (client, title))
            db.execute("INSERT INTO accounts VALUES(?,?,?,?,?)", (main, client, "Текущий", "BYN", balance))
        extra_currency = currency_by_extra[i-1]
        extra = f"DEMO-{extra_currency}-G{i:02}-02"
        db.execute("INSERT INTO accounts VALUES(?,?,?,?,?)", (extra, client, "Дополнительный", extra_currency, base))
        partners = []
        for j, role in enumerate(PARTNERS):
            serial = i * 10 + j
            partner = (f"demo-party-{serial}", client, f"Демо «{brand} {role}»",
                       f"0001{serial:05d}", f"DEMO-RECIPIENT-{serial:03d}")
            counterparties.append(partner)
            partners.append(partner)
        active.append((main, "BYN", partners, base, i))
        if client not in empty_secondaries:
            active.append((extra, extra_currency, partners, base // 4, i))
    db.executemany("INSERT INTO counterparties VALUES(?,?,?,?,?)", counterparties)

    def add(acct, currency, partner, day, cents, category, direction="out", status=17041):
        created = max(start, day - timedelta(days=rng.randrange(3)))
        executed = f"{day.isoformat()}T{rng.randrange(8,19):02d}:00:00" if status == 17041 else None
        docs.append((f"DEMO-GEN-{len(docs)+1:05d}", status, created.isoformat(), executed, acct,
                     partner[0], partner[2], partner[3], partner[4], cents, currency,
                     f"Демо · {category}", direction, category))

    for acct, currency, partners, base, i in active:
        # Volatility differs by business; fixed and changing series share the same document schema.
        for n in range(12):
            month = shift_month(as_of.replace(day=1), n-12)
            day = month.replace(day=12 + rng.randint(-2, 2))
            if day >= start and not (i == 6 and n == 4):
                add(acct, currency, partners[2], day, base * (105 if n >= 9 else 100)//100, "Аренда")
            day = month.replace(day=22)
            if day >= start:
                add(acct, currency, partners[6], day, base * rng.randint(8, 24)//10, "Выручка", "in")
            if n % 3 == 2:
                add(acct, currency, partners[5], month.replace(day=9), base//3, "ПО")
        for week in range(52):
            day = start + timedelta(days=week*7 + 3 + rng.choice((-1, 0, 0, 1)))
            if day <= as_of and not (week % 17 == 0 and i in (3, 5)):
                add(acct, currency, partners[3], day, base * rng.randint(18, 22)//100, "Транспорт")
        # A same-day pair of different counterparties can legitimately have the same amount.
        for partner in partners[:2]:
            add(acct, currency, partner, as_of-timedelta(days=6), base//2, "Закупки")

    # Sparse USD/EUR account, with an almost empty history. Dedicated old reserves remain empty.
    add("DEMO-USD-G01-02", "USD", counterparties[0], as_of-timedelta(days=3), 3900, "Связь")
    for offset, cents, category in ((41, 6400, "Связь"), (23, 9700, "Комиссия"), (5, 55000, "Внеплановые расходы")):
        add("DEMO-USD-G05-02", "USD", counterparties[30], as_of-timedelta(days=offset), cents, category)
    # A non-executed-only supplier under the studio profile.
    add("DEMO-BYN-2001", "BYN", counterparties[8], as_of, 30000, "Закупки", status=32)
    exact_account = "DEMO-BYN-G02-03"
    db.execute("INSERT INTO accounts VALUES(?,?,?,?,?)", (exact_account, "studio", "Ровно на платёж", "BYN", 25000))
    for n in range(1, 7):
        add(exact_account, "BYN", counterparties[12], shift_month(as_of.replace(day=17), -n), 25000, "ПО")

    while len(docs) + 4 < target:
        acct, currency, partners, base, i = rng.choice(active)
        partner = rng.choice((partners[0], partners[4], partners[6]))
        day = start + timedelta(days=rng.randrange(span + 1))
        category = rng.choice(CATEGORIES)
        scale = 2 if day.month in (11, 12) and i in (1, 4) else 1
        status = rng.choice((17041, 17041, 17041, 17041, 17020, 31, 32))
        add(acct, currency, partner, day, base * scale * rng.randint(8, 230)//100, category, status=status)
    db.executemany("""INSERT INTO documents (id,status_id,document_date,executed_at,payer_account,
        counterparty_id,supplier,unp,recipient_account,amount_minor,currency,purpose,direction,category)
        VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)""", docs)


def generate(directory, seed, as_of, target):
    if not 1000 <= target <= 1500 or not 2000 <= as_of.year or as_of > minsk_today():
        raise ValueError("Укажите 1000–1500 операций и опорную дату с 2000 года по сегодня.")
    directory.mkdir(parents=True, exist_ok=True)
    file = directory / "bank.sqlite"
    config = json.dumps({"seed": seed, "as_of": as_of.isoformat(), "target": target}, sort_keys=True)
    if file.exists():
        with closing(sqlite3.connect(file.resolve().as_uri() + "?mode=ro", uri=True)) as db:
            if db.execute("SELECT 1 FROM sqlite_master WHERE name='demo_dataset'").fetchone():
                if db.execute("SELECT config FROM demo_dataset").fetchone() == (config,):
                    return counts(db)
        raise ValueError("Каталог уже содержит другую базу. Укажите новый каталог.")
    with tempfile.TemporaryDirectory(dir=directory) as staging:
        generated = Path(staging) / "bank.sqlite"
        with closing(sqlite3.connect(generated)) as db:
            db.execute("PRAGMA foreign_keys=ON")
            initialize_bank(db)
            with db:
                populate(db, seed, as_of, target)
                db.execute("CREATE TABLE demo_dataset(config TEXT NOT NULL, as_of TEXT NOT NULL)")
                db.execute("INSERT INTO demo_dataset VALUES(?,?)", (config, as_of.isoformat()))
            result = counts(db)
        # Publish only a complete database. A competing destination is never replaced.
        file.hardlink_to(generated)
        return result


def counts(db):
    return {table: db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
            for table in ("clients", "accounts", "counterparties", "documents")}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--directory", type=Path, required=True)
    parser.add_argument("--seed", type=int, default=314159)
    parser.add_argument("--as-of", type=date.fromisoformat, default=minsk_today())
    parser.add_argument("--operations", type=int, default=1200)
    args = parser.parse_args()
    if not 1000 <= args.operations <= 1500:
        parser.error("--operations: 1000–1500")
    if args.as_of > minsk_today() or args.as_of.year < 2000:
        parser.error("--as-of: date from 2000 through today in Europe/Minsk")
    try:
        print(json.dumps(generate(args.directory, args.seed, args.as_of, args.operations)))
    except (ValueError, sqlite3.Error, OSError) as error:
        parser.exit(1, str(error) + "\n")


if __name__ == "__main__":
    main()
