"""A sub-SELECT whose query is an aggregate, kept as the codes its aggregate
answers with, and an aggregate over a sub-SELECT alone (vortex-rdflib#83).

The hook answers an aggregate in code space, but rdflib's ``Extend`` and
``Project`` around a sub-SELECT's aggregate made its solutions rdflib terms
— its keys decoded, a literal built for each count — which a block joining
the sub-SELECT encoded again. Such a sub-SELECT's solutions are kept as
codes instead: its keys', its counts' and its folded terms'. A block joins
them as they are, and rdflib reads them decoded. Under an aggregate, a
sub-SELECT alone is a leaf of the block, so the aggregate folds those codes,
as BSBM BI Q5's greatest count per country does. The answers are checked
against Oxigraph's, and against rdflib's own where rdflib departs from
SPARQL in ways the hook keeps."""

import pytest
from rdflib import Dataset, Literal, URIRef, Variable
from rdflib.plugins.sparql import algebra, evaluate
from rdflib.plugins.sparql.operators import register_custom_function, unregister_custom_function
from rdflib.plugins.sparql.parser import parseQuery
from tests import oracle
from tests.support import both_ways, captured_trace
from vortex_rdf import serialize_rdf

from vortex_rdflib import VortexRdflibStore, register_sparql_pushdown
from vortex_rdflib.pushdown import blocks, subselect
from vortex_rdflib.settings import SETTINGS

_XSD = "http://www.w3.org/2001/XMLSchema#"
_INT = f"<{_XSD}integer>"
_DEC = f"<{_XSD}decimal>"

#: Products with features and offers: the offers of _:b1 are priced, one of
#: p3's is not a number.
DATA = f"""
<http://ex/p1> <http://ex/feature> <http://ex/f1> .
<http://ex/p1> <http://ex/feature> <http://ex/f2> .
<http://ex/p2> <http://ex/feature> <http://ex/f2> .
<http://ex/p3> <http://ex/feature> <http://ex/f3> .
_:b1 <http://ex/feature> <http://ex/f3> .
<http://ex/o1> <http://ex/product> <http://ex/p1> .
<http://ex/o2> <http://ex/product> <http://ex/p1> .
<http://ex/o3> <http://ex/product> <http://ex/p2> .
<http://ex/o4> <http://ex/product> <http://ex/p3> .
<http://ex/o5> <http://ex/product> _:b1 .
<http://ex/o6> <http://ex/product> _:b1 .
<http://ex/o1> <http://ex/price> "10"^^{_INT} .
<http://ex/o2> <http://ex/price> "2"^^{_INT} .
<http://ex/o3> <http://ex/price> "5"^^{_INT} .
<http://ex/o4> <http://ex/price> "n/a" .
<http://ex/o5> <http://ex/price> "2"^^{_INT} .
<http://ex/o6> <http://ex/price> "3.5"^^{_DEC} .
<http://ex/a> <http://ex/score> "1"^^{_INT} <http://ex/g1> .
<http://ex/a> <http://ex/score> "2"^^{_INT} <http://ex/g1> .
<http://ex/a> <http://ex/score> "3"^^{_INT} <http://ex/g2> .
<http://ex/b> <http://ex/score> "4"^^{_INT} <http://ex/g2> .
"""

#: The offers of each product, per feature.
_PER_PRODUCT = """SELECT ?f ?p (COUNT(*) AS ?n) WHERE {
    ?p <http://ex/feature> ?f . ?o <http://ex/product> ?p } GROUP BY ?f ?p"""
#: The sum of each product's prices, per feature: p3's errs on "n/a".
_SUMS = """SELECT ?f ?p (SUM(?x) AS ?t) WHERE { ?p <http://ex/feature> ?f .
    ?o <http://ex/product> ?p ; <http://ex/price> ?x } GROUP BY ?f ?p"""

