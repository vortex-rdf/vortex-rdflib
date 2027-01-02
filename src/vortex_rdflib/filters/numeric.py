"""XPath's numbers as SPARQL 1.1 computes with them: the numeric datatypes and
their lexical forms, type promotion, the arithmetic operators, sums and
averages, and a computed number as the literal it is.

A number is a ``(rank, value)`` pair (:func:`numeric_operand`): the rank its
datatype has in XPath's promotion, and its value as Python holds it.
"""

import math
import re
import struct
from array import array
from decimal import MAX_EMAX, MAX_PREC, MIN_EMIN, Context, Decimal, InvalidOperation, localcontext
from fractions import Fraction
from itertools import accumulate, chain

import rdflib
from vortex_rdf import sum_selections

from ..terms import LITERAL, UNREAD, XSD, TermView
from .errors import ERROR

XSD_INTEGER = XSD + "integer"


#: The datatypes derived from xsd:integer, each with its lexical form
#: ``[+-]?[0-9]+`` and, where the type bounds it, its value range.
_INT_LIKE = frozenset(
    XSD + name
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


XSD_DECIMAL = XSD + "decimal"


XSD_FLOAT = XSD + "float"


XSD_DOUBLE = XSD + "double"


_RANGES = {
    XSD + "long": (-(2**63), 2**63 - 1),
    XSD + "int": (-(2**31), 2**31 - 1),
    XSD + "short": (-32768, 32767),
    XSD + "byte": (-128, 127),
    XSD + "unsignedLong": (0, 2**64 - 1),
    XSD + "unsignedInt": (0, 2**32 - 1),
    XSD + "unsignedShort": (0, 65535),
    XSD + "unsignedByte": (0, 255),
    XSD + "nonNegativeInteger": (0, None),
    XSD + "positiveInteger": (1, None),
    XSD + "nonPositiveInteger": (None, 0),
    XSD + "negativeInteger": (None, -1),
}


_INTEGER_LEX = re.compile(r"[+-]?[0-9]+")
_DECIMAL_LEX = re.compile(r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)")
_FLOAT_LEX = re.compile(r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?|[+-]?INF|NaN")


#: The ranks of XPath's numeric type promotion (F&O §B.1): an operation on
#: two numbers promotes both to the wider type, integer < decimal < float <
#: double. Every type derived from xsd:integer ranks as xsd:integer.
INTEGER_RANK, DECIMAL_RANK, FLOAT_RANK, DOUBLE_RANK = range(4)


_RANK = dict.fromkeys(_INT_LIKE, INTEGER_RANK) | {
    XSD_DECIMAL: DECIMAL_RANK,
    XSD_FLOAT: FLOAT_RANK,
    XSD_DOUBLE: DOUBLE_RANK,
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


def nearest_single(double: float, exact) -> float:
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


def parsed_number(dt: str, lex: str):
    """The value of a numeric lexical form of type ``dt``, or ``None``."""
    if dt in _INT_LIKE:
        if not _INTEGER_LEX.fullmatch(lex):
            return None
        value = int(lex)
        lo, hi = _RANGES.get(dt, (None, None))
        if (lo is not None and value < lo) or (hi is not None and value > hi):
            return None
        return value
    if dt == XSD_DECIMAL:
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
    return nearest_single(value, lambda: Decimal(lex)) if dt == XSD_FLOAT else value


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
        value = None if rank is None else parsed_number(dt, lex)
        if value is not None:
            operand = (rank, value)
    view.operand = operand
    return operand


def numeric_value(view: TermView):
    """The value of a well-typed numeric literal (:func:`numeric_operand`),
    or ``None``."""
    operand = numeric_operand(view)
    return None if operand is None else operand[1]


def promote(value, rank: int, to: int):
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
    return nearest_single(double, lambda: value) if to == FLOAT_RANK else double


def common(a: tuple, b: tuple):
    """The values of two numeric operands, both promoted to the wider type."""
    (ra, x), (rb, y) = a, b
    rank = max(ra, rb)
    return promote(x, ra, rank), promote(y, rb, rank)


def add(a: tuple, b: tuple, subtract: bool) -> tuple:
    """``A + B`` (or ``A - B``) over two numeric operands, in the wider of
    their types: exact for integers and decimals, IEEE for floats and
    doubles (a float sum computed in double precision and rounded once, which
    gives the single-precision sum)."""
    rank = max(a[0], b[0])
    x, y = common(a, b)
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
    x, y = common(a, b)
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
    x, y = common(a, b)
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
        return rank, nearest_single(quotient, lambda: Fraction(value) / count)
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
_RANK_TYPE = (XSD_INTEGER, XSD_DECIMAL, XSD_FLOAT, XSD_DOUBLE)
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
    nearest float (:func:`nearest_single`), an integer's as it is."""
    lex, dt, operand = number.lex, number.dt, number.operand
    assert isinstance(operand, tuple) and dt is not None, "a computed number is typed and known"
    rank = operand[0]
    if rank >= FLOAT_RANK and rdflib.NORMALIZE_LITERALS:
        double = float(lex)
        lex = repr(double)
        if math.isinf(double) or math.isnan(double):
            operand = None
        elif rank == FLOAT_RANK:
            operand = rank, nearest_single(double, lambda: Decimal(lex))
        else:
            operand = rank, double
    elif rank != INTEGER_RANK:
        # A decimal, and a float or a double rdflib leaves as it is spelled.
        value = parsed_number(dt, lex)
        operand = None if value is None else (rank, value)
    view = TermView(LITERAL, lex, dt)
    view.operand = operand
    return view


def written_spelling(written: TermView) -> str:
    """The spelling the dictionary would hold a written number's literal
    by (:func:`written_number`), as ``terms.canonical_spelling`` spells the
    literal: a number's lexical form holds nothing the store escapes."""
    return f'"{written.lex}"^^<{written.dt}>'
