"""A relation's rows as native columns (``relation._column_batches``): the
batches hold, in order, the rows :func:`relation._code_rows` reads one by
one."""

import sys
from contextlib import closing

import pytest
from vortex_rdf import U64Column

from vortex_rdflib.code_columns import column_codes
from vortex_rdflib.pushdown import relation
from vortex_rdflib.pushdown.relation import Relation
from vortex_rdflib.settings import SETTINGS

ROWS = [(i % 3, 10 + i, 20 + i % 2) for i in range(10)]


def _views(rows) -> tuple:
    return tuple(memoryview(U64Column(col)).cast("Q") for col in zip(*rows, strict=True))


def _streamed(pieces) -> Relation:
    return Relation(("a", "b", "c"), None, None, 0, pieces=pieces)


def _odd(row) -> bool:
    return bool(row[1] % 2)


#: The same rows in each body a relation has.
BODIES = {
    "rows": lambda: Relation.from_rows(("a", "b", "c"), ROWS),
    "columns": lambda: Relation.from_cols(("a", "b", "c"), _views(ROWS)),
    "pieces": lambda: _streamed(iter([_views(ROWS[:4]), _views(ROWS[4:])])),
}


def _read(batches) -> list[tuple]:
    """The rows of the batches, each batch's columns as long as it says."""
    rows = []
    for size, columns in batches:
        held = [column_codes(column) for column in columns]
        assert all(len(column) == size for column in held)
        rows += list(zip(*held, strict=True)) if held else [()] * size
    return rows


@pytest.mark.parametrize("positions", [(), (1,), (2, 0), (0, 1, 2)], ids=len)
@pytest.mark.parametrize("filtered", [False, True], ids=["whole", "filtered"])
@pytest.mark.parametrize("body", BODIES.values(), ids=BODIES.keys())
def test_batches_hold_the_rows(body, filtered, positions):
    rel, expected = body(), ROWS
    if filtered:
        rel, expected = relation._filter_relation(rel, [_odd]), [row for row in ROWS if _odd(row)]
    rows = _read(relation._column_batches(rel, positions))
    assert rows == [tuple(row[i] for i in positions) for row in expected]


def test_rows_may_be_unbound_or_foreign():
    rows = [(1, None), (-2, 5), (None, None)]
    rel = Relation(("a", "b"), None, rows, len(rows), frozenset({"a", "b"}))
    assert _read(relation._column_batches(rel, (0, 1))) == rows


def test_a_columnar_body_s_columns_are_not_copied():
    columns = [U64Column(col) for col in zip(*ROWS, strict=True)]
    rel = Relation.from_cols(("a", "b", "c"), tuple(memoryview(c).cast("Q") for c in columns))
    [(_, [c, a])] = relation._column_batches(rel, (2, 0))
    assert c is columns[2]
    assert a is columns[0]


def test_filtered_rows_come_in_batches(monkeypatch):
    """A body still to be filtered is tested row by row, and its columns
    made of a few thousand rows at a time, never of them all."""
    monkeypatch.setattr(SETTINGS, "chunk_max", 2)
    rel = relation._filter_relation(BODIES["columns"](), [_odd])
    sizes = [size for size, _ in relation._column_batches(rel, (0,))]
    assert sizes == [2, 2, 1]


class _Pieces:
    """An iterator of pieces that watches, at each pull, how many columns of
    the pieces before it the reader still holds."""

    def __init__(self, pieces):
        self._pieces = iter(pieces)
        self._given: list[U64Column] = []
        self.held: list[int] = []
        self.closed = False

    def __iter__(self):
        return self

    def __next__(self):
        given, mine = self._given, [U64Column([0])]
        alone = sys.getrefcount(mine[0])  # of a column that only a list holds
        self.held.append(sum(sys.getrefcount(given[i]) > alone for i in range(len(given))))
        columns = [U64Column(col) for col in zip(*next(self._pieces), strict=True)]
        self._given += columns
        return tuple(memoryview(column).cast("Q") for column in columns)

    def close(self):
        self.closed = True


def test_a_streamed_body_lets_a_piece_go_before_the_next():
    pieces = _Pieces([ROWS[:4], ROWS[4:7], ROWS[7:]])
    for _size, _columns in relation._column_batches(_streamed(pieces), (0, 1)):
        del _columns
    assert pieces.held == [0, 0, 0, 0]
    assert pieces.closed


def test_a_reader_that_stops_closes_the_pieces():
    pieces = _Pieces([ROWS[:4], ROWS[4:]])
    with closing(relation._column_batches(_streamed(pieces), (0,))) as batches:
        next(batches)
        assert not pieces.closed
    assert pieces.closed
