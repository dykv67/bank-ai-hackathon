"""Local intent and slot extraction. Only exact UI commands may confirm a draft."""
import calendar
import re
from dataclasses import dataclass, fields, replace
from datetime import date, datetime, timedelta
from decimal import Decimal
from difflib import SequenceMatcher
from enum import StrEnum
from zoneinfo import ZoneInfo

from calendar_utils import shift_month


class Intent(StrEnum):
    SEARCH = "search"
    REPEAT = "repeat"
    WHY = "why"
    CONFIRM = "confirm"
    CANCEL = "cancel"
    ACCOUNT = "account"
    FORECAST = "forecast"
    OTHER = "other"


@dataclass(frozen=True)
class PaymentQuery:
    supplier: str | None = None
    document_id: str | None = None
    amount_minor: int | None = None
    currency: str | None = None
    date_from: str | None = None
    date_to: str | None = None

    def merge(self, update):
        return replace(self, **{field.name: getattr(update, field.name) for field in fields(update)
                                if getattr(update, field.name) is not None})

    def filters(self):
        params = {"amountMinor": self.amount_minor, "currency": self.currency,
                  "dateFrom": self.date_from, "dateTo": self.date_to}
        return {key: value for key, value in params.items() if value is not None}

    def matches(self, doc):
        day = (doc["executed_at"] or doc["document_date"])[:10]
        return ((self.amount_minor is None or self.amount_minor == doc["amount_minor"])
                and (self.currency is None or self.currency == doc["currency"])
                and (not self.date_from or self.date_from <= day)
                and (not self.date_to or day <= self.date_to))


@dataclass(frozen=True)
class Command:
    intent: Intent = Intent.OTHER
    query: PaymentQuery = PaymentQuery()
    reference: bool = False
    explicit: bool = False
    clarification: str | None = None


SEARCH = re.compile(r"(най[дт]|наид|ищ|поищ|поиск|покаж|показ|посмотр|смотр|глян|отыщ|провер)")
REPEAT = re.compile(r"(повтор|дублир|продублир|воспроизвед|скопир|снова|опять)")
PAYMENT = re.compile(r"(плат[её][жш]|оплат|заплат|перевод|перечисл|транзакц|операц|платил|поручен)")
RECENT = re.compile(r"(последн|предыдущ|прежн|недавн|прошл|крайн|свеж|ласт$)")
COUNTERPARTY = re.compile(r"(поставщик|контрагент|получател|компани|организаци)")
EDIT = re.compile(r"(поменя|измени|изменить|замени|исправ|отредакт|установи)")
UNSUPPORTED = re.compile(r"(кредит|ипотек|депозит|инвестици|парол|погод|пицц|реклам)")
KNOWN_ACTIONS = {"найди", "поищи", "покажи", "покажите", "посмотри", "повтори", "скопируй", "дублируй"}
FILLERS = frozenset("""а бы в во для из и мне мы наш нашу наши нашему нашим от по пожалуйста про
    прошу хочу можно надо нужно интересует давай дай смогли сможешь какой какую какая как когда где
    был была было были у что самый сведения опять тогда лучше теперь вместо
    этот эту это тот ту то его ее они их же раз еще сведения информацию историю
    выписке выписку быстро через поручение последний платеж поставщику унп сумму сумма""".split())
DEMO_CURRENCIES = {"byn": "BYN", "руб": "BYN", "рубль": "BYN", "рубля": "BYN", "рублей": "BYN",
                   "usd": "USD", "доллар": "USD", "доллара": "USD", "долларов": "USD",
                   "eur": "EUR", "евро": "EUR", "rub": "RUB"}
CURRENCY = r"(?:белорусских\s+)?(?:" + "|".join(sorted(DEMO_CURRENCIES, key=len, reverse=True)) + r")(?!\w)"
AMOUNT = r"-?\d{1,12}(?:[ \u00a0\u202f]\d{3})*(?:[,.]\d{1,2})?"
AMOUNT_WITH_CURRENCY = re.compile(rf"(?<![\d.,-])(?P<amount>{AMOUNT})\s*(?P<currency>{CURRENCY})")
AMOUNT_WITH_MARKER = re.compile(rf"\b(?:на\s+|сумм[ауеы]\s*[:=]?\s*)(?P<amount>{AMOUNT})(?![\d.,])")
UNP = re.compile(r"\b(?:унп\s*[:№]?\s*)?(?P<unp>\d{9})\b")
QUOTED = re.compile(r"""[«"“„]([^»"”]{1,120})[»"”]""")
WORD = re.compile(r"[^\W_]+(?:[-&][^\W_]+)*")
MONTHS = ("январ", "феврал", "март", "апрел", "ма", "июн", "июл", "август", "сентябр",
          "октябр", "ноябр", "декабр")
