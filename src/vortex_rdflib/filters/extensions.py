"""The operators SPARQL 1.1 leaves to the implementation (§17.3.1, operator
extensibility): the equality of two values of an XML Schema type it names no
operator for, such as two durations, and a date, a time or a duration added to
or taken from another. rdflib's own operators answer them, over two terms at a
time, so a value is the same wherever a query computes it; what they refuse is
a type error. And what such a value is sorted by (:func:`magnitude`).
"""

from datetime import UTC, time, timedelta
from types import SimpleNamespace

from rdflib.plugins.sparql import operators
from rdflib.term import Literal
from rdflib.xsd_datetime import Duration

from ..terms import XSD, TermView, term_of, view_of
from .dates import canonical
from .errors import ERROR

#: The types rdflib adds and subtracts.
_TEMPORAL = frozenset(
    XSD + name
    for name in ("dateTime", "date", "time", "duration", "dayTimeDuration", "yearMonthDuration")
)


def equal(a: TermView, b: TermView):
    """``A = B`` of two literals, one at least of a type SPARQL leaves open:
    two durations, times or gYears of one type are equal by value."""
    found = _asked(operators.RelationalExpression, expr=term_of(a), op="=", other=term_of(b))
    return ERROR if found is None else found.value


def add(op: str, a: TermView, b: TermView):
    """``A + B`` or ``A - B`` (``op``) of two terms that are no numbers: a
    dateTime, a date or a time and a duration, or the difference of two
    dateTimes or two dates."""
    if op not in "+-" or a.dt not in _TEMPORAL or b.dt not in _TEMPORAL:
        return ERROR
    left, right = term_of(a), term_of(b)
    if any(getattr(term, "value", None) is None for term in (left, right)):
        return ERROR  # ill-typed, or a year Python's dates do not reach
    found = _asked(operators.AdditiveExpression, expr=left, op=[op], other=[right])
    if found is None:
        return ERROR
    view = view_of(found)
    return TermView(view.kind, canonical(view.lex), dt=view.dt)


_MICROSECOND = timedelta(microseconds=1)

#: The mean month of the Gregorian calendar, 400 years of 146,097 days, in
#: microseconds.
_MONTH = 146_097 * 86_400 * 1_000_000 // 4_800


def magnitude(view: TermView):
    """What a literal of a type SPARQL has no order for is sorted by, among
    those of its type: the value rdflib reads in it, or ``None`` where it
    reads none. A duration's is its length, a month the mean one, which keeps
    the order of any two whose lengths no calendar turns round; a time
    without a timezone is read in UTC."""
    value = getattr(term_of(view), "value", None)
    if isinstance(value, Duration):
        months = 12 * value.years + value.months
        return value.tdelta // _MICROSECOND + int(months * _MONTH)
    if isinstance(value, timedelta):
        return value // _MICROSECOND
    if isinstance(value, time) and value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value


def _asked(operator, **operands) -> Literal | None:
    """rdflib's answer for the operands, ``None`` where it raises: an
    ``SPARQLError`` for a type error, and for the pairs it does not check
    what Python's dates raise, a ``TypeError`` for a time less a time and an
    ``OverflowError`` past the year 9999 among them."""
    try:
        return operator(SimpleNamespace(**operands), None)
    except Exception:  # noqa: BLE001 - see above
        return None
