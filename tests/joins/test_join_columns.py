"""A hash join step joins columns: a side held as rows of dictionary codes —
a probe step's rows — becomes native columns first
(:func:`relation._columnar_sides`), and the native kernels join it. Sides
that share several variables are paired on one of them, and the pairs kept
where the others agree. Rows that columns cannot hold, and sides that share
no variable, keep the Python row join."""

import random

import pytest
from rdflib import Dataset, Variable
from tests.join_corpus import _PREFIX, CHAIN, LOOP, LOOPED, TWIN, _fields, _traced_both_ways
from vortex_rdf import U64Column

import vortex_rdflib.pushdown as pd
from vortex_rdflib import VortexRdflibStore
from vortex_rdflib.settings import SETTINGS

K, X, Y, Z = (Variable(name) for name in "kxyz")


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
    """`?k :loop ?k` repeats `?k`: its match is the ten loops of a key onto
    itself, in columns as any other's. Joined with the four `ra` rows on
    `?k` alone, they make the four answers, rdflib's."""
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
    rows hold what a u64 column cannot, when the join shares no variable, or
    when the body is empty or weighted."""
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


def test_sides_that_share_several_variables_join_as_columns():
    """Rows and columns sharing `?k` and `?x`: the rows become columns, and
    the join keeps the pairs that agree on both, in nested-loop order — the
    left rows in order, each with its matches in theirs, a repeated row with
    each of them again."""
    left = pd.relation.Relation.from_rows((K, X), [(1, 10), (1, 11), (2, 10), (3, 12), (1, 10)])
    right = pd.relation.Relation.from_cols(
        (X, K, Y), _columns([10, 12, 10, 10, 11], [1, 1, 2, 1, 2], [100, 101, 102, 103, 104])
    )
    left, right = pd.relation._columnar_sides(left, right)
    assert pd.relation._hash_kind(left, right) == "hash_columns"
    joined, _ = pd.relation._hash_join(left, right)
    assert joined.schema == (K, X, Y)
    assert joined.cols is not None
    assert joined.row_list() == [
        (1, 10, 100), (1, 10, 103), (2, 10, 102), (1, 10, 100), (1, 10, 103),
    ]  # fmt: skip


@pytest.mark.parametrize("extra", [(), (Z,)], ids=["tests-only", "binds"])
@pytest.mark.parametrize("shared", [(K, X), (K, X, Y)], ids=["two", "three"])
def test_a_join_on_several_variables_makes_the_row_joins_rows(shared, extra):
    """Over random codes, few enough to meet often and to leave rows of
    either side without a match: the rows of the Python row join, in its
    order, whichever shared variable the pairs are made on."""
    rng = random.Random(7)
    for spread in (2, 5, 40):
        codes = [range(1, rng.randint(1, spread) + 1) for _ in range(4)]
        rows_a = [tuple(rng.choice(c) for c in codes[: len(shared)]) for _ in range(60)]
        width = len(shared) + len(extra)
        rows_b = [tuple(rng.choice(c) for c in codes[:width]) for _ in range(45)]
        left = pd.relation.Relation.from_cols(
            shared, _columns(*map(list, zip(*rows_a, strict=True)))
        )
        right = pd.relation.Relation.from_cols(
            shared + extra, _columns(*map(list, zip(*rows_b, strict=True)))
        )
        joined, _ = pd.relation._hash_join(left, right)
        schema, rows = pd.relation._join(shared, rows_a, shared + extra, rows_b)
        assert joined.cols is not None
        assert (joined.schema, joined.row_list(), joined.nrows) == (schema, rows, len(rows))


def _two_keys() -> tuple:
    """Two sides of 20 rows sharing `?k`, one code on every row of both,
    which makes 400 pairs, and `?x`, a code of its own per row, which makes
    the ten of the codes both sides hold."""
    left = pd.relation.Relation.from_cols((K, X), _columns([1] * 20, list(range(20))))
    right = pd.relation.Relation.from_cols((K, X), _columns([1] * 20, list(range(10, 30))))
    return left, right


def test_the_pairs_are_made_on_the_variable_that_makes_the_fewest(monkeypatch):
    """The budget holds the pairs of the shared variable that makes the
    fewest, wherever it stands: ten here, where the first makes 400."""
    left, right = _two_keys()
    monkeypatch.setattr(SETTINGS, "pair_budget", 10)
    joined, pairs = pd.relation._hash_join(left, right)
    assert pairs == 10
    assert joined.row_list() == [(1, code) for code in range(10, 20)]


def test_a_join_over_budget_on_every_shared_variable_is_refused(monkeypatch):
    """With the fewest pairs over the budget, the join is refused with their
    count."""
    left, right = _two_keys()
    monkeypatch.setattr(SETTINGS, "pair_budget", 9)
    with pytest.raises(pd.relation.OverBudget) as over:
        pd.relation._hash_join(left, right)
    assert over.value.pairs == 10


@pytest.mark.parametrize(("sparql", "answers"), [(TWIN, 10), (LOOP, 2)], ids=["seed", "probed"])
def test_a_step_on_two_shared_variables_joins_columns(graph, monkeypatch, capsys, sparql, answers):
    """The star's seed columns, and the chain's two probed rows, joined with
    a pattern that shares both its variables with them: natively, and the
    answers are rdflib's."""
    (with_pushdown, without_pushdown), events = _traced_both_ways(
        graph, monkeypatch, capsys, sparql
    )
    assert with_pushdown == without_pushdown
    assert len(with_pushdown) == answers
    step = _fields(events, "bgp_join_step_complete")[-1]
    assert (step["strategy"], step["shared_variable_count"]) == ("hash_columns", 2)
    assert step["output_rows"] == answers


def test_patterns_under_a_graph_variable_join_on_it_too(tier_quads_vortex, monkeypatch, capsys):
    """Under `GRAPH ?g` every pattern binds `?g`, so two that share `?s`
    share two variables: joined natively, a subject's rows meet only those
    of their own graph."""
    view = Dataset(store=VortexRdflibStore(str(tier_quads_vortex)), default_union=True)
    (with_pushdown, without_pushdown), events = _traced_both_ways(
        view,
        monkeypatch,
        capsys,
        _PREFIX + "SELECT ?g ?s ?x ?c WHERE { GRAPH ?g { ?s :ta ?x . ?s :tl ?c } }",
    )
    assert with_pushdown == without_pushdown
    assert with_pushdown
    [step] = _fields(events, "bgp_join_step_complete")
    assert (step["strategy"], step["shared_variable_count"]) == ("hash_columns", 2)