MONTH = "(?:" + "|".join(f"{base}[а-я]*" if base != "ма" else "май|мая|мае" for base in MONTHS) + ")"
DAY = r"(?:\d{4}-\d{2}-\d{2}|\d{1,2}\.\d{1,2}\.\d{4})"
FORECAST = re.compile(
    r"\b(?:прогноз\w*|хватит\s+ли|(?:не\s+)?хват\w+\s+(?:денег|средств)|"
    r"остан(?:ется|утся)|законч(?:атся|ится)\s+(?:деньги|средства)|"
    r"регулярн\w*\s+(?:расход\w*|списан\w*|платеж\w*)|предстоит\s+оплатить|"
    r"что\s+(?:мне\s+)?(?:надо|нужно)\s+будет\s+оплатить|кассов\w*\s+разрыв)\b"
)
FORECAST_WHY = re.compile(r"(как.*посчитал|откуда.*цифр|операци\w*.*учит\w*|почему|объясн|поясн)")
FORECAST_PERIOD = re.compile(rf"\b(?:до\s+|к\s+|через\s+|на\s+)?(?:{DAY}|завтра|послезавтра|"
                             rf"\d{{1,2}}\s+(?:{MONTH})(?:\s+\d{{4}})?|"
                             r"кон\w*\s+месяца|следующ\w*\s+(?:месяц\w*|недел\w*)|"
                             r"(?:через|на)\s+(?:\d+\s+)?(?:дн\w*|день|недел\w*|месяц\w*))\b")


def normalize(text):
    return text.casefold().replace("ё", "е")


def forecast_period_reply(message):
    text = normalize(message).strip(" .?!")
    text = re.sub(r"^(?:а\s+)?(?:если\s+(?:посмотреть|посчитать|взять)\s+)?", "", text)
    return bool(FORECAST_PERIOD.fullmatch(text))


def forecast_horizon(message, today):
    text = normalize(message)
    if match := re.search(rf"\b({DAY})\b", text):
        return date_value(match[1])
    if match := re.search(rf"\b(\d{{1,2}})\s+({MONTH})(?:\s+(\d{{4}}))?\b", text):
        return date(int(match[3] or today.year), month_number(match[2]), int(match[1]))
    if "послезавтра" in text:
        return today + timedelta(days=2)
    if "завтра" in text:
        return today + timedelta(days=1)
    if "ближайшие дни" in text:
        return today + timedelta(days=7)
    if re.search(r"следующ\w*\s+месяц", text):
        return shift_month(today.replace(day=1), 2) - timedelta(days=1)
    if re.search(r"следующ\w*\s+недел", text):
        return today + timedelta(days=13-today.weekday())
    if match := re.search(r"\b(?:через|на)\s+(?:(\d+)\s+)?(д(?:ень|ня|ней)|недел\w*|месяц\w*)\b", text):
        n = int(match[1] or "1")
        if n > 366:
            raise ValueError("period too long")
        if match[2].startswith("месяц"):
            return shift_month(today, n)
        return today + timedelta(days=n * (7 if match[2].startswith("недел") else 1))
    if re.search(r"\bдо\s+кон\w*\s+месяца\b", text):
        return shift_month(today.replace(day=1), 1) - timedelta(days=1)
    if re.search(r"\b(?:дат\w*|заданн\w*|указанн\w*|период\w*|до|через|сегодня|вчера)\b", text):
        raise ValueError("missing or unsupported horizon")
    return shift_month(today.replace(day=1), 1) - timedelta(days=1)


def lexical_cue(word):
    if SEARCH.match(word):
        return Intent.SEARCH
    if REPEAT.match(word):
        return Intent.REPEAT
    if word.isalpha() and len(word) >= 4:
        for action in sorted(KNOWN_ACTIONS):
            if (abs(len(word) - len(action)) <= 1
                    and SequenceMatcher(None, word, action).ratio() >= .80):
                return Intent.SEARCH if SEARCH.match(action) else Intent.REPEAT
    return None


