"""SPARQL 1.1's value semantics over term views (:class:`~vortex_rdflib.terms.TermView`):
the value spaces of literals, the relational operators (§17.3), the effective
boolean value (§17.2.2), ``sameTerm`` and the casts (§17.5). Each answers
``True``, ``False``, ``ERROR`` (a type error) or, for an operand the fast
route cannot evaluate, ``UNKNOWN``.

Where rdflib's evaluator differs, these follow the specification
(``docs/pushdown.md``, "SPARQL semantics"). A literal is read as written: its
lexical form must be in its datatype's lexical space (XML Schema), else it is
ill-typed and has no value.
"""

import math
from collections.abc import Callable
from typing import Any

from rdflib.plugins.sparql.parserutils import CompValue
from rdflib.plugins.sparql.sparql import SPARQLError
from rdflib.term import Literal, URIRef

from ..nodes import term_class, var_like
from ..terms import IRI, LITERAL, UNREAD, XSD, XSD_STRING, TermView
from . import dates, numeric
from .dates import XSD_DATE, XSD_DATETIME
from .errors import ERROR, UNKNOWN
from .exprs import expr_vars
from .numeric import (
    BINARY_RANKS,
    DECIMAL_RANK,
    DOUBLE_RANK,
    FLOAT_RANK,
    INTEGER_RANK,
    NUMERIC_TYPES,
    XSD_DECIMAL,
    XSD_DOUBLE,
    XSD_FLOAT,
    XSD_INTEGER,
    numeric_operand,
)

XSD_BOOLEAN = XSD + "boolean"


RDF_LANGSTRING = "http://www.w3.org/1999/02/22-rdf-syntax-ns#langString"


#: How rdflib's parser spells ``IN ()``; its evaluator reads it back as the
#: empty list.
RDF_NIL = URIRef("http://www.w3.org/1999/02/22-rdf-syntax-ns#nil")


_NUMERIC, _STRING, _LANG, _BOOLEAN, _DATETIME, _DATE = range(6)


def _lexical_form(view: TermView) -> str:
    return view.lex


def _boolean_value(view: TermView):
    if view.lex in ("true", "1"):
        return True
    if view.lex in ("false", "0"):
        return False
    return None


#: The value spaces SPARQL compares, by datatype: each datatype's space and
#: the reader of a literal's value in it, ``None`` for an ill-typed one. A
#: language-tagged literal is in a space of its own.
_SPACES = {
    XSD_STRING: (_STRING, _lexical_form),
    XSD_BOOLEAN: (_BOOLEAN, _boolean_value),
    XSD_DATETIME: (_DATETIME, dates.datetime_value),
    XSD_DATE: (_DATE, dates.date_value),
    **dict.fromkeys(NUMERIC_TYPES, (_NUMERIC, numeric_operand)),
}


def _left_open(view: TermView) -> bool:
    """A literal of an XML Schema type SPARQL 1.1 names no operator for (time,
    the durations, gYear and the other XSD types outside :data:`_SPACES`):
    the specification leaves what its values equal, and how they order, to
    the implementation (§17.4.1.7), and rdflib's evaluator decides it."""
    dt = view.dt
    return dt is not None and dt.startswith(XSD) and dt not in _SPACES


def literal_value(view: TermView):
    """``(space, value)`` of a literal in a value space SPARQL compares
    (:data:`_SPACES`), or ``None`` for one it does not: an unknown datatype,
    or an ill-typed literal of a known one. The view keeps the answer
    (``TermView.compared``), so a date or a dateTime compared on many rows
    is parsed once, as a number is (vortex-rdflib#112)."""
    compared = view.compared
    if compared is UNREAD:
        compared = view.compared = _literal_value(view)
    return compared


def _literal_value(view: TermView):
    if view.lang:
        return _LANG, (view.lex, view.lang.lower())
    dt = view.dt
    if dt is None or dt == XSD_STRING:
        return _STRING, view.lex
    if dt not in _SPACES:
        return None
    space, read = _SPACES[dt]
    value = read(view)
    return None if value is None else (space, value)


def string_like(view) -> bool:
    """A string literal SPARQL's string functions accept: simple, xsd:string
    or language-tagged."""
    return (
        isinstance(view, TermView)
        and view.kind == LITERAL
        and (view.dt is None or view.dt == XSD_STRING)
    )


