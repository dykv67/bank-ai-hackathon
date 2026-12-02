"""Read-only business metrics and cash scenarios for a single bank account."""
from collections import Counter, defaultdict
import hashlib
import json
from datetime import date, timedelta
import re

from forecast import MAX_HORIZON, analyze, history
from model.business_intent import NEGATION, OFF_TOPIC, interpret
from model.requests import (AMOUNT_WORDS, DAY, NAMED_DATE, RELATIVE_DAYS, THOUSANDS, WEEKDAY, extract_money,
                            extract_period, forecast_horizon, forecast_period_reply, normalize, word_value)

SPELLED_MONEY = re.compile(r"\b(?:минус\s+)?(?:" + "|".join(sorted(AMOUNT_WORDS.keys() | THOUSANDS))
                           + r")(?:\s+(?:" + "|".join(sorted(AMOUNT_WORDS.keys() | THOUSANDS)) + r"))*\b")


def intent(text, previous, *, learned=True):
    if learned and (NEGATION.search(text) or OFF_TOPIC.search(text)):
        return None
    if previous == "autopilot" and re.search(
            r"^(?:подготов\w*\b.{0,70}\b(?:ближайш\w*|событи\w*)|по (?:истории|прогнозу)\b)", text):
        return "autopilot_prepare"
    if re.search(r"\b(?:пульс|финансовое состояние)\b|\bкак\b.{0,30}\bдела\b.{0,30}\bбизнес", text):
        return "pulse"
    if re.search(r"\bавтопилот\b|\b(?:календарь|график|расписание) (?:плановых )?(?:расходов|платежей)\b|"
                 r"\bпредстоящ\w*\s+(?:платеж|расход)|\bрасход\w*\s+меня жд", text):
        return "autopilot"
    if re.search(r"\b(?:смоделируй|гипотетическ\w*|сценарий)\b", text) or (
            re.match(r"^(?:а[, ]+)?(?:что[, ]+)?если\b", text)
            and re.search(r"\b(?:куп|потрач|потрат|оплач|перевед|получ|поступ|расход)\w*", text)):
        return "what_if"
    if learned and (SCENARIO_ACTION.match(text) or MOVE_REGULAR.match(text)):
        return "what_if"
    if previous == "what_if" and (
            forecast_period_reply(text) or re.match(
                r"^(?:нет[, ]+(?:давай|лучше)|давай |добав|убер|удал|замен|перенес|измени|поменяй|увелич|уменьш)", text)):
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
    observed = min((row["day"] for row in rows), default=None)
    previous = (flows(rows, previous_start, previous_end)
                if previous_start >= beginning and observed and observed <= previous_start else None)
    projection = analyze(rows, account, beginning, today + timedelta(days=30))
    coverage = projection["expected_minor"]
    result = {
        "period_from": start.isoformat(), "period_to": end.isoformat(), "currency": account["currency"],
        "balance_minor": account["balance_minor"], "current": current, "previous": previous,
        "forecast_minor": projection["remaining_minor"], "expected_minor": coverage,
        "deficit_date": projection["deficit_date"],
        "observed_from": projection["first_observation"],
        "previous_period": {"from": previous_start.isoformat(), "to": previous_end.isoformat()} if previous else None,
        "forecast_status": projection["status"],
        "observations": [],

    }
    for key in ("incoming_minor", "outgoing_minor"):
        result[key + "_change_pct"] = relative_change(current[key], previous[key]) if previous else None
    if current["categories"]:
        category, amount = current["categories"][0]
        result["largest_category"] = {"name": category, "amount_minor": amount,
                                      "share_percent": (100 * amount + current["outgoing_minor"] // 2)
                                      // current["outgoing_minor"]}
    if previous:
        older = dict(previous["categories"])
        recent = dict(current["categories"])
        movements = {name: recent.get(name, 0) - older.get(name, 0) for name in older.keys() | recent.keys()}
        if movements:
            name = min(movements, key=lambda key: (-abs(movements[key]), key))
            if movements[name]:
                result["largest_change"] = {"name": name, "difference_minor": movements[name]}
    if previous and current["count"] and previous["count"] and coverage is not None:
        factors = {
            "Регулярные списания покрыты": account["balance_minor"] >= coverage,
            "Дефицит на горизонте не выявлен": projection["deficit_date"] is None,
            "Чистый поток неотрицательный": current["net_minor"] >= 0,
            "Есть резерв на 30 дней по среднему расходу": account["balance_minor"] * span.days >= current["outgoing_minor"] * 30,
        }
        result["score"] = sum(factors.values()) * 25
        result["factors"] = factors
    else:
        result.update(score=None, factors={})
    if not previous:
        result["observations"].append("История не покрывает полный предыдущий период. Сравнение недоступно.")
    if projection["status"] == "no_regular":
        result["observations"].append("По истории не выявлены регулярные списания. Возможные разовые расходы вне расчёта.")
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
    ahead = re.search(r"\bближайш\w+\s+(?=(?:\d|одну?|две|три|четыре|пять|семь|день|недел|месяц))(.+)$", text)
    explicit_period = re.search(r"\b(?:до|через|завтра|послезавтра|следующ\w*)\b", text)
    end = forecast_horizon("через " + ahead[1].strip(" ?. ") if ahead else
                           text if explicit_period else "через две недели", today)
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
                    and document["amount_minor"] in {details["amount_minor"],
                        snapshot.get("planned", {}).get("source_amount_minor")}
                    and document["currency"] == details["currency"]):
                return True
        if len(batch) < 100:
            return False
    raise ValueError("Не удалось проверить возможную повторную оплату по истории.")


EVENT_INDEX = re.compile(r"(?:событи[еяю]|расход\w*|поступлени\w*)\s*(?:№|номер)?\s*(\d{1,2})(?![\d.,])")
EVENT_ORDINAL = re.compile(r"\b(перв\w*|втор\w*|трет\w*|четверт\w*|пят\w*)\s+(?:событи|расход|поступлени)\w*")
SCENARIO_ACTION = re.compile(r"^(?:(?:сохрани|очисти|пересчитай|покажи)\s+(?:текущий\s+)?сценарий|сравни\s+варианты|"
                             r"вернись к базовому прогнозу|базовый сценарий)(?:[\s?.!,]|$)")
MOVE_REGULAR = re.compile(r"^перенес\w*\s+(?:ожидаем\w*|регулярн\w*|планов\w*)\s+(?:платеж|расход|списан)")
SHIFT_EVENT = re.compile(r"(на\s+\S+(?:\s+\S+)?)\s+(позже|раньше)\b")


def event_target(text, count):
    if match := EVENT_INDEX.search(text):
        index = int(match[1]) - 1
    elif match := EVENT_ORDINAL.search(text):
        index = next(i for i, stem in enumerate(("перв", "втор", "трет", "четверт", "пят"))
                     if match[1].startswith(stem))
    else:
        return (0 if count == 1 else None), text
    if not 0 <= index < count:
        raise ValueError(f"В текущем списке {count} событий. Укажите номер из списка.")
    return index, text[:match.start()] + " " + text[match.end():]


def event_timing(text):
    return (RELATIVE_DAYS.search(text) or NAMED_DATE.search(text) or WEEKDAY.search(text)
            or re.search(rf"\b(?:{DAY}|сегодня|завтра|послезавтра)\b", text))


class MissingScenarioDate(ValueError):
    def __init__(self, event):
        super().__init__("На какой день поставить это гипотетическое событие? Например, «через неделю».")
        self.event = event


def scenario_event(message, account, existing):
    text = normalize(message).strip(" .?!")
    events = list(existing)
    today = date.fromisoformat(account["as_of"])
    if re.match(r"^(?:очисти сценарий|вернись к базовому прогнозу|базовый сценарий)$", text):
        return []
    if text in {"пересчитай сценарий", "покажи сценарий", "покажи текущий сценарий", "сравни варианты"}:
        return events
    editing = bool(events) and re.match(
        r"^(?:нет\b|давай\b|убер|удал|замен|перенес|измени|поменяй|увелич|уменьш)", text)
    index, text = event_target(text, len(events)) if editing else (None, text)
    if editing and (match := re.search(r"\bпоследн\w*\s+(событи|поступлени|расход)", text)):
        direction = {"поступлени": "in", "расход": "out"}.get(match[1])
        index = next((i for i in reversed(range(len(events)))
                      if direction is None or events[i]["direction"] == direction), None)
    if editing and index is None:
        raise ValueError("Укажите номер события, например «удали событие № 2».")
    if re.match(r"^(?:убер|удал)", text):
        if index is None:
            raise ValueError("В сценарии пока нет событий.")
        return [event for i, event in enumerate(events) if i != index]
    prior = events[index] if index is not None else None
    if prior and prior.get("source_date"):
        raise ValueError("Перенос регулярного расхода можно удалить и задать заново по календарю.")
    timing = event_timing(text)
    shift = SHIFT_EVENT.search(text) if prior else None
    date_part = shift or timing
    money_text = text if not date_part else text[:date_part.start()] + " " + text[date_part.end():]
    amount, currency, _ = extract_money(money_text, payment_slots=True)
    if not amount and (match := SPELLED_MONEY.search(money_text)):
        value = word_value(match[0])
        if not 0 < value < 1_000_000_000_000:
            raise ValueError("Укажите положительную сумму в валюте счёта.")
        amount = int(value * 100)
    if currency and currency != account["currency"]:
        raise ValueError("Укажите сумму в валюте выбранного счёта.")
    if not amount:
        if not prior:
            raise ValueError("Укажите сумму гипотетического поступления или расхода.")
        amount = prior["amount_minor"]
    direction = ("in" if re.search(r"\b(?:поступ|пополн|получ)\w*", text)
                 else prior["direction"] if prior and not re.search(r"\b(?:куп|расход|потра)\w*", text)
                 else "out")
    if shift and (relative := RELATIVE_DAYS.fullmatch(shift[1])):
        base = date.fromisoformat(prior["date"])
        delta = forecast_horizon(relative[0], base) - base
        day = base + (delta if shift[2] == "позже" else -delta)
    elif timing:
        day = today if timing[0] == "сегодня" else forecast_horizon(timing[0], today)
    elif prior:
        day = date.fromisoformat(prior["date"])
    else:
        raise MissingScenarioDate({"amount_minor": amount, "direction": direction})
    if not 0 <= (day - today).days <= MAX_HORIZON:
        raise ValueError("Выберите дату в пределах года начиная с сегодняшнего дня.")
    item = {"date": day.isoformat(), "amount_minor": amount, "direction": direction}
    if index is not None:
        events[index] = item
    elif len(events) < 20:
        events.append(item)
    else:
        raise ValueError("Сценарий уже содержит двадцать событий.")
    return events


def move_regular(message, account, rows, beginning, events, calendar=None):
    today = date.fromisoformat(account["as_of"])
    calendar = calendar or autopilot(rows, account, beginning, "через месяц")
    index, text = event_target(normalize(message), len(calendar["events"]))
    if index is None:
        raise ValueError("Укажите номер регулярного расхода из календаря.")
    timing = event_timing(text)
    if not timing:
        raise ValueError("Укажите новую дату регулярного расхода.")
    day = today if timing[0] == "сегодня" else forecast_horizon(timing[0], today)
    source = calendar["events"][index]
    if day.isoformat() == source["date"]:
        raise ValueError("Укажите дату, которая отличается от исходной.")
    if len(events) >= 20:
        raise ValueError("Сценарий уже содержит двадцать событий.")
    return [*events, {"date": day.isoformat(), "amount_minor": source["amount_minor"], "direction": "out",
                      "source_date": source["date"], "source_ids": source["source_ids"],
                      "supplier": source["supplier"]}]


def scenario(message, account, rows, beginning, state, calendar=None):
    text = normalize(message).strip(" .?!")
    variants = dict(state.get("variants", {}))
    events = state.get("events", [])
    if match := re.fullmatch(r"сохрани сценарий(?: как)?\s+(.{1,48})", text):
        title = match[1].strip(' "«»')
        if not title or not events:
            raise ValueError("Для сохранения назовите сценарий с хотя бы одним событием.")
        if title not in variants and len(variants) == 3:
            raise ValueError("Можно сравнить до трёх сохранённых сценариев. Назовите существующий вариант для замены.")
        variants[title] = events
    elif MOVE_REGULAR.match(text):
        events = move_regular(text, account, rows, beginning, events, calendar)
    elif forecast_period_reply(text):
        today = date.fromisoformat(account["as_of"])
        when = forecast_horizon(text, today)
        if not 0 <= (when - today).days <= MAX_HORIZON:
            raise ValueError("Выберите дату в пределах года начиная с сегодняшнего дня.")
        if draft := state.get("draft"):
            if len(events) >= 20:
                raise ValueError("Сценарий уже содержит двадцать событий.")
            events = [*events, {**draft, "date": when.isoformat()}]
        elif len(events) == 1 and not events[0].get("source_date"):
            events = [{**events[0], "date": when.isoformat()}]
        else:
            raise ValueError("Укажите номер события для изменения даты.")
    else:
        try:
            events = scenario_event(text, account, events)
        except MissingScenarioDate as pending:
            return {**state, "draft": pending.event}, None
    horizon = max((value for plan in [events, *variants.values()] for event in plan
                   for value in (event["date"], event.get("source_date", event["date"]))), default=None)
    projection = what_if(rows, account, beginning, events, horizon=horizon)
    comparison = []
    for title, alternative in variants.items():
        try:
            result = what_if(rows, account, beginning, alternative, horizon=horizon)
        except ValueError:
            comparison.append({"title": title, "stale": True})
        else:
            comparison.append({"title": title, **{key: result.get(key) for key in
                               ("scenario_minor", "minimum_minor", "deficit_date", "deficit_days", "difference_minor")}})
    projection["comparison"] = comparison
    return {"events": events, "variants": variants}, projection


def what_if(rows, account, beginning, events, *, horizon=None):
    today = date.fromisoformat(account["as_of"])
    if any(not 0 <= (date.fromisoformat(event["date"]) - today).days <= MAX_HORIZON for event in events):
        raise ValueError("Дата сценария устарела. Начните новый сценарий с будущими датами.")
    end = max([today + timedelta(days=30), *(date.fromisoformat(event["date"]) for event in events),
               date.fromisoformat(horizon) if horizon else today])
    forecast = analyze(rows, account, beginning, end)
    result = {"events": events, "as_of": today.isoformat(), "period_to": end.isoformat(),
              "currency": account["currency"], "balance_minor": account["balance_minor"],
              "baseline_minor": forecast["remaining_minor"], "scenario_minor": None}
    if forecast["remaining_minor"] is None:
        return result
    changes = defaultdict(int)
    projected = {(event["date"], tuple(event["source_ids"])): event["amount_minor"]
                 for event in planned_events(forecast)}
    moved = set()
    incoming = outgoing = 0
    for event in events:
        if source := event.get("source_date"):
            key = source, tuple(event["source_ids"])
            if key in moved or projected.get(key) != event["amount_minor"]:
                raise ValueError("Исходное списание изменилось или уже перенесено. Сверьте календарь и выберите расход заново.")
            moved.add(key)
            changes[source] += event["amount_minor"]
            changes[event["date"]] -= event["amount_minor"]
        elif event["direction"] == "in":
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