def date_value(text):
    if "-" in text:
        return date.fromisoformat(text)
    day, month, year = map(int, text.split("."))
    return date(year, month, day)


def month_number(text):
    return next(i for i, prefix in enumerate(MONTHS, 1) if text.startswith(prefix))


def month_range(year, month):
    return date(year, month, 1), date(year, month, calendar.monthrange(year, month)[1])


def extract_period(text, today):
    for pattern, dates in (
        (rf"\bс\s+({DAY})\s+(?:по|до)\s+({DAY})(?!\d)", lambda m: (date_value(m[1]), date_value(m[2]))),
        (rf"\bс\s+(\d{{1,2}})\s+по\s+(\d{{1,2}})\s+({MONTH})(?:\s+(\d{{4}}))?\b",
         lambda m: tuple(date(int(m[4] or today.year), month_number(m[3]), int(m[i])) for i in (1, 2))),
        (rf"\b(?:за|от|на|период)\s+({DAY})(?!\d)", lambda m: (date_value(m[1]),) * 2),
        (rf"\b(?:за|от|на)\s+(\d{{1,2}})\s+({MONTH})(?:\s+(\d{{4}}))?\b",
         lambda m: (date(int(m[3] or today.year), month_number(m[2]), int(m[1])),) * 2),
        (rf"\b(?:за|в)\s+({MONTH})(?:\s+(\d{{4}})(?:\s+года)?)?\b",
         lambda m: month_range(int(m[2] or today.year), month_number(m[1]))),
        (r"\bза\s+(?:этот|текущий)\s+месяц\b", lambda m: (today.replace(day=1), today)),
        (r"\bза\s+(?:последнюю\s+)?неделю\b", lambda m: (today - timedelta(days=6), today)),
        (r"\bза\s+(?:последний\s+)?месяц\b", lambda m: (today - timedelta(days=29), today)),
    ):
        if match := re.search(pattern, text):
            start, end = dates(match)
            if start > end:
                raise ValueError("Начало периода должно быть раньше окончания.")
            return match.span(), start, end

    if match := re.search(r"\bза\s+(?:(?:последни\w*|прошедши\w*)\s+)?(\d{1,4})\s+(д(?:ень|ня|ней)|недел\w*)\b", text):
        count = int(match[1]) * (7 if match[2].startswith("недел") else 1)
        if not 1 <= count <= 3660:
            raise ValueError("Укажите период от 1 до 3660 дней.")
        return match.span(), today - timedelta(days=count - 1), today
    if match := re.search(r"\b(?:за\s+)?(?:прошл(?:ый|ую)\s+(месяц|неделю)|сегодня|вчера|позавчера)\b", text):
        if match[1] == "месяц":
            end = today.replace(day=1) - timedelta(days=1)
            start = end.replace(day=1)
        elif match[1] == "неделю":
            end = today - timedelta(days=today.weekday() + 1)
            start = end - timedelta(days=6)
        else:
            start = end = today - timedelta(days=2 if "позавчера" in match[0] else int("вчера" in match[0]))
        return match.span(), start, end
    return None


