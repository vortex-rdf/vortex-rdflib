"""Joins over rdflib's solutions and sub-SELECTs: a group join the block
solver declines is hash-joined over its sides' solutions, duplicates kept and
an unbound value carried as ``None`` compatible with any term
(vortex-rdflib#44), a right side of BGPs, each under BINDs or none, narrowed
first to the left side's keys, a lazy join's a batch of left rows at a time; a
sub-SELECT is solved once per query and active graph, on its own, and joined
on the variables it projects (vortex-rdflib#45). rdflib's evaluator departs
from SPARQL 1.1 on both, so the answers are checked against Oxigraph's."""

import random

import pytest
import rdflib.plugins.sparql.evaluate as rdflib_evaluate
from rdflib import Dataset, URIRef, Variable
from rdflib.plugins.sparql.sparql import FrozenBindings
from tests import oracle
from tests.support import CTX, captured_trace
from vortex_rdf import serialize_rdf

from vortex_rdflib import (
    Cancelled,
    CancelToken,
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


#: DATA with a thousand more prices: a price pattern that a few keys probe,
#: being over ``SETTINGS.probe_fanout`` times as large.
WIDE_DATA = DATA + "".join(
    f'<http://ex/w{i}> <http://ex/price> "{i}"^^{_INT} .\n' for i in range(1000)
)


def _serialized(tmp_path_factory, data: str) -> str:
    directory = tmp_path_factory.mktemp("solution-joins")
    source = directory / "data.nq"
    source.write_text(data, encoding="utf-8")
    path = directory / "data.vortex"
    serialize_rdf(str(source), str(path), layout="dictionary")
    return str(path)


@pytest.fixture(scope="module")
def quads_file(tmp_path_factory):
    return _serialized(tmp_path_factory, DATA)


@pytest.fixture(scope="module")
def wide_file(tmp_path_factory):
    return _serialized(tmp_path_factory, WIDE_DATA)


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


def _lazy_joins(monkeypatch) -> list:
    """The joins rdflib's lazy join evaluates, as it is called."""
    joins: list = []
    original = rdflib_evaluate.evalLazyJoin
    monkeypatch.setattr(
        rdflib_evaluate,
        "evalLazyJoin",
        lambda ctx, join: joins.append(join) or original(ctx, join),
    )
    return joins


def test_a_lazy_join_into_a_sub_select_is_a_block(quads_file, monkeypatch, capsys):
    """The sub-SELECT is a leaf of the block, the table of its solutions
    (vortex-rdflib#63): solved once and joined there, rdflib's lazy join
    never run."""
    lazy_joins = _lazy_joins(monkeypatch)
    dataset = _dataset(quads_file)
    _traced(monkeypatch, capsys)
    _rows(dataset, SPEC_SHAPES["private-variables"])
    trace = captured_trace(capsys)
    assert [event for event in trace if event["event"] == "join_over_solutions"] == []
    leaves = [
        event["rows"]
        for event in trace
        if event["event"] == "block_operator_complete" and event["operator"] == "SubSelect"
    ]
    assert leaves == [2]  # the average price of each of the two products
    assert lazy_joins == []


def test_a_lazy_join_into_a_sub_select_is_hash_joined(quads_file, monkeypatch, capsys):
    """A left side the block solver declines (a BIND) makes the join the
    hook's: both sides solved once and hash-joined, rdflib's lazy join never
    run."""
    lazy_joins = _lazy_joins(monkeypatch)
    dataset = _dataset(quads_file)
    _traced(monkeypatch, capsys)
    sparql = f"""SELECT ?offer ?avg ?one WHERE {{
        ?offer <http://ex/product> ?product ; <http://ex/price> ?price BIND(1 AS ?one)
        {_AVERAGE} }}"""
    assert _rows(dataset, sparql) == oracle.query_rows(DATA, sparql)
    trace = captured_trace(capsys)
    joined = [event for event in trace if event["event"] == "join_over_solutions"]
    assert [(event["lazy"], event["right_node"]) for event in joined] == [(True, "ToMultiSet")]
    complete = [event for event in trace if event["event"] == "join_over_solutions_complete"]
    assert [(event["left_rows"], event["rows"]) for event in complete] == [(3, 3)]
    assert lazy_joins == []


def test_a_lazy_join_of_other_parts_stays_rdflibs(quads_file, monkeypatch, capsys):
    """A lazy join whose right side is neither a sub-SELECT nor BGPs, each
    under BINDs or none, through UNIONs — here a FILTER — is left to
    rdflib's bind join, which solves the right side under each left row."""
    lazy_joins = _lazy_joins(monkeypatch)
    dataset = _dataset(quads_file)
    _traced(monkeypatch, capsys)
    sparql = """SELECT ?offer ?q WHERE { ?offer <http://ex/price> ?price
        { { ?offer <http://ex/product> ?q }
          UNION { ?offer <http://ex/price> ?q FILTER(?q > 5) } } }"""
    assert _rows(dataset, sparql) == oracle.query_rows(DATA, sparql)
    trace = captured_trace(capsys)
    assert [e for e in trace if e["event"].startswith("join_")] == []
    assert len(lazy_joins) == 1


#: Lazy joins whose right side is BGPs, each under BINDs or none, through
#: UNIONs: rdflib solves it under each left row, which for such a side is
#: its join with the row, so the hook joins the left rows a batch at a time
#: with the BGPs matched for the batch's keys.
LAZY_SHAPES = {
    "union-right": """SELECT ?offer ?x WHERE { ?offer <http://ex/product> <http://ex/q>
        { ?offer <http://ex/price> ?x } UNION { ?offer <http://ex/product> ?x } }""",
    # A key the store does not hold narrows its pattern to no row.
    "foreign-key": """SELECT ?offer ?x WHERE {
        { { ?offer <http://ex/product> <http://ex/q> }
          UNION { BIND(<http://ex/nothing> AS ?offer) } }
        { ?offer <http://ex/price> ?x } UNION { ?offer <http://ex/product> ?x } }""",
    # A literal key narrows nothing: its pattern is matched whole.
    "literal-key": """SELECT ?offer ?other WHERE {
        { { ?offer <http://ex/price> ?x } UNION { BIND(5 AS ?x) } }
        { ?other <http://ex/price> ?x } UNION { ?other <http://ex/price> ?x } }""",
    # rdflib carries a GROUP BY key never bound as None: unbound, it joins
    # every right row, whose term the merged row keeps.
    "unbound-key": """SELECT ?product ?country ?c WHERE {
        { SELECT ?country ?product WHERE { ?o <http://ex/product> ?product ; <http://ex/price> 5 }
          GROUP BY ?country ?product }
        { ?c <http://ex/country> ?country } UNION { ?c <http://ex/country> ?country } }""",
    "two-keys": """SELECT ?offer ?product WHERE {
        { { ?offer <http://ex/product> ?product }
          UNION { BIND(<http://ex/o1> AS ?offer) BIND(<http://ex/q> AS ?product) } }
        { ?offer <http://ex/product> ?product } UNION { ?offer <http://ex/product> ?product } }""",
    "empty-right": """SELECT ?offer WHERE { ?offer <http://ex/price> ?price
        { ?offer <http://ex/nothing> ?x } UNION { ?offer <http://ex/nothing> ?x } }""",
    "named-graph": """SELECT ?s ?v ?w WHERE { GRAPH <http://ex/g2> { ?s <http://ex/score> ?v
        { ?s <http://ex/score> ?w } UNION { ?s <http://ex/score> ?w } } }""",
    "graph-variable": """SELECT ?g ?s ?v ?w WHERE { GRAPH ?g { ?s <http://ex/score> ?v
        { ?s <http://ex/score> ?w } UNION { ?s <http://ex/score> ?w } } }""",
    # A left side that is no block: a right side of one pattern is joined so.
    "one-pattern": """SELECT ?offer ?x WHERE {
        { ?offer <http://ex/product> <http://ex/p> }
        UNION { ?offer <http://ex/product> <http://ex/q> }
        ?offer <http://ex/price> ?x }""",
    # Both sides' duplicates are kept.
    "duplicates": """SELECT ?offer ?x WHERE {
        { ?offer <http://ex/product> <http://ex/q> }
        UNION { ?offer <http://ex/product> <http://ex/q> }
        { ?offer <http://ex/price> ?x } UNION { ?offer <http://ex/price> ?x } }""",
    # More left rows than the right side has rows per pattern.
    "over-the-cap": """SELECT ?offer ?c WHERE { ?offer <http://ex/price> ?price
        { ?c <http://ex/country> ?k } UNION { ?c <http://ex/nothing> ?k } }""",
    # A branch that is a group of several patterns, joined to a batch's keys
    # one pattern at a time.
    "group-branch": """SELECT ?offer ?x ?product WHERE { ?offer <http://ex/price> ?p
        { ?offer <http://ex/price> ?x . ?offer <http://ex/product> ?product }
        UNION { ?offer <http://ex/product> ?product } }""",
    # Its second pattern joins through a variable the first binds.
    "group-chain": """SELECT ?offer ?other WHERE { ?offer <http://ex/price> ?p
        { ?offer <http://ex/product> ?prod . ?other <http://ex/product> ?prod }
        UNION { ?offer <http://ex/price> ?other } }""",
    # Its second pattern shares no variable with the keys: a cross product.
    "group-cross": """SELECT ?offer ?c WHERE { ?offer <http://ex/product> <http://ex/q>
        { ?offer <http://ex/price> ?x . ?c <http://ex/country> ?k }
        UNION { ?offer <http://ex/price> ?c } }""",
    # A left side that is no block, and a right side of one group.
    "union-left-group": """SELECT ?offer ?x ?prod WHERE {
        { ?offer <http://ex/product> <http://ex/q> } UNION { ?offer <http://ex/price> 10 }
        ?offer <http://ex/price> ?x . ?offer <http://ex/product> ?prod }""",
    # A branch that is a BIND alone, or a BIND over a group.
    "bind-branch": """SELECT ?offer ?q WHERE { ?offer <http://ex/price> ?p
        { ?offer <http://ex/product> ?q } UNION { BIND(<http://ex/DE> AS ?q) } }""",
    "bind-over-pattern": """SELECT ?offer ?y WHERE { ?offer <http://ex/product> ?prod
        { ?offer <http://ex/price> ?x BIND(?x AS ?y) } UNION { ?offer <http://ex/product> ?y } }""",
    # A BIND reading a variable only the left side binds reads it unbound.
    "bind-left-reads": """SELECT ?offer ?y WHERE { ?offer <http://ex/price> ?p
        { ?offer <http://ex/product> ?y } UNION { BIND(?p AS ?y) } }""",
    # A group with a pattern that matches nothing is empty.
    "empty-group": """SELECT ?offer WHERE { ?offer <http://ex/price> ?price
        { ?offer <http://ex/price> ?x . ?offer <http://ex/nothing> ?y }
        UNION { ?offer <http://ex/nothing> ?z } }""",
    # A group, and a BIND over a pattern, in each named graph.
    "graph-variable-group": """SELECT ?g ?s ?v ?w ?u WHERE { GRAPH ?g { ?s <http://ex/score> ?v
        { ?s <http://ex/score> ?w . ?s <http://ex/score> ?u }
        UNION { ?s <http://ex/score> ?w BIND(?w AS ?u) } } }""",
}


@pytest.mark.parametrize("in_memory", [False, True], ids=["file", "mem"])
@pytest.mark.parametrize("sparql", LAZY_SHAPES.values(), ids=LAZY_SHAPES.keys())
def test_a_lazy_join_of_patterns_answers_as_sparql_does(quads_file, in_memory, sparql):
    assert _rows(_dataset(quads_file, in_memory), sparql) == oracle.query_rows(DATA, sparql)


@pytest.mark.parametrize("in_memory", [False, True], ids=["file", "mem"])
@pytest.mark.parametrize("sparql", LAZY_SHAPES.values(), ids=LAZY_SHAPES.keys())
def test_a_lazy_join_of_patterns_answers_as_sparql_does_over_wide_data(
    wide_file, in_memory, sparql
):
    assert _rows(_dataset(wide_file, in_memory), sparql) == oracle.query_rows(WIDE_DATA, sparql)


def _batches(trace: list[dict]) -> list[tuple]:
    return [
        (e["batch"], e["narrowed"], e["left_rows"], e["keys"], e["right_rows"])
        for e in trace
        if e["event"] == "join_right_narrowed" and e["lazy"]
    ]


def test_a_lazy_join_of_patterns_is_narrowed_batch_by_batch(quads_file, monkeypatch, capsys):
    """rdflib's lazy join is never run: the left side's one row is read in
    a first batch, and each pattern matched for its one key."""
    lazy_joins = _lazy_joins(monkeypatch)
    dataset = _dataset(quads_file)
    _traced(monkeypatch, capsys)
    sparql = LAZY_SHAPES["union-right"]
    assert _rows(dataset, sparql) == oracle.query_rows(DATA, sparql)
    assert _batches(captured_trace(capsys)) == [(1, True, 1, 2, 2)]
    assert lazy_joins == []


def test_a_lazy_batch_probes_a_far_larger_pattern_for_its_keys(wide_file, monkeypatch, capsys):
    dataset = _dataset(wide_file)
    _traced(monkeypatch, capsys)
    sparql = LAZY_SHAPES["union-right"]
    assert _rows(dataset, sparql) == oracle.query_rows(WIDE_DATA, sparql)
    plans = [event for event in captured_trace(capsys) if event["event"] == "join_plan_complete"]
    assert [(e["strategy"], e["input_rows"], e["native_probe_call_count"]) for e in plans] == [
        ("probe", 1, 1),
        ("hash", 1, 0),
    ]


_EVERY_PRICE = """SELECT ?offer ?x WHERE { ?offer <http://ex/price> ?p
    { ?offer <http://ex/price> ?x } UNION { ?offer <http://ex/product> ?x } }"""


def test_a_lazy_join_under_a_limit_reads_one_batch(wide_file, monkeypatch, capsys):
    """A consumer that stops early reads no further than its batch: the
    first ``SETTINGS.chunk_start`` of the 1,003 left rows."""
    dataset = _dataset(wide_file)
    _traced(monkeypatch, capsys)
    assert len(_rows(dataset, _EVERY_PRICE + " LIMIT 1")) == 1
    assert [batch[:3] for batch in _batches(captured_trace(capsys))] == [(1, True, 64)]


def test_a_lazy_join_past_the_cap_joins_the_whole_right_side(wide_file, monkeypatch, capsys):
    """Once the left rows read outnumber the right side's rows per pattern
    (1,006 over two patterns), narrowing could cost more than the whole
    right side, which is solved once and hash-joined with the rest: two
    batches are narrowed (64 and 256 rows), and the third is joined whole."""
    dataset = _dataset(wide_file)
    _traced(monkeypatch, capsys)
    assert _rows(dataset, _EVERY_PRICE) == oracle.query_rows(WIDE_DATA, _EVERY_PRICE)
    trace = captured_trace(capsys)
    assert [batch[:3] for batch in _batches(trace)] == [
        (1, True, 64),
        (2, True, 256),
        (3, False, 683),
    ]
    joined = [event for event in trace if event["event"] == "join_over_solutions"]
    assert [(event["lazy"], event["right_rows"]) for event in joined] == [(True, 1006)]


@pytest.mark.parametrize("shape", ["empty-right", "empty-group"])
def test_an_empty_right_side_reads_no_left_row_of_a_lazy_join(
    quads_file, monkeypatch, capsys, shape
):
    """A group with a pattern that matches nothing counts no row."""
    dataset = _dataset(quads_file)
    _traced(monkeypatch, capsys)
    assert _rows(dataset, LAZY_SHAPES[shape]) == []
    assert _batches(captured_trace(capsys)) == [(0, True, 0, 0, 0)]


def test_a_lazy_group_is_joined_to_a_batch_one_pattern_at_a_time(wide_file, monkeypatch, capsys):
    """A right side of one group of two patterns: the batch's three offers
    are joined to its price pattern, far larger, by a probe for each, then
    to its product pattern; rdflib's lazy join never runs."""
    lazy_joins = _lazy_joins(monkeypatch)
    dataset = _dataset(wide_file)
    _traced(monkeypatch, capsys)
    sparql = """SELECT ?offer ?x ?prod WHERE {
        { ?offer <http://ex/product> <http://ex/q> }
        UNION { ?offer <http://ex/product> <http://ex/p> }
        ?offer <http://ex/price> ?x . ?offer <http://ex/product> ?prod }"""
    assert _rows(dataset, sparql) == oracle.query_rows(WIDE_DATA, sparql)
    trace = captured_trace(capsys)
    assert _batches(trace) == [(1, True, 3, 3, 3)]
    plans = [event for event in trace if event["event"] == "join_plan_complete"]
    assert [(e["strategy"], e["input_rows"]) for e in plans] == [("probe", 3), ("hash", 3)]
    assert lazy_joins == []


def test_a_lazy_bind_branch_is_joined_in_batches(quads_file, monkeypatch, capsys):
    """A BIND branch gives the same row under every left row: it is solved
    once, with the pattern branch matched for the batch's one key."""
    lazy_joins = _lazy_joins(monkeypatch)
    dataset = _dataset(quads_file)
    _traced(monkeypatch, capsys)
    sparql = """SELECT ?offer ?q WHERE { ?offer <http://ex/product> <http://ex/q>
        { ?offer <http://ex/product> ?q } UNION { BIND(<http://ex/DE> AS ?q) } }"""
    assert _rows(dataset, sparql) == oracle.query_rows(DATA, sparql)
    assert _batches(captured_trace(capsys)) == [(1, True, 1, 1, 2)]
    assert lazy_joins == []


def test_a_lazy_bind_of_a_volatile_function_stays_rdflibs(quads_file, monkeypatch):
    """A BIND of a function whose value changes from call to call, here
    BNODE(), is left to rdflib's lazy join, which solves it under each left
    row: each offer gets a blank node of its own, as without the hook."""
    lazy_joins = _lazy_joins(monkeypatch)
    dataset = _dataset(quads_file)
    sparql = """SELECT ?offer ?b WHERE { ?offer <http://ex/price> ?p
        { ?offer <http://ex/product> ?b } UNION { BIND(BNODE() AS ?b) } }"""
    rows = _rows(dataset, sparql)
    assert len({b for _, b in rows if b.startswith("_:")}) == 3
    assert len(lazy_joins) == 1


_BOUND_BIND = """SELECT ?offer ?q WHERE { ?offer <http://ex/product> ?q
    { ?offer <http://ex/price> ?x } UNION { BIND(<http://ex/q> AS ?q) } }"""


def test_a_lazy_batch_binding_a_bind_variable_is_joined_row_by_row(quads_file, monkeypatch, capsys):
    """Where the left row binds the BIND's variable, rdflib's lazy join
    keeps the row's term without comparing it with the BIND's, as SPARQL
    would: each offer comes twice, where Oxigraph gives o1 and o2 once. A
    batch whose rows bind it is joined row by row, as rdflib answers."""
    dataset = _dataset(quads_file)
    _traced(monkeypatch, capsys)
    rows = _rows(dataset, _BOUND_BIND)
    o1, o2, o3 = "<http://ex/o1>", "<http://ex/o2>", "<http://ex/o3>"
    p, q = "<http://ex/p>", "<http://ex/q>"
    assert rows == [(o1, p), (o1, p), (o2, p), (o2, p), (o3, q), (o3, q)]
    assert rows != oracle.query_rows(DATA, _BOUND_BIND)
    lazy = [e for e in captured_trace(capsys) if e["event"] == "join_right_narrowed"]
    assert [(e["batch"], e["by_row"], e["left_rows"]) for e in lazy] == [(1, True, 3)]
    unregister_sparql_pushdown()
    try:
        assert _rows(dataset, _BOUND_BIND) == rows
    finally:
        register_sparql_pushdown()


#: Literals the store holds as they are spelled, one of them not in the
#: canonical form rdflib reads it in: ``"042"^^xsd:integer`` reads 42.
RESPELLED_DATA = f"""
<http://ex/d> <http://ex/age> "042"^^{_INT} .
<http://ex/e> <http://ex/age> "42"^^{_INT} .
<http://ex/f> <http://ex/rank> "042"^^{_INT} .
"""


@pytest.fixture(scope="module")
def respelled_file(tmp_path_factory):
    return _serialized(tmp_path_factory, RESPELLED_DATA)


_RESPELLED_KEYS = f"""SELECT ?x ?a WHERE {{ VALUES ?a {{ 42 "042"^^{_INT} }}
    {{ ?x <http://ex/age> ?a }} UNION {{ ?x <http://ex/rank> ?a }} }}"""


@pytest.mark.parametrize("in_memory", [False, True], ids=["file", "mem"])
def test_a_lazy_batch_binding_a_literal_is_joined_row_by_row(
    respelled_file, monkeypatch, capsys, in_memory
):
    """rdflib's lazy join substitutes each left row's terms into the
    patterns, and the store finds a literal as it is spelled, where the
    term a pattern's row decodes to is in canonical form: a batch that
    binds a pattern's variable to a literal is joined row by row, as
    rdflib's lazy join does. ``"042"`` finds the two literals spelled so,
    and 42 the one spelled 42, as rdflib's own evaluator answers."""
    dataset = _dataset(respelled_file, in_memory)
    _traced(monkeypatch, capsys)
    rows = _rows(dataset, _RESPELLED_KEYS)
    assert rows == [
        ("<http://ex/d>", f'"042"^^{_INT}'),
        ("<http://ex/e>", f'"42"^^{_INT}'),
        ("<http://ex/f>", f'"042"^^{_INT}'),
    ]
    lazy = [e for e in captured_trace(capsys) if e["event"] == "join_right_narrowed"]
    assert [(e["batch"], e["by_row"], e["narrowed"], e["left_rows"]) for e in lazy] == [
        (1, True, False, 2)
    ]
    unregister_sparql_pushdown()
    try:
        assert _rows(dataset, _RESPELLED_KEYS) == rows
    finally:
        register_sparql_pushdown()


#: Joins the hook narrows: rdflib would solve each side once, and the right
#: side is BGPs, each under BINDs or none, or a UNION of them, so it is
#: matched only for the keys the left rows bind.
NARROWED_SHAPES = {
    # A key the store does not hold narrows its pattern to no row.
    "foreign-key": """SELECT ?offer ?x WHERE {
        { { ?offer <http://ex/product> <http://ex/q> . { ?offer <http://ex/price> ?price } }
          UNION { BIND(<http://ex/nothing> AS ?offer) } }
        { ?offer <http://ex/price> ?x } UNION { ?offer <http://ex/product> ?x } }""",
    # A literal key, and a variable the left side does not bind, narrow
    # nothing: those patterns are matched whole.
    "literal-key": """SELECT ?offer ?other WHERE {
        { { ?offer <http://ex/price> ?x . { ?offer <http://ex/product> <http://ex/q> } }
          UNION { BIND(5 AS ?x) } }
        { ?other <http://ex/price> ?x } UNION { ?other <http://ex/price> ?x } }""",
    # Nor does a key rdflib carries as None (a GROUP BY key never bound).
    "unbound-key": """SELECT ?product ?c WHERE {
        { { SELECT ?country ?product WHERE { ?o <http://ex/product> ?product ; <http://ex/price> 5 }
            GROUP BY ?country ?product }
          ?o2 <http://ex/product> ?product }
        { ?c <http://ex/country> ?country } UNION { ?c <http://ex/country> ?country } }""",
    "two-keys": """SELECT ?offer ?product WHERE {
        { { ?offer <http://ex/product> ?product . { ?offer <http://ex/price> 5 } }
          UNION { BIND(<http://ex/o1> AS ?offer) BIND(<http://ex/q> AS ?product) } }
        { ?offer <http://ex/product> ?product } UNION { ?offer <http://ex/product> ?product } }""",
    "empty-right": """SELECT ?offer WHERE {
        { ?offer <http://ex/price> ?price . { ?offer <http://ex/product> ?p } }
        { ?offer <http://ex/nothing> ?x } UNION { ?offer <http://ex/nothing> ?x } }""",
    "named-graph": """SELECT ?s ?v ?w WHERE { GRAPH <http://ex/g2> {
        { ?s <http://ex/score> ?v . { ?s <http://ex/score> ?v } }
        { ?s <http://ex/score> ?w } UNION { ?s <http://ex/score> ?w } } }""",
    # More left rows than the right side has rows per pattern: not narrowed.
    "over-the-cap": """SELECT ?offer ?c WHERE {
        { ?offer <http://ex/price> ?price . { ?offer <http://ex/product> ?p } }
        { ?c <http://ex/country> ?k } UNION { ?c <http://ex/nothing> ?k } }""",
    # A group of several patterns, and a BIND, as the right side's branches.
    "group-branch": """SELECT ?offer ?x ?product WHERE {
        { ?offer <http://ex/price> ?p . { ?offer <http://ex/product> ?pp } }
        { ?offer <http://ex/price> ?x . ?offer <http://ex/product> ?product }
        UNION { ?offer <http://ex/product> ?product } }""",
    "bind-branch": """SELECT ?offer ?q WHERE {
        { ?offer <http://ex/product> <http://ex/q> . { ?offer <http://ex/price> ?p } }
        { ?offer <http://ex/product> ?q } UNION { BIND(<http://ex/DE> AS ?q) } }""",
    "bind-over-pattern": """SELECT ?offer ?y WHERE {
        { ?offer <http://ex/product> ?prod . { ?offer <http://ex/price> ?pp } }
        { ?offer <http://ex/price> ?x BIND(?x AS ?y) } UNION { ?offer <http://ex/product> ?y } }""",
    # The left rows read before the cap are joined once, though rdflib
    # gives a UNION's solutions as a list.
    "over-the-cap-union": """SELECT ?offer ?x WHERE {
        { { ?offer <http://ex/price> ?price . { ?offer <http://ex/product> ?p } }
          UNION { BIND(<http://ex/nothing> AS ?offer) } }
        { ?offer <http://ex/price> ?x } UNION { ?offer <http://ex/product> ?x } }""",
}

#: Whether each shape is narrowed, and the keys its patterns are matched for.
NARROWED_PATHS = {
    "foreign-key": (True, 4),
    "literal-key": (True, 0),
    "unbound-key": (True, 0),
    "two-keys": (True, 4),
    "empty-right": (True, 0),
    "named-graph": (True, 4),
    "over-the-cap": (False, 0),
    "group-branch": (True, 6),
    "bind-branch": (True, 1),
    "bind-over-pattern": (True, 6),
    "over-the-cap-union": (False, 0),
}

NARROWED_GRAPH_VARIABLE = """SELECT ?g ?s ?v ?w WHERE { GRAPH ?g {
    { ?s <http://ex/score> ?v . { ?s <http://ex/score> ?v } }
    { ?s <http://ex/score> ?w } UNION { ?s <http://ex/score> ?w } } }"""


@pytest.mark.parametrize("in_memory", [False, True], ids=["file", "mem"])
@pytest.mark.parametrize("sparql", NARROWED_SHAPES.values(), ids=NARROWED_SHAPES.keys())
def test_a_narrowed_join_answers_as_sparql_does(quads_file, in_memory, sparql):
    assert _rows(_dataset(quads_file, in_memory), sparql) == oracle.query_rows(DATA, sparql)


@pytest.mark.parametrize("in_memory", [False, True], ids=["file", "mem"])
@pytest.mark.parametrize("sparql", NARROWED_SHAPES.values(), ids=NARROWED_SHAPES.keys())
def test_a_narrowed_join_answers_as_sparql_does_over_wide_data(wide_file, in_memory, sparql):
    """Over WIDE_DATA, the price pattern outnumbers a few keys and is probed
    for them, a key the store does not hold among them (``foreign-key``,
    ``over-the-cap-union``)."""
    assert _rows(_dataset(wide_file, in_memory), sparql) == oracle.query_rows(WIDE_DATA, sparql)


@pytest.mark.parametrize("in_memory", [False, True], ids=["file", "mem"])
def test_a_join_is_narrowed_in_each_named_graph(quads_file, in_memory):
    """Under ``GRAPH ?g`` the right side is counted and matched in the
    graph rdflib made active, each row twice for the UNION's two copies."""
    a, b = "<http://ex/a>", "<http://ex/b>"
    g1, g2 = "<http://ex/g1>", "<http://ex/g2>"
    expected = sorted(
        [(g1, a, _integer(v), _integer(w)) for v in (1, 2) for w in (1, 2)] * 2
        + [(g2, a, _integer(3), _integer(3)), (g2, b, _integer(4), _integer(4))] * 2
    )
    assert _rows(_dataset(quads_file, in_memory), NARROWED_GRAPH_VARIABLE) == expected


def _narrowing(trace: list[dict]) -> dict:
    """The narrowing of the one join rdflib would solve side by side."""
    (event,) = [e for e in trace if e["event"] == "join_right_narrowed" and not e["lazy"]]
    fields = ("narrowed", "leaves", "keys", "left_rows", "right_rows", "right_total")
    return {name: event[name] for name in fields}


@pytest.mark.parametrize("shape", NARROWED_PATHS.keys())
def test_each_narrowed_shape_takes_its_path(quads_file, monkeypatch, capsys, shape):
    dataset = _dataset(quads_file)
    _traced(monkeypatch, capsys)
    _rows(dataset, NARROWED_SHAPES[shape])
    narrowing = _narrowing(captured_trace(capsys))
    assert (narrowing["narrowed"], narrowing["keys"]) == NARROWED_PATHS[shape]


def test_a_right_side_of_patterns_is_narrowed_to_the_left_keys(quads_file, monkeypatch, capsys):
    """Of the six rows the right side holds, each pattern is matched for
    the one offer the left side binds: two rows, and no hash join over the
    whole right side."""
    dataset = _dataset(quads_file)
    _traced(monkeypatch, capsys)
    sparql = """SELECT ?offer ?x WHERE {
        { ?offer <http://ex/product> <http://ex/q> . { ?offer <http://ex/price> ?price } }
        { ?offer <http://ex/price> ?x } UNION { ?offer <http://ex/product> ?x } }"""
    assert _rows(dataset, sparql) == oracle.query_rows(DATA, sparql)
    trace = captured_trace(capsys)
    assert _narrowing(trace) == {
        "narrowed": True,
        "leaves": 2,
        "keys": 2,
        "left_rows": 1,
        "right_rows": 2,
        "right_total": 6,
    }
    assert [event for event in trace if event["event"] == "join_over_solutions"] == []


@pytest.mark.parametrize("in_memory", [False, True], ids=["file", "mem"])
def test_a_narrowed_pattern_is_probed_for_the_keys(wide_file, monkeypatch, capsys, in_memory):
    """Each pattern meets the keys as a lazy join's one-pattern side meets
    its left rows: the price pattern, a thousand times as large as the one
    key, is probed for it, and the product pattern, three rows, matched
    whole."""
    dataset = _dataset(wide_file, in_memory)
    _traced(monkeypatch, capsys)
    sparql = """SELECT ?offer ?x WHERE {
        { SELECT DISTINCT ?offer WHERE { ?offer <http://ex/product> <http://ex/q> } }
        { ?offer <http://ex/price> ?x } UNION { ?offer <http://ex/product> ?x } }"""
    assert _rows(dataset, sparql) == oracle.query_rows(WIDE_DATA, sparql)
    plans = [event for event in captured_trace(capsys) if event["event"] == "join_plan_complete"]
    assert [(e["strategy"], e["input_rows"], e["native_probe_call_count"]) for e in plans] == [
        ("probe", 1, 1),
        ("hash", 1, 0),
    ]


def test_a_left_side_over_the_cap_joins_the_whole_right_side(quads_file, monkeypatch, capsys):
    """The right side's two patterns hold one row: past one left row per
    pattern, narrowing would cost more than the whole right side, which is
    hash-joined as any other."""
    dataset = _dataset(quads_file)
    _traced(monkeypatch, capsys)
    _rows(dataset, NARROWED_SHAPES["over-the-cap"])
    trace = captured_trace(capsys)
    narrowing = _narrowing(trace)
    assert (narrowing["narrowed"], narrowing["left_rows"], narrowing["right_total"]) == (
        False,
        1,
        1,
    )
    joined = [event for event in trace if event["event"] == "join_over_solutions"]
    assert [event["right_rows"] for event in joined] == [1]


def test_an_empty_right_side_reads_no_left_row(quads_file, monkeypatch, capsys):
    dataset = _dataset(quads_file)
    _traced(monkeypatch, capsys)
    assert _rows(dataset, NARROWED_SHAPES["empty-right"]) == []
    narrowing = _narrowing(captured_trace(capsys))
    assert (narrowing["left_rows"], narrowing["right_total"]) == (0, 0)


def test_a_variable_the_query_binds_does_not_narrow(quads_file):
    """A variable the query's initBindings bind is a constant of the right
    side's patterns, matched as rdflib matches it."""
    dataset = _dataset(quads_file)
    sparql = """SELECT ?offer ?x WHERE {
        { ?offer <http://ex/price> ?price . { ?offer <http://ex/product> ?p } }
        { ?offer <http://ex/price> ?x } UNION { ?offer <http://ex/product> ?x } }"""
    bindings = {"offer": URIRef("http://ex/o1")}
    with_pushdown = _rows(dataset, sparql, initBindings=bindings)
    unregister_sparql_pushdown()
    try:
        without = _rows(dataset, sparql, initBindings=bindings)
    finally:
        register_sparql_pushdown()
    o1 = "<http://ex/o1>"
    assert with_pushdown == without == [(o1, _integer(10)), (o1, "<http://ex/p>")]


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
