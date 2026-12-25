"""A sub-SELECT beside a group — a side of a group join, an OPTIONAL or a
MINUS — as a leaf of the block (vortex-rdflib#63): solved once, on its own,
and joined as the table of the solutions it projects, so the node over the
group (an aggregate, a FILTER, the head) is solved in code space. SPARQL
evaluates a sub-SELECT bottom-up (§18.2.1); rdflib solves one per row of a
lazy join or an OPTIONAL, so the answers are checked against Oxigraph's."""

import pytest
from rdflib import Dataset, URIRef, Variable
from tests import oracle
from tests.support import captured_trace
from vortex_rdf import serialize_rdf

from vortex_rdflib import VortexRdflibStore, register_sparql_pushdown
from vortex_rdflib.pushdown import blocks

_INT = "<http://www.w3.org/2001/XMLSchema#integer>"

DATA = f"""
<http://ex/p1> <http://ex/feature> <http://ex/f1> .
<http://ex/p1> <http://ex/feature> <http://ex/f2> .
<http://ex/p2> <http://ex/feature> <http://ex/f2> .
<http://ex/p3> <http://ex/feature> <http://ex/f3> .
<http://ex/p1> <http://ex/label> "one" .
<http://ex/p2> <http://ex/label> "two" .
<http://ex/p4> <http://ex/label> "four" .
<http://ex/o1> <http://ex/product> <http://ex/p1> .
<http://ex/o2> <http://ex/product> <http://ex/p1> .
<http://ex/o3> <http://ex/product> <http://ex/p2> .
<http://ex/o4> <http://ex/product> <http://ex/p4> .
_:b1 <http://ex/product> <http://ex/p3> .
<http://ex/o1> <http://ex/price> "10"^^{_INT} .
<http://ex/o2> <http://ex/price> "2"^^{_INT} .
<http://ex/o3> <http://ex/price> "5"^^{_INT} .
<http://ex/o4> <http://ex/price> "1"^^{_INT} .
_:b1 <http://ex/price> "2"^^{_INT} .
<http://ex/a> <http://ex/score> "1"^^{_INT} <http://ex/g1> .
<http://ex/a> <http://ex/score> "2"^^{_INT} <http://ex/g1> .
<http://ex/a> <http://ex/score> "3"^^{_INT} <http://ex/g2> .
<http://ex/b> <http://ex/score> "4"^^{_INT} <http://ex/g2> .
"""

#: The offers per product, computed: the counts 1 and 2 are prices in the data too.
_OFFERS = """{ SELECT ?p (COUNT(*) AS ?n) WHERE { ?x <http://ex/product> ?p } GROUP BY ?p }"""

