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
    NEW = "new"
    CLARIFY = "clarify"
    OTHER = "other"


@dataclass(frozen=True)
class PaymentQuery:
    supplier: str | None = None
    document_id: str | None = None
    amount_minor: int | None = None
    currency: str | None = None
    date_from: str | None = None
    date_to: str | None = None
    before_id: str | None = None
    repeat_after: bool | None = None
    selected_only: bool | None = None
    purpose: str | None = None

    def merge(self, update):
        return replace(self, **{field.name: getattr(update, field.name) for field in fields(update)
                                if getattr(update, field.name) is not None})

    def filters(self):
        params = {"amountMinor": self.amount_minor, "currency": self.currency,
                  "dateFrom": self.date_from, "dateTo": self.date_to, "beforeId": self.before_id}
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


SEARCH = re.compile(r"(най[дт]|наид|ищ|поищ|поиск|покаж|показ|посмотр|смотр|глян|разыщ|отыщ|провер|достан|подним|сверь)")
REPEAT = re.compile(r"(повтор|дублир|продублир|воспроизвед|скопир|снова|опять)")
PAYMENT = re.compile(r"(плат[её]?[жш]|оплат|заплат|перевод|перечисл|транзакц|операц|платил|поручен|проводк|квитанц)")
RECENT = re.compile(r"(последн|предыдущ|прежн|недавн|прошл|крайн|свеж|ласт$)")
COUNTERPARTY = re.compile(r"(поставщик|контрагент|получател|компани|организаци)")
EDIT = re.compile(r"(поменя|измени|изменить|замени|исправ|отредакт|установи)")
UNSUPPORTED = re.compile(r"(кредит|ипотек|депозит|инвестици|парол|погод|пицц|реклам)")
NEW_ACTION = re.compile(r"\b(?:переведи|перечисли|отправь|перекинь|заплати|оплати|выпиши|оформи)\b")
TRANSFER_OBJECT = re.compile(r"\b(?:деньг\w*|денег|средств\w*|платеж\w*|счет\w*|поставщик\w*|это|\d+)\b")
EARLIER = re.compile(r"^(?:а\s+)?(?:предыдущ\w*|предшествующ\w*|раньше|более ранн\w*)(?:\s+(?:платеж\w*|операци\w*|документ\w*))?$")
SEQUENCE = re.compile(r"\s+(?:и(?:\s+затем)?|а\s+потом)\s+повтори\s+(?:его|этот\s+платеж|эту\s+операцию)$")
SELECTED = re.compile(r"\b(?:по|с|на)\s+(?:(?:этот|этого|этом)|(?:выбранн|текущ|активн)\w*)\s+счет\w*\b")
SUPPORT = "Доступны поиск, повтор исполненного платежа, прогноз остатка по счёту и объяснение результата."
KNOWN_ACTIONS = {"найди", "поищи", "покажи", "покажите", "посмотри", "повтори", "скопируй", "дублируй"}
FILLERS = frozenset("""а бы в во о об для из и мне мы наш нашу наши нашему нашим от по пожалуйста про
    прошу хочу можно надо нужно интересует давай дай смогли сможешь какой какую какая как когда где
    был была было были у что самый сведения опять тогда лучше теперь вместо в пользу за на
    этот эту это тот ту то его ее они их же раз еще сведения информацию историю
    выписке выписку архиве архив быстро через поручение последний платеж поставщику унп сумму сумма
    перечисли отправь переведи перекинь заплати оплати выпиши оформи новый новое нового новому
    идут деньги денег средств средства счет счета счету еще раз уже исполненный совершенный
    исполненную проведенный завершенную номер дату начисление""".split())
DEMO_CURRENCIES = {"byn": "BYN", "руб": "BYN", "рубль": "BYN", "рубля": "BYN", "рублей": "BYN",
                   "usd": "USD", "доллар": "USD", "доллара": "USD", "долларов": "USD",
                   "eur": "EUR", "евро": "EUR", "rub": "RUB"}
