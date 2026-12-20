"""Joins over rdflib's solutions and sub-SELECTs: a group join the block
solver declines is hash-joined over its sides' solutions, duplicates kept and
an unbound value carried as ``None`` compatible with any term
(vortex-rdflib#44); a sub-SELECT is solved once per query and active graph,
on its own, and joined on the variables it projects (vortex-rdflib#45).
rdflib's evaluator departs from SPARQL 1.1 on both, so the answers are
checked against Oxigraph's."""

import random

import pytest
import rdflib.plugins.sparql.evaluate as rdflib_evaluate
from rdflib import Dataset, URIRef, Variable
from rdflib.plugins.sparql.sparql import FrozenBindings
from tests import oracle
from tests.support import CTX, captured_trace
from vortex_rdf import Cancelled, CancelToken, serialize_rdf

from vortex_rdflib import (
    VortexRdflibStore,
    query_scope,
    register_sparql_pushdown,
    unregister_sparql_pushdown,
)
from vortex_rdflib.pushdown import solution_joins, subselect

_INT = "<http://www.w3.org/2001/XMLSchema#integer>"

DATA = f"""
<http://ex/o1> <http://ex/product> <http://ex/p> .
<http://ex/o1> <http://ex/price> "10"^^{_INT} .
<http://ex/o2> <http://ex/product> <http://ex/p> .
<http://ex/o2> <http://ex/price> "20"^^{_INT} .
<http://ex/o3> <http://ex/product> <http://ex/q> .
<http://ex/o3> <http://ex/price> "5"^^{_INT} .
<http://ex/c1> <http://ex/country> <http://ex/DE> .
<http://ex/a> <http://ex/score> "1"^^{_INT} <http://ex/g1> .
<http://ex/a> <http://ex/score> "2"^^{_INT} <http://ex/g1> .
<http://ex/a> <http://ex/score> "3"^^{_INT} <http://ex/g2> .
<http://ex/b> <http://ex/score> "4"^^{_INT} <http://ex/g2> .
"""

_AVERAGE = """{ SELECT ?product (AVG(?price) AS ?avg)
    WHERE { ?offer <http://ex/product> ?product ; <http://ex/price> ?price }
    GROUP BY ?product }"""

#: Shapes where rdflib's evaluator departs from SPARQL 1.1, by name.
SPEC_SHAPES = {
    # A lazy join solves its sub-SELECT under each row's ?offer and ?price.
    "private-variables": f"""SELECT ?offer ?avg WHERE {{
        ?offer <http://ex/product> ?product ; <http://ex/price> ?price . {_AVERAGE} }}""",
    "private-variables-filtered": f"""SELECT (COUNT(*) AS ?n) WHERE {{
        ?offer <http://ex/product> ?product ; <http://ex/price> ?price . {_AVERAGE}
        FILTER(?price < ?avg) }}""",
    "aggregate-without-groups": """SELECT ?offer ?n WHERE { ?offer <http://ex/price> ?price
        { SELECT (COUNT(*) AS ?n) WHERE { ?offer <http://ex/product> ?product } } }""",
    # An OPTIONAL solves its sub-SELECT, LIMIT included, once per row.
    "optional-limit": """SELECT ?offer ?price WHERE { ?offer <http://ex/product> ?product
        OPTIONAL { SELECT ?offer ?price WHERE { ?offer <http://ex/price> ?price }
                   ORDER BY ?price LIMIT 1 } }""",
    "optional-private-variable": """SELECT ?offer ?n WHERE { ?offer <http://ex/product> ?product
        OPTIONAL { SELECT ?product (COUNT(?offer) AS ?n)
                   WHERE { ?offer <http://ex/product> ?product } GROUP BY ?product } }""",
    # An EXISTS body is solved once per row too, its private ?c and ?offer
    # bound by the row; Oxigraph keeps them private, as the hook does.
    "exists-private-variable": """SELECT ?c WHERE { ?c <http://ex/country> ?country
        FILTER EXISTS { SELECT ?x WHERE { ?c <http://ex/product> ?x } } }""",
    "not-exists-private-variable": """SELECT ?offer WHERE { ?offer <http://ex/price> ?price
        FILTER NOT EXISTS { SELECT ?product WHERE { ?offer <http://ex/product> ?product }
                            GROUP BY ?product HAVING (COUNT(?offer) > 1) } }""",
    # A join over a nested group is not lazy: rdflib puts its right side in
    # a set, and compares a None it carries as a term.
    "union-duplicates": """SELECT ?offer WHERE {
        { ?offer <http://ex/price> ?price . { ?offer <http://ex/product> ?p } }
        { { ?offer <http://ex/product> ?q } UNION { ?offer <http://ex/product> ?q } } }""",
    "unbound-group-key": """SELECT ?c ?product ?avg WHERE {
        { ?c <http://ex/country> ?country . { ?c <http://ex/country> ?country } }
        { SELECT ?country ?product (AVG(?price) AS ?avg)
          WHERE { ?o <http://ex/product> ?product ; <http://ex/price> ?price }
          GROUP BY ?country ?product } }""",
    # The sub-SELECT is solved in the named graph, without the row's ?v.
    "named-graph": """SELECT ?s ?v ?total WHERE { GRAPH <http://ex/g1> { ?s <http://ex/score> ?v
        { SELECT ?s (SUM(?v) AS ?total) WHERE { ?s <http://ex/score> ?v } GROUP BY ?s } } }""",
}

