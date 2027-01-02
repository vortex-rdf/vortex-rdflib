"""The order of terms: ORDER BY's (§15.1), by which MIN and MAX choose too
(§18.5.1.5, §18.5.1.6).

SPARQL puts unbound first, then blank nodes, IRIs and literals, and orders the
literals ``<`` compares. What it leaves open follows rdflib: literals go by
datatype, a simple one as an xsd:string; by language tag, none first; then by
value, or by lexical form where a type has none.

rdflib's comparator is no order of all terms, as this one is, so that a sort
neither fails nor turns on the order its rows come in. Every number has one
place, xsd:integer's, and a NaN comes before the others, as in XQuery's
``order by``; a dateTime, a date or a time without a timezone is read in UTC,
before the one that says so; and the ill-typed literals of a type follow its
values.
"""

from collections import defaultdict
from collections.abc import Iterable
from operator import itemgetter
from typing import Any

from ..terms import BLANK, IRI, XSD_STRING, TermView, parse_spelling
from . import extensions, values
from .numeric import NUMERIC_TYPES, XSD_INTEGER, numeric_operand

#: The literals of one datatype: NaN, the values, and those without one.
_NAN, _VALUE, _TEXT = range(3)

#: The classes of terms, in order; a literal's goes on with its datatype.
_BLANKS, _IRIS, _LITERALS = (0,), (1,), (2,)
_STRINGS = (*_LITERALS, XSD_STRING, _VALUE)
_NUMBERS = (*_LITERALS, XSD_INTEGER, _VALUE)
_NANS = (*_LITERALS, XSD_INTEGER, _NAN)


class _Read:
    """What rdflib reads in a literal of a type SPARQL has no order for, and
    the literal's lexical form: what a class is sorted by whose values have no
    order, as XML documents have none."""

    __slots__ = ("lex", "value")

    def __init__(self, value: Any, lex: str) -> None:
        self.value, self.lex = value, lex

    def __lt__(self, other: "_Read") -> bool:
        return self.value < other.value


def place(view: TermView) -> tuple[tuple, Any]:
    """Where a term sorts: its class, and its value among those of its class.
    The lesser of two terms has the lesser place, and two terms of one value,
    ``1`` and ``1.0``, have equal ones."""
    if view.kind == IRI:
        return _IRIS, view.lex
    if view.kind == BLANK:
        return _BLANKS, view.lex
    if view.lang:
        return (*_STRINGS, view.lang.lower()), view.lex
    number = numeric_operand(view)
    if number is not None:
        value = number[1]
        return _NUMBERS if value == value else _NANS, value
    datatype = view.dt or XSD_STRING
    if datatype in values.COMPARED:
        read = values.literal_value(view)
        if read is not None:
            return (*_LITERALS, datatype, _VALUE), read[1]
        if datatype in NUMERIC_TYPES:
            datatype = XSD_INTEGER
    else:
        value = extensions.magnitude(view)
        if value is not None:
            return (*_LITERALS, datatype, _VALUE), _Read(value, view.lex)
    return (*_LITERALS, datatype, _TEXT), view.lex


def ranks(views: dict, spelled: Iterable[tuple[Any, str]] = ()) -> dict:
    """The rank of each key of ``views`` by the place of its term, equal places
    sharing one; an unbound value, ``None``, comes first. And of each key of
    ``spelled``, whose term is given as the dictionary spells it: no view is
    made of an IRI, a blank node, or a simple literal that escapes nothing,
    as their spellings show their places."""
    found: dict = {}
    classes: dict = defaultdict(list)
    for key, view in views.items():
        if view is None:
            found[key] = -1
        else:
            group, value = place(view)
            classes[group].append((value, key))
    iris, blanks, strings = classes[_IRIS], classes[_BLANKS], classes[_STRINGS]
    for key, spelling in spelled:
        if spelling[0] == "<":
            iris.append((spelling[1:-1], key))
        elif spelling[0] == "_":
            blanks.append((spelling[2:], key))
        elif spelling[-1] == '"' and "\\" not in spelling:
            strings.append((spelling[1:-1], key))
        else:
            group, value = place(parse_spelling(spelling))
            classes[group].append((value, key))
    rank = 0
    for group in sorted([group for group, members in classes.items() if members]):
        members = _sorted(classes[group])
        before = members[0][0]
        for value, key in members:
            if before < value:
                rank += 1
                before = value
            found[key] = rank
        rank += 1
    return found


def _sorted(members: list) -> list:
    """The ``(value, key)`` pairs of a class by value, or by lexical form
    where the values have no order (:class:`_Read`)."""
    by_value = itemgetter(0)
    try:
        return sorted(members, key=by_value)
    except TypeError:
        return sorted([(read.lex, key) for read, key in members], key=by_value)