#: Aggregates over a sub-SELECT alone, each folding its codes, by name.
OVER = {
    # BSBM BI Q5's shape: the greatest count per feature.
    "max-of-counts": f"SELECT ?f (MAX(?n) AS ?m) WHERE {{ {{ {_PER_PRODUCT} }} }} GROUP BY ?f",
    "no-group-by": f"""SELECT (COUNT(*) AS ?c) (SUM(?n) AS ?t) (MIN(?n) AS ?lo) (AVG(?n) AS ?avg)
        WHERE {{ {{ {_PER_PRODUCT} }} }}""",
    "distinct": f"""SELECT (COUNT(DISTINCT ?n) AS ?c) (SUM(DISTINCT ?n) AS ?t)
        (COUNT(DISTINCT ?p) AS ?k) WHERE {{ {{ {_PER_PRODUCT} }} }}""",
    # The sub-SELECT leaves p3's sum unbound, and an unbound value is an
    # error that AVG does not skip (§18.5), as Oxigraph has it.
    "avg-of-sums": f"""SELECT ?f (AVG(?t) AS ?a) (COUNT(?t) AS ?c) (COUNT(*) AS ?all)
        WHERE {{ {{ {_SUMS} }} }} GROUP BY ?f""",
    # A key the sub-SELECT's pattern never binds: one group, its key unbound.
    "unbound-key": """SELECT ?c (COUNT(*) AS ?k) (COUNT(?c) AS ?bound) (SUM(?t) AS ?s) WHERE {
        { SELECT ?c ?p (COUNT(?x) AS ?t) WHERE { ?o <http://ex/product> ?p ; <http://ex/price> ?x }
          GROUP BY ?c ?p } } GROUP BY ?c""",
    "inner-no-group-by": """SELECT (MAX(?n) AS ?m) (COUNT(*) AS ?c) WHERE {
        { SELECT (COUNT(*) AS ?n) WHERE { ?o <http://ex/product> ?p } } }""",
    "inner-no-rows": """SELECT (COUNT(*) AS ?c) (MAX(?n) AS ?m) WHERE {
        { SELECT (COUNT(*) AS ?n) WHERE { ?p <http://ex/none> ?x } } }""",
    "filter-over": f"""SELECT ?f (COUNT(*) AS ?c) WHERE {{ {{ {_PER_PRODUCT} }} FILTER(?n > 1) }}
        GROUP BY ?f""",
    "nested-twice": f"""SELECT (MAX(?m) AS ?top) WHERE {{
        {{ SELECT ?f (MAX(?n) AS ?m) WHERE {{ {{ {_PER_PRODUCT} }} }} GROUP BY ?f }} }}""",
}

#: Sub-SELECTs beside a group, whose aggregate the block joins as codes.
BESIDE = {
    "join-counts": f"SELECT ?o ?n WHERE {{ ?o <http://ex/product> ?p . {{ {_PER_PRODUCT} }} }}",
    "join-sums": """SELECT ?o ?t WHERE { ?o <http://ex/product> ?p .
        { SELECT ?p (SUM(?x) AS ?t) WHERE { ?q <http://ex/product> ?p ; <http://ex/price> ?x }
          GROUP BY ?p } }""",
}

#: The offers of each product: the groups the HAVINGs below decide.
_OFFERS = "SELECT ?p (COUNT(*) AS ?n) WHERE { ?q <http://ex/product> ?p } GROUP BY ?p"
#: The prices of each product's offers.
_PRICED = "?q <http://ex/product> ?p ; <http://ex/price> ?x"

