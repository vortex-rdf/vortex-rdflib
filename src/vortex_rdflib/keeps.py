"""Which codes a native match admits at one position: a keep, the value of
``keep={position: ...}`` in vortex-rdf's calls. It is one of

- a code range ``(lo, hi)``, half-open;
- several code ranges, a list of them, ascending and with a code between any
  two; the empty list admits nothing;
- a column of codes, a ``U64Column``, ascending and unique.

One range is always the pair, never a list of one: a native call reads it
faster (:func:`of_ranges`).
"""

from array import array
from bisect import bisect_left
from collections.abc import Callable, Hashable, Iterable

from vortex_rdf import U64Column

type CodeRange = tuple[int, int]
type Ranges = CodeRange | list[CodeRange]
type Keep = Ranges | U64Column


def is_empty(keep: Keep) -> bool:
    """Whether ``keep`` admits no code."""
    if isinstance(keep, U64Column):
        return not len(keep)
    return all(lo >= hi for lo, hi in _listed(keep))


def of_ranges(ranges: Iterable[CodeRange]) -> Ranges:
    """The keep that admits the codes of ``ranges``, given in any order:
    ranges that touch or overlap become one, and an empty one goes."""
    merged: list[CodeRange] = []
    for lo, hi in sorted(ranges):
        if lo >= hi:
            continue
        if merged and lo <= merged[-1][1]:
            merged[-1] = merged[-1][0], max(merged[-1][1], hi)
        else:
            merged.append((lo, hi))
    return merged[0] if len(merged) == 1 else merged


def intersect(keeps: Iterable[Keep]) -> Keep:
    """The keep that admits the codes every one of ``keeps`` (at least one)
    admits. Columns meet in the native merge join, and ranges slice what it
    leaves."""
    columns: list[U64Column] = []
    common: list[CodeRange] | None = None
    for keep in keeps:
        if isinstance(keep, U64Column):
            columns.append(keep)
        else:
            common = _listed(keep) if common is None else _overlaps(common, _listed(keep))
    if not columns:
        assert common is not None, "an intersection of no keeps"
        return of_ranges(common)
    columns.sort(key=len)
    result = columns[0]
    for other in columns[1:]:
        if not len(result):
            break
        rows, _ = result.join_indices(other)
        result = result.take(rows)
    return result if common is None else _sliced(result, common)


def holds(column: U64Column) -> Callable[[int], bool]:
    """A column keep as a test of one code, for rows that no native match
    narrowed."""
    view = memoryview(column).cast("Q")

    def test(code: int) -> bool:
        index = bisect_left(view, code)
        return index < len(view) and view[index] == code

    return test


def key(keep: Keep) -> Hashable:
    """What a memoized match is found by: a keep's ranges, or a column
    itself, as comparing its codes would cost what it saves."""
    return tuple(keep) if isinstance(keep, list) else keep


def summary(keep: Keep) -> dict:
    """A keep as an event's JSON: its ranges, or how many codes it lists."""
    if isinstance(keep, U64Column):
        return {"codes": len(keep)}
    if isinstance(keep, tuple):
        return {"range": list(keep)}
    return {"ranges": [list(bounds) for bounds in keep]}


def _listed(keep: Ranges) -> list[CodeRange]:
    return [keep] if isinstance(keep, tuple) else keep


def _overlaps(left: list[CodeRange], right: list[CodeRange]) -> list[CodeRange]:
    """The codes in a range of both, each side ascending and its ranges
    apart."""
    out = []
    i = j = 0
    while i < len(left) and j < len(right):
        lo, hi = max(left[i][0], right[j][0]), min(left[i][1], right[j][1])
        if lo < hi:
            out.append((lo, hi))
        if left[i][1] < right[j][1]:
            i += 1
        else:
            j += 1
    return out


def _sliced(column: U64Column, ranges: list[CodeRange]) -> U64Column:
    """The codes of ``column`` that ``ranges`` hold; itself where they hold
    all."""
    view = memoryview(column).cast("Q")
    codes = array("Q")
    for lo, hi in ranges:
        codes.frombytes(view[bisect_left(view, lo) : bisect_left(view, hi)].cast("B"))
    return column if len(codes) == len(view) else U64Column(codes)
