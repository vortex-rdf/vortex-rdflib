"""The groups an aggregate's rows fall in (:mod:`vortex_rdflib.pushdown.partition`),
counted natively, against a plain count of the same rows."""

import random
from collections import Counter

import pytest
from vortex_rdf import U64Column

from vortex_rdflib.code_columns import code_column, column_codes
from vortex_rdflib.pushdown import partition
from vortex_rdflib.pushdown.partition import Partition
from vortex_rdflib.settings import SETTINGS


def _rows(count: int, width: int, seed: int, unbound: bool = False) -> list[tuple]:
    """``count`` rows of ``width`` codes, few enough that rows repeat; with
    ``unbound``, some of them unbound and some a foreign term's."""
    rng = random.Random(seed)
    codes: list = [0, 1, 2, 1 << 40]
    if unbound:
        codes += [None, -1]
    return [tuple(rng.choice(codes) for _ in range(width)) for _ in range(count)]


def _columns(rows: list[tuple], positions) -> list[U64Column]:
    return [code_column([row[i] for row in rows]) for i in positions]


def _groups(rows: list[tuple], keys) -> dict[tuple, list[int]]:
    """The rows of each group, by key, in the order the keys are first
    seen."""
    found: dict[tuple, list[int]] = {}
    for n, row in enumerate(rows):
        found.setdefault(tuple(row[i] for i in keys), []).append(n)
    return found


SHAPES = [
    pytest.param(rows, keys, id=f"{len(rows)}-rows-by-{len(keys)}{'-unbound' * unbound}")
    for unbound in (False, True)
    for keys in ((), (0,), (0, 1))
    for rows in (_rows(1, 3, 1, unbound), _rows(200, 3, 2, unbound))
]


@pytest.mark.parametrize(("rows", "keys"), SHAPES)
def test_groups_are_numbered_as_first_seen(rows, keys):
    """Each group's first row holds its key, and ``gather`` gives the codes
    of any of the groups, in row order."""
    groups, firsts = Partition.of(len(rows), _columns(rows, keys))
    expected = _groups(rows, keys)
    assert groups.size == len(expected)
    assert column_codes(firsts) == [members[0] for members in expected.values()]
    [column] = _columns(rows, [2])
    held = [[rows[n][2] for n in members] for members in expected.values()]
    every = range(groups.size)
    assert groups.gather(column, every) == held
    assert groups.gather(column, every[::2]) == held[::2]


@pytest.mark.parametrize(("rows", "keys"), SHAPES)
@pytest.mark.parametrize("weighted", [False, True], ids=["rows", "weights"])
def test_counts(rows, keys, weighted):
    """A group's rows, and those that bind a column; a row may stand for
    several (``weights``)."""
    weights = [n % 5 + 1 for n in range(len(rows))] if weighted else [1] * len(rows)
    groups, _ = Partition.of(
        len(rows), _columns(rows, keys), U64Column(weights) if weighted else None
    )
    expected = _groups(rows, keys).values()
    assert groups.counts() == [sum(weights[n] for n in members) for members in expected]
    [column] = _columns(rows, [2])
    assert groups.counts(column) == [
        sum(weights[n] for n in members if rows[n][2] is not None) for members in expected
    ]


@pytest.mark.parametrize(("rows", "keys"), SHAPES)
def test_a_group_s_first_bound_code(rows, keys):
    """The code of a group's first row that binds the column, whatever binds
    the rows before it; ``None`` for a group that binds it nowhere."""
    groups, _ = Partition.of(len(rows), _columns(rows, keys))
    [column] = _columns(rows, [2])
    assert groups.first_bound(column) == [
        next((rows[n][2] for n in members if rows[n][2] is not None), None)
        for members in _groups(rows, keys).values()
    ]


