"""Deterministic cash projection from settled account history."""
from collections import defaultdict
from datetime import date, timedelta
from statistics import median_low

from bank_client import BankError
from calendar_utils import shift_month

PAGE = 100
EXECUTED = 17041
MIN_SPAN = 14
MAX_HORIZON = 366
ASSUMPTIONS = [
    "Текущий баланс уже отражает прошлые списания.",
    "Оценка будущих списаний основана на повторяемости. Будущие поступления и разовые расходы не включены.",
    "Даты списаний приблизительные. Это сценарная оценка, а не гарантия.",
]


def history(bank, account):
    as_of = date.fromisoformat(account["as_of"])
    start = shift_month(as_of, -12)
    rows = {}
    for offset in range(0, 10000, PAGE):
        batch = bank.get("/account-history", accountNumber=account["number"],
                         dateFrom=start.isoformat(), dateTo=as_of.isoformat(), offset=offset, limit=PAGE)
        for row in batch:
            if row["payer_account"] != account["number"] or row["currency"] != account["currency"]:
                raise BankError("Банк вернул историю другого счёта или валюты.")
            if row["status_id"] == EXECUTED and row["executed_at"]:
                day = date.fromisoformat(row["executed_at"][:10])
                if start <= day <= as_of and row["amount_minor"] > 0:
                    rows[row["id"]] = {**row, "day": day}
        if len(batch) < PAGE:
            return start, rows.values()
    raise BankError("История превышает предел одного расчёта.")


def scheduled_day(day, step, cadence, anchor=None):
    if cadence == "weekly":
        return day + timedelta(days=7*step)
    return shift_month(day, step if cadence == "monthly" else step*3, anchor=anchor)


def pattern(observations, as_of):
    """Select a series with at least two direct repeats; allow skipped cycles and outliers."""
    def fit(sample, cadence, tolerance):
        # Use the first accepted gap or one missed cycle. An occasional off-cycle debit
        # can be skipped while looking for the next observed date in this same series.
        best = []
        best_direct = 0
        paths = []
        for i, current in enumerate(sample):
            chain, direct = [current], 0
            for j in range(i - 1, -1, -1):
                prev = sample[j]
                if (current[0] - prev[0]).days > 193:
                    break
                for step in (1, 2):
                    expected = scheduled_day(prev[0], step, cadence)
                    if abs((current[0] - expected).days) <= tolerance:
                        prior, hits = paths[j]
                        candidate_hits = hits + (step == 1)
                        if (len(prior) + 1, candidate_hits) > (len(chain), direct):
                            chain, direct = [*prior, current], candidate_hits
                        break
            paths.append((chain, direct))
            if (len(chain) * 4 >= len(observations)*3 and direct >= 2
                    and as_of <= scheduled_day(current[0], 2, cadence) + timedelta(days=tolerance)
                    and (len(chain), direct) > (len(best), best_direct)):
                best, best_direct = chain, direct
        return best

    if len(observations) < 3:
        return None
    typical = median_low([value for _, value, _ in observations])
    inliers = [ob for ob in observations if abs(ob[1]-typical)*4 <= typical]
    candidates = []
    for cadence, tolerance in (("weekly", 2), ("monthly", 4), ("quarterly", 7)):
        chain = fit(inliers, cadence, tolerance)
        if chain:
            candidates.append((len(chain), cadence, chain))
    if candidates:
        _, cadence, chain = max(candidates, key=lambda x: x[0])
        return cadence, chain
    return None


