"""Read-only business metrics and cash scenarios for a single bank account."""
from collections import Counter, defaultdict
import hashlib
import json
from datetime import date, timedelta
import re

from forecast import MAX_HORIZON, analyze, history
from model.business_intent import NEGATION, OFF_TOPIC, interpret
from model.requests import (AMOUNT_WORDS, DAY, NAMED_DATE, RELATIVE_DAYS, THOUSANDS, WEEKDAY, extract_money,
                            extract_period, forecast_horizon, normalize, word_value)

SPELLED_MONEY = re.compile(r"\b(?:минус\s+)?(?:" + "|".join(sorted(AMOUNT_WORDS.keys() | THOUSANDS))
                           + r")(?:\s+(?:" + "|".join(sorted(AMOUNT_WORDS.keys() | THOUSANDS)) + r"))*\b")


def intent(text, previous, *, learned=True):
    if learned and (NEGATION.search(text) or OFF_TOPIC.search(text)):
        return None
    if previous == "autopilot" and re.search(r"\bподготов\w*\b.{0,30}\bближайш\w*", text):
        return "autopilot_prepare"
    if re.search(r"\b(?:пульс|финансовое состояние)\b|\bкак\b.{0,30}\bдела\b.{0,30}\bбизнес", text):
        return "pulse"
    if re.search(r"\bавтопилот\b|\bкалендарь (?:расходов|платежей)\b|"
                 r"\bпредстоящ\w*\s+(?:платеж|расход)|\bрасход\w*\s+меня жд", text):
        return "autopilot"
    if re.search(r"\b(?:смоделируй|гипотетическ\w*|сценарий)\b", text) or (
            re.match(r"^(?:а[, ]+)?(?:что[, ]+)?если\b", text)
            and re.search(r"\b(?:куп|потрач|потрат|оплач|перевед|получ|поступ|расход)\w*", text)):
        return "what_if"
    if previous == "what_if" and re.match(r"^(?:нет[, ]+|давай |добав|убер|удал|замен|перенес)", text):
        return "what_if"
    return interpret(text) if learned else None


