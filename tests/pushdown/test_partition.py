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


def _weighed(batches) -> dict[tuple, int]:
    """What :func:`partition.weighed` makes of ``batches``, lists of rows of
    one width: each distinct row with its weight, none twice."""
    given = ((len(rows), _columns(rows, range(len(rows[0])))) for rows in batches)
    rows, columns, weights = partition.weighed(given)
    assert weights is not None
    found = [column_codes(column) for column in (weights, *columns)]
    held = {tuple(row): weight for weight, *row in zip(*found, strict=True)}
    assert len(held) == rows
    return held


@pytest.mark.parametrize("width", [0, 1, 3])
def test_batches_are_weighed_as_their_rows(width):
    """The distinct rows of every batch together, each with how many rows it
    stands for, in the order they are first seen."""
    batches = [_rows(50, width, seed, unbound=True) for seed in range(20)]
    expected = Counter(row for rows in batches for row in rows)
    found = _weighed(batches)
    assert found == expected
    assert list(found) == list(expected)


def test_no_batch_weighs_nothing():
    assert partition.weighed(iter(())) == (0, [], None)


def test_a_stream_holds_its_distinct_rows_alone(monkeypatch):
    """A stream's batches are weighed as they come: at no time are more rows
    held than a few times the distinct ones, however long the stream, and
    weighing them again as they gather costs a few passes over the stream."""
    monkeypatch.setattr(SETTINGS, "chunk_max", 64)
    batches = [_rows(100, 3, seed) for seed in range(200)]
    distinct = len({row for rows in batches for row in rows})
    held: list[int] = []
    original = Partition.of

    def of(rows, keys, weights=None):
        held.append(rows)
        return original(rows, keys, weights)

    monkeypatch.setattr(Partition, "of", of)
    _weighed(batches)
    assert max(held) <= max(100, 64, 2 * distinct) + distinct
    assert sum(held) <= 3 * 100 * len(batches)
