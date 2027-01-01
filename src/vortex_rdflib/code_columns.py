"""Native columns (``vortex_rdf.U64Column``) of a query's term codes: the
dictionary's as they are, a foreign term's (negative,
``QueryTerms.foreign``) in two's complement, and an unbound value as
:data:`UNBOUND`. So any rows of codes go through vortex-rdf's kernels, which
compare 64 bits.
"""

import sys
from array import array
from itertools import compress, count
from operator import eq

from vortex_rdf import U64Column

#: An unbound value: the least signed code, no foreign term's, which count
#: down from -1.
UNBOUND = -(1 << 63)
#: The byte of a code, in the host's order, that tells it from
#: :data:`UNBOUND`, its highest, and a 0 for that byte of an unbound value.
_TOP_BYTE = 7 if sys.byteorder == "little" else 0
_UNBOUND_TOP = 0x80
_IS_BOUND = bytes(byte != _UNBOUND_TOP for byte in range(256))
#: A 1 for that byte of a dictionary's code, which has no sign bit.
_IS_STORED = bytes(byte < 0x80 for byte in range(256))


def code_column(codes: list) -> U64Column:
    """A list of codes, ``None`` unbound, as a native column."""
    try:
        held = array("q", codes)
    except TypeError:
        held = array("q", [UNBOUND if code is None else code for code in codes])
    return U64Column(memoryview(held).cast("B"))


def column_codes(column: U64Column) -> list:
    """The codes of a native column, ``None`` unbound."""
    codes = memoryview(column).cast("q").tolist()
    if bound_rows(column) is None:
        return codes
    return [None if code == UNBOUND else code for code in codes]


def bound_rows(column: U64Column) -> bytes | None:
    """A byte a row of a native column, 0 where it is unbound; ``None`` where
    every row is bound."""
    tops = bytes(memoryview(column)[_TOP_BYTE::8])
    return tops.translate(_IS_BOUND) if _UNBOUND_TOP in tops else None


def _equal_rows_in_python(a: U64Column, b: U64Column) -> U64Column:
    """The rows where two equally long columns hold the same code,
    ascending."""
    codes = (memoryview(column).cast("Q") for column in (a, b))
    return U64Column(array("Q", compress(count(), map(eq, *codes))))


#: :func:`_equal_rows_in_python` inside vortex-rdf, from the release that has
#: it (vortex-rdf/vortex-rdf#446).
equal_rows = getattr(U64Column, "equal_rows", _equal_rows_in_python)


def first_stored(column: U64Column) -> int | None:
    """The first code of a native column that is the dictionary's, neither a
    foreign term's nor an unbound value; ``None`` where there is none."""
    row = bytes(memoryview(column)[_TOP_BYTE::8]).translate(_IS_STORED).find(1)
    return None if row < 0 else memoryview(column).cast("q")[row]
