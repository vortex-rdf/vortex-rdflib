"""SPARQL 1.1's functions of terms (§17.4), each written over its operands'
term views and answering a term view, a bool or ``ERROR`` (:data:`STRICT`).

They are the strict ones: a call with an operand that errs or is unbound is
an error, which the compiler sees to (:mod:`.compiler`), so none is ever
given one. What SPARQL calls a functional form — ``BOUND``, ``IF``,
``COALESCE``, the logical connectives, ``IN`` — and what is called by its IRI
are the compiler's.
"""

import hashlib
import re
from collections.abc import Callable
from typing import Any
from urllib.parse import quote

from rdflib.term import URIRef

from .. import query_scope
from ..terms import BLANK, IRI, LITERAL, XSD_STRING, TermView
from . import dates, exprs, numeric, regex
from .errors import ERROR
from .values import RDF_LANGSTRING, same_term, simple_literal, string_like


def _simple(text: str) -> TermView:
    return TermView(LITERAL, text)


# --- of any term (§17.4.2) --------------------------------------------------


def _is_kind(kind: str):
    return lambda a: a.kind == kind


def _is_numeric(a):
    return numeric.numeric_value(a) is not None


def _str(a):
    """An IRI's string or a literal's lexical form as written; a blank node
    has none."""
    return ERROR if a.kind == BLANK else _simple(a.lex)


def _lang(a):
    return _simple(a.lang or "") if a.kind == LITERAL else ERROR


def _datatype(a):
    if a.kind != LITERAL:
        return ERROR
    return TermView(IRI, RDF_LANGSTRING if a.lang else a.dt or XSD_STRING)


#: A string that holds a character no IRI holds.
_NO_IRI = re.compile(r'[\x00-\x20<>"{}|^`\\]')


def iri_of(prologue) -> Callable[[TermView], Any]:
    """``IRI``, and ``URI``: an IRI is itself, and a simple literal the IRI
    the query would read between ``<`` and ``>``, resolved against its BASE
    (``prologue``); a string no IRI can be is an error."""

    def iri(a):
        if a.kind == IRI:
            return a
        if not simple_literal(a) or _NO_IRI.search(a.lex):
            return ERROR
        node = URIRef(a.lex)
        return TermView(IRI, str(node if prologue is None else prologue.absolutize(node)))

    return iri


def _strdt(a, datatype):
    if not simple_literal(a) or datatype.kind != IRI:
        return ERROR
    return TermView(LITERAL, a.lex, dt=None if datatype.lex == XSD_STRING else datatype.lex)


#: A language tag's form (SPARQL's LANGTAG).
_TAG = re.compile(r"[a-zA-Z]+(?:-[a-zA-Z0-9]+)*")


def _strlang(a, tag):
    """A tag is the same in any case (RDF 1.1 Concepts, §3.3), and the store
    holds it in lower case."""
    if not (simple_literal(a) and simple_literal(tag) and _TAG.fullmatch(tag.lex)):
        return ERROR
    return TermView(LITERAL, a.lex, lang=tag.lex.lower())


# --- of strings (§17.4.3) ---------------------------------------------------


def _of_text(change: Callable[[str], str]):
    """A function of one string literal to the string literal of its kind
    (§17.4.3.1.3): its language tag is kept."""
    return lambda a: TermView(LITERAL, change(a.lex), lang=a.lang) if string_like(a) else ERROR


def _compatible(a, b) -> bool:
    """Whether ``b`` is an argument compatible with ``a`` (§17.4.3.1.2): two
    string literals, the second's language tag, if any, the first's."""
    return string_like(a) and string_like(b) and (not b.lang or a.lang == b.lang)


def _test(op: Callable[[str, str], bool]):
    """A test of two compatible strings."""
    return lambda a, b: op(a.lex, b.lex) if _compatible(a, b) else ERROR


def _strlen(a):
    return numeric.number_term((numeric.INTEGER_RANK, len(a.lex))) if string_like(a) else ERROR


