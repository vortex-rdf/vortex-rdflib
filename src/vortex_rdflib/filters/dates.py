"""XML Schema's dateTimes and dates: their lexical forms, the instants they
name and the partial order of those, and their components (§17.4.5)."""

import re
from decimal import Decimal
from typing import NamedTuple

from ..terms import LITERAL, XSD, TermView
from .errors import ERROR

XSD_DATETIME = XSD + "dateTime"
XSD_DATE = XSD + "date"
XSD_DAY_TIME_DURATION = XSD + "dayTimeDuration"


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


class Components(NamedTuple):
    """What a dateTime or a date is made of, in its own timezone: ``offset``
    is that timezone in seconds, ``None`` without one."""

    year: int
    month: int
    day: int
    hour: int = 0
    minute: int = 0
    second: Decimal = Decimal(0)
    offset: int | None = None


def components(view: TermView) -> Components | None:
    """The components of a well-typed dateTime or date (F&O §10.5), ``None``
    for any other term. The end of a day, ``24:00:00``, is the next one's
    midnight, as its value is."""
    if view.dt == XSD_DATE and date_value(view) is not None:
        m = _DATE_LEX.fullmatch(view.lex)
        assert m is not None, "a date's value is read from its lexical form"
        year, month, day, tz = m.groups()
        return Components(int(year), int(month), int(day), offset=_timezone_seconds(tz))
    if view.dt != XSD_DATETIME or datetime_value(view) is None:
        return None
    m = _DATETIME_LEX.fullmatch(view.lex)
    assert m is not None, "a dateTime's value is read from its lexical form"
    year, month, day, hour, minute = (int(g) for g in m.group(1, 2, 3, 4, 5))
    if hour == 24:
        hour, day = 0, day + 1
        if day > _month_days(year, month):
            month, day = month + 1, 1
            if month > 12:
                year, month = year + 1, 1
    offset = _timezone_seconds(m.group(7))
    return Components(year, month, day, hour, minute, Decimal(m.group(6)), offset)


def _clock(offset: int) -> tuple[str, int, int]:
    """A timezone's sign, hours and minutes."""
    hours, minutes = divmod(abs(offset) // 60, 60)
    return "-" if offset < 0 else "", hours, minutes


def timezone_duration(offset: int) -> TermView:
    """``TIMEZONE`` of a dateTime with the timezone ``offset``: the
    xsd:dayTimeDuration, as XML Schema's canonical form writes it."""
    sign, hours, minutes = _clock(offset)
    time = f"{hours}H" * (hours > 0) + f"{minutes}M" * (minutes > 0)
    return TermView(LITERAL, f"{sign}PT{time or '0S'}", dt=XSD_DAY_TIME_DURATION)


def timezone_name(offset: int | None) -> str:
    """``TZ`` of a dateTime with the timezone ``offset``."""
    if not offset:
        return "" if offset is None else "Z"
    sign, hours, minutes = _clock(offset)
    return f"{sign or '+'}{hours:02}:{minutes:02}"


#: The minutes, the seconds, their fraction and the timezone that end a
#: dateTime or a time as Python writes one.
_PYTHON_END = re.compile(r"(:[0-9]{2}:[0-9]{2})(\.[0-9]*[1-9])?0*([+-][0-9]{2}:[0-9]{2})?\Z")


def canonical(lex: str) -> str:
    """A dateTime or a time as Python writes it in XML Schema's canonical
    form, the one data most often has: ``Z`` for UTC, and no trailing zeros
    in the seconds. Any other lexical form is itself."""
    return _PYTHON_END.sub(
        lambda m: f"{m[1]}{m[2] or ''}{'Z' if m[3] == '+00:00' else m[3] or ''}", lex
    )