def parse_message(message, classifier, today=None):
    text = normalize(message).strip(" .!")
    exact = {"да": Intent.CONFIRM, "подтвердить в симуляции": Intent.CONFIRM, "подтверждаю": Intent.CONFIRM,
             "нет": Intent.CANCEL, "отмена": Intent.CANCEL, "отмени": Intent.CANCEL}
    if text in exact:
        return Command(exact[text], explicit=True)
    if text == "использовать выбранный счет":
        return Command(Intent.ACCOUNT, explicit=True)

    # A correction such as «не повторяй, а покажи…» supersedes the first clause.
    corrected = re.split(r"[,;]\s*(?:а\s+|лучше\s+|вместо\s+этого\s+)", text, maxsplit=1)
    if len(corrected) == 2 and (FORECAST.search(corrected[1]) or
                               any(lexical_cue(w) for w in WORD.findall(corrected[1])[:3])):
        text = corrected[1]
    words = WORD.findall(QUOTED.sub(" ", text))
    cues = {cue for word in words if (cue := lexical_cue(word))}
    if not cues and re.match(r"^(?:почему\b|объясн\w*\b|поясн\w*\b|обосну\w*\b|откуда\b)", text):
        return Command(Intent.WHY, explicit=True)
    if re.search(r"\b(?:курс\w*\s+валют|погод\w*|цен\w+\s+акци\w*)\b", text):
        return Command(clarification="Доступны поиск, повтор платежа и прогноз остатка по счёту.")
    if FORECAST.search(text):
        if Intent.REPEAT in cues or re.search(r"\bне\s+(?:надо|нужен|делай|показывай)", text):
            return Command(clarification="Уточните один запрос. Можно запросить прогноз остатка или повтор платежа.")
        return Command(Intent.FORECAST, explicit=True)
    references = bool(re.search(r"\b(?:этот|эту|его|ее|тот же|ту же|найденн\w*|показанн\w*)\b", text))
    if (any(EDIT.match(w) for w in words)
            or re.search(r"\b(?:нов\w+\s+(?:платеж|перевод)|с\s+другой\s+суммой|на\s+другую\s+сумму)\b", text)):
        return Command(clarification="Доступен повтор исполненного платежа по его реквизитам. Для поиска укажите сумму или период.")
    if len(cues) > 1 or ("или" in words and (cues or any(PAYMENT.match(word) for word in words))):
        return Command(clarification="Уточните один запрос или одного поставщика.")
    if "не" in words or any(UNSUPPORTED.match(word) for word in words):
        return Command(clarification="Доступны поиск, повтор исполненного платежа и объяснение результата.")

    # Remove quoted names before parsing amounts, periods and action words.
    quoted = QUOTED.search(text)
    residual = QUOTED.sub(" ", text)
    try:
        period = extract_period(residual, today or datetime.now(ZoneInfo("Europe/Minsk")).date())
    except (ValueError, OverflowError):
        return Command(clarification="Уточните период. Например, «с 18.11.2026 по 20.11.2026».")
    start = end = None
    if period:
        (a, b), start, end = period
        residual = residual[:a] + " " + residual[b:]
    elif re.search(
        r"\b(?:период\b|(?:с|по|от)\s+\d|за\s+(?:\d|прошл|последн|пару\b|несколько\b|квартал|год|месяц|недел))",
        residual,
    ) and not re.search(r"\b(?:за|от)\s+\d{9}\b", residual):
        return Command(clarification="Уточните период датами или числом дней.")

    amounts = list(AMOUNT_WITH_CURRENCY.finditer(residual))
    if len(amounts) > 1:
        return Command(clarification="Укажите одну сумму для поиска.")
    monet = amounts[0] if amounts else AMOUNT_WITH_MARKER.search(residual)
    amount = currency = None
    if monet:
        value = Decimal(re.sub(r"\s+", "", monet["amount"]).replace(",", "."))
        if value <= 0 or value >= Decimal("1000000000000"):
            return Command(clarification="Укажите положительную сумму меньше триллиона, например 1 250,00 BYN.")
        amount = int(value * 100)
        suffix = monet.groupdict().get("currency")
        currency = DEMO_CURRENCIES[suffix.split()[-1]] if suffix else None
        residual = residual[:monet.start()] + " " + residual[monet.end():]
    elif re.search(r"\bсумм[ауеы]\s*[:=]?\s*-?\d", residual):
        return Command(clarification="Укажите сумму с точностью до двух знаков после запятой.")

    unp = UNP.search(residual)
    if unp:
        supplier = unp["unp"]
    elif quoted:
        supplier = quoted[1].strip()
    else:
        supplier = " ".join(
            word for word in WORD.findall(residual)
            if word not in FILLERS and not any(regex.match(word) for regex in (PAYMENT, RECENT, COUNTERPARTY))
            and lexical_cue(word) is None
        )
    query = PaymentQuery(supplier or None, amount_minor=amount, currency=currency,
                         date_from=start.isoformat() if start else None, date_to=end.isoformat() if end else None)
    if cues:
        return Command(next(iter(cues)), query, references, explicit=True)
    intent = Intent(classifier.predict(text))
    if intent == Intent.WHY:
        # Keep names such as «Причина» eligible as supplier replies in an active dialog.
        explicit = bool(re.search(r"\b(?:почему|объясн\w*|поясн\w*|обосну\w*|откуда)\b", text))
        return Command(intent, query, explicit=explicit)
    return Command(intent, query, references)
