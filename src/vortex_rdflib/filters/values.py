"""SPARQL 1.1's value semantics over term views (:class:`~vortex_rdflib.terms.TermView`):
the value spaces of literals, the relational operators (§17.3), the effective
boolean value (§17.2.2), ``sameTerm`` and ``REGEX`` (XPath's flags and
anchors). Each answers ``True``, ``False``, ``ERROR`` (a type error) or, for
an operand the fast route cannot evaluate, ``UNKNOWN``.

Where rdflib's evaluator differs, these follow the specification
(``docs/pushdown.md``, "SPARQL semantics"). A literal is read as written: its
lexical form must be in its datatype's lexical space (XML Schema), else it is
ill-typed and has no value.
"""

import math
import re
import struct
from array import array
from decimal import MAX_EMAX, MAX_PREC, MIN_EMIN, Context, Decimal, InvalidOperation, localcontext
from fractions import Fraction
from itertools import accumulate, chain
from typing import NamedTuple

import rdflib
from rdflib.plugins.sparql.datatypes import XSD_DTs
from rdflib.plugins.sparql.parserutils import CompValue
from rdflib.plugins.sparql.sparql import SPARQLError
from rdflib.term import Literal, URIRef
from vortex_rdf import sum_selections

from ..nodes import field, term_class, var_like
from ..terms import IRI, LITERAL, UNREAD, TermView, view_of
from .exprs import expr_vars


class _Sentinel:
    __slots__ = ("name",)

    def __init__(self, name: str):
        self.name = name

    def __repr__(self) -> str:
        return self.name


ERROR = _Sentinel("ERROR")


UNKNOWN = _Sentinel("UNKNOWN")


_XSD = "http://www.w3.org/2001/XMLSchema#"


XSD_STRING = _XSD + "string"


XSD_BOOLEAN = _XSD + "boolean"


_XSD_INTEGER = _XSD + "integer"


_XSD_DATETIME = _XSD + "dateTime"


_XSD_DATE = _XSD + "date"


RDF_LANGSTRING = "http://www.w3.org/1999/02/22-rdf-syntax-ns#langString"


#: How rdflib's parser spells ``IN ()``; its evaluator reads it back as the
#: empty list.
RDF_NIL = URIRef("http://www.w3.org/1999/02/22-rdf-syntax-ns#nil")


_XSD_DTS = frozenset(str(dt) for dt in XSD_DTs)


#: The datatypes derived from xsd:integer, each with its lexical form
#: ``[+-]?[0-9]+`` and, where the type bounds it, its value range.
_INT_LIKE = frozenset(
    _XSD + name
    for name in (
        "integer",
        "nonPositiveInteger",
        "negativeInteger",
        "nonNegativeInteger",
        "positiveInteger",
        "long",
        "unsignedLong",
        "int",
        "short",
        "byte",
        "unsignedInt",
        "unsignedShort",
        "unsignedByte",
    )
)


_DECIMAL = _XSD + "decimal"


FLOAT = _XSD + "float"


_DOUBLE = _XSD + "double"


_RANGES = {
    _XSD + "long": (-(2**63), 2**63 - 1),
    _XSD + "int": (-(2**31), 2**31 - 1),
    _XSD + "short": (-32768, 32767),
    _XSD + "byte": (-128, 127),
    _XSD + "unsignedLong": (0, 2**64 - 1),
    _XSD + "unsignedInt": (0, 2**32 - 1),
    _XSD + "unsignedShort": (0, 65535),
    _XSD + "unsignedByte": (0, 255),
    _XSD + "nonNegativeInteger": (0, None),
    _XSD + "positiveInteger": (1, None),
    _XSD + "nonPositiveInteger": (None, 0),
    _XSD + "negativeInteger": (None, -1),
}