GRAPH_VARIABLE = """SELECT ?g ?s ?v ?total WHERE { GRAPH ?g { ?s <http://ex/score> ?v
    { SELECT ?s (SUM(?v) AS ?total) WHERE { ?s <http://ex/score> ?v } GROUP BY ?s } } }"""


@pytest.fixture(scope="module")
def quads_file(tmp_path_factory):
    directory = tmp_path_factory.mktemp("solution-joins")
    source = directory / "data.nq"
    source.write_text(DATA, encoding="utf-8")
    path = directory / "data.vortex"
    serialize_rdf(str(source), str(path), layout="dictionary")
    return str(path)


def _dataset(path: str, in_memory: bool = False) -> Dataset:
    register_sparql_pushdown()
    return Dataset(store=VortexRdflibStore(path, in_memory=in_memory), default_union=False)


def _rows(dataset: Dataset, sparql: str, **options) -> list[tuple]:
    return sorted(
        tuple("" if term is None else term.n3() for term in row)
        for row in dataset.query(sparql, **options)
    )


@pytest.mark.parametrize("in_memory", [False, True], ids=["file", "mem"])
@pytest.mark.parametrize("sparql", SPEC_SHAPES.values(), ids=SPEC_SHAPES.keys())
def test_answers_as_sparql_does(quads_file, in_memory, sparql):
    assert _rows(_dataset(quads_file, in_memory), sparql) == oracle.query_rows(DATA, sparql)


@pytest.mark.parametrize("sparql", SPEC_SHAPES.values(), ids=SPEC_SHAPES.keys())
def test_rdflib_departs_on_each_shape(quads_file, sparql):
    """Each shape is one rdflib's own evaluator answers differently, so the
    test above checks the hook's own answer."""
    dataset = _dataset(quads_file)
    unregister_sparql_pushdown()
    try:
        assert _rows(dataset, sparql) != oracle.query_rows(DATA, sparql)
    finally:
        register_sparql_pushdown()


def _events(capsys, name: str) -> list[dict]:
    return [event for event in captured_trace(capsys) if event["event"] == name]


def _traced(monkeypatch, capsys) -> None:
    monkeypatch.setenv("VORTEX_RDF_TRACE_QUERY", "1")
    register_sparql_pushdown()
    capsys.readouterr()


@pytest.mark.parametrize(
    "shape",
    [
        "private-variables",
        "optional-private-variable",
        "optional-limit",
        "not-exists-private-variable",
    ],
)
def test_a_sub_select_is_solved_once_per_query(quads_file, monkeypatch, capsys, shape):
    """rdflib evaluates the sub-SELECT once per row of the lazy join, the
    OPTIONAL or the EXISTS; it is solved once, and the other evaluations
    read its solutions. A first evaluation that an EXISTS leaves at its
    first row keeps nothing, and the second solves the sub-SELECT whole."""
    dataset = _dataset(quads_file)
    _traced(monkeypatch, capsys)
    _rows(dataset, SPEC_SHAPES[shape])
    assert len(_events(capsys, "subselect_solved")) == 1