#: Sub-SELECTs with a HAVING, which the hook decides over the codes its
#: aggregate answers with (vortex-rdflib#93), by name; each a leaf of a
#: block, joined or under an aggregate.
HAVING = {
    # BSBM BI Q3's shape: a sub-SELECT whose HAVING keeps some groups, joined.
    "joined": f"""SELECT ?o ?n WHERE {{ ?o <http://ex/product> ?p .
        {{ {_OFFERS} HAVING (COUNT(*) > 1) }} }}""",
    "counted": f"SELECT (COUNT(*) AS ?c) WHERE {{ {{ {_OFFERS} HAVING (COUNT(*) > 1) }} }}",
    # p3's sum errs on "n/a", and so does its HAVING: the group goes.
    "sum-errs": f"""SELECT ?o ?t WHERE {{ ?o <http://ex/product> ?p .
        {{ SELECT ?p (SUM(?x) AS ?t) WHERE {{ {_PRICED} }} GROUP BY ?p
           HAVING (SUM(?x) > 4) }} }}""",
    "avg": f"""SELECT ?o ?a WHERE {{ ?o <http://ex/product> ?p .
        {{ SELECT ?p (AVG(?x) AS ?a) WHERE {{ {_PRICED} }} GROUP BY ?p
           HAVING (AVG(?x) >= 3) }} }}""",
    # Two conditions, one over an aggregate the sub-SELECT does not project.
    "two-conditions": f"""SELECT (COUNT(*) AS ?c) (SUM(?n) AS ?s) WHERE {{
        {{ SELECT ?p (COUNT(*) AS ?n) WHERE {{ {_PRICED} }} GROUP BY ?p
           HAVING (COUNT(*) > 1) (SUM(?x) < 10) }} }}""",
    # A group key, which rdflib reads as a SAMPLE of it.
    "group-key": f"""SELECT ?o ?n WHERE {{ ?o <http://ex/product> ?p .
        {{ {_OFFERS} HAVING (isIRI(?p) && ?p != <http://ex/p2>) }} }}""",
    "distinct": """SELECT ?f ?k WHERE { ?x <http://ex/feature> ?f .
        { SELECT ?f (COUNT(DISTINCT ?p) AS ?k) WHERE { ?p <http://ex/feature> ?f } GROUP BY ?f
          HAVING (COUNT(DISTINCT ?p) > 1) } }""",
    # A term the store holds, p3's "n/a" among them.
    "lowest": f"""SELECT ?o ?lo WHERE {{ ?o <http://ex/product> ?p .
        {{ SELECT ?p (MIN(?x) AS ?lo) WHERE {{ {_PRICED} }} GROUP BY ?p
           HAVING (isLiteral(MIN(?x)) && STR(MIN(?x)) != "2") }} }}""",
    "false": f"SELECT (COUNT(*) AS ?c) WHERE {{ {{ {_OFFERS} HAVING (false) }} }}",
    "no-group-by": """SELECT (COUNT(*) AS ?c) (SUM(?n) AS ?s) WHERE {
        { SELECT (COUNT(*) AS ?n) WHERE { ?o <http://ex/product> ?p } HAVING (COUNT(*) > 5) } }""",
    "no-group-by-fails": """SELECT (COUNT(*) AS ?c) WHERE {
        { SELECT (COUNT(*) AS ?n) WHERE { ?o <http://ex/product> ?p } HAVING (COUNT(*) > 6) } }""",
    # The alias is bound after the HAVING, which sees it unbound.
    "alias": f"SELECT (COUNT(*) AS ?c) WHERE {{ {{ {_OFFERS} HAVING (?n > 1) }} }}",
    # A head that sorts, or a DISTINCT, reads a sub-SELECT alone as a block.
    "sorted": f"""SELECT ?p ?n WHERE {{ {{ {_OFFERS} HAVING (isIRI(?p)) }} }}
        ORDER BY DESC(?n) ?p""",
    "distinct-head": f"SELECT DISTINCT ?n WHERE {{ {{ {_OFFERS} HAVING (COUNT(*) >= 1) }} }}",
    # BSBM BI Q5's greatest count, of the groups a HAVING keeps.
    "under-max": """SELECT ?f (MAX(?n) AS ?m) (COUNT(*) AS ?c) WHERE {
        { SELECT ?f ?p (COUNT(*) AS ?n) WHERE { ?p <http://ex/feature> ?f .
            ?o <http://ex/product> ?p } GROUP BY ?f ?p HAVING (COUNT(*) > 1) } } GROUP BY ?f""",
}

#: Sub-SELECTs whose query is no aggregate's solutions renamed and filtered
#: by the FILTER route: the block joins their solutions encoded again.
TERMS = {
    "computed": """SELECT (MAX(?m) AS ?x) WHERE { { SELECT ?p ((COUNT(*) * 2) AS ?m)
        WHERE { ?o <http://ex/product> ?p } GROUP BY ?p } }""",
    # The FILTER route refuses an impure expression.
    "impure-having": f"""SELECT ?o ?n WHERE {{ ?o <http://ex/product> ?p .
        {{ {_OFFERS} HAVING (RAND() < 2) }} }}""",
}

#: Aggregates over a sub-SELECT in a named graph: rdflib's ``evalGraph``
#: makes the graph active, and the sub-SELECT is kept as codes in it.
IN_GRAPHS = {
    "named-graph": """SELECT (MAX(?n) AS ?m) WHERE { GRAPH <http://ex/g2> {
        { SELECT ?s (COUNT(*) AS ?n) WHERE { ?s <http://ex/score> ?v } GROUP BY ?s } } }""",
    "having-in-graph": """SELECT (MAX(?n) AS ?m) (COUNT(*) AS ?c) WHERE { GRAPH <http://ex/g1> {
        { SELECT ?s (COUNT(*) AS ?n) WHERE { ?s <http://ex/score> ?v } GROUP BY ?s
          HAVING (SUM(?v) > 2) } } }""",
}

#: Where rdflib departs from SPARQL in ways the hook keeps, by name: rdflib
#: solves a sub-SELECT under ``GRAPH ?g`` in each named graph (Oxigraph 0.5
#: over every one), gives a GROUP BY over no rows a solution that binds
#: nothing, and the labels of blank nodes are its own.
RDFLIB = {
    "graph-variable": """SELECT ?g (MAX(?n) AS ?m) WHERE { GRAPH ?g {
        { SELECT ?s (COUNT(*) AS ?n) WHERE { ?s <http://ex/score> ?v } GROUP BY ?s } } }
        GROUP BY ?g""",
    "group-by-over-no-rows": """SELECT (COUNT(*) AS ?c) (MAX(?n) AS ?m) WHERE {
        { SELECT ?p (COUNT(*) AS ?n) WHERE { ?p <http://ex/none> ?x } GROUP BY ?p } }""",
    "blank-node-keys": f"""SELECT ?p (SAMPLE(?p) AS ?s) (COUNT(*) AS ?c) WHERE {{
        {{ {_PER_PRODUCT} }} }} GROUP BY ?p""",
}