CURRENCY = r"(?:белорусских\s+)?(?:" + "|".join(sorted(DEMO_CURRENCIES, key=len, reverse=True)) + r")(?!\w)"
AMOUNT = r"-?\d{1,12}(?:[ \u00a0\u202f]\d{3})*(?:[,.]\d{1,2})?"
AMOUNT_WITH_CURRENCY = re.compile(rf"(?<![\d.,-])(?P<amount>{AMOUNT})\s*(?P<currency>{CURRENCY})")
AMOUNT_WITH_MARKER = re.compile(rf"\b(?:на\s+|сумм[ауеы]\s*[:=]?\s*)(?P<amount>{AMOUNT})(?![\d.,])")
UNP = re.compile(r"\b(?:унп\s*[:№]?\s*)?(?P<unp>\d{9})\b")
QUOTED = re.compile(r"""[«"“„]([^»"”]{1,120})[»"”]""")
PURPOSE = re.compile(r"\bназначени[её](?:\s+плат[её]жа)?\s*[:=]\s*(.*)$", re.IGNORECASE | re.DOTALL)
WORD = re.compile(r"[^\W_]+(?:[-&][^\W_]+)*")
MONTHS = ("январ", "феврал", "март", "апрел", "ма", "июн", "июл", "август", "сентябр",
          "октябр", "ноябр", "декабр")
MONTH = "(?:" + "|".join(f"{base}[а-я]*" if base != "ма" else "май|мая|мае" for base in MONTHS) + ")"
DAY = r"(?:\d{4}-\d{2}-\d{2}|\d{1,2}\.\d{1,2}\.\d{4})"
FORECAST = re.compile(
    r"\b(?:прогн[оа]з\w*|спрогноз\w*|хватит\s+ли|(?:не\s+)?хват\w+\s+(?:денег|средств)|"
    r"остан(?:ется|утся)|законч(?:атся|ится)\s+(?:деньги|средства)|"
    r"(?:регулярн\w*|предстоящ\w*|будущ\w*)\s+(?:расход\w*|списан\w*|платеж\w*)|предстоит\s+оплатить|"
    r"что\s+(?:мне\s+)?(?:надо|нужно)\s+будет\s+оплатить|кассов\w*\s+разрыв|"
    r"денежн\w*\s+(?:просад\w*|подушк\w*|резерв\w*|разрыв\w*))\b"
)
FORECAST_WHY = re.compile(r"(как.*посчитал|откуда.*цифр|операци\w*.*учит\w*|почему|объясн|поясн)")
FORECAST_PERIOD = re.compile(rf"\b(?:до\s+|к\s+|через\s+|на\s+)?(?:{DAY}|завтра|послезавтра|"
                             rf"\d{{1,2}}\s+(?:{MONTH})(?:\s+\d{{4}})?|"
                             r"(?:заданн\w*|указанн\w*)\s+дат\w*|"
                             r"кон\w*\s+месяца|следующ\w*\s+(?:месяц\w*|недел\w*)|"
                             r"(?:через|на)\s+(?:\d+\s+)?(?:дн\w*|день|недел\w*|месяц\w*))\b")


def normalize(text):
    return text.casefold().replace("ё", "е").replace("−", "-")


AMOUNT_WORDS = {
    "ноль": 0, "один": 1, "одна": 1, "одну": 1, "два": 2, "две": 2, "три": 3,
    "четыре": 4, "пять": 5, "шесть": 6, "семь": 7, "восемь": 8, "девять": 9,
    "десять": 10, "одиннадцать": 11, "двенадцать": 12, "тринадцать": 13, "четырнадцать": 14,
    "пятнадцать": 15, "шестнадцать": 16, "семнадцать": 17, "восемнадцать": 18, "девятнадцать": 19,
    "двадцать": 20, "тридцать": 30, "сорок": 40, "пятьдесят": 50, "шестьдесят": 60,
    "семьдесят": 70, "восемьдесят": 80, "девяносто": 90, "сто": 100, "двести": 200,
    "триста": 300, "четыреста": 400, "пятьсот": 500, "шестьсот": 600, "семьсот": 700,
    "восемьсот": 800, "девятьсот": 900, "полторы": Decimal("1.5"),
}
WEEKDAYS = ("понедельник", "вторник", "сред", "четверг", "пятниц", "суббот", "воскресень")
WEEKDAY = re.compile(r"\b(?:до|к|в|на)\s+(" + "|".join(base + r"\w*" for base in WEEKDAYS) + r")\b")
COUNT_WORDS = {word: value for word, value in AMOUNT_WORDS.items() if type(value) is int and value <= 20}
COUNT_WORDS.update({"пару": 2, "трое": 3, "четверо": 4})
ORDINAL_DAYS = dict(zip(
    ("первого второго третьего четвертого пятого шестого седьмого восьмого девятого "
     "десятого одиннадцатого двенадцатого тринадцатого четырнадцатого пятнадцатого "
     "шестнадцатого семнадцатого восемнадцатого девятнадцатого двадцатого").split(), range(1, 21)))
