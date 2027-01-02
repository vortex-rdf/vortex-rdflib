"""XML Schema's dateTimes and dates: their lexical forms, the instants they
name and the partial order of those."""

import re
from decimal import Decimal

from ..terms import LITERAL, XSD, TermView
from .errors import ERROR

XSD_DATETIME = XSD + "dateTime"
XSD_DATE = XSD + "date"


_DATETIME_LEX = re.compile(
    r"(-?(?:[1-9][0-9]{3,}|0[0-9]{3}))-([0-9]{2})-([0-9]{2})"
    r"T([0-9]{2}):([0-9]{2}):([0-9]{2}(?:\.[0-9]+)?)(Z|[+-][0-9]{2}:[0-9]{2})?"
)
_DATE_LEX = re.compile(
    r"(-?(?:[1-9][0-9]{3,}|0[0-9]{3}))-([0-9]{2})-([0-9]{2})(Z|[+-][0-9]{2}:[0-9]{2})?"
)
#: How far a value without a timezone can lie from UTC: 14 hours each way.
_FOURTEEN_HOURS = 14 * 3600


def _days_from_civil(year: int, month: int, day: int) -> int:
    """Days since 1970-01-01 of a proleptic Gregorian date (any year)."""
    year -= month <= 2
    era = (year if year >= 0 else year - 399) // 400
    yoe = year - era * 400
    doy = (153 * (month + (-3 if month > 2 else 9)) + 2) // 5 + day - 1
    doe = yoe * 365 + yoe // 4 - yoe // 100 + doy
    return era * 146097 + doe - 719468


def _month_days(year: int, month: int) -> int:
    if month == 2:
        return 29 if year % 4 == 0 and (year % 100 != 0 or year % 400 == 0) else 28
    return 30 if month in (4, 6, 9, 11) else 31


def _timezone_seconds(tz: str | None):
    """A timezone's offset in seconds, ``None`` for none, or ``ERROR``."""
    if tz is None:
        return None
    if tz == "Z":
        return 0
    hours, minutes = int(tz[1:3]), int(tz[4:6])
    if minutes > 59 or hours > 14 or (hours == 14 and minutes):
        return ERROR
    offset = hours * 3600 + minutes * 60
    return -offset if tz[0] == "-" else offset


def _instant(year, month, day, hour, minute, second: Decimal, tz):
    """``(seconds, has_timezone)``: seconds since the epoch, in UTC when the
    value has a timezone, else as local time; ``None`` for an invalid date."""
    if not 1 <= month <= 12 or not 1 <= day <= _month_days(year, month):
        return None
    if hour == 24:
        if minute or second:
            return None
    elif hour > 23 or minute > 59 or second >= 60:
        return None
    offset = _timezone_seconds(tz)
    if offset is ERROR:
        return None
    seconds = Decimal(_days_from_civil(year, month, day) * 86400 + hour * 3600 + minute * 60)
    seconds += second
    if offset is not None:
        seconds -= offset
    return seconds, offset is not None


def datetime_value(view: TermView):
    m = None if view.lex is None else _DATETIME_LEX.fullmatch(view.lex)
    if m is None:
        return None
    year, month, day, hour, minute = (int(g) for g in m.group(1, 2, 3, 4, 5))
    return _instant(year, month, day, hour, minute, Decimal(m.group(6)), m.group(7))


def date_value(view: TermView):
    m = None if view.lex is None else _DATE_LEX.fullmatch(view.lex)
    if m is None:
        return None
    year, month, day = (int(g) for g in m.group(1, 2, 3))
    return _instant(year, month, day, 0, 0, Decimal(0), m.group(4))


def instant_order(a, b):
    """-1, 0 or 1 for two ``(seconds, has_timezone)`` instants, or ``ERROR``
    when XML Schema leaves them unordered: one has a timezone, the other
    does not, and they lie within 14 hours of each other."""
    (sa, tza), (sb, tzb) = a, b
    if tza == tzb:
        return (sa > sb) - (sa < sb)
    if tza:
        if sa < sb - _FOURTEEN_HOURS:
            return -1
        if sa > sb + _FOURTEEN_HOURS:
            return 1
        return ERROR
    if sa + _FOURTEEN_HOURS < sb:
        return -1
    if sa - _FOURTEEN_HOURS > sb:
        return 1
    return ERROR


def midnight(date: TermView):
    """A date's cast to xsd:dateTime (XPath): its day's midnight, in its
    timezone."""
    m = _DATE_LEX.fullmatch(date.lex)
    if m is None:  # literal_value reads no other date
        return ERROR
    year, month, day, tz = m.groups()
    return TermView(LITERAL, f"{year}-{month}-{day}T00:00:00{tz or ''}", dt=XSD_DATETIME)