#: _PER_PRODUCT spelled apart: its algebra is equal to _PER_PRODUCT's.
_PER_PRODUCT_AGAIN = """SELECT ?f ?p (COUNT(*) AS ?n) {
    ?p <http://ex/feature> ?f .
    ?o <http://ex/product> ?p . } GROUP BY ?f ?p"""
#: A sum per graph: 3 in <http://ex/g1>, 7 in <http://ex/g2>.
_SCORES = "SELECT (SUM(?v) AS ?t) WHERE { ?s <http://ex/score> ?v }"

#: Queries holding two equal sub-SELECTs (vortex-rdflib#104), by name, each
#: with how many sub-SELECTs it solves and how many take the solutions of an
#: equal one: BSBM BI Q5's shape, its count per product once under a MAX and
#: once beside it. They project no product: one is a blank node, whose label
#: is each engine's own.
TWICE = {
    "beside": (
        f"SELECT ?f ?n WHERE {{ {{ {_PER_PRODUCT} }} {{ {_PER_PRODUCT_AGAIN} }} }}",
        1,
        1,
    ),
    "max-and-beside": (
        f"""SELECT ?f ?n WHERE {{
        {{ SELECT ?f (MAX(?n) AS ?m) WHERE {{ {{ {_PER_PRODUCT} }} }} GROUP BY ?f }}
        {{ {_PER_PRODUCT_AGAIN} }}
        FILTER(?n = ?m) }}""",
        2,
        1,
    ),
    "in-two-graphs": (
        f"""SELECT ?t WHERE {{ {{ GRAPH <http://ex/g1> {{ {{ {_SCORES} }} }} }}
        UNION {{ GRAPH <http://ex/g2> {{ {{ {_SCORES} }} }} }} }}""",
        2,
        0,
    ),
}

#: Equal sub-SELECTs whose query makes a new value at each call (§17.4), by
#: name: each solved on its own, so the join on those values keeps no row.
FRESH = {
    name: f"""SELECT * WHERE {{
        {{ SELECT ?p ({call} AS ?x) WHERE {{ ?o <http://ex/product> ?p }} }}
        {{ SELECT ?p ({call} AS ?x) WHERE {{ ?o <http://ex/product> ?p }} }} }}"""
    for name, call in (
        ("struuid", "STRUUID()"),
        ("uuid", "UUID()"),
        ("bnode", "BNODE()"),
        ("rand", "RAND()"),
    )
}

#: Sub-SELECTs alike but for an operator's name, which rdflib's algebra
#: leaves out of its comparison (a ``CompValue`` compares as a dict): each
#: solved on its own. The least price of each product joined with its
#: greatest keeps p2's and p3's alone; streamed in a UNION, the first is
#: kept before the second is evaluated. Each projects a variable bound on
#: every row: rdflib drops a solution that binds nothing.
UNLIKE = {
    "min-and-max": """SELECT ?v WHERE {
        { SELECT ?p (MIN(?x) AS ?v) WHERE { ?o <http://ex/product> ?p ; <http://ex/price> ?x }
          GROUP BY ?p }
        { SELECT ?p (MAX(?x) AS ?v) WHERE { ?o <http://ex/product> ?p ; <http://ex/price> ?x }
          GROUP BY ?p } }""",
    "ucase-and-lcase": """SELECT ?o ?u WHERE {
        { SELECT ?o (UCASE(?x) AS ?u) WHERE { ?o <http://ex/price> ?x } }
        UNION { SELECT ?o (LCASE(?x) AS ?u) WHERE { ?o <http://ex/price> ?x } } }""",
}

#: Sub-SELECTs alike but for a language tag's case, which rdflib's literals
#: leave out of their comparison, though LANG keeps it as written.
LANGUAGE_CASE = """SELECT ?l WHERE {
    { SELECT (LANG("a"@EN) AS ?l) WHERE { } }
    UNION { SELECT (LANG("a"@en) AS ?l) WHERE { } } }"""

ORACLE = {
    **OVER,
    **BESIDE,
    **HAVING,
    **TERMS,
    **IN_GRAPHS,
    **{name: sparql for name, (sparql, _, _) in TWICE.items()},
    **FRESH,
    **UNLIKE,
}


@pytest.fixture(scope="module")
def quads_file(tmp_path_factory):
    directory = tmp_path_factory.mktemp("subselect-codes")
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


def _handed_back(trace: list[dict]) -> list[str]:
    """The nodes handed back to rdflib, in order."""
    return [event["algebra_node"] for event in _events(trace, "eval_part_fallback")]


def _leaves(trace: list[dict]) -> list[dict]:
    """The sub-SELECTs solved as leaves of a block."""
    solved = _events(trace, "block_operator_complete")
    return [event for event in solved if event["operator"] == "SubSelect"]