def _integer(value: int) -> str:
    return f'"{value}"^^{_INT}'


@pytest.mark.parametrize("in_memory", [False, True], ids=["file", "mem"])
def test_a_sub_select_read_once_is_streamed(quads_file, monkeypatch, capsys, in_memory):
    """A sub-SELECT is read as rdflib solves it on its first evaluation:
    under an outer LIMIT, the query stops before its end, and nothing is
    kept or solved whole."""
    dataset = _dataset(quads_file, in_memory)
    _traced(monkeypatch, capsys)
    sparql = "SELECT ?s WHERE { { SELECT ?s WHERE { ?s ?p ?o } } } LIMIT 1"
    assert len(_rows(dataset, sparql)) == 1
    assert _events(capsys, "subselect_solved") == []


@pytest.mark.parametrize("in_memory", [False, True], ids=["file", "mem"])
def test_a_sub_select_is_solved_in_each_named_graph(quads_file, monkeypatch, capsys, in_memory):
    """``GRAPH ?g`` makes each named graph active in turn (SPARQL 1.1 §18.6),
    so the sub-SELECT is solved once in each, on its own. Oxigraph 0.5 solves
    a sub-SELECT below ``GRAPH ?g`` over every named graph, and leaves ``?g``
    unbound where it is the group's only member, so SPARQL's answer is
    written out."""
    dataset = _dataset(quads_file, in_memory)
    _traced(monkeypatch, capsys)
    assert _rows(dataset, GRAPH_VARIABLE) == [
        ("<http://ex/g1>", "<http://ex/a>", _integer(1), _integer(3)),
        ("<http://ex/g1>", "<http://ex/a>", _integer(2), _integer(3)),
        ("<http://ex/g2>", "<http://ex/a>", _integer(3), _integer(3)),
        ("<http://ex/g2>", "<http://ex/b>", _integer(4), _integer(4)),
    ]
    solved = _events(capsys, "subselect_solved")
    assert sorted(event["rows"] for event in solved) == [1, 2]  # g1: a; g2: a and b
    unregister_sparql_pushdown()
    try:
        assert _rows(dataset, GRAPH_VARIABLE)[0][3] == _integer(1)  # rdflib: under ?v = 1
    finally:
        register_sparql_pushdown()


def test_a_lazy_join_into_a_sub_select_is_hash_joined(quads_file, monkeypatch, capsys):
    """Neither side is a block, so the join is the hook's: both sides solved
    once and hash-joined, rdflib's lazy join never run."""
    lazy_joins: list = []
    original = rdflib_evaluate.evalLazyJoin
    monkeypatch.setattr(
        rdflib_evaluate,
        "evalLazyJoin",
        lambda ctx, join: lazy_joins.append(join) or original(ctx, join),
    )
    dataset = _dataset(quads_file)
    _traced(monkeypatch, capsys)
    _rows(dataset, SPEC_SHAPES["private-variables"])
    trace = captured_trace(capsys)
    joined = [event for event in trace if event["event"] == "join_over_solutions"]
    assert [(event["lazy"], event["right_node"]) for event in joined] == [(True, "ToMultiSet")]
    complete = [event for event in trace if event["event"] == "join_over_solutions_complete"]
    assert [(event["left_rows"], event["rows"]) for event in complete] == [(3, 3)]
    assert lazy_joins == []


def test_a_lazy_join_of_patterns_stays_rdflibs(quads_file, monkeypatch, capsys):
    """A lazy join whose right side is not a sub-SELECT is left to rdflib's
    bind join, which solves the right side under each left row."""
    dataset = _dataset(quads_file)
    _traced(monkeypatch, capsys)
    sparql = """SELECT ?offer ?q WHERE { ?offer <http://ex/price> ?price
        { { ?offer <http://ex/product> ?q } UNION { ?q <http://ex/country> ?offer } } }"""
    assert _rows(dataset, sparql) == oracle.query_rows(DATA, sparql)
    assert _events(capsys, "join_over_solutions") == []