ORDINAL_DAY = r"(?:двадцать\s+(?:" + "|".join(list(ORDINAL_DAYS)[:9]) + r")|тридцать\s+первого|тридцатого|" + "|".join(ORDINAL_DAYS) + r")"
WORDS_DATE = re.compile(rf"\b({ORDINAL_DAY})(?:\s+({MONTH})(?:\s+(\d{{4}}))?)?\b")
NAMED_DATE = re.compile(rf"\b(\d{{1,2}})\s+({MONTH})(?:\s+(\d{{4}}))?\b")
MONTH_END = re.compile(rf"\b(?:[вк]\s+конце|(?:до|к)\s+конц[ау])\s+({MONTH})\b")
PARTIAL_DATE = re.compile(r"\b(?:до|к|на)\s+(\d{1,2})\.(\d{1,2})(?![.\d])")

RELATIVE_DAYS = re.compile(
    r"\b(?:через|на)\s+(?:(\d{1,4}|" + "|".join(COUNT_WORDS) + r")\s+)?"
    r"(день|дня|дней|сут(?:ки|ок)|недел\w*|месяц\w*)\b"
)
THOUSANDS = {"тысяча", "тысячу", "тысячи", "тысяч"}
WORD_MONEY = re.compile(
    r"\b(?P<amount>(?:минус\s+)?(?:(?:" + "|".join(sorted(AMOUNT_WORDS.keys() | THOUSANDS))
    + rf")\s+){{1,6}})(?P<currency>{CURRENCY})"
)


def word_value(text):
    sign = -1 if text.startswith("минус ") else 1
    total = group = 0
    previous = 1000
    for token in text.removeprefix("минус ").split():
        if token in THOUSANDS:
            if total:
                raise ValueError("Повторяющийся разряд суммы.")
            total, group, previous = (group or 1) * 1000, 0, 1000
        else:
            value = AMOUNT_WORDS[token]
            scale = 100 if value >= 100 else 10 if value >= 10 else 1
            if scale >= previous or (10 <= group % 100 < 20):
                raise ValueError("Неоднозначная сумма словами.")
            group, previous = group + value, scale
    return sign * (total + group)