def _tables(monkeypatch) -> list[tuple]:
    """The variables of each table made of a sub-SELECT's solutions encoded
    again, in order."""
    tables = []
    solve_values = blocks._solve_values

    def spy(ctx, store, node, frame):
        tables.append(node.vars)
        return solve_values(ctx, store, node, frame)

    monkeypatch.setattr(blocks, "_solve_values", spy)
    return tables


@pytest.mark.parametrize("in_memory", [False, True], ids=["file", "mem"])
@pytest.mark.parametrize("sparql", ORACLE.values(), ids=ORACLE.keys())
def test_answers_as_sparql_does(quads_file, in_memory, sparql):
    assert _rows(_dataset(quads_file, in_memory), sparql) == oracle.query_rows(DATA, sparql)


@pytest.mark.parametrize("sparql", RDFLIB.values(), ids=RDFLIB.keys())
def test_answers_as_rdflib_does(quads_file, sparql):
    with_pushdown, without_pushdown = both_ways(_dataset(quads_file), sparql)
    assert with_pushdown == without_pushdown


@pytest.mark.parametrize("sparql", OVER.values(), ids=OVER.keys())
def test_the_aggregate_folds_the_sub_select_s_codes(quads_file, monkeypatch, capsys, sparql):
    """No aggregate is handed back to rdflib: each sub-SELECT is a leaf of
    the block under the aggregate over it, its solutions the codes its own
    aggregate answers with, and no table is made of them encoded again."""
    dataset = _dataset(quads_file)
    tables = _tables(monkeypatch)
    _traced(monkeypatch, capsys)
    _rows(dataset, sparql)
    trace = captured_trace(capsys)
    subselects = sparql.count("SELECT") - 1
    assert "AggregateJoin" not in _handed_back(trace)
    assert len(_leaves(trace)) == len(_events(trace, "subselect_solved")) == subselects
    assert tables == []


@pytest.mark.parametrize("sparql", BESIDE.values(), ids=BESIDE.keys())
def test_a_block_joins_a_sub_select_s_codes(quads_file, monkeypatch, capsys, sparql):
    dataset = _dataset(quads_file)
    tables = _tables(monkeypatch)
    _traced(monkeypatch, capsys)
    _rows(dataset, sparql)
    trace = captured_trace(capsys)
    assert len(_leaves(trace)) == len(_events(trace, "subselect_solved")) == 1
    assert _events(trace, "join_over_solutions") == []
    assert tables == []


def _filters(monkeypatch) -> list[str]:
    """The FILTERs rdflib's ``evalFilter`` evaluates, by their expression's
    name, in order."""
    evaluated = []
    eval_filter = evaluate.evalFilter

    def spy(ctx, part):
        evaluated.append(part.expr.name)
        return eval_filter(ctx, part)

    monkeypatch.setattr(evaluate, "evalFilter", spy)
    return evaluated


@pytest.mark.parametrize("sparql", HAVING.values(), ids=HAVING.keys())
def test_a_having_is_decided_over_the_codes(quads_file, monkeypatch, capsys, sparql):
    """The sub-SELECT is a leaf of the block, its solutions the codes its
    aggregate answers with, the HAVING decided over them and not over
    rdflib's solutions, and no table is made of them encoded again."""
    dataset = _dataset(quads_file)
    tables = _tables(monkeypatch)
    _traced(monkeypatch, capsys)
    _rows(dataset, sparql)
    trace = captured_trace(capsys)
    assert _events(trace, "filter_over_rdflib_rows") == []
    assert len(_leaves(trace)) == len(_events(trace, "subselect_solved")) == 1
    assert _events(trace, "join_over_solutions") == []
    assert tables == []


def test_a_having_in_a_named_graph_is_decided_over_the_codes(quads_file, monkeypatch, capsys):
    """Under ``GRAPH``, where rdflib's aggregate reads the sub-SELECT's
    codes decoded, its HAVING is decided over them too."""
    dataset = _dataset(quads_file)
    _traced(monkeypatch, capsys)
    _rows(dataset, IN_GRAPHS["having-in-graph"])
    trace = captured_trace(capsys)
    assert _events(trace, "filter_over_rdflib_rows") == []
    assert len(_events(trace, "subselect_solved")) == 1


def test_a_having_left_to_rdflib_stays_rdflib_s(quads_file, monkeypatch):
    """With FILTER left to rdflib (``VORTEX_RDF_PUSHDOWN_OPS``), rdflib
    evaluates the HAVING, once, and the block joins the sub-SELECT's
    solutions as rdflib's terms."""
    tables = _tables(monkeypatch)
    filtered = _filters(monkeypatch)
    monkeypatch.setattr(SETTINGS, "enabled_ops", SETTINGS.enabled_ops - {"Filter"})
    sparql = HAVING["joined"]
    assert _rows(_dataset(quads_file), sparql) == oracle.query_rows(DATA, sparql)
    assert filtered == ["RelationalExpression"]
    assert len(tables) == 1