#: Groups joining a sub-SELECT, each solved in code space, by name.
BLOCK_SHAPES = {
    # A join key the sub-SELECT leaves unbound (p4 has no feature) is
    # compatible with every left row (vortex-rdflib#85).
    "unbound-key": """SELECT ?p ?f ?l WHERE { ?p <http://ex/feature> ?f .
        { SELECT ?f ?l WHERE { ?q <http://ex/label> ?l
            OPTIONAL { ?q <http://ex/feature> ?f } } } }""",
    # BSBM BI Q5's shape: the second sub-SELECT projects a ?p its pattern
    # never binds, so the key is unbound in each of its rows, each of which
    # joins every row of the first.
    "unbound-key-under-filter": """SELECT ?p ?n ?l WHERE {
        { SELECT ?p (COUNT(*) AS ?n) WHERE { ?o <http://ex/product> ?p } GROUP BY ?p }
        { SELECT ?p ?l WHERE { ?q <http://ex/label> ?l } }
        FILTER(?n > 0) } ORDER BY ?p""",
    # BSBM BI Q4's shape: offers whose product lacks a feature, per feature.
    "aggregate-not-exists": """SELECT ?f (COUNT(*) AS ?n) WHERE {
        { SELECT DISTINCT ?f WHERE { ?p <http://ex/feature> ?f } }
        ?o <http://ex/product> ?q .
        FILTER NOT EXISTS { ?q <http://ex/feature> ?f } } GROUP BY ?f""",
    "aggregate-exists": """SELECT ?f (COUNT(*) AS ?n) WHERE {
        { SELECT DISTINCT ?f WHERE { ?p <http://ex/feature> ?f } }
        ?o <http://ex/product> ?q .
        FILTER EXISTS { ?q <http://ex/feature> ?f } } GROUP BY ?f""",
    # A lazy join into an aggregate's solutions, duplicates on the left.
    "join-right": f"SELECT ?p ?n WHERE {{ ?o <http://ex/product> ?p . {_OFFERS} }}",
    # Computed counts joined with the stored prices that spell them.
    "join-computed-key": f"""SELECT ?p ?q WHERE {{
        ?o <http://ex/price> ?n ; <http://ex/product> ?q . {_OFFERS} }}""",
    # A sub-SELECT's duplicates kept: f2 is two products' feature.
    "join-left-duplicates": """SELECT ?f ?p WHERE {
        { SELECT ?f WHERE { ?x <http://ex/feature> ?f } } ?p <http://ex/feature> ?f }""",
    "filter-over-join": f"""SELECT ?p ?n WHERE {{ ?o <http://ex/product> ?p . {_OFFERS}
        FILTER(?n > 1) }}""",
    "optional-right": """SELECT ?o ?f WHERE { ?o <http://ex/product> ?p FILTER(isIRI(?o))
        OPTIONAL { SELECT ?p ?f WHERE { ?p <http://ex/feature> ?f } } }""",
    "optional-left": """SELECT ?p ?l WHERE {
        { SELECT DISTINCT ?p WHERE { ?o <http://ex/product> ?p } }
        OPTIONAL { ?p <http://ex/label> ?l } }""",
    "minus": """SELECT ?p WHERE { ?p <http://ex/label> ?l
        MINUS { SELECT ?p WHERE { ?p <http://ex/feature> <http://ex/f2> } } }""",
    # The sub-SELECT's own group joins a sub-SELECT.
    "nested": """SELECT ?p ?n WHERE { ?p <http://ex/label> ?l .
        { SELECT ?p (COUNT(*) AS ?n) WHERE { ?o <http://ex/product> ?p .
            { SELECT DISTINCT ?p WHERE { ?p <http://ex/feature> ?f } } } GROUP BY ?p } }""",
    "no-shared-variable": """SELECT ?p ?m WHERE { ?p <http://ex/label> ?l .
        { SELECT (COUNT(*) AS ?m) WHERE { ?o <http://ex/product> ?x } } }""",
    "no-solutions": """SELECT ?p WHERE { ?p <http://ex/label> ?l .
        { SELECT ?p WHERE { ?p <http://ex/feature> <http://ex/none> } } }""",
    # An EXISTS body that joins a sub-SELECT: the features of two products.
    "exists-body": """SELECT ?o WHERE { ?o <http://ex/product> ?p FILTER(isIRI(?o))
        FILTER EXISTS { ?p <http://ex/feature> ?f .
            { SELECT ?f WHERE { ?x <http://ex/feature> ?f } GROUP BY ?f
              HAVING (COUNT(*) > 1) } } }""",
}