def analyze(rows, account, start, end):
    as_of = date.fromisoformat(account["as_of"])
    balance = account["balance_minor"]
    spent = defaultdict(dict)
    dates = set()
    coverage = {"executed": 0, "incoming": 0, "unattributed_outgoing": 0, "eligible_expenses": 0}
    for row in rows:
        coverage["executed"] += 1
        day = row["day"]
        dates.add(day)
        if row["direction"] != "out":
            coverage["incoming"] += 1
            continue
        if not row["counterparty_id"]:
            coverage["unattributed_outgoing"] += 1
            continue
        coverage["eligible_expenses"] += 1
        key = (row["counterparty_id"], row["category"] or "Без категории")
        days = spent[key]
        total, previous = days.get(day, (0, []))
        days[day] = (total + row["amount_minor"], previous + [row])

    regular, timeline = [], defaultdict(int)
    for (_, category), days in spent.items():
        observations = [(day, total, records) for day, (total, records) in sorted(days.items())]
        detected = pattern(observations, as_of)
        if not detected:
            continue
        cadence, used = detected
        anchor = median_low([day.day for day, _, _ in used])
        amount = median_low([total for _, total, _ in used[-3:]])
        label = used[-1][2][-1]["supplier"]
        projected = []
        for step in range(1, MAX_HORIZON//7 + 4):
            day = scheduled_day(used[-1][0], step, cadence, anchor)
            if day > end:
                break
            if day > as_of:
                timeline[day] += amount
                projected.append(day.isoformat())
        regular.append({
            "supplier": label, "category": category, "cadence": cadence,
            "amount_minor": amount, "projected_dates": projected, "total_minor": amount*len(projected),
            "observations": [
                {"date": day.isoformat(), "amount_minor": value, "document_ids": [r["id"] for r in records]}
                for day, value, records in used
            ],
        })

    result = {
        "as_of": as_of.isoformat(), "period_from": (as_of + timedelta(days=1)).isoformat(),
        "period_to": end.isoformat(), "history_from": start.isoformat(), "history_to": as_of.isoformat(),
        "first_observation": min(dates).isoformat() if dates else None,
        "last_observation": max(dates).isoformat() if dates else None,
        "account_number": account["number"], "account_title": account["title"],
        "currency": account["currency"], "balance_minor": balance,
        "expected_minor": None, "remaining_minor": None, "deficit_date": None,
        "regular": regular, "assumptions": ASSUMPTIONS, "coverage": coverage,
        "method": [
            "Списания одного контрагента и категории за день складываются в одно наблюдение.",
            "Для серии нужно минимум три наблюдения, два перехода без пропуска цикла и покрытие от 75% дат группы.",
            "Допуск по датам для недели, месяца и квартала — 2, 4 и 7 дней. Допуск суммы — 25% от нижней медианы группы.",
            "Сумма будущего списания — нижняя медиана до трёх последних наблюдений серии.",
        ],
    }
    coverage["used_expenses"] = sum(len(point["document_ids"])
                                    for series in regular for point in series["observations"])
    coverage["expenses_outside_series"] = coverage["eligible_expenses"] - coverage["used_expenses"]
    if not dates or (not regular and (len(dates) < 3 or (max(dates) - min(dates)).days < MIN_SPAN)):
        result.update(status="insufficient_history" if dates else "no_history",
                      calculation="Для численного прогноза требуется больше исполненных наблюдений.",
                      limitations=["Доступная история слишком короткая для проверки повторяемости."])
        return result

    current = balance
    points = [{"date": as_of.isoformat(), "balance_minor": current}]
    for day, amount in sorted(timeline.items()):
        current -= amount
        points.append({"date": day.isoformat(), "balance_minor": current, "expense_minor": amount})
        if current < 0 and not result["deficit_date"]:
            result["deficit_date"] = day.isoformat()
    result.update(
        status=("no_regular" if not regular else "deficit" if current < 0 else "exact" if current == 0 else "enough"),
        expected_minor=balance-current, remaining_minor=current, points=points,
        calculation="Текущий баланс − сумма оценок регулярных списаний в будущем периоде.",
        limitations=["Модель требует минимум три наблюдения и может пропустить редкие или недавно изменившиеся расходы."] +
                    (["Повторяемость не выявлена. Нулевая оценка регулярных расходов оставляет возможные расходы вне расчёта."]
                     if not regular else []),
    )
    return result