def extract_money(text, payment_slots):
    text = re.sub(r"\bминус\s+(?=\d)", "-", text)
    text = re.sub(r"([$€])\s*(\d+(?:[,.]\d{1,2})?)",
                  lambda m: m[2] + (" usd" if m[1] == "$" else " eur"), text)
    text = text.replace("$", " usd").replace("€", " eur")
    amounts = sorted((*AMOUNT_WITH_CURRENCY.finditer(text), *WORD_MONEY.finditer(text)),
                     key=lambda match: match.start())
    if len(amounts) > 1:
        raise ValueError("Укажите одну сумму.")
    monet = amounts[0] if amounts else AMOUNT_WITH_MARKER.search(text)
    if not monet and payment_slots:
        monet = re.search(rf"(?<![\w.,-])(?P<amount>{AMOUNT})(?![\w.,-])", UNP.sub(lambda m: " "*len(m[0]), text))
    if not monet:
        if re.search(rf"\bсумм[ауеы]\s*[:=]?\s*-?\d|\d\s*{CURRENCY}", text):
            raise ValueError("Укажите сумму с точностью до двух знаков после запятой.")
        only_currency = re.fullmatch(rf"(?:только\s+)?(?:в\s+)?({CURRENCY})(?:\s+сша)?", text.strip(" ?!."))
        currency = DEMO_CURRENCIES[only_currency[1].split()[-1]] if only_currency else None
        return None, currency, "" if currency else text
    raw_amount = monet["amount"]
    value = (Decimal(re.sub(r"\s+", "", raw_amount).replace(",", "."))
             if raw_amount.lstrip("-")[0].isdecimal() else word_value(raw_amount))
    if value <= 0 or value >= Decimal("1000000000000"):
        raise ValueError("Укажите положительную сумму меньше триллиона, например 1 250,00 BYN.")
    suffix = monet.groupdict().get("currency")
    currency = DEMO_CURRENCIES[suffix.split()[-1]] if suffix else None
    return int(value * 100), currency, text[:monet.start()] + " " + text[monet.end():]


def forecast_period_reply(message):
    text = normalize(message).strip(" .?!")
    text = re.sub(r"^(?:(?:а|тогда)\s+)?(?:если\s+(?:(?:посмотреть|посчитать|взять)\s+)?)?", "", text)
    date_phrase = re.sub(r"^(?:до|к|на)\s+", "", text).removesuffix(" числа")
    return bool(FORECAST_PERIOD.fullmatch(text) or RELATIVE_DAYS.fullmatch(text) or WEEKDAY.fullmatch(text)
                or PARTIAL_DATE.fullmatch(text) or WORDS_DATE.fullmatch(date_phrase)
                or MONTH_END.fullmatch(text)
                or re.fullmatch(r"(?:до|к)\s+конц[ау]\s+квартала|через полторы недели", text))