def simple_literal(view) -> bool:
    """A simple literal (or its ``xsd:string`` twin): a :func:`string_like`
    without a language tag."""
    return string_like(view) and not view.lang


def fold(node, consts: dict):
    """An operand without block variables — a constant, a context-bound
    variable (``consts`` maps those to rdflib terms), or an expression over
    them — evaluated once by rdflib's own evaluator: the rdflib term it
    evaluates to, ``ERROR`` for an error value, or ``None`` for an operand
    that reads any other variable, one rdflib cannot evaluate, or a value no
    term holds. The fast route's compiler reads what its whitelist leaves
    through it, and the native recognizer every constant."""
    if term_class(node) in (Literal, URIRef):
        return node
    if var_like(node):
        term = consts.get(node)
        return term if term_class(term) in (Literal, URIRef) else None
    if not isinstance(node, CompValue) or any(v not in consts for v in expr_vars(node)):
        return None
    try:
        result = node.eval(dict(consts))
    except Exception:  # noqa: BLE001 - an operand this route cannot rely on
        return None
    if isinstance(result, SPARQLError):
        return ERROR
    return result if term_class(result) in (Literal, URIRef) else None


def same_term(a: TermView, b: TermView) -> bool:
    """``sameTerm``: the same RDF term, as written (a simple literal and its
    xsd:string twin are one term; language tags compare case-insensitively)."""
    if a.kind != b.kind or a.lex != b.lex:
        return False
    if a.kind != LITERAL:
        return True
    dta = None if a.dt == XSD_STRING else a.dt
    dtb = None if b.dt == XSD_STRING else b.dt
    return dta == dtb and (a.lang or "").lower() == (b.lang or "").lower()


def value_eq(a: TermView, b: TermView):
    """``A = B`` over two terms.

    Two literals in one value space compare by value (numbers after type
    promotion; dates in XML Schema's partial order). Two literals in
    different known value spaces are unequal. A literal SPARQL has no value
    for (an unknown datatype, an ill-typed literal) equals only itself, is
    unequal to a language-tagged literal when it has no language tag of its
    own, and is otherwise a type error (RDFterm-equal, §17.4.1.7) — or
    ``UNKNOWN``, for rdflib's evaluator, when it is of a type SPARQL leaves
    open (:func:`_left_open`) and the other literal one SPARQL compares or
    leaves open too. IRIs and blank nodes equal only themselves."""
    if a.kind != LITERAL or b.kind != LITERAL:
        return a.kind == b.kind and a.lex == b.lex
    va, vb = literal_value(a), literal_value(b)
    if va is None or vb is None:
        if same_term(a, b):
            return True
        if bool(a.lang) != bool(b.lang):
            return False
        if (_left_open(a) or _left_open(b)) and all(
            value is not None or _left_open(view) for view, value in ((a, va), (b, vb))
        ):
            return UNKNOWN
        return ERROR
    (space, x), (other, y) = va, vb
    if space != other:
        return False
    if space == _NUMERIC:
        x, y = numeric.common(x, y)
        return x == y
    if space in (_DATETIME, _DATE):
        order = dates.instant_order(x, y)
        return ERROR if order is ERROR else order == 0
    return x == y


def _ordered(a: TermView, b: TermView):
    """``(A < B, A = B)`` for two terms of one ordered value space (numbers,
    strings, booleans, dateTimes, dates), ``UNKNOWN`` for two of one type
    SPARQL leaves open (:func:`_left_open`), or ``ERROR``."""
    if a.kind != LITERAL or b.kind != LITERAL:
        return ERROR
    va, vb = literal_value(a), literal_value(b)
    if va is None or vb is None or va[0] != vb[0] or va[0] == _LANG:
        return UNKNOWN if a.dt == b.dt and _left_open(a) else ERROR
    space, x, y = va[0], va[1], vb[1]
    if space == _NUMERIC:
        x, y = numeric.common(x, y)
        return x < y, x == y
    if space in (_DATETIME, _DATE):
        order = dates.instant_order(x, y)
        return ERROR if order is ERROR else (order < 0, order == 0)
    return x < y, x == y