#: Groups joining a sub-SELECT whose answers are checked, by name: the
#: shapes above, and these.
SHAPES = {
    **BLOCK_SHAPES,
    # A BIND's terms the store lacks, joined with a VALUES table's.
    "foreign-terms": """SELECT ?p ?k WHERE { VALUES ?k { "p-one" "p-none" }
        { SELECT ?p (CONCAT("p-", STR(?l)) AS ?k) WHERE { ?p <http://ex/label> ?l } } }""",
    # A MINUS key the sub-SELECT never binds: no row shares a bound
    # variable with the left rows, so none is removed. The block refuses it
    # only once both sub-SELECTs are solved.
    "unbound-minus-key": """SELECT ?p ?n WHERE {
        { SELECT ?p (COUNT(*) AS ?n) WHERE { ?o <http://ex/product> ?p } GROUP BY ?p }
        MINUS { SELECT ?p ?l WHERE { ?q <http://ex/label> ?l } }
        FILTER(?n > 0) } ORDER BY ?p""",
    # rdflib's OPTIONAL, its left side no block, solves the group on its
    # right once per left row, the sub-SELECT's table under each row's ?p.
    "optional-per-row": """SELECT ?o ?l ?n WHERE {
        ?o <http://ex/product> ?p BIND(1 AS ?one) FILTER(isIRI(?o))
        OPTIONAL { ?p <http://ex/label> ?l .
            { SELECT ?p (COUNT(*) AS ?n) WHERE { ?x <http://ex/product> ?p } GROUP BY ?p } } }""",
    "named-graph": """SELECT ?s ?v ?n WHERE { GRAPH <http://ex/g2> { ?s <http://ex/score> ?v .
        { SELECT ?s (COUNT(*) AS ?n) WHERE { ?s <http://ex/score> ?v } GROUP BY ?s } } }""",
    # An EXISTS body under a GRAPH: its sub-SELECT is solved in that graph.
    "exists-body-named-graph": """SELECT ?s ?v WHERE { GRAPH <http://ex/g2> {
        ?s <http://ex/score> ?v
        FILTER EXISTS { ?s <http://ex/score> ?v .
            { SELECT ?v WHERE { <http://ex/a> <http://ex/score> ?v } } } } }""",
    # Computed IRIs probing a pattern, one the store holds and one it lacks.
    "computed-key-probe": """SELECT ?p ?l WHERE {
        { SELECT ?p WHERE { VALUES ?n { "p1" "p9" } BIND(IRI(CONCAT("http://ex/", ?n)) AS ?p) } }
        ?p <http://ex/label> ?l }""",
}


@pytest.fixture(scope="module")
def quads_file(tmp_path_factory):
    directory = tmp_path_factory.mktemp("subselect-blocks")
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


def _traced(monkeypatch, capsys) -> None:
    monkeypatch.setenv("VORTEX_RDF_TRACE_QUERY", "1")
    register_sparql_pushdown()
    capsys.readouterr()


def _events(trace: list[dict], name: str) -> list[dict]:
    return [event for event in trace if event["event"] == name]


#: The nodes of a group and of an aggregate over it. A sub-SELECT's own
#: head, under its aggregate's BINDs, is rdflib's whatever its group.
_GROUP_NODES = frozenset({"AggregateJoin", "Filter", "Join", "LeftJoin", "Minus"})


def _handed_back(trace: list[dict]) -> list[str]:
    """The nodes handed back to rdflib, in order."""
    return [event["algebra_node"] for event in _events(trace, "eval_part_fallback")]


def _leaves(trace: list[dict]) -> list[dict]:
    """The sub-SELECTs solved as leaves of a block."""
    solved = _events(trace, "block_operator_complete")
    return [event for event in solved if event["operator"] == "SubSelect"]


@pytest.mark.parametrize("in_memory", [False, True], ids=["file", "mem"])
@pytest.mark.parametrize("sparql", SHAPES.values(), ids=SHAPES.keys())
def test_answers_as_sparql_does(quads_file, in_memory, sparql):
    assert _rows(_dataset(quads_file, in_memory), sparql) == oracle.query_rows(DATA, sparql)


@pytest.mark.parametrize("sparql", BLOCK_SHAPES.values(), ids=BLOCK_SHAPES.keys())
def test_the_group_is_solved_in_code_space(quads_file, monkeypatch, capsys, sparql):
    """Each sub-SELECT is solved once, as a leaf of the block; no group,
    nor an aggregate over one, is handed back to rdflib, and no join goes
    over rdflib's solutions."""
    dataset = _dataset(quads_file)
    _traced(monkeypatch, capsys)
    _rows(dataset, sparql)
    trace = captured_trace(capsys)
    subselects = sparql.count("SELECT") - 1
    assert len(_leaves(trace)) == len(_events(trace, "subselect_solved")) == subselects
    assert [node for node in _handed_back(trace) if node in _GROUP_NODES] == []
    assert _events(trace, "join_over_solutions") == []