@pytest.mark.parametrize(("sparql", "solved", "shared"), TWICE.values(), ids=TWICE.keys())
def test_an_equal_sub_select_takes_the_solutions_of_the_first(
    quads_file, monkeypatch, capsys, sparql, solved, shared
):
    """A sub-SELECT is solved on its own, so one whose algebra is equal to a
    sub-SELECT's solved before in the query and graph takes that one's
    solutions instead of being solved again (vortex-rdflib#104); one in
    another graph is solved there."""
    dataset = _dataset(quads_file)
    _traced(monkeypatch, capsys)
    _rows(dataset, sparql)
    trace = captured_trace(capsys)
    assert len(_events(trace, "subselect_solved")) == solved
    assert len(_events(trace, "subselect_shared")) == shared


@pytest.mark.parametrize("sparql", FRESH.values(), ids=FRESH.keys())
def test_a_sub_select_making_new_values_is_solved_again(quads_file, monkeypatch, capsys, sparql):
    """RAND, BNODE, UUID and STRUUID make a new value at each call, so an
    equal sub-SELECT that calls one is solved again, its values its own."""
    dataset = _dataset(quads_file)
    _traced(monkeypatch, capsys)
    assert _rows(dataset, sparql) == []
    assert _events(captured_trace(capsys), "subselect_shared") == []


@pytest.mark.parametrize("sparql", UNLIKE.values(), ids=UNLIKE.keys())
def test_sub_selects_alike_but_for_an_operator_are_each_solved(
    quads_file, monkeypatch, capsys, sparql
):
    dataset = _dataset(quads_file)
    _traced(monkeypatch, capsys)
    _rows(dataset, sparql)
    assert _events(captured_trace(capsys), "subselect_shared") == []


def test_sub_selects_alike_but_for_a_language_tag_s_case_are_each_solved(quads_file):
    with_pushdown, without_pushdown = both_ways(_dataset(quads_file), LANGUAGE_CASE)
    assert with_pushdown == without_pushdown
    assert sorted(str(row[0]) for row in without_pushdown) == ["EN", "en"]


def test_a_sub_select_calling_an_application_s_function_is_solved_again(
    quads_file, monkeypatch, capsys
):
    """A function an application registers may make a new value at each
    call, as this counter does, so an equal sub-SELECT that calls one is
    solved again: the join on the counts keeps no row."""
    counter = iter(range(1, 1000))
    iri = URIRef("http://ex/next")
    register_custom_function(iri, lambda expr, ctx: Literal(next(counter)), raw=True)
    try:
        dataset = _dataset(quads_file)
        _traced(monkeypatch, capsys)
        sparql = f"""SELECT * WHERE {{
            {{ SELECT ?p (<{iri}>() AS ?x) WHERE {{ ?o <http://ex/product> ?p }} }}
            {{ SELECT ?p (<{iri}>() AS ?x) WHERE {{ ?o <http://ex/product> ?p }} }} }}"""
        assert _rows(dataset, sparql) == []
        assert _events(captured_trace(capsys), "subselect_shared") == []
    finally:
        unregister_custom_function(iri)


def test_a_query_run_inside_another_solves_its_own_sub_selects(quads_file, tmp_path):
    """A query an application's function runs while another is evaluated
    has a scope of its own, and takes none of the solutions of that one's
    sub-SELECTs: an alike sub-SELECT is solved again, over the inner query's
    own store."""
    source = tmp_path / "other.nq"
    source.write_text("<http://ex/o9> <http://ex/product> <http://ex/p9> .\n", encoding="utf-8")
    serialize_rdf(str(source), str(tmp_path / "other.vortex"), layout="dictionary")
    other = _dataset(str(tmp_path / "other.vortex"))
    counted = "SELECT (COUNT(*) AS ?n) WHERE { ?o <http://ex/product> ?p }"
    iri = URIRef("http://ex/inner")

    def inner(expr, ctx):
        return next(iter(other.query(f"SELECT ?n WHERE {{ {{ {counted} }} }}")))[0]

    register_custom_function(iri, inner, raw=True)
    try:
        rows = _rows(
            _dataset(quads_file), f"SELECT ?n ?m WHERE {{ {{ {counted} }} BIND(<{iri}>() AS ?m) }}"
        )
    finally:
        unregister_custom_function(iri)
    assert rows == [(f'"6"^^{_INT}', f'"1"^^{_INT}')]