def forecast_horizon(message, today):
    text = normalize(message)
    if match := re.search(rf"\b({DAY})\b", text):
        return date_value(match[1])
    if match := NAMED_DATE.search(text):
        return future_day(today, int(match[1]), month_number(match[2]), match[3])
    if match := PARTIAL_DATE.search(text):
        return future_day(today, int(match[1]), int(match[2]))
    if (match := WORDS_DATE.search(text)) and (match[2] or
            re.search(r"(?:до|к|на)\s*$", text[:match.start()]) or text[match.end():].startswith(" числа")):
        words = match[1].split()
        day = ORDINAL_DAYS.get(words[-1], 30)
        if len(words) == 2:
            day += {"двадцать": 20, "тридцать": 30}[words[0]]
        return future_day(today, day, month_number(match[2]) if match[2] else None, match[3])
    if match := MONTH_END.search(text):
        month = month_number(match[1])
        year = today.year + (month < today.month)
        return shift_month(date(year, month, 1), 1) - timedelta(days=1)
    if re.search(r"\b(?:до|к)\s+конц[ау]\s+квартала\b", text):
        start = today.replace(month=((today.month - 1) // 3) * 3 + 1, day=1)
        return shift_month(start, 3) - timedelta(days=1)
    if re.search(r"\bчерез полторы недели\b", text):
        return today + timedelta(days=11)
    if match := WEEKDAY.search(text):
        weekday = next(index for index, stem in enumerate(WEEKDAYS) if match[1].startswith(stem))
        return today + timedelta(days=(weekday - today.weekday()) % 7 or 7)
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
    if match := RELATIVE_DAYS.search(text):
        count = match[1] or "1"
        n = int(count) if count.isdecimal() else COUNT_WORDS[count]
        if n > 366:
            raise ValueError("period too long")
        if match[2].startswith("месяц"):
            return shift_month(today, n)
        return today + timedelta(days=n * (7 if match[2].startswith("недел") else 1))
    if re.search(r"\bдо\s+кон\w*\s+месяца\b", text):
        return shift_month(today.replace(day=1), 1) - timedelta(days=1)
    if re.search(r"\b(?:дат\w*|заданн\w*|указанн\w*|период\w*|горизонт\w*|квартал\w*|суток|"
                 r"до|через|сегодня|вчера)\b", text):
        raise ValueError("missing or unsupported horizon")
    return shift_month(today.replace(day=1), 1) - timedelta(days=1)


def future_day(today, day, month=None, year=None):
    if year:
        return date(int(year), month, day)
    if not 1 <= day <= 31 or month is not None and not 1 <= month <= 12:
        raise ValueError("Некорректная дата.")
    first = today.replace(day=1) if month is None else date(today.year, month, 1)
    for offset in range(5 if month is None else 9):
        candidate = shift_month(first, offset if month is None else offset * 12)
        try:
            candidate = candidate.replace(day=day)
        except ValueError:
            continue
        if candidate >= today:
            return candidate
    raise ValueError("Дата не существует.")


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


def parse_message(message, classifier, today=None, payment_slots=False):
    purpose = PURPOSE.search(message)
    if purpose and not (payment_slots or NEW_ACTION.search(normalize(message[:purpose.start()]))):
        purpose = None
    text = normalize(message[:purpose.start()] if purpose else message).strip(" .!;,")
    exact = {"да": Intent.CONFIRM, "подтвердить в симуляции": Intent.CONFIRM, "подтверждаю": Intent.CONFIRM,
             "нет": Intent.CANCEL, "отмена": Intent.CANCEL, "отмени": Intent.CANCEL}
    if text in exact:
        return Command(exact[text], explicit=True)
    if re.fullmatch(r"нет[\s,]+отмена", text):
        return Command(Intent.CANCEL, explicit=True)
    if text == "использовать выбранный счет":
        return Command(Intent.ACCOUNT, explicit=True)

    # A correction such as «не повторяй, а покажи…» supersedes the first clause.
    corrected = re.split(r"[,;]\s*(?:а\s+|лучше\s+|вместо\s+этого\s+)", text, maxsplit=1)
    if len(corrected) == 2 and (FORECAST.search(corrected[1]) or NEW_ACTION.search(corrected[1]) or
                               any(lexical_cue(w) for w in WORD.findall(corrected[1])[:3])):
        text = corrected[1]
    if EARLIER.fullmatch(text.strip("?")):
        return Command(Intent.CLARIFY, explicit=True)
    sequence = SEQUENCE.search(text.strip("?"))
    if sequence:
        text = text[:sequence.start()]
    selected = bool(SELECTED.search(text))
    text = SELECTED.sub(" ", text)
    words = WORD.findall(QUOTED.sub(" ", text))
    cues = {cue for word in words if (cue := lexical_cue(word))}
    if not cues and re.match(r"^(?:почему\b|объясн\w*\b|поясн\w*\b|обосну\w*\b|откуда\b)", text):
        return Command(Intent.WHY, explicit=True)
    if re.search(r"\b(?:курс\w*\s+валют|погод\w*|цен\w+\s+акци\w*)\b", text):
        return Command(clarification="Доступны поиск, повтор платежа и прогноз остатка по счёту.")
    finance = re.search(r"\b(?:денег|деньг\w*|средств\w*|баланс\w*|остат\w*|бюджет\w*|"
                        r"счет\w*|оплат\w*|списан\w*|расход\w*|трат\w*|платеж\w*|кассов\w*|"
                        r"денежн\w*)\b", text)
    forecast_suffix = re.search(r"\bпрогноз\s+(.+)$", text)
    forecast_only = re.fullmatch(r"(?:(?:нужен|покажи|покажите|дай|сделай)\s+)?прогноз\s*\??", text)
    forecast_with_period = forecast_suffix and forecast_period_reply(forecast_suffix[1])
    if FORECAST.search(text) and (finance or forecast_only or forecast_with_period):
        if Intent.REPEAT in cues or re.search(r"\bне\s+(?:надо|нужен|делай|показывай)", text):
            return Command(clarification="Уточните один запрос. Можно запросить прогноз остатка или повтор платежа.")
        return Command(Intent.FORECAST, explicit=True)
    references = bool(re.search(r"\b(?:этот|эту|его|ее|тот же|ту же|найденн\w*|показанн\w*)\b", text))
    if (any(EDIT.match(w) for w in words)
            or re.search(r"\b(?:с\s+другой\s+суммой|на\s+другую\s+сумму)\b", text)
            or re.match(r"^(?:да|подтверждаю)\s*[,;]", text)):
        return Command(clarification="Исполненный платёж можно повторить по его реквизитам. "
                                     "Для другой суммы подготовьте новый платёж.")
    if len(cues) > 1 or ("или" in words and (cues or NEW_ACTION.search(text)
                                           or any(PAYMENT.match(word) for word in words))):
        return Command(clarification="Уточните один запрос или одного поставщика.")
    inferred = Intent(classifier.predict(text))
    if inferred == Intent.FORECAST and finance and Intent.REPEAT not in cues and not NEW_ACTION.search(text):
        return Command(Intent.FORECAST, explicit=True)
    bank_subject = (TRANSFER_OBJECT.search(text) or any(PAYMENT.match(word) for word in words)
                    or re.search(r"\b(?:баланс\w*|остат\w*|трат\w*|бюджет\w*|унп|byn|usd|eur|евро)\b", text))
    if not (bank_subject or references or selected):
        if inferred in (Intent.SEARCH, Intent.FORECAST, Intent.NEW, Intent.REPEAT):
            inferred = Intent.OTHER
        if len(words) > 1:
            cues.clear()
    if inferred == Intent.CANCEL and not cues and not re.search(r"\b(?:но|однако|или)\b", text):
        return Command(Intent.CANCEL, explicit=True)
    if "не" in words or any(UNSUPPORTED.match(word) for word in words):
        return Command(clarification=SUPPORT)
    new_payment = not cues and bool(
        (NEW_ACTION.search(text) and TRANSFER_OBJECT.search(text))
        or re.match(r"^(?:заплати|уплати|оплати)\b", text)
        or re.search(r"\bнов\w+\s+(?:платеж|перевод|оплат)", text)
    )

    # Remove quoted names before parsing amounts, periods and action words.
    quoted = QUOTED.search(text)
    residual = QUOTED.sub(" ", text)
    try:
        period = extract_period(residual, today or datetime.now(ZoneInfo("Europe/Minsk")).date())
        if period is None and (bare_date := re.fullmatch(rf"\s*({DAY})\s*\??", residual)):
            period = (bare_date.span(), date_value(bare_date[1]), date_value(bare_date[1]))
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

    try:
        amount, currency, residual = extract_money(residual, payment_slots or new_payment or inferred == Intent.NEW)
    except ValueError as error:
        return Command(Intent.NEW if new_payment or payment_slots else Intent.OTHER,
                       explicit=new_payment, clarification=str(error))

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
                         date_from=start.isoformat() if start else None, date_to=end.isoformat() if end else None,
                         repeat_after=True if sequence else None, selected_only=True if selected else None,
                         purpose=purpose[1].strip() if purpose else None)
    if cues:
        intent = next(iter(cues))
        if intent == Intent.REPEAT and amount is not None:
            return Command(clarification="Повтор сохраняет исходную сумму. Для другой суммы подготовьте новый платёж.")
        if sequence and intent != Intent.SEARCH:
            return Command(clarification="Сначала уточните, какой платёж нужно найти.")
        return Command(intent, query, references, explicit=True)
    if new_payment:
        return Command(Intent.NEW, query, explicit=True)
    if inferred == Intent.NEW and NEW_ACTION.search(text):
        return Command(Intent.NEW, query, explicit=True)
    if inferred == Intent.REPEAT and amount is not None:
        return Command(clarification="Для повтора нужна исходная сумма. Изменение суммы в повторе недоступно.")
    if inferred == Intent.WHY:
        # Keep names such as «Причина» eligible as supplier replies in an active dialog.
        explicit = bool(re.search(r"\b(?:почему|объясн\w*|поясн\w*|обосну\w*|откуда)\b", text))
        return Command(inferred, query, explicit=explicit)
    return Command(inferred, query, references)
