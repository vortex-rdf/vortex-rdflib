"""The codes a native match admits at one position (``vortex_rdflib.keeps``):
one code range, several, or a column of codes."""

from itertools import product

import pytest
from tests.support import kept_codes
from vortex_rdf import U64Column

from vortex_rdflib import keeps

#: Keeps of every form over the codes 0 to 19, each with the codes it admits.
KEEPS = {
    "a range": (4, 11),
    "a range of one code": (9, 10),
    "every code": (0, 20),
    "no code of a range": (7, 7),
    "ranges": [(1, 3), (6, 10), (14, 20)],
    "ranges between those": [(3, 6), (12, 14)],
    "ranges that overlap them": [(0, 2), (9, 15)],
    "no range": [],
    "codes": U64Column([0, 2, 6, 7, 9, 10, 14, 19]),
    "other codes": U64Column([2, 3, 9, 12, 13, 14]),
    "no codes": U64Column([]),
}


def in_the_shortest_form(keep) -> bool:
    """One range is a pair, and several are ascending with a code between
    any two, none of them empty."""
    if not isinstance(keep, list):
        return True
    bounds = [bound for lo_hi in keep for bound in lo_hi]
    return len(keep) != 1 and bounds == sorted(set(bounds))


@pytest.mark.parametrize(
    ("ranges", "keep"),
    [
        ([(3, 8)], (3, 8)),
        ([(3, 8), (10, 12)], [(3, 8), (10, 12)]),
        ([(10, 12), (3, 8)], [(3, 8), (10, 12)]),
        ([(3, 8), (8, 12)], (3, 12)),
        ([(3, 9), (5, 7), (8, 12)], (3, 12)),
        ([(3, 8), (5, 5), (9, 9), (12, 14)], [(3, 8), (12, 14)]),
        ([(5, 5)], []),
        ([], []),
    ],
)
def test_ranges_become_the_shortest_keep(ranges, keep):
    """Ranges that touch or overlap are one, an empty one is none, and one
    range is a pair: the form a native call reads fastest."""
    assert keeps.of_ranges(ranges) == keep


@pytest.mark.parametrize("count", [1, 2, 3])
def test_an_intersection_admits_the_codes_every_keep_admits(count):
    for names in product(KEEPS, repeat=count):
        parts = [KEEPS[name] for name in names]
        common = sorted(set.intersection(*(set(kept_codes(part)) for part in parts)))
        keep = keeps.intersect(parts)
        assert kept_codes(keep) == common, names
        assert in_the_shortest_form(keep), names
        columns = [part for part in parts if isinstance(part, U64Column)]
        assert isinstance(keep, U64Column) == bool(columns), names


def test_a_column_every_range_admits_is_kept_as_it_is():
    column = U64Column([4, 6, 9])
    assert keeps.intersect([column, (0, 20)]) is column
    assert keeps.intersect([[(2, 8), (9, 10)], column]) is column


@pytest.mark.parametrize("name", list(KEEPS))
def test_an_empty_keep_admits_no_code(name):
    keep = KEEPS[name]
    assert keeps.is_empty(keep) == (not kept_codes(keep))


def test_a_column_holds_its_codes():
    holds = keeps.holds(U64Column([0, 2, 6, 7, 2**64 - 1]))
    assert [code for code in [*range(10), 2**64 - 1] if holds(code)] == [0, 2, 6, 7, 2**64 - 1]
    assert not keeps.holds(U64Column([]))(0)


def test_keeps_that_admit_alike_ranges_share_a_memo_key():
    """What a memoized match is found by: ranges compare by their bounds, a
    column by identity, and no form is another's."""
    column = U64Column([3, 4])
    distinct = [(3, 5), [(3, 5), (7, 9)], [(3, 5), (7, 10)], column, U64Column([3, 4])]
    assert len({keeps.key(keep) for keep in distinct}) == len(distinct)
    assert keeps.key([(3, 5), (7, 9)]) == keeps.key([(3, 5), (7, 9)])
    assert keeps.key((3, 5)) == keeps.key((3, 5))
    assert keeps.key(column) == keeps.key(column)


def test_a_keep_is_summed_up_for_the_trace():
    assert keeps.summary((3, 5)) == {"range": [3, 5]}
    assert keeps.summary([(3, 5), (7, 9)]) == {"ranges": [[3, 5], [7, 9]]}
    assert keeps.summary(U64Column([3, 9])) == {"codes": 2}