def test_q4_counts_each_feature_s_offers_without_it(quads_file):
    """BSBM BI Q4's shape, written out: f1 is p1's alone, f2 p1's and p2's,
    f3 p3's; p1 has two offers, the others one each."""
    rows = _rows(_dataset(quads_file), BLOCK_SHAPES["aggregate-not-exists"])
    assert rows == [
        ("<http://ex/f1>", f'"3"^^{_INT}'),
        ("<http://ex/f2>", f'"2"^^{_INT}'),
        ("<http://ex/f3>", f'"4"^^{_INT}'),
    ]


def test_a_graph_over_the_group_is_rdflibs_and_the_group_a_block(quads_file, monkeypatch, capsys):
    """rdflib's ``evalGraph`` makes the named graph active and hands the
    group back to the hook, which solves it as a block: the sub-SELECT in
    that graph alone."""
    dataset = _dataset(quads_file)
    _traced(monkeypatch, capsys)
    assert _rows(dataset, SHAPES["named-graph"]) == [
        ("<http://ex/a>", f'"3"^^{_INT}', f'"1"^^{_INT}'),
        ("<http://ex/b>", f'"4"^^{_INT}', f'"1"^^{_INT}'),
    ]
    trace = captured_trace(capsys)
    handed_back = _handed_back(trace)
    assert "Graph" in handed_back
    assert [node for node in handed_back if node in _GROUP_NODES] == []
    assert _events(trace, "join_over_solutions") == []
    assert [event["rows"] for event in _leaves(trace)] == [2]
    assert [event["rows"] for event in _events(trace, "subselect_solved")] == [2]


def _tables(monkeypatch) -> list[tuple]:
    """The variables of each table a block solver makes, in order."""
    tables = []
    solve_values = blocks._solve_values

    def spy(ctx, store, node, frame):
        tables.append(node.vars)
        return solve_values(ctx, store, node, frame)

    monkeypatch.setattr(blocks, "_solve_values", spy)
    return tables


def test_a_sub_select_s_table_is_made_once_however_often_the_block_is_tried(
    quads_file, monkeypatch, capsys
):
    """A MINUS key that a sub-SELECT's solutions leave unbound refuses the
    block only once they are solved, and the hook tries the block again at
    each node rdflib then offers it: the head, the FILTER, the MINUS. Each
    sub-SELECT is solved once in the query, and its table made once, not
    once per try: the first's of the codes its aggregate answers with
    (vortex-rdflib#83), the second's of its solutions encoded again."""
    tables = _tables(monkeypatch)
    dataset = _dataset(quads_file)
    _traced(monkeypatch, capsys)
    sparql = SHAPES["unbound-minus-key"]
    assert _rows(dataset, sparql) == oracle.query_rows(DATA, sparql)
    trace = captured_trace(capsys)
    assert len(_leaves(trace)) > 2
    assert len(_events(trace, "subselect_solved")) == 2
    assert tables == [(Variable("p"), Variable("l"))]


def test_a_sub_select_s_table_is_made_under_each_binding(quads_file, monkeypatch):
    """Under a context that binds a variable the sub-SELECT projects, as
    rdflib's OPTIONAL makes for each left row, its table is that binding's:
    made for each row whose group is solved (o1 and o2 share p1)."""
    tables = _tables(monkeypatch)
    sparql = SHAPES["optional-per-row"]
    assert _rows(_dataset(quads_file), sparql) == oracle.query_rows(DATA, sparql)
    assert tables == [(Variable("p"), Variable("n"))] * 4


def test_init_bindings_reach_the_sub_select_and_the_group(quads_file):
    """The query's initBindings bind in the sub-SELECT's own context and in
    the group's: the sub-SELECT is solved under them, and its rows that bind
    them otherwise are not joined."""
    sparql = f"SELECT ?o ?n WHERE {{ ?o <http://ex/product> ?p . {_OFFERS} }}"
    p1 = URIRef("http://ex/p1")
    rows = _rows(_dataset(quads_file), sparql, initBindings={Variable("p"): p1})
    assert rows == [("<http://ex/o1>", f'"2"^^{_INT}'), ("<http://ex/o2>", f'"2"^^{_INT}')]