_INTEGER_LEX = re.compile(r"[+-]?[0-9]+")
_DECIMAL_LEX = re.compile(r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)")
_FLOAT_LEX = re.compile(r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?|[+-]?INF|NaN")


#: The ranks of XPath's numeric type promotion (F&O §B.1): an operation on
#: two numbers promotes both to the wider type, integer < decimal < float <
#: double. Every type derived from xsd:integer ranks as xsd:integer.
INTEGER_RANK, DECIMAL_RANK, FLOAT_RANK, DOUBLE_RANK = range(4)


_RANK = dict.fromkeys(_INT_LIKE, INTEGER_RANK) | {
    _DECIMAL: DECIMAL_RANK,
    FLOAT: FLOAT_RANK,
    _DOUBLE: DOUBLE_RANK,
}


#: The numeric datatypes: the ones XPath's promotion ranks.
NUMERIC_TYPES = frozenset(_RANK)
#: The ranks of the binary floating-point types, xsd:float and xsd:double.
#: Promotion within each of the two kinds of number is exact — an integer is
#: the decimal it equals, and a float the double it equals — so two numbers
#: of one kind compare as their values do; from an integer or a decimal to a
#: float or a double it rounds.
BINARY_RANKS = frozenset({FLOAT_RANK, DOUBLE_RANK})


#: Exact decimal arithmetic: xsd:decimal has no precision limit.
_EXACT = Context(prec=MAX_PREC, Emax=MAX_EMAX, Emin=MIN_EMIN)


#: A float's bytes: a double packed into them rounds to single precision.
_SINGLE = struct.Struct("<f")


def _single(value: float) -> float:
    """A double rounded to IEEE single precision, as xsd:float holds it: to
    the nearest float, ties to even, and to infinity past the largest."""
    try:
        return _SINGLE.unpack(_SINGLE.pack(value))[0]
    except OverflowError:
        return math.copysign(math.inf, value)


def _adjacent_single(single: float, toward: float) -> float:
    """The float next to ``single`` in the direction of ``toward``."""
    if single == 0:
        return math.copysign(struct.unpack("f", struct.pack("I", 1))[0], toward)
    (bits,) = struct.unpack("I", struct.pack("f", single))
    bits += 1 if (toward > single) == (single > 0) else -1
    return struct.unpack("f", struct.pack("I", bits))[0]


#: A double's bits, read through its bytes.
_DOUBLE_BYTES = struct.Struct("<d")
_DOUBLE_BITS = struct.Struct("<Q")
#: The bits of a double's significand below a float's (52 - 23 of them): in
#: the normal float range, a double exactly halfway between two floats has
#: the first of them set and the others clear.
_BELOW_SINGLE = (1 << 29) - 1
_HALFWAY = 1 << 28
_SMALLEST_NORMAL_SINGLE = 2.0**-126


def _nearest_single(double: float, exact) -> float:
    """The float nearest a number given as its nearest double and as a
    callable for its exact value (an ``int``, a ``Decimal`` or a
    ``Fraction``).

    Rounding the double again misleads only when the double is exactly
    halfway between two floats; there the exact value decides. In the normal
    float range, the double's low bits tell a halfway point (vortex-rdflib#103);
    elsewhere the floats around it do."""
    single = _single(double)
    if single == double or math.isinf(double) or math.isnan(double):
        return single
    if (
        abs(double) >= _SMALLEST_NORMAL_SINGLE
        and not math.isinf(single)
        and _DOUBLE_BITS.unpack(_DOUBLE_BYTES.pack(double))[0] & _BELOW_SINGLE != _HALFWAY
    ):
        return single
    if math.isinf(single):
        largest = struct.unpack("f", struct.pack("I", 0x7F7FFFFF))[0]
        low, high = sorted((math.copysign(largest, double), math.copysign(2.0**128, double)))
    else:
        low, high = sorted((single, _adjacent_single(single, double)))
    if double != (low + high) / 2:
        return single
    gap = Fraction(exact()) - Fraction(double)
    if gap == 0:
        return single
    nearer = low if gap < 0 else high
    return math.copysign(math.inf, nearer) if abs(nearer) == 2.0**128 else nearer


def _parsed_number(dt: str, lex: str):
    """The value of a numeric lexical form of type ``dt``, or ``None``."""
    if dt in _INT_LIKE:
        if not _INTEGER_LEX.fullmatch(lex):
            return None
        value = int(lex)
        lo, hi = _RANGES.get(dt, (None, None))
        if (lo is not None and value < lo) or (hi is not None and value > hi):
            return None
        return value
    if dt == _DECIMAL:
        if not _DECIMAL_LEX.fullmatch(lex):
            return None
        try:
            return Decimal(lex)
        except InvalidOperation:
            return None
    digits = lex.replace(".", "", 1)
    if digits.isascii() and digits.isdigit():
        # A plain numeral, in every float lexical space (vortex-rdflib#103).
        value = float(lex)
    elif _FLOAT_LEX.fullmatch(lex):
        value = float(lex.replace("INF", "inf"))
    else:
        return None
    return _nearest_single(value, lambda: Decimal(lex)) if dt == FLOAT else value


def numeric_operand(view: TermView):
    """``(rank, value)`` of a well-typed numeric literal — the value an
    ``int``, a ``Decimal``, or a ``float`` (an xsd:float held at single
    precision) — or ``None`` for anything else: not a literal, another
    datatype, a lexical form outside its type's lexical space, or a value
    outside its type's range. The view keeps the answer
    (``TermView.operand``), so a view read again is not parsed again."""
    operand = view.operand
    if operand is not UNREAD:
        return operand
    operand = None
    dt, lex = view.dt, view.lex
    if view.kind == LITERAL and dt is not None and lex is not None:
        rank = _RANK.get(dt)
        value = None if rank is None else _parsed_number(dt, lex)
        if value is not None:
            operand = (rank, value)
    view.operand = operand
    return operand


def numeric_value(view: TermView):
    """The value of a well-typed numeric literal (:func:`numeric_operand`),
    or ``None``."""
    operand = numeric_operand(view)
    return None if operand is None else operand[1]


def _promote(value, rank: int, to: int):
    """A number of one rank as the wider type ``to`` holds it: an integer
    becomes a decimal exactly, and an integer or a decimal the nearest float
    or double; a float is already a double."""
    if rank == to or to == DOUBLE_RANK and rank == FLOAT_RANK:
        return value
    if to == DECIMAL_RANK:
        return Decimal(value)
    try:
        double = float(value)
    except OverflowError:  # an integer past the double range
        double = math.copysign(math.inf, value)
    return _nearest_single(double, lambda: value) if to == FLOAT_RANK else double


def _common(a: tuple, b: tuple):
    """The values of two numeric operands, both promoted to the wider type."""
    (ra, x), (rb, y) = a, b
    rank = max(ra, rb)
    return _promote(x, ra, rank), _promote(y, rb, rank)


def add(a: tuple, b: tuple, subtract: bool) -> tuple:
    """``A + B`` (or ``A - B``) over two numeric operands, in the wider of
    their types: exact for integers and decimals, IEEE for floats and
    doubles (a float sum computed in double precision and rounded once, which
    gives the single-precision sum)."""
    rank = max(a[0], b[0])
    x, y = _common(a, b)
    if rank == DECIMAL_RANK:
        return rank, _EXACT.subtract(x, y) if subtract else _EXACT.add(x, y)
    total = x - y if subtract else x + y
    return rank, _single(total) if rank == FLOAT_RANK else total


def multiply(a: tuple, b: tuple) -> tuple:
    """``A * B`` over two numeric operands (op:numeric-multiply), in the
    wider of their types: exact for integers and decimals, IEEE for floats
    and doubles (the product of two floats is exact in double precision, so
    rounding it once gives the single-precision product)."""
    rank = max(a[0], b[0])
    x, y = _common(a, b)
    if rank == DECIMAL_RANK:
        return rank, _EXACT.multiply(x, y)
    product = x * y
    return rank, _single(product) if rank == FLOAT_RANK else product


def divide(a: tuple, b: tuple):
    """``A / B`` over two numeric operands (op:numeric-divide), in the wider
    of their types, a quotient of two integers a decimal. A decimal quotient
    is rounded to 28 digits (:data:`_QUOTIENT`, as an average's is: XPath
    leaves the precision to the implementation), and a decimal divided by
    zero is ``ERROR``. A float or a double divided by zero is an infinity of
    the quotient's sign, NaN for a zero or NaN dividend (IEEE 754); a float
    quotient is computed in double precision and rounded once, which gives
    the single-precision quotient."""
    rank = max(a[0], b[0], DECIMAL_RANK)
    if rank == DECIMAL_RANK:
        x, y = a[1], b[1]
        if y == 0:
            return ERROR
        try:
            return rank, _QUOTIENT.divide(Decimal(x), Decimal(y))
        except ArithmeticError:  # a quotient past the context's exponents
            return ERROR
    x, y = _common(a, b)
    if y == 0:
        if x == 0 or math.isnan(x):
            return rank, math.nan
        return rank, math.copysign(math.inf, x) * math.copysign(1.0, y)
    quotient = x / y
    return rank, _single(quotient) if rank == FLOAT_RANK else quotient


def numeric_sum(operands: list) -> tuple:
    """SPARQL's Sum (§18.5.1) of numeric operands: op:numeric-add over them in
    order, from ``"0"^^xsd:integer``, as :func:`add` adds two — the widest of
    their types, exact for integers and decimals, a float sum rounded to
    single precision at each addition, a double sum in IEEE order. Python
    adds a list of one type in one call; a mixed list promotes as it goes."""
    if not operands:
        return INTEGER_RANK, 0
    rank = max(r for r, _ in operands)
    if any(r != rank for r, _ in operands):
        total = (INTEGER_RANK, 0)
        for operand in operands:
            total = add(total, operand, False)
        return total
    return uniform_sum(rank, [[value for _, value in operands]])


def uniform_sum(rank: int, segments: list) -> tuple:
    """:func:`numeric_sum` of operands all of the rank ``rank``, given by
    their values, a segment (a sequence) after another: one sum, in order,
    across the segments."""
    if rank == INTEGER_RANK:
        return rank, sum([sum(segment) for segment in segments])
    if rank == DECIMAL_RANK:
        with localcontext(_EXACT):
            return rank, sum([sum(segment, Decimal(0)) for segment in segments], Decimal(0))
    if rank == FLOAT_RANK:
        # An array item holds what it is given at single precision, rounded
        # as `_single` rounds it — a C cast, infinite past the largest float
        # — in one step, where `_single` packs and unpacks.
        held = array("f", [0.0])
        try:
            for segment in segments:
                for number in segment:
                    held[0] += number
        except OverflowError:
            return rank, _single_sum(segments)
        return rank, held[0]
    # Not `sum`: Python's float sum compensates its rounding, IEEE does not.
    total = 0.0
    for segment in segments:
        for number in segment:
            total += number
    return rank, total


def _single_sum(segments: list) -> float:
    """The float sum of the segments' floats, rounded to single precision at
    each addition."""
    total = 0.0
    for segment in segments:
        for number in segment:
            total = _single(total + number)
    return total


def selected_sums(rank: int, numbers: list, selections: list, all_but: bool) -> list[tuple]:
    """:func:`uniform_sum` of the numbers at each of ``selections``, or with
    ``all_but`` of all the others: one native call
    (``vortex_rdf.sum_selections``) over ``numbers``, floats or doubles of
    the rank ``rank``. A selection is a sequence of ascending positions;
    ``None`` among the numbers is a position no sum reads."""
    held = array(
        "f" if rank == FLOAT_RANK else "d",
        [0.0 if number is None else number for number in numbers],
    )
    rows = array("Q", chain.from_iterable(selections))
    offsets = array("Q", accumulate(map(len, selections), initial=0))
    found = sum_selections(held, rows, offsets, all_but=all_but)
    sums = found.sums
    assert sums is not None, "floats and doubles have sums"
    # vortex-rdf takes a NaN for a null, and adds it nowhere.
    skipped = memoryview(found.nulls).cast("Q")
    return [
        (rank, math.nan if nans else total)
        for total, nans in zip(sums.to_list(), skipped, strict=True)
    ]


def sums_exactly(rank: int) -> bool:
    """Whether numbers of the rank ``rank`` add up exactly — integers and
    decimals — so that their sum is the same in any order, and a total less
    some of its operands is the sum of the others."""
    return rank <= DECIMAL_RANK


class ExactSums:
    """Sums of some of ``numbers`` — integers or decimals of the rank
    ``rank`` (:func:`sums_exactly`), ``None`` where there is none — each as
    :func:`uniform_sum` sums those operands. The sum of all but a few is the
    total less those few (:meth:`without`).

    A part is the sum of some operands and their least exponent (a decimal's;
    ``0`` for integers): a decimal sum is written with the least of ``0``
    and its operands' exponents ("1.10" plus "2.5" is "3.60"), which a total
    less an operand may not have ("3.601" less "0.001" is "3.600"), so
    :meth:`join` writes its parts' sum with that exponent."""

    def __init__(self, rank: int, numbers: list):
        self.rank = rank
        self.numbers = numbers
        present = [number for number in numbers if number is not None]
        self._decimal = rank == DECIMAL_RANK
        self._exponents: dict = {}
        if self._decimal:
            for number in present:
                exponent = number.as_tuple().exponent
                self._exponents[exponent] = self._exponents.get(exponent, 0) + 1
            with localcontext(_EXACT):
                total = sum(present, Decimal(0))
        else:
            total = sum(present)
        self._every = (total, min(self._exponents, default=0))

    def every(self) -> tuple:
        """The part of all the numbers."""
        return self._every

    def only(self, positions) -> tuple:
        """The part of the numbers at ``positions``."""
        numbers = self.numbers
        found = [numbers[p] for p in positions if numbers[p] is not None]
        if not self._decimal:
            return sum(found), 0
        with localcontext(_EXACT):
            total = sum(found, Decimal(0))
        return total, min([number.as_tuple().exponent for number in found], default=0)

    def without(self, positions) -> tuple:
        """The part of the numbers but those at ``positions``: the total
        less theirs."""
        numbers = self.numbers
        found = [numbers[p] for p in positions if numbers[p] is not None]
        if not found:
            return self._every
        total = self._every[0]
        if not self._decimal:
            return total - sum(found), 0
        left = dict(self._exponents)
        for number in found:
            left[number.as_tuple().exponent] -= 1
        with localcontext(_EXACT):
            total -= sum(found, Decimal(0))
        return total, min([exponent for exponent, n in left.items() if n], default=0)

    def join(self, parts: list) -> tuple:
        """:func:`uniform_sum` of the operands of ``parts``: their sums
        added, a decimal one written with the least of ``0`` and their
        exponents. Only trailing zeros go: every operand has as many
        digits after the point or fewer."""
        if not self._decimal:
            return self.rank, sum([total for total, _ in parts])
        exponent = min([0, *(exponent for _, exponent in parts)])
        with localcontext(_EXACT):
            total = sum([total for total, _ in parts], Decimal(0))
            return self.rank, total.quantize(Decimal((0, (1,), exponent)))


#: The precision of an average's decimal quotient: XPath leaves it to the
#: implementation (at least 18 digits); rdflib divides in Python's default
#: context, 28 digits, rounding half to even.
_QUOTIENT = Context(prec=28)


def numeric_average(total: tuple, count: int) -> tuple:
    """SPARQL's Avg (§18.5.1) of ``count`` numbers whose Sum is ``total``:
    op:numeric-divide of the sum by the count — an integer sum's quotient a
    decimal (28 digits, :data:`_QUOTIENT`), a float's a float rounded once to
    single precision, a double's a double."""
    rank, value = total
    if rank <= DECIMAL_RANK:
        return DECIMAL_RANK, _QUOTIENT.divide(Decimal(value), Decimal(count))
    quotient = value / count
    if rank == FLOAT_RANK:
        return rank, _nearest_single(quotient, lambda: Fraction(value) / count)
    return rank, quotient


def _float_spelling(value: float, single: bool) -> str:
    """A float or double as Python spells it ("6.0", "1e+100"), with the
    fewest digits that read back as the same value; XML Schema's spellings of
    the special values."""
    if math.isnan(value):
        return "NaN"
    if math.isinf(value):
        return "INF" if value > 0 else "-INF"
    if not single:
        return repr(value)
    for digits in range(1, 10):
        text = f"{value:.{digits}g}"
        if _single(float(text)) == value:
            break
    return text if "." in text or "e" in text else text + ".0"


#: The datatype of an arithmetic result of each rank.
_RANK_TYPE = (_XSD_INTEGER, _DECIMAL, FLOAT, _DOUBLE)
#: The datatypes of an arithmetic result's literal.
RESULT_TYPES = frozenset(_RANK_TYPE)


def _number_spelling(operand: tuple) -> str:
    """The lexical form rdflib writes for a number of a rank."""
    rank, value = operand
    if rank == INTEGER_RANK:
        return str(value)
    if rank == DECIMAL_RANK:
        return format(value, "f")
    return _float_spelling(value, rank == FLOAT_RANK)


class _NumberView(TermView):
    """A computed number, a sum or a cast, as the literal it is. Its value,
    ``operand``, is known; its lexical form, the one rdflib writes for that
    value (:func:`_number_spelling`), is written the first time it is read,
    since a comparison or a sum reads the value alone."""

    __slots__ = ()

    def __init__(self, operand: tuple):
        self.kind, self.dt, self.lang = LITERAL, _RANK_TYPE[operand[0]], None
        self.operand, self.compared = operand, UNREAD

    def __getattr__(self, name: str):
        # Only reached for an empty slot: `lex`, until it is first read.
        operand = self.operand
        if name != "lex" or not isinstance(operand, tuple):
            raise AttributeError(name)
        self.lex = lex = _number_spelling(operand)
        return lex


def number_term(operand: tuple) -> TermView:
    """An arithmetic result as the literal it is: its type the operands'
    wider one, its lexical form the one rdflib writes for that value, where
    the specification leaves the form open."""
    return _NumberView(operand)


def written_number(number: TermView) -> TermView:
    """The term view of the literal rdflib makes of a computed number
    (:func:`number_term`), ``Literal(lex, datatype=dt)``, built without the
    literal, which a query that only compares the number never needs
    (vortex-rdflib#111). rdflib normalizes the lexical form of a float or a
    double it makes to Python's spelling of the double the form reads as:
    "9.25e+03" to "9250.0", and "INF" to "inf", which no XML Schema float
    spells, so the literal is no number. The view keeps the number its
    lexical form reads as (``TermView.operand``), the one a parse of it
    gives: a float's from the double its spelling reads as, rounded to the
    nearest float (:func:`_nearest_single`), an integer's as it is."""
    lex, dt, operand = number.lex, number.dt, number.operand
    assert isinstance(operand, tuple) and dt is not None, "a computed number is typed and known"
    rank = operand[0]
    if rank >= FLOAT_RANK and rdflib.NORMALIZE_LITERALS:
        double = float(lex)
        lex = repr(double)
        if math.isinf(double) or math.isnan(double):
            operand = None
        elif rank == FLOAT_RANK:
            operand = rank, _nearest_single(double, lambda: Decimal(lex))
        else:
            operand = rank, double
    elif rank != INTEGER_RANK:
        # A decimal, and a float or a double rdflib leaves as it is spelled.
        value = _parsed_number(dt, lex)
        operand = None if value is None else (rank, value)
    view = TermView(LITERAL, lex, dt)
    view.operand = operand
    return view


def written_spelling(written: TermView) -> str:
    """The spelling the dictionary would hold a written number's literal
    by (:func:`written_number`), as ``terms.canonical_spelling`` spells the
    literal: a number's lexical form holds nothing the store escapes."""
    return f'"{written.lex}"^^<{written.dt}>'


# --- dateTime and date: XML Schema's partial order -------------------------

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


def _datetime_value(view: TermView):
    m = None if view.lex is None else _DATETIME_LEX.fullmatch(view.lex)
    if m is None:
        return None
    year, month, day, hour, minute = (int(g) for g in m.group(1, 2, 3, 4, 5))
    return _instant(year, month, day, hour, minute, Decimal(m.group(6)), m.group(7))


def _date_value(view: TermView):
    m = None if view.lex is None else _DATE_LEX.fullmatch(view.lex)
    if m is None:
        return None
    year, month, day = (int(g) for g in m.group(1, 2, 3))
    return _instant(year, month, day, 0, 0, Decimal(0), m.group(4))


def _instant_order(a, b):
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


# --- value spaces ------------------------------------------------------------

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
    _XSD_DATETIME: (_DATETIME, _datetime_value),
    _XSD_DATE: (_DATE, _date_value),
    **dict.fromkeys(NUMERIC_TYPES, (_NUMERIC, numeric_operand)),
}