def test_init_bindings_reach_a_sub_select(quads_file):
    """The query's initBindings bind in the sub-SELECT's own context, as
    rdflib's: a sub-SELECT solved under them alone gives rdflib's answer."""
    dataset = _dataset(quads_file)
    sparql = """SELECT ?product ?n WHERE {
        { SELECT ?product (COUNT(?offer) AS ?n)
          WHERE { ?offer <http://ex/product> ?product } GROUP BY ?product }
        ?offer <http://ex/product> ?product }"""
    bindings = {"product": URIRef("http://ex/p")}
    with_pushdown = _rows(dataset, sparql, initBindings=bindings)
    unregister_sparql_pushdown()
    try:
        without = _rows(dataset, sparql, initBindings=bindings)
    finally:
        register_sparql_pushdown()
    assert with_pushdown == without == [("<http://ex/p>", f'"2"^^{_INT}')] * 2


def test_a_query_drops_its_sub_selects_solutions(quads_file, monkeypatch):
    """The solutions are kept in the query's scope, which drops them when
    the query's results are read."""
    scopes: list = []

    class Recorded(subselect._Solved):
        __slots__ = ()

        def __init__(self, part, inner) -> None:
            scopes.append(query_scope.current())
            super().__init__(part, inner)

    monkeypatch.setattr(subselect, "_Solved", Recorded)
    _rows(_dataset(quads_file), SPEC_SHAPES["optional-private-variable"])
    assert scopes
    assert all(scope.subselects == {} for scope in scopes)


_X, _Y, _Z, _W = (Variable(name) for name in "xyzw")
_TERMS = [URIRef(f"http://ex/t{i}") for i in range(3)]


def _random_rows(rng: random.Random, count: int) -> list[FrozenBindings]:
    """Rows over a few variables, each holding a random subset of them,
    some as ``None`` (rdflib's unbound), with repeats."""
    rows = []
    for _ in range(count):
        held = [var for var in (_X, _Y, _Z, _W) if rng.random() < 0.6]
        rows.append(
            FrozenBindings(
                CTX, {var: None if rng.random() < 0.15 else rng.choice(_TERMS) for var in held}
            )
        )
    return rows


def _nested_loop(left, right, left_wins: bool) -> list[dict]:
    """SPARQL's join, as a nested loop over the bags in order: ``None`` is
    unbound, and a bound term wins over it in the merged row."""
    out = []
    for a in left:
        for b in right:
            shared = a.keys() & b.keys()
            if all(a[v] is None or b[v] is None or a[v] == b[v] for v in shared):
                first, second = (b, a) if left_wins else (a, b)
                merged = {var: term for var, term in first.items() if term is not None}
                merged.update({var: term for var, term in second.items() if term is not None})
                out.append(merged)
    return out


@pytest.mark.parametrize("left_wins", [False, True], ids=["rdflib-join", "lazy-join"])
@pytest.mark.parametrize("seed", range(40))
def test_the_hash_join_joins_like_a_nested_loop(seed, left_wins):
    rng = random.Random(seed)
    left, right = _random_rows(rng, rng.randrange(12)), _random_rows(rng, rng.randrange(12))
    joined = solution_joins._join_solutions(CTX, iter(left), right, left_wins=left_wins)
    bound = [{var: term for var, term in row.items() if term is not None} for row in joined]
    assert bound == _nested_loop(left, right, left_wins)


def test_the_hash_join_checks_the_cancel_token():
    token = CancelToken()
    scope = query_scope.QueryScope()
    scope.cancel = token
    entered = query_scope.enter(scope)
    try:
        left = (FrozenBindings(CTX, {_X: _TERMS[0]}) for _ in range(5000))
        rows = solution_joins._join_solutions(
            CTX, left, [FrozenBindings(CTX, {_X: _TERMS[0]})], left_wins=False
        )
        next(rows)
        token.cancel()
        with pytest.raises(Cancelled):
            list(rows)
    finally:
        query_scope.leave(entered)
