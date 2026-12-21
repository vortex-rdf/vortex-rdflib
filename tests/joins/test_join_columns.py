"""A hash join step whose two sides share one variable joins columns: a side
held as rows of dictionary codes — a probe step's rows, a pattern that
repeats a variable — becomes native columns first
(:func:`relation._columnar_sides`), and the native kernels join it. Rows
that columns cannot hold, and sides that share several variables or none,
keep the Python row join."""

import pytest
from rdflib import Variable
from tests.join_corpus import CHAIN, LOOPED, _fields, _traced_both_ways
from vortex_rdf import U64Column

import vortex_rdflib.pushdown as pd

K, X, Y = (Variable(name) for name in "kxy")


def _columns(*columns: list[int]) -> tuple:
    """A columnar body: each column a u64 view over a native column, as a
    matched pattern's are."""
    return tuple(memoryview(U64Column(column)).cast("Q") for column in columns)


def _steps(events) -> list[tuple]:
    """Each completed join step's strategy, input rows and output rows."""
    return [
        (step["strategy"], step["input_rows"], step["output_rows"])
        for step in _fields(events, "bgp_join_step_complete")
    ]


def test_a_probe_steps_rows_join_the_next_pattern_as_columns(graph, monkeypatch, capsys):
    """The chain's anchor is probed into its two `r` keys, two rows. The `?k`
    step joins them with the 150 `t` rows on `?k` alone: the two rows become
    columns, so the step joins natively, and the 20 answers are rdflib's."""
    (with_pushdown, without_pushdown), events = _traced_both_ways(graph, monkeypatch, capsys, CHAIN)
    assert with_pushdown == without_pushdown
    assert len(with_pushdown) == 20
    assert _steps(events) == [("probe", 1, 2), ("hash_columns", 2, 20)]


def test_a_pattern_that_repeats_a_variable_joins_as_columns(graph, monkeypatch, capsys):
    """`?k :loop ?k` repeats `?k`, so its match is checked row by row and
    held as rows: the ten loops of a key onto itself. Joined with the four
    `ra` rows on `?k` alone, they become columns, and the four answers are
    rdflib's."""
    (with_pushdown, without_pushdown), events = _traced_both_ways(
        graph, monkeypatch, capsys, LOOPED
    )
    assert with_pushdown == without_pushdown
    assert len(with_pushdown) == 4
    assert [strategy for strategy, _, _ in _steps(events)] == ["hash_columns"]


@pytest.mark.parametrize("rows_on", ["left", "right"])
def test_rows_become_columns_and_join_in_nested_loop_order(rows_on):
    """Rows sharing `?k` alone with a columnar side become columns, on either
    side: the join is the columnar one, and it makes the row join's rows in
    nested-loop order — the left rows in order, each with its matches in
    theirs."""
    rows = pd.relation.Relation.from_rows((K, X), [(5, 100), (7, 101), (5, 102), (3, 103)])
    cols = pd.relation.Relation.from_cols((K, Y), _columns([5, 7, 7, 9], [200, 201, 202, 203]))
    left, right = (rows, cols) if rows_on == "left" else (cols, rows)
    left, right = pd.relation._columnar_sides(left, right)
    assert left.cols is not None and right.cols is not None
    assert pd.relation._hash_kind(left, right) == "hash_columns"
    joined, pairs = pd.relation._hash_join(left, right)
    assert pairs is None
    expected = {
        "left": [(5, 100, 200), (7, 101, 201), (7, 101, 202), (5, 102, 200)],
        "right": [(5, 200, 100), (5, 200, 102), (7, 201, 101), (7, 202, 101)],
    }
    assert joined.row_list() == expected[rows_on]


def test_both_sides_as_rows_become_columns():
    """Two row sides sharing `?k` alone both become columns."""
    left = pd.relation.Relation.from_rows((K, X), [(1, 10), (2, 20)])
    right = pd.relation.Relation.from_rows((K, Y), [(2, 30), (1, 40), (2, 50)])
    left, right = pd.relation._columnar_sides(left, right)
    assert pd.relation._hash_kind(left, right) == "hash_columns"
    assert pd.relation._hash_join(left, right)[0].row_list() == [
        (1, 10, 40),
        (2, 20, 30),
        (2, 20, 50),
    ]


def _kept_as_rows() -> dict[str, tuple]:
    """Per case, a row side that stays rows and the side it joins."""
    cols = pd.relation.Relation.from_cols((K, Y), _columns([5, 7], [200, 201]))
    return {
        # A negative code stands for a term outside the dictionary.
        "foreign-code": (pd.relation.Relation.from_rows((K, X), [(5, 100), (7, -1)]), cols),
        # `None` is an unbound variable, which a hash join cannot key.
        "nullable": (
            pd.relation.Relation((K, X), None, [(5, None)], 1, nullable=frozenset({X})),
            cols,
        ),
        "two-shared": (
            pd.relation.Relation.from_rows((K, Y), [(5, 200)]),
            cols,
        ),
        "none-shared": (pd.relation.Relation.from_rows((X,), [(100,)]), cols),
        "empty": (pd.relation.Relation.from_rows((K, X), []), cols),
        # Only the aggregate reads a weighted body.
        "weighted": (
            pd.relation.Relation((K, X), None, [(5, 100)], 1, weights=[3]),
            cols,
        ),
    }


@pytest.mark.parametrize("case", list(_kept_as_rows()))
def test_rows_that_columns_cannot_hold_stay_rows(case):
    """A row side stays as it is, and the join takes the row path, when the
    rows hold what a u64 column cannot, when the join does not share exactly
    one variable, or when the body is empty or weighted."""
    rows, cols = _kept_as_rows()[case]
    left, right = pd.relation._columnar_sides(rows, cols)
    assert left is rows and right is cols


def test_a_foreign_code_keeps_the_row_join():
    """The row that holds a foreign code joins on its key like the other, and
    the row join keeps the code as it is."""
    rows, cols = _kept_as_rows()["foreign-code"]
    left, right = pd.relation._columnar_sides(rows, cols)
    assert pd.relation._hash_kind(left, right) == "hash_rows"
    assert pd.relation._hash_join(left, right)[0].row_list() == [(5, 100, 200), (7, -1, 201)]