def _left_open(view: TermView) -> bool:
    """A literal of an XML Schema type SPARQL 1.1 names no operator for (time,
    the durations, gYear and the other XSD types outside :data:`_SPACES`):
    the specification leaves what its values equal, and how they order, to
    the implementation (§17.4.1.7), and rdflib's evaluator decides it."""
    dt = view.dt
    return dt is not None and dt.startswith(_XSD) and dt not in _SPACES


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
        x, y = _common(x, y)
        return x == y
    if space in (_DATETIME, _DATE):
        order = _instant_order(x, y)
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
        x, y = _common(x, y)
        return x < y, x == y
    if space in (_DATETIME, _DATE):
        order = _instant_order(x, y)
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
    {XSD_STRING, FLOAT, _DOUBLE, _DECIMAL, _XSD_INTEGER, XSD_BOOLEAN, _XSD_DATETIME}
)


#: The rank of each numeric type a cast can target.
_CAST_RANK = {
    _XSD_INTEGER: INTEGER_RANK,
    _DECIMAL: DECIMAL_RANK,
    FLOAT: FLOAT_RANK,
    _DOUBLE: DOUBLE_RANK,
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
    if target != _XSD_DATETIME or space == _LANG:
        return ERROR
    return a if space == _DATETIME else _midnight(a)


def _cast_lexical(target: str, text: str):
    """A string's cast: its whitespace-collapsed lexical form ``text`` read in
    ``target``'s lexical space (XML Schema), an error outside it."""
    if target == XSD_BOOLEAN:
        value = _BOOLEAN_LEX.get(text)
        return ERROR if value is None else TRUE if value else FALSE
    if target == _XSD_DATETIME:
        view = TermView(LITERAL, text, dt=_XSD_DATETIME)
        return view if _datetime_value(view) is not None else ERROR
    value = _parsed_number(target, text)
    return ERROR if value is None else number_term((_CAST_RANK[target], value))


def spelled_cast(target: str) -> "SpelledCast":
    """The cast to ``target``, one of :data:`CAST_TYPES` but xsd:string, of a
    term's string (``STR``, or the cast to xsd:string), read from the term's
    spelling, as the dictionary holds it, without the term's view: a
    literal's lexical form, whatever its datatype or tag, or an IRI's string
    read in ``target``'s lexical space (:func:`_cast_lexical`), as
    :func:`cast` reads the simple literal ``STR`` makes; ``ERROR`` for a
    blank node, which has no string. ``None`` for a spelling that escapes a
    character, whose lexical form its view unescapes, and for one
    ``terms.parse_spelling`` rejects: the caller reads those from their
    views. To a float or a double, the cast also reads a batch of spellings
    to numbers (:meth:`SpelledCast.numbers`)."""
    return SpelledCast(target)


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


class SpelledCast:
    """The cast of a term's string to ``target``, read from the term's
    spelling (:func:`spelled_cast`): called on one spelling, its value.
    ``rank`` is the rank of the numbers :meth:`numbers` reads, ``None``
    where the target is neither a float nor a double and it reads none."""

    __slots__ = ("target", "rank")

    def __init__(self, target: str) -> None:
        self.target = target
        self.rank = binary_rank(target)

    def __call__(self, spelling: str):
        text = _spelled_string(spelling)
        if text is None or text is ERROR:
            return text
        return _cast_lexical(self.target, text.strip(_XML_SPACE))

    def numbers(self, spellings: list) -> list:
        """The number, ``(rank, value)``, of each spelling whose string is a
        plain numeral, digits with at most one point, where the target is a
        float or a double: the value the cast of that spelling alone reads
        (:func:`_parsed_number`), read in one batch with no term view
        (vortex-rdflib#110). ``None`` for every other spelling, and for
        every spelling where the target is another type: the caller casts
        those one at a time."""
        found: list = [None] * len(spellings)
        rank = self.rank
        if rank is None:
            return found
        at, texts = [], []
        for k, spelling in enumerate(spellings):
            text = _spelled_string(spelling)
            if text is not None and text is not ERROR:
                digits = text.replace(".", "", 1)
                if digits.isascii() and digits.isdigit():
                    at.append(k)
                    texts.append(text)
        doubles = list(map(float, texts))
        if rank == DOUBLE_RANK:
            for k, double in zip(at, doubles, strict=True):
                found[k] = (rank, double)
            return found
        # Every double rounded to single precision at once, and its bits,
        # which tell where the rounding needs _nearest_single's care.
        singles = array("f", doubles)
        bits = array("Q", array("d", doubles).tobytes())
        for k, text, double, single, low in zip(at, texts, doubles, singles, bits, strict=True):
            if single != double and (
                low & _BELOW_SINGLE == _HALFWAY
                or math.isinf(single)
                or abs(double) < _SMALLEST_NORMAL_SINGLE
            ):
                single = _nearest_single(double, lambda text=text: Decimal(text))
            found[k] = (rank, single)
        return found


def _cast_number(target: str, rank: int, value):
    """XPath's cast of a number of ``rank`` (a boolean is 1 or 0): to a
    boolean, false for zero and NaN; to a number, the target type's value —
    the nearest one for a float or a double (:func:`_promote`), the number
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
    return number_term((to, int(value) if to == INTEGER_RANK else _promote(value, rank, to)))


def _midnight(date: TermView):
    """A date's cast to xsd:dateTime (XPath): its day's midnight, in its
    timezone."""
    m = _DATE_LEX.fullmatch(date.lex)
    if m is None:  # literal_value reads no other date
        return ERROR
    year, month, day, tz = m.groups()
    return TermView(LITERAL, f"{year}-{month}-{day}T00:00:00{tz or ''}", dt=_XSD_DATETIME)


# --- REGEX: XPath's flags and metacharacters ---------------------------------

#: XPath's REGEX flags (F&O §5.6.1.1) and the ``re`` flags they set.
_REGEX_FLAGS = {"i": re.IGNORECASE, "s": re.DOTALL, "m": re.MULTILINE, "x": 0, "q": 0}


#: What ``re.compile`` raises for a pattern it cannot compile: a syntax error,
#: a repetition count past its limit, nesting past the recursion limit.
_COMPILE_ERRORS = (re.error, OverflowError, RecursionError)


#: XPath escapes Python's ``re`` lacks: Unicode categories and blocks
#: (``\p{Lu}``) and XML name characters (``\i``, ``\c``).
_XPATH_ONLY_ESCAPE = re.compile(r"\\[pPiIcC]")


#: XPath's whitespace, which flag ``x`` removes outside character classes.
_XPATH_SPACE = frozenset("\t\n\r ")


class RegexSpec(NamedTuple):
    """A REGEX's pattern and flags once checked, and the pattern compiled
    (:func:`regex_spec`)."""

    pattern: str
    flags: str
    regex: re.Pattern


def regex_spec(node, consts: dict):
    """A REGEX node's pattern and flags, when neither reads a block variable
    (:func:`fold`, with ``consts``), as XPath's ``fn:matches`` reads them
    (§17.4.3.14): a :class:`RegexSpec`; ``ERROR`` when they make every call
    an error — the pattern or the flags no simple literal, a flag not
    XPath's, a pattern XPath rejects; ``None`` for a pattern or flags read
    per row, or a pattern XPath accepts and ``re`` cannot compile
    (:data:`_COMPILE_ERRORS`), which only rdflib's evaluator can try. The
    fast route and the native recognizer read a REGEX through it."""
    given = field(node, "flags")
    pattern = fold(field(node, "pattern"), consts)
    flags = None if given is None else fold(given, consts)
    if pattern is None or (given is not None and flags is None):
        return None
    operands = (pattern,) if flags is None else (pattern, flags)
    if not all(isinstance(term, Literal) and simple_literal(view_of(term)) for term in operands):
        return ERROR
    flags = "" if flags is None else str(flags)
    if not all(flag in _REGEX_FLAGS for flag in flags):
        return ERROR
    try:
        regex = _compile(str(pattern), flags)
    except _COMPILE_ERRORS:
        return None
    if regex is ERROR:
        return ERROR
    return RegexSpec(str(pattern), flags, regex)


def _xpath_pattern(pattern: str, flags: str) -> str:
    """An XPath regular expression (``fn:matches``) as a Python one: ``x``
    drops whitespace outside character classes, and ``$`` matches only at the
    very end unless ``m`` (Python's also matches before a final newline)."""
    out = []
    depth = 0
    chars = iter(pattern)
    for char in chars:
        if char == "\\":
            out.append(char + next(chars, ""))
            continue
        if char == "[":
            depth += 1
        elif char == "]" and depth:
            depth -= 1
        elif depth == 0:
            if "x" in flags and char in _XPATH_SPACE:
                continue
            if char == "$" and "m" not in flags:
                char = r"\Z"
        out.append(char)
    return "".join(out)


def _compile(pattern: str, flags: str):
    """A REGEX pattern compiled as XPath reads it with ``flags`` (XPath's,
    checked), or ``ERROR`` for a pattern XPath rejects too (§17.4.3.14: an
    invalid pattern is an error). With ``q`` the pattern is matched
    literally, and only ``i`` still applies.

    A pattern XPath accepts but ``re`` cannot compile — an XPath-only escape
    (``\\p{Lu}``), a repetition count past ``re``'s limit, nesting past the
    recursion limit — raises what ``re`` raised (:data:`_COMPILE_ERRORS`):
    it cannot be evaluated here."""
    compile_flags = 0
    if "q" in flags:
        source = re.escape(pattern)
        if "i" in flags:
            compile_flags = re.IGNORECASE
    else:
        source = _xpath_pattern(pattern, flags)
        for flag in flags:
            compile_flags |= _REGEX_FLAGS[flag]
    try:
        return re.compile(source, compile_flags)
    except re.error:
        if _XPATH_ONLY_ESCAPE.search(pattern):
            raise
        return ERROR