def compare(op: str, a: TermView, b: TermView):
    """A relational operator (``= != < > <= >=``) over two terms (§17.3).
    ``A <= B`` is ``A < B || A = B`` within one ordered value space, as the
    operator mapping table defines it, so a NaN is no less than, equal to or
    greater than anything."""
    if op == "=":
        return value_eq(a, b)
    if op == "!=":
        return logical_not(value_eq(a, b))
    if op in ("<", "<="):
        order = _ordered(a, b)
    else:
        order = _ordered(b, a)
    if order is ERROR or order is UNKNOWN:
        return order
    less, equal = order
    return less or equal if op in ("<=", ">=") else less


def truth(value):
    """The effective boolean value of an evaluated value (§17.2.2): a bool, a
    term view, ``None`` (unbound), ``ERROR`` or ``UNKNOWN``. A boolean is its
    value and a string its non-emptiness; a number is false for zero and NaN;
    an ill-typed boolean or number is false; anything else is an error."""
    if value is True or value is False or value is ERROR or value is UNKNOWN:
        return value
    if value is None or value.kind != LITERAL:
        return ERROR
    dt = value.dt or XSD_STRING
    if value.lang or dt == XSD_STRING:
        return len(value.lex) > 0
    if dt not in _SPACES:
        return ERROR
    space, read = _SPACES[dt]
    if space != _BOOLEAN and space != _NUMERIC:
        return ERROR  # a dateTime or a date has no effective boolean value
    read_value = read(value)
    if read_value is None:
        return False  # an ill-typed boolean or number
    if space == _BOOLEAN:
        return read_value
    number = read_value[1]
    return not (isinstance(number, float) and math.isnan(number)) and number != 0


def logical_not(value):
    if value is True or value is False:
        return not value
    return value


# --- casts: XPath's constructor functions (§17.5) ----------------------------

#: The types SPARQL 1.1's casting table casts to, the casts rdflib's
#: evaluator registers (``default_cast``).
CAST_TYPES = frozenset(
    {XSD_STRING, XSD_FLOAT, XSD_DOUBLE, XSD_DECIMAL, XSD_INTEGER, XSD_BOOLEAN, XSD_DATETIME}
)


#: The rank of each numeric type a cast can target.
_CAST_RANK = {
    XSD_INTEGER: INTEGER_RANK,
    XSD_DECIMAL: DECIMAL_RANK,
    XSD_FLOAT: FLOAT_RANK,
    XSD_DOUBLE: DOUBLE_RANK,
}


def binary_rank(target: str) -> int | None:
    """The rank of ``target``, the type a cast makes, where it is xsd:float
    or xsd:double (:data:`BINARY_RANKS`), else ``None``."""
    rank = _CAST_RANK.get(target)
    return rank if rank in BINARY_RANKS else None


#: XML Schema's whitespace. A cast from a string collapses it first, and no
#: lexical space a cast reads holds any inside a value, so collapsing it is
#: stripping it.
_XML_SPACE = " \t\n\r"


#: xsd:boolean's lexical space.
_BOOLEAN_LEX = {"true": True, "1": True, "false": False, "0": False}


#: The xsd:boolean terms: a comparison's value (§17.3), and a cast's.
TRUE = TermView(LITERAL, "true", dt=XSD_BOOLEAN)
FALSE = TermView(LITERAL, "false", dt=XSD_BOOLEAN)