def _encode_for_uri(a):
    return _simple(quote(a.lex, safe="")) if string_like(a) else ERROR


def _integer(a) -> int | None:
    """The value of an xsd:integer, or of a type derived from it."""
    operand = numeric.numeric_operand(a)
    return operand[1] if operand is not None and operand[0] == numeric.INTEGER_RANK else None


def _substr(a, start, length=None):
    """The characters from the ``start``th on, the first being 1, or the
    ``length`` of them from there (fn:substring): those before the first and
    past the last are none."""
    first = _integer(start)
    count = 0 if length is None else _integer(length)
    if not string_like(a) or first is None or count is None:
        return ERROR
    end = None if length is None else max(first + count - 1, 0)
    return TermView(LITERAL, a.lex[max(first - 1, 0) : end], lang=a.lang)


def _strbefore(a, b):
    """What precedes the first ``b`` in ``a``, as ``a`` is tagged; a simple
    empty string where ``a`` holds none."""
    if not _compatible(a, b):
        return ERROR
    before, found, _ = _partition(a.lex, b.lex)
    return TermView(LITERAL, before, lang=a.lang) if found else _simple("")


def _strafter(a, b):
    """What follows the first ``b`` in ``a``, as :func:`_strbefore`."""
    if not _compatible(a, b):
        return ERROR
    _, found, after = _partition(a.lex, b.lex)
    return TermView(LITERAL, after, lang=a.lang) if found else _simple("")


def _partition(text: str, part: str) -> tuple[str, bool, str]:
    """``text`` before the first ``part``, whether it holds one, and after."""
    at = text.find(part)
    return text[: max(at, 0)], at >= 0, text[at + len(part) :]


def concat(*texts):
    """``CONCAT``: string literals joined, with the language tag they all
    have, if they have one."""
    if not all(map(string_like, texts)):
        return ERROR
    tags = {text.lang for text in texts}
    return TermView(
        LITERAL, "".join([text.lex for text in texts]), lang=tags.pop() if len(tags) == 1 else None
    )


def _lang_matches(tag, range_):
    """RFC 4647's basic filtering, over two simple literals. ``*`` matches
    any non-empty tag; another range matches a tag equal to it or starting
    with it and a hyphen, case-insensitively."""
    if not (simple_literal(tag) and simple_literal(range_)):
        return ERROR
    text, wanted = tag.lex.lower(), range_.lex.lower()
    if text == "":
        return False
    if wanted == "*":
        return True
    return text == wanted or text.startswith(wanted + "-")


# --- of numbers (§17.4.4, §17.3) --------------------------------------------


def _of_number(function: Callable[[tuple], tuple]):
    def of(a):
        operand = numeric.numeric_operand(a)
        return ERROR if operand is None else numeric.number_term(function(operand))

    return of


# --- of dates and times (§17.4.5) -------------------------------------------


def _component(rank: int, read: Callable[[dates.Components], Any], *datatypes: str):
    """The number ``read`` takes from a literal of one of ``datatypes``."""

    def of(a):
        found = dates.components(a) if a.dt in datatypes else None
        return ERROR if found is None else numeric.number_term((rank, read(found)))

    return of


def _of_day(read):
    """A part of a dateTime's day, or of a date, which rdflib reads too."""
    return _component(numeric.INTEGER_RANK, read, dates.XSD_DATETIME, dates.XSD_DATE)


def now() -> TermView:
    """``NOW``: the query's time (:func:`~vortex_rdflib.query_scope.now`)."""
    written = dates.canonical(query_scope.now().isoformat())
    return TermView(LITERAL, written, dt=dates.XSD_DATETIME)


def _timezone(a):
    found = dates.components(a) if a.dt == dates.XSD_DATETIME else None
    if found is None or found.offset is None:
        return ERROR
    return dates.timezone_duration(found.offset)