@pytest.mark.parametrize(("rows", "keys"), SHAPES)
@pytest.mark.parametrize("read", [(), (2,), (1, 2), (0, 1, 2)], ids=len)
def test_distinct_rows(rows, keys, read):
    """The first row of each group that holds the same codes, as rows of the
    same groups."""
    groups, _ = Partition.of(len(rows), _columns(rows, keys))
    distinct, firsts = groups.distinct(_columns(rows, read))
    expected, seen = [], set()
    for n, row in enumerate(rows):
        held = tuple(row[i] for i in (*keys, *read))
        if held not in seen:
            seen.add(held)
            expected.append(n)
    assert column_codes(firsts) == expected
    assert distinct.size == groups.size
    held = Counter(tuple(rows[n][i] for i in keys) for n in expected)
    assert distinct.counts() == [held[key] for key in _groups(rows, keys)]


def _read(batches, every=False) -> tuple[list[tuple], list[int]]:
    """The rows :func:`partition.held_rows` holds of ``batches``, lists of
    rows of one width, and how many rows each stands for."""
    given = ((len(rows), _columns(rows, range(len(rows[0])))) for rows in batches)
    rows, columns, weights = partition.held_rows(given, every=every)
    codes = [column_codes(column) for column in columns]
    held = list(zip(*codes, strict=True)) if codes else [()] * rows
    assert len(held) == rows
    return held, [1] * rows if weights is None else column_codes(weights)


@pytest.mark.parametrize("bound", [1, 64, 4096])
@pytest.mark.parametrize("width", [0, 1, 3])
def test_a_stream_s_rows_keep_their_number_and_their_order(monkeypatch, width, bound):
    """Each distinct row stands for as many rows as hold it, and comes where
    it is first seen."""
    monkeypatch.setattr(SETTINGS, "held_rows", bound)
    batches = [_rows(50, width, seed, unbound=True) for seed in range(20)]
    expected = Counter(row for rows in batches for row in rows)
    held, weights = _read(batches)
    found: Counter = Counter()
    for row, weight in zip(held, weights, strict=True):
        found[row] += weight
    assert found == expected
    assert list(found) == list(expected)
    if bound == 1:
        assert len(held) <= 3 * len(expected)


def test_every_row_is_held_where_every_row_is_read(monkeypatch):
    monkeypatch.setattr(SETTINGS, "held_rows", 1)
    batches = [_rows(50, 2, seed, unbound=True) for seed in range(20)]
    held, weights = _read(batches, every=True)
    assert held == [row for rows in batches for row in rows]
    assert set(weights) == {1}


def test_no_batch_holds_no_row():
    assert partition.held_rows(iter(()), every=False) == (0, [], None)


def test_one_batch_is_held_as_it_is():
    """A body held whole is grouped once: its columns are not reduced, nor
    copied."""
    rows = _rows(5000, 2, 7)
    columns = _columns(rows, (0, 1))
    held, [first, second], weights = partition.held_rows([(len(rows), columns)], every=False)
    assert (held, weights) == (len(rows), None)
    assert first is columns[0]
    assert second is columns[1]


def test_a_stream_holds_about_its_distinct_rows(monkeypatch):
    """However long the stream, no more rows are held at a time than a few
    times the distinct ones and one batch, and making the repeated ones one
    reads each row a few times."""
    monkeypatch.setattr(SETTINGS, "held_rows", 64)
    batches = [_rows(100, 3, seed) for seed in range(200)]
    distinct = len({row for rows in batches for row in rows})
    grouped: list[int] = []
    original = Partition.of

    def of(rows, keys, weights=None):
        grouped.append(rows)
        return original(rows, keys, weights)

    monkeypatch.setattr(Partition, "of", of)
    _read(batches)
    assert max(grouped) <= max(64, 2 * distinct) + 100
    assert sum(grouped) <= 3 * 100 * len(batches)


def test_groups_are_merged_as_their_partition_says():
    """Groups of a partition made one: their rows, weights kept, in one
    group."""
    groups, _ = Partition.of(5, [U64Column([7, 8, 9, 7, 9])], U64Column([1, 2, 3, 4, 5]))
    into, _ = Partition.of(3, [U64Column([1, 2, 1])])
    merged = groups.merged(into)
    assert merged.size == 2
    assert merged.counts() == [13, 2]
    assert merged.gather(U64Column([10, 11, 12, 13, 14]), [0, 1]) == [[10, 12, 13, 14], [11]]