def cast(target: str, a: TermView):
    """``target(a)``, the cast to one of :data:`CAST_TYPES` (§17.5): a term
    view, ``ERROR``, or ``UNKNOWN`` for a literal of an XML Schema type SPARQL
    1.1 leaves open (:func:`_left_open`), whose casts rdflib's evaluator
    decides.

    To xsd:string, an IRI is its string and a literal its lexical form as the
    data writes it, as ``STR`` reads it (XPath would write a typed value's
    canonical form, ``"1"`` for ``"01"^^xsd:integer``); a blank node has none.
    To another type, XPath's cast of a value of a type SPARQL's table lists:
    a simple literal or an xsd:string is read in the target's lexical space
    once XML Schema's whitespace collapse has run (:func:`_cast_lexical`), a
    number or a boolean is converted (:func:`_cast_number`), and a date or a
    dateTime is a dateTime. Anything else is an error: an IRI, a
    language-tagged literal, an ill-typed one, an unknown datatype."""
    if a.kind != LITERAL:
        return TermView(LITERAL, a.lex) if a.kind == IRI and target == XSD_STRING else ERROR
    if target == XSD_STRING:
        return TermView(LITERAL, a.lex)
    read = literal_value(a)
    if read is None:
        return UNKNOWN if _left_open(a) else ERROR
    space, value = read
    if space == _STRING:
        return _cast_lexical(target, value.strip(_XML_SPACE))
    if space == _NUMERIC:
        return _cast_number(target, *value)
    if space == _BOOLEAN:
        return _cast_number(target, INTEGER_RANK, int(value))
    if target != XSD_DATETIME or space == _LANG:
        return ERROR
    return a if space == _DATETIME else dates.midnight(a)


def _cast_lexical(target: str, text: str):
    """A string's cast: its whitespace-collapsed lexical form ``text`` read in
    ``target``'s lexical space (XML Schema), an error outside it."""
    if target == XSD_BOOLEAN:
        value = _BOOLEAN_LEX.get(text)
        return ERROR if value is None else TRUE if value else FALSE
    if target == XSD_DATETIME:
        view = TermView(LITERAL, text, dt=XSD_DATETIME)
        return view if dates.datetime_value(view) is not None else ERROR
    value = numeric.parsed_number(target, text)
    return ERROR if value is None else numeric.number_term((_CAST_RANK[target], value))


def spelled_cast(target: str) -> Callable[[str], Any]:
    """The cast to ``target``, one of :data:`CAST_TYPES` but xsd:string, of a
    term's string (``STR``, or the cast to xsd:string), read from the term's
    spelling, as the dictionary holds it, without the term's view: a
    literal's lexical form, whatever its datatype or tag, or an IRI's string
    read in ``target``'s lexical space (:func:`_cast_lexical`), as
    :func:`cast` reads the simple literal ``STR`` makes; ``ERROR`` for a
    blank node, which has no string. ``None`` for a spelling that escapes a
    character, whose lexical form its view unescapes, and for one
    ``terms.parse_spelling`` rejects: the caller reads those from their
    views."""

    def value(spelling: str):
        text = _spelled_string(spelling)
        if text is None or text is ERROR:
            return text
        return _cast_lexical(target, text.strip(_XML_SPACE))

    return value


def _spelled_string(spelling: str):
    """A term's string read from its spelling, as :func:`spelled_cast` reads
    it: a literal's lexical form, an IRI's string, ``ERROR`` for a blank
    node, ``None`` for a spelling that escapes a character or one
    ``terms.parse_spelling`` rejects."""
    if "\\" in spelling:
        return None
    if spelling.startswith('"'):
        # The split parse_spelling makes: the last quote closes the form.
        end = spelling.rfind('"')
        suffix = spelling[end + 1 :]
        if end <= 0 or (
            suffix
            and not (suffix.startswith("^^<") and suffix.endswith(">"))
            and not (suffix.startswith("@") and len(suffix) > 1)
        ):
            return None
        return spelling[1:end]
    if spelling.startswith("<") and spelling.endswith(">"):
        return spelling[1:-1]
    return ERROR if spelling.startswith("_:") else None


def _cast_number(target: str, rank: int, value):
    """XPath's cast of a number of ``rank`` (a boolean is 1 or 0): to a
    boolean, false for zero and NaN; to a number, the target type's value —
    the nearest one for a float or a double (:func:`promote`), the number
    truncated toward zero for an integer, its exact value for a decimal
    (xsd:decimal has no precision limit here) — and an error for NaN or an
    infinity, which neither holds; to a dateTime, an error."""
    if target == XSD_BOOLEAN:
        return FALSE if value == 0 or value != value else TRUE
    to = _CAST_RANK.get(target)
    if to is None:
        return ERROR
    if to <= DECIMAL_RANK and rank >= FLOAT_RANK and not math.isfinite(value):
        return ERROR
    return numeric.number_term(
        (to, int(value) if to == INTEGER_RANK else numeric.promote(value, rank, to))
    )
