"""Numbers read by term code from the value columns of the dictionary, with
no term decoded (:func:`column_numbers`, vortex-rdflib#69).

vortex-rdf orders a dictionary's literals by type and then by value and
keeps the values of each type in a column: an integer's in ``int``, a
float's in ``float``, and in ``number`` the number another datatype's text
spells, such as a price typed with a currency. An operand that reads the
number of a variable, or casts the variable or its string to xsd:float or
xsd:double, finds it there for every row of a column of codes in one native
call.
"""

import sys
from array import array
from collections.abc import Iterable
from typing import NamedTuple

from vortex_rdf import CodeValues, GroupFold, U64Column, fold_by_group

from .. import boundary
from ..code_columns import code_column, first_stored
from ..terms import IRI
from .numeric import DECIMAL_RANK, DOUBLE_RANK, FLOAT_RANK, INTEGER_RANK


class NumberRead(NamedTuple):
    """Which number of a term an operand reads: the term's own (``rank``
    ``None``), or the one a cast to xsd:float or xsd:double, the type of the
    rank ``rank``, makes of the term or of its string (``of_string``)."""

    rank: int | None = None
    of_string: bool = False


#: The rank of the numbers a value column holds.
_COLUMN_RANK = {
    "int": INTEGER_RANK,
    "decimal": DECIMAL_RANK,
    "float": FLOAT_RANK,
    "double": DOUBLE_RANK,
    "number": DOUBLE_RANK,
}

#: The value columns that hold what each read makes of a term, or the double
#: it is the nearest float to. ``number`` answers a cast of a term's string
#: alone: a literal of an unknown datatype is no number to SPARQL. A string's
#: double is not in ``float``, which holds it rounded to single precision,
#: and the ``-0.0`` that ``"-0"`` spells not in ``int``, which has one zero.
_ANSWERED_BY = {
    NumberRead(): frozenset({"int", "decimal", "float", "double"}),
    NumberRead(FLOAT_RANK): frozenset({"int", "float", "double"}),
    NumberRead(DOUBLE_RANK): frozenset({"int", "float", "double"}),
    NumberRead(FLOAT_RANK, of_string=True): frozenset({"float", "double", "number"}),
    NumberRead(DOUBLE_RANK, of_string=True): frozenset({"double", "number"}),
}


class Numbers(NamedTuple):
    """The numbers of a column of terms, a row a term: ``rank`` is their
    type's, ``values`` holds them as that type does (an integer in 64 bits,
    an xsd:float at single precision) and ``valid`` has a byte a row, 0 where
    the row holds none."""

    rank: int
    values: CodeValues | array
    valid: bytes | bytearray

    def to_list(self) -> list:
        """Each row's number, ``None`` where it holds none."""
        if isinstance(self.values, CodeValues):
            return self.values.to_list()
        if 0 not in self.valid:
            return self.values.tolist()
        return [n if ok else None for n, ok in zip(self.values, self.valid, strict=True)]

    def at(self, rows: Iterable[int]) -> list:
        """The numbers at ``rows``, which hold one each: integers, floats or
        doubles."""
        held = self.values
        raw = memoryview(held).cast(held.format) if isinstance(held, CodeValues) else held
        return [raw[row] for row in rows]

    def fold(self, ids: U64Column, groups: int) -> GroupFold:
        """The numbers of each of ``groups`` groups, ``ids`` each row's, folded
        by vortex-rdf (``fold_by_group``): a row without one is a null."""
        valid = None if isinstance(self.values, CodeValues) else self.valid
        return fold_by_group(self.values, ids, groups, validity=valid)