@pytest.mark.parametrize("sparql", TERMS.values(), ids=TERMS.keys())
def test_a_sub_select_of_another_query_is_joined_as_its_terms(quads_file, monkeypatch, sparql):
    """A computed number over the aggregate is a step of the hook's renames
    over its solutions, and a HAVING the FILTER route refuses is rdflib's:
    the block joins the solutions as rdflib's terms, encoded again."""
    tables = _tables(monkeypatch)
    assert _rows(_dataset(quads_file), sparql) == oracle.query_rows(DATA, sparql)
    assert len(tables) == 1


#: Two sub-SELECTs, the first in a UNION outside an aggregate, which is no
#: block, so rdflib's join over solutions reads each; the second leaves the
#: join key unbound in every row. (Oxigraph labels blank nodes its own way.)
UNION_BESIDE = """SELECT ?p ?n ?t WHERE {
    { { SELECT ?p (COUNT(*) AS ?n) WHERE { ?o <http://ex/product> ?p } GROUP BY ?p }
      UNION { ?p <http://ex/none> ?n } }
    { SELECT ?p (COUNT(?x) AS ?t) WHERE { ?o <http://ex/price> ?x } GROUP BY ?p }
    FILTER(?n > 0 && isIRI(?p)) }"""


def test_rdflib_reads_the_codes_kept(quads_file, monkeypatch, capsys):
    """Each sub-SELECT is solved once, into codes, and rdflib's join reads
    them decoded: the right side's first."""
    dataset = _dataset(quads_file)
    _traced(monkeypatch, capsys)
    assert _rows(dataset, UNION_BESIDE) == oracle.query_rows(DATA, UNION_BESIDE)
    trace = captured_trace(capsys)
    assert [event["rows"] for event in _events(trace, "subselect_solved")] == [1, 4]
    assert _events(trace, "join_over_solutions") != []


def test_init_bindings_reach_the_codes(quads_file):
    """The query's initBindings bind in the sub-SELECT's own context: its
    aggregate counts o1's offer alone."""
    sparql = f"SELECT ?o ?n WHERE {{ ?o <http://ex/product> ?p . {{ {_PER_PRODUCT} }} }}"
    o1 = URIRef("http://ex/o1")
    rows = _rows(_dataset(quads_file), sparql, initBindings={Variable("o"): o1})
    assert rows == [("<http://ex/o1>", f'"1"^^{_INT}'), ("<http://ex/o1>", f'"1"^^{_INT}')]


def test_init_bindings_reach_the_having(quads_file, monkeypatch, capsys):
    """The HAVING decides the counts the initBindings leave, over the codes:
    o1's offer alone, whose count of one the first keeps and the second
    does not."""
    o1 = URIRef("http://ex/o1")
    dataset = _dataset(quads_file)
    _traced(monkeypatch, capsys)
    found = []
    for having in ("COUNT(*) >= 1", "COUNT(*) > 1"):
        sparql = f"""SELECT ?o ?n WHERE {{ ?o <http://ex/product> ?p .
            {{ SELECT ?p (COUNT(*) AS ?n) WHERE {{ ?o <http://ex/product> ?p }} GROUP BY ?p
               HAVING ({having}) }} }}"""
        found.append(_rows(dataset, sparql, initBindings={Variable("o"): o1}))
    assert found == [[("<http://ex/o1>", f'"1"^^{_INT}')], []]
    assert _events(captured_trace(capsys), "filter_over_rdflib_rows") == []


# rdflib binds each variable a grouped query projects by an Extend of its
# own: the sub-SELECT's ?f, ?p and ?n.
@pytest.mark.parametrize(("ablated", "nodes"), [("AggregateJoin", 1), ("Extend", 3)])
def test_an_operator_left_to_rdflib_stays_rdflib_s_in_a_sub_select(
    quads_file, monkeypatch, ablated, nodes
):
    """An operator the switches leave to rdflib (``VORTEX_RDF_PUSHDOWN_OPS``)
    stays rdflib's in a sub-SELECT of an aggregate: rdflib evaluates each of
    the sub-SELECT's nodes of it once, and nothing answers them as codes."""
    evaluated = []
    rdflib_eval = getattr(evaluate, f"eval{ablated}")

    def spy(ctx, part):
        evaluated.append(part.name)
        return rdflib_eval(ctx, part)

    monkeypatch.setattr(evaluate, f"eval{ablated}", spy)
    monkeypatch.setattr(SETTINGS, "enabled_ops", SETTINGS.enabled_ops - {ablated})
    sparql = BESIDE["join-counts"]
    assert _rows(_dataset(quads_file), sparql) == oracle.query_rows(DATA, sparql)
    assert evaluated == [ablated] * nodes


