"""Render audited facts and projections in Russian without inventing banking data."""
from decimal import Decimal
from functools import lru_cache
import re

from model.benchmark import corpus, report
from model.intent import fit
from model.requests import normalize


@lru_cache(maxsize=1)
def style_model():
    return fit(list(corpus("response_style_train")), 18)


def requested_mode(text):
    text = normalize(text).strip(" .?!")
    labels = {
        "ответь кратко": "brief", "без технических подробностей": "brief",
        "объясни попроще": "brief", "покажи все расчеты": "detail", "расскажи подробнее": "detail",
    }
    if text in labels:
        return labels[text]
    if re.match(r"^(?:на чем основан|по какой причине|откуда взял|выведи в одном предложении|"
                r"только итогов|напиши покороче|распиши|хочу подробн|покажи промежуточн)", text):
        choice = style_model().predict(text)
        return choice if choice != "other" else None
    return None


def amount(value, currency):
    return f"{Decimal(value).scaleb(-2):,.2f}".replace(",", " ").replace(".", ",") + " " + currency


def forecast_explanation(result, mode):
    if not result or result["remaining_minor"] is None:
        return None
    currency = result["currency"]
    balance, expenses, remaining = (amount(result[field], currency)
                                for field in ("balance_minor", "expected_minor", "remaining_minor"))
    conclusion = f"Оценка остатка — {remaining}. Из текущего баланса {balance} вычтено {expenses} регулярных расходов."
    if mode == "brief":
        return conclusion
    names = list(dict.fromkeys(series["supplier"] or series["category"] for series in result["regular"]
                              if series["projected_dates"]))
    if names:
        source = ("По исполненным операциям выбранного счёта в расчёт вошли " + ", ".join(names[:3])
                  + (" и другие регулярные расходы." if len(names) > 3 else "."))
    else:
        source = "По исполненной истории регулярные списания на этот срок не выявлены."
    message = conclusion + " " + source
    if mode == "detail":
        message += (" Прогноз до " + result["period_to"] + ". " + result["method"][-1]
                    + " Неподтверждённые доходы и разовые расходы вне расчёта.")
    return message


def audited_explanation(reply, text):
    detail = reply.get("explanation")
    mode = requested_mode(text) or style_model().predict(text)
    if forecast := forecast_explanation(reply.get("forecast"), mode):
        return reply["message"] + "\n\n" + forecast
    if not detail:
        return reply["message"]
    message = reply["message"]
    if mode != "brief":
        completed = list(dict.fromkeys(step["label"] for step in detail["steps"]
                                  if step.get("method") and step["state"] == "completed"))
        if completed:
            message += "\n\nИз локального mock API получены данные. Выполнены шаги: " + ", ".join(completed[:5]) + "."
        if mode == "detail" and detail.get("next_action") and detail["next_action"] not in message:
            message += "\n\n" + detail["next_action"]
    return message


if __name__ == "__main__":
    import json
    rows = list(corpus("response_style_test"))
    print(json.dumps({"learned": report(rows, style_model().classify),
                      "standard_only": report(rows, lambda _: ("standard", False))},
                     ensure_ascii=False, indent=2))
