import calendar
from datetime import date, datetime
from zoneinfo import ZoneInfo


def minsk_today():
    return datetime.now(ZoneInfo("Europe/Minsk")).date()


def shift_month(day, months, anchor=None):
    year, month = divmod(day.year * 12 + day.month - 1 + months, 12)
    return date(year, month + 1, min(anchor or day.day, calendar.monthrange(year, month + 1)[1]))