def _tz(a):
    found = dates.components(a) if a.dt == dates.XSD_DATETIME else None
    return ERROR if found is None else _simple(dates.timezone_name(found.offset))


# --- hashes (§17.4.6) -------------------------------------------------------


def _hash(name: str):
    def of(a):
        if not simple_literal(a):
            return ERROR
        return _simple(hashlib.new(name, a.lex.encode(), usedforsecurity=False).hexdigest())

    return of


#: Each strict function by the name of rdflib's node for a call of it: the
#: fields that hold its operands, in order, of which an optional one may be
#: absent, and the function of their term views.
STRICT: dict[str, tuple[tuple[str, ...], Callable]] = {
    **{name: (("arg",), _is_kind(kind)) for name, kind in exprs.KIND_BUILTINS.items()},
    "Builtin_isNUMERIC": (("arg",), _is_numeric),
    "Builtin_STR": (("arg",), _str),
    "Builtin_LANG": (("arg",), _lang),
    "Builtin_DATATYPE": (("arg",), _datatype),
    "Builtin_STRDT": (("arg1", "arg2"), _strdt),
    "Builtin_STRLANG": (("arg1", "arg2"), _strlang),
    "Builtin_sameTerm": (("arg1", "arg2"), same_term),
    "Builtin_STRLEN": (("arg",), _strlen),
    "Builtin_SUBSTR": (("arg", "start", "length"), _substr),
    "Builtin_UCASE": (("arg",), _of_text(str.upper)),
    "Builtin_LCASE": (("arg",), _of_text(str.lower)),
    "Builtin_STRSTARTS": (("arg1", "arg2"), _test(str.startswith)),
    "Builtin_STRENDS": (("arg1", "arg2"), _test(str.endswith)),
    "Builtin_CONTAINS": (("arg1", "arg2"), _test(lambda a, b: b in a)),
    "Builtin_STRBEFORE": (("arg1", "arg2"), _strbefore),
    "Builtin_STRAFTER": (("arg1", "arg2"), _strafter),
    "Builtin_ENCODE_FOR_URI": (("arg",), _encode_for_uri),
    "Builtin_LANGMATCHES": (("arg1", "arg2"), _lang_matches),
    "Builtin_REGEX": (("text", "pattern", "flags"), regex.matches),
    "Builtin_REPLACE": (("arg", "pattern", "replacement", "flags"), regex.replace),
    "UnaryMinus": (("expr",), _of_number(numeric.negate)),
    "UnaryPlus": (("expr",), _of_number(lambda operand: operand)),
    "Builtin_ABS": (("arg",), _of_number(numeric.absolute)),
    "Builtin_ROUND": (("arg",), _of_number(numeric.nearest)),
    "Builtin_CEIL": (("arg",), _of_number(numeric.ceiling)),
    "Builtin_FLOOR": (("arg",), _of_number(numeric.floor)),
    "Builtin_YEAR": (("arg",), _of_day(lambda at: at.year)),
    "Builtin_MONTH": (("arg",), _of_day(lambda at: at.month)),
    "Builtin_DAY": (("arg",), _of_day(lambda at: at.day)),
    "Builtin_HOURS": (
        ("arg",),
        _component(numeric.INTEGER_RANK, lambda at: at.hour, dates.XSD_DATETIME),
    ),
    "Builtin_MINUTES": (
        ("arg",),
        _component(numeric.INTEGER_RANK, lambda at: at.minute, dates.XSD_DATETIME),
    ),
    "Builtin_SECONDS": (
        ("arg",),
        _component(numeric.DECIMAL_RANK, lambda at: at.second, dates.XSD_DATETIME),
    ),
    "Builtin_TIMEZONE": (("arg",), _timezone),
    "Builtin_TZ": (("arg",), _tz),
    **{
        f"Builtin_{name}": (("arg",), _hash(name.lower()))
        for name in ("MD5", "SHA1", "SHA256", "SHA384", "SHA512")
    },
}