def flows(rows, start, end):
    incoming = outgoing = count = outgoing_count = 0
    categories = Counter()
    for row in rows:
        if not start <= row["day"] <= end:
            continue
        count += 1
        if row["direction"] == "in":
            incoming += row["amount_minor"]
        elif row["direction"] == "out":
            outgoing += row["amount_minor"]
            outgoing_count += 1
            categories[row["category"] or "Без категории"] += row["amount_minor"]
    return {"incoming_minor": incoming, "outgoing_minor": outgoing, "net_minor": incoming - outgoing,
            "count": count, "categories": categories.most_common(),
            "average_minor": outgoing // outgoing_count if outgoing_count else None,
            "daily_minor": outgoing // ((end - start).days + 1)}


def relative_change(current, previous):
    return round(100 * (current - previous) / previous, 1) if previous else None


def pulse(rows, account, beginning, message):
    today = date.fromisoformat(account["as_of"])
    period = extract_period(normalize(message), today)
    _, start, end = period or (None, today - timedelta(days=29), today)
    span = end - start + timedelta(days=1)
    if start < beginning or end > today or span.days < 1:
        raise ValueError("Укажите исторический период в пределах доступных 12 месяцев.")
    previous_end = start - timedelta(days=1)
    previous_start = start - span
    current = flows(rows, start, end)
    previous = flows(rows, previous_start, previous_end) if previous_start >= beginning else None
    projection = analyze(rows, account, beginning, today + timedelta(days=30))
    coverage = projection["expected_minor"]
    result = {
        "period_from": start.isoformat(), "period_to": end.isoformat(), "currency": account["currency"],
        "balance_minor": account["balance_minor"], "current": current, "previous": previous,
        "forecast_minor": projection["remaining_minor"], "expected_minor": coverage,
        "deficit_date": projection["deficit_date"],
        "observed_from": projection["first_observation"],
    }
    for key in ("incoming_minor", "outgoing_minor"):
        result[key + "_change_pct"] = relative_change(current[key], previous[key]) if previous else None
    observed = date.fromisoformat(result["observed_from"]) if result["observed_from"] else None
    if previous and observed and observed <= previous_start and current["count"] and previous["count"] and coverage is not None:
        factors = {
            "Регулярные списания покрыты": account["balance_minor"] >= coverage,
            "Дефицит на горизонте не выявлен": projection["deficit_date"] is None,
            "Чистый поток неотрицательный": current["net_minor"] >= 0,
            "Есть резерв на 30 дней по среднему расходу": account["balance_minor"] >= current["daily_minor"] * 30 + coverage,
        }
        result["score"] = sum(factors.values()) * 25
        result["factors"] = factors
    else:
        result.update(score=None, factors={})
    return result


def planned_events(projection):
    events = [{"date": day, "supplier": series["supplier"], "category": series["category"],
               "cadence": series["cadence"], "amount_minor": series["amount_minor"],
               "source_ids": series["observations"][-1]["document_ids"]}
              for series in projection["regular"] for day in series["projected_dates"]]
    return sorted(events, key=lambda event: (event["date"], event["supplier"] or ""))


def autopilot(rows, account, beginning, message):
    today = date.fromisoformat(account["as_of"])
    text = normalize(message)
    ahead = re.search(r"\bближайш\w+\s+(.+)$", text)
    end = forecast_horizon("через " + ahead[1].strip(" ?. ") if ahead else
                           text if re.search(r"\b(?:до|через|завтра|послезавтра)\b", text) else
                           "через две недели", today)
    if not 1 <= (end - today).days <= MAX_HORIZON:
        raise ValueError("Укажите период ожидания от одного дня до года.")
    forecast = analyze(rows, account, beginning, end)
    return {"period_from": forecast["period_from"], "period_to": end.isoformat(),
            "currency": account["currency"], "balance_minor": account["balance_minor"],
            "events": planned_events(forecast), "expected_minor": forecast["expected_minor"],
            "remaining_minor": forecast["remaining_minor"], "deficit_date": forecast["deficit_date"]}


def plan_key(client_id, account, event, counterparty):
    identity = [client_id, account, event["date"], event["category"], counterparty]
    return hashlib.sha256(json.dumps(identity, ensure_ascii=False).encode("utf-8")).hexdigest()


def recent_candidate_exists(bank, snapshot):
    """Treat accepted and executed matches after the source as possible double payment."""
    details = snapshot["details"]
    cutoff = snapshot["source_date"]
    for offset in range(0, 10000, 100):
        batch = bank.get("/operations", accountNumber=details["payer_account"], offset=offset, limit=100)
        for document in batch:
            if document["payer_account"] != details["payer_account"]:
                raise ValueError("Операции другого счёта не участвуют в проверке.")
            day = (document["executed_at"] or document["document_date"] or "")[:10]
            if day < cutoff:
                return False
            if (document["id"] != snapshot["source_id"] and document["status_id"] in {17041, 17020, 31}
                    and document["direction"] == "out" and document["counterparty_id"] == details["counterparty_id"]
                    and document["amount_minor"] == details["amount_minor"] and document["currency"] == details["currency"]):
                return True
        if len(batch) < 100:
            return False
    raise ValueError("Не удалось проверить возможную повторную оплату по истории.")


def scenario_event(message, account, existing):
    text = normalize(message).strip(" .?!")
    events = list(existing)
    today = date.fromisoformat(account["as_of"])
    if events and re.match(r"^(?:убер|удал)", text):
        return events[:-1]
    replacing = events and not re.match(r"^добав", text)
    prior = events[-1] if replacing else None
    timing = (RELATIVE_DAYS.search(text) or NAMED_DATE.search(text) or WEEKDAY.search(text)
              or re.search(rf"\b(?:{DAY}|сегодня|завтра|послезавтра)\b", text))
    money_text = text if not timing else text[:timing.start()] + " " + text[timing.end():]
    amount, currency, _ = extract_money(money_text, payment_slots=True)
    if not amount and (match := SPELLED_MONEY.search(money_text)):
        value = word_value(match[0])
        if not 0 < value < 1_000_000_000_000:
            raise ValueError("Укажите положительную сумму в валюте счёта.")
        amount = value * 100
    if currency and currency != account["currency"]:
        raise ValueError("Укажите сумму в валюте выбранного счёта.")
    if not amount:
        if not prior or not text.startswith("перенес"):
            raise ValueError("Укажите сумму гипотетического поступления или расхода.")
        amount = prior["amount_minor"]
    if timing:
        day = today if timing[0] == "сегодня" else forecast_horizon(timing[0], today)
    elif prior:
        day = date.fromisoformat(prior["date"])
    else:
        raise ValueError("Укажите дату гипотетического события, например «завтра».")
    if not 0 <= (day - today).days <= MAX_HORIZON:
        raise ValueError("Выберите дату в будущем в пределах года.")
    direction = ("in" if re.search(r"\b(?:поступ|пополн|получ)\w*", text)
                 else prior["direction"] if prior and not re.search(r"\b(?:куп|расход|потра)\w*", text)
                 else "out")
    result = events[:-1] if replacing else events
    if len(result) >= 20:
        raise ValueError("Сценарий уже содержит двадцать событий.")
    return [*result, {"date": day.isoformat(), "amount_minor": amount, "direction": direction}]


def what_if(rows, account, beginning, events):
    today = date.fromisoformat(account["as_of"])
    if any(not 0 <= (date.fromisoformat(event["date"]) - today).days <= MAX_HORIZON for event in events):
        raise ValueError("Дата сценария устарела. Начните новый сценарий с будущими датами.")
    end = max([today + timedelta(days=30), *(date.fromisoformat(event["date"]) for event in events)])
    forecast = analyze(rows, account, beginning, end)
    result = {"events": events, "as_of": today.isoformat(), "period_to": end.isoformat(),
              "currency": account["currency"], "balance_minor": account["balance_minor"],
              "baseline_minor": forecast["remaining_minor"], "scenario_minor": None}
    if forecast["remaining_minor"] is None:
        return result
    changes = defaultdict(int)
    incoming = outgoing = 0
    for event in events:
        if event["direction"] == "in":
            incoming += event["amount_minor"]
            changes[event["date"]] += event["amount_minor"]
        else:
            outgoing += event["amount_minor"]
            changes[event["date"]] -= event["amount_minor"]
    baseline = {point["date"]: point["balance_minor"] for point in forecast["points"]}
    balance = account["balance_minor"]
    difference = 0
    points = []
    for day in sorted(set(baseline) | set(changes) | {end.isoformat()}):
        balance = baseline.get(day, balance)
        difference += changes[day]
        points.append({"date": day, "baseline_minor": balance, "balance_minor": balance + difference})
    minimum = min(points, key=lambda point: point["balance_minor"])
    deficit_date = next((point["date"] for point in points if point["balance_minor"] < 0), None)
    deficit_days = sum((date.fromisoformat(b["date"]) - date.fromisoformat(a["date"])).days
                       for a, b in zip(points, points[1:]) if a["balance_minor"] < 0)
    if points[-1]["balance_minor"] < 0:
        deficit_days += 1
    result.update(scenario_minor=points[-1]["balance_minor"], difference_minor=difference, points=points,
                  incoming_minor=incoming, outgoing_minor=outgoing,
                  baseline_minimum_minor=min(baseline.values()),
                  minimum_minor=minimum["balance_minor"], minimum_date=minimum["date"],
                  deficit_date=deficit_date, deficit_days=deficit_days)
    return result