#: Group keys and folded terms whose codes a decode and an encode may move:
#: literals rdflib normalizes ("01" reads as "1", the boolean "1" as
#: "true"), a blank node, and the terms of a VALUES table the store lacks.
MOVED_DATA = f"""
<http://ex/o1> <http://ex/grade> "01"^^{_INT} .
<http://ex/o2> <http://ex/grade> "1"^^{_INT} .
<http://ex/o3> <http://ex/grade> "+2"^^{_INT} .
<http://ex/o4> <http://ex/grade> "1"^^<{_XSD}boolean> .
<http://ex/o5> <http://ex/grade> "true"^^<{_XSD}boolean> .
<http://ex/o6> <http://ex/grade> "1E0"^^<{_XSD}double> .
<http://ex/o7> <http://ex/grade> _:g .
<http://ex/o8> <http://ex/grade> <http://ex/top> .
<http://ex/o1> <http://ex/shelf> <http://ex/s1> .
<http://ex/o2> <http://ex/shelf> <http://ex/s1> .
<http://ex/o3> <http://ex/shelf> <http://ex/s2> .
<http://ex/o4> <http://ex/shelf> <http://ex/s2> .
<http://ex/o5> <http://ex/shelf> <http://ex/s3> .
<http://ex/o6> <http://ex/shelf> <http://ex/s3> .
<http://ex/o7> <http://ex/shelf> <http://ex/s4> .
<http://ex/o8> <http://ex/shelf> <http://ex/s4> .
"""

_GRADES = "SELECT ?g (COUNT(*) AS ?n) WHERE { ?x <http://ex/grade> ?g } GROUP BY ?g"
_LOWEST = """SELECT ?s (MIN(?g) AS ?lo) (SAMPLE(?g) AS ?any) WHERE {
    ?x <http://ex/shelf> ?s ; <http://ex/grade> ?g } GROUP BY ?s"""

#: Queries over the moved codes, by name.
MOVED = {
    "keys-joined": f"SELECT ?o ?g ?n WHERE {{ ?o <http://ex/grade> ?g . {{ {_GRADES} }} }}",
    "keys-grouped": f"""SELECT ?n (COUNT(*) AS ?c) (SAMPLE(?g) AS ?k) WHERE {{ {{ {_GRADES} }} }}
        GROUP BY ?n""",
    "folds-joined": f"""SELECT ?o ?s ?lo ?any WHERE {{ ?o <http://ex/grade> ?lo .
        {{ {_LOWEST} }} }}""",
    "folds-grouped": f"""SELECT ?lo (COUNT(*) AS ?c) WHERE {{ {{ {_LOWEST} }} }} GROUP BY ?lo""",
    "foreign-keys": """SELECT ?k ?n ?o WHERE { ?o <http://ex/grade> ?k .
        { SELECT ?k (COUNT(*) AS ?n) WHERE { VALUES ?k { "zz" "01" "1" <http://ex/top> }
          ?x <http://ex/shelf> <http://ex/s1> } GROUP BY ?k } }""",
}


@pytest.fixture(scope="module")
def moved_file(tmp_path_factory):
    directory = tmp_path_factory.mktemp("subselect-moved-codes")
    source = directory / "data.nq"
    source.write_text(MOVED_DATA, encoding="utf-8")
    path = directory / "data.vortex"
    serialize_rdf(str(source), str(path), layout="dictionary")
    return str(path)


@pytest.mark.parametrize("in_memory", [False, True], ids=["file", "mem"])
@pytest.mark.parametrize("sparql", MOVED.values(), ids=MOVED.keys())
def test_codes_answer_as_the_terms_encoded_again(moved_file, monkeypatch, in_memory, sparql):
    """Each code the block joins is the one the sub-SELECT's solution, as
    rdflib's term, encoded again would give it: the answers are those of
    the solutions read as rdflib's terms."""
    dataset = _dataset(moved_file, in_memory)
    coded = _rows(dataset, sparql)
    monkeypatch.setattr(subselect, "_coded", lambda ctx, store, inner: None)
    assert _rows(dataset, sparql) == coded


def test_twins_are_listed_for_the_blank_node_map_of_one_evaluation():
    """The sub-SELECTs that one evaluation solved are taken only by that
    evaluation's own. Their list is keyed by the id of the evaluation's
    blank-node map and keeps the map, so another evaluation that gets the
    id once the first map is freed (simulated here with the same key) starts
    a list of its own."""
    query = algebra.translateQuery(
        parseQuery("SELECT ?n WHERE { { SELECT (COUNT(*) AS ?n) WHERE { ?s ?p ?o } } }")
    )
    parts: list = []
    algebra.traverse(
        query.algebra,
        visitPre=lambda node: (
            parts.append(node) if getattr(node, "name", None) == "ToMultiSet" else None
        ),
    )
    [part] = parts
    first, second, third = (subselect._Solved(part, part.p) for _ in range(3))
    twins: dict = {}
    key, mine, another = (12345, "<urn:graph>"), {}, {}
    assert not first.share(twins, key, mine)
    first.rows = []
    assert not second.share(twins, key, another)
    second.rows = []
    assert third.share(twins, key, another)