def column_numbers(codes, read: NumberRead, column: U64Column) -> Numbers | None:
    """The number ``read`` reads of the term of each code of ``column``
    (codes of the file's dictionary, ``OpenFile.codes``), from the value
    column of the first code's type; ``None`` where that column does not hold
    it (:data:`_ANSWERED_BY`), or no code is the dictionary's.

    A row holds no number, and is the caller's to compute from its term,
    where the code is of another column's type, has no value there (an
    ill-typed literal, a special float, an integer past 64 bits), is not the
    dictionary's (negative in two's complement: the query's own code or an
    unbound value), or where rounding its double to an xsd:float might miss
    the nearest float (:func:`_doubtful_rows`)."""
    first = first_stored(column)
    section = None if first is None else codes.sections.section_of_code(first)
    name = None if section is None else section.column
    if name is None or name not in _ANSWERED_BY[read]:
        return None
    dictionary = boundary.dictionary(codes)
    try:
        held = dictionary.values_of_codes(name, column)
    except ValueError:  # a code that is not the dictionary's: read as one without a number
        iri, _ = codes.kind_ranges.range(IRI)
        signed = memoryview(column).cast("q")
        held = dictionary.values_of_codes(
            name, array("q", [code if code >= 0 else iri for code in signed])
        )
    rank = _COLUMN_RANK[name] if read.rank is None else read.rank
    if rank == _COLUMN_RANK[name]:
        return Numbers(rank, held, held.validity)
    raw = memoryview(held).cast(held.format)
    doubles = raw if held.format == "d" else array("d", raw)
    if rank == DOUBLE_RANK:
        return Numbers(rank, array("d", doubles), held.validity)
    valid = bytearray(held.validity)
    for row in _doubtful_rows(doubles):
        valid[row] = 0
    return Numbers(rank, array("f", doubles), valid)


def numbers_by_code(codes, read: NumberRead, given: Iterable) -> tuple[int, dict]:
    """The numbers ``read`` reads of the terms of ``given``, codes or ``None``
    for an unbound value, that one value column holds
    (:func:`column_numbers`): their type's rank, and the number at each code
    it holds one of."""
    listed = [code for code in given if code is not None]
    found = column_numbers(codes, read, code_column(listed))
    if found is None:
        return INTEGER_RANK, {}
    numbers = zip(listed, found.to_list(), strict=True)
    if 0 in found.valid:
        return found.rank, {code: number for code, number in numbers if number is not None}
    return found.rank, dict(numbers)


#: Where a double keeps, in the host's byte order, the bytes of its
#: significand below a float's — its low 29 bits, lowest byte first — and
#: the byte of its sign and the top of its exponent.
_LITTLE = sys.byteorder == "little"
_LOW_BYTES, _HALF_BYTE, _TOP_BYTE = ((0, 1, 2), 3, 7) if _LITTLE else ((7, 6, 5), 4, 0)
#: Which values of the byte that holds the top five of those bits a number
#: halfway between two floats has: the first bit set, the others clear.
_IS_HALF = bytes(byte & 0x1F == 0x10 for byte in range(256))
#: Which top bytes a double below 2**-111 has: zero, every number below the
#: normal floats (2**-126) and a few above.
_IS_TINY = bytes(byte & 0x7F <= 0x38 for byte in range(256))


def _doubtful_rows(doubles) -> list[int]:
    """The rows of ``doubles``, each the nearest double to a number, whose
    nearest float may not be the number's: a double exactly halfway between
    two floats, where the number itself decides, and one but zero below the
    normal floats, whose halfway points are elsewhere
    (:func:`.numeric.nearest_single`). Found a byte of every double at a
    time, so that a column of numbers without one costs no step a row."""
    raw = memoryview(doubles).cast("B")
    doubtful = []
    halves = bytes(raw[_HALF_BYTE::8]).translate(_IS_HALF)
    row = halves.find(1)
    while row >= 0:
        if not any(raw[8 * row + byte] for byte in _LOW_BYTES):
            doubtful.append(row)
        row = halves.find(1, row + 1)
    tiny = bytes(raw[_TOP_BYTE::8]).translate(_IS_TINY)
    row = tiny.find(1)
    while row >= 0:
        if doubles[row]:
            doubtful.append(row)
        row = tiny.find(1, row + 1)
    return doubtful
