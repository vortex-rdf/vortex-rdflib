"""The pushdown's FILTERs: conjuncts pushed into a pattern scan, the fast
route, a term decoded once, the query's initBindings, and the IRI keep
paths against rdflib's answers."""

import pytest
from rdflib import Graph, Literal, URIRef
from tests.support import (
    XSD,
    both_ways,
    counting_term_dict,
    row_key,
    run,
    store_file,
    three_predicate_graph,
    trace_events,
)

import vortex_rdflib.pushdown as pd
from vortex_rdflib import (
    VortexRdflibStore,
    filters,
    register_sparql_pushdown,
    unregister_sparql_pushdown,
)
from vortex_rdflib.settings import SETTINGS


def test_filter_decodes_a_generic_only_conjunct_once(tmp_path):
    """A FILTER conjunct with no fast route is answered by rdflib's evaluator
    over the store's decoded terms, so the batch decode that readies the fast
    route's parsed terms must skip it: each of the 20 `?a` and 20 `?b` codes
    of this 400-row cross product is decoded once."""
    graph = three_predicate_graph(tmp_path, "t", lambda i: i + 1000, n=20)
    register_sparql_pushdown()
    counting = counting_term_dict(graph)
    rows = run(
        graph,
        """SELECT ?a WHERE {
            ?s <http://ex.org/p> ?a .
            ?t <http://ex.org/q> ?b
            FILTER(CONCAT(STR(?a), STR(?b)) = "x") }""",
    )
    assert rows == []
    assert counting.decoded == 40


def test_filter_reuses_the_terms_its_early_pass_decoded(tmp_path):
    """Terms a mid-join FILTER attempt decoded before deferring are not
    decoded again by the FILTER above. Pruning stops once 20 of the 1,000
    `p`/`q` rows pass; the FILTER then reads all 2,000 joined rows, so each
    of the 1,000 `?a` and 1,000 `?b` codes is decoded once, plus the 1,000
    subjects the answer names."""
    graph = three_predicate_graph(tmp_path, "s", lambda i: i + 1000, n=1000)
    register_sparql_pushdown()
    counting = counting_term_dict(graph)
    rows = run(
        graph,
        """SELECT ?s WHERE {
            ?s <http://ex.org/p> ?a .
            ?s <http://ex.org/q> ?b .
            ?s <http://ex.org/r> ?c
            FILTER(?a < ?b) }""",
    )
    assert len(rows) == 2000
    assert counting.decoded == 3000


def test_an_operand_of_one_variable_is_computed_once_per_code(tmp_path, monkeypatch):
    """A conjunct over two variables computes its operand of one variable,
    ``xsd:integer(STR(?a))``, once per code of ``?a``, however many rows
    carry the code: the 400 rows of this cross product cast 20 terms, the
    mid-join pass and the FILTER above it reading the same values. The
    answer is rdflib's."""
    graph = three_predicate_graph(tmp_path, "t", lambda i: i + 5, n=20)
    sparql = """PREFIX xsd: <http://www.w3.org/2001/XMLSchema#>
        SELECT ?a ?b WHERE {
            ?s <http://ex.org/p> ?a .
            ?t <http://ex.org/q> ?b
            FILTER(xsd:integer(STR(?a)) < ?b) }"""
    casts: list = []
    original = filters.values._cast_lexical
    monkeypatch.setattr(
        filters.values,
        "_cast_lexical",
        lambda target, text: casts.append(text) or original(target, text),
    )
    register_sparql_pushdown()
    rows = run(graph, sparql)
    assert len(casts) == 20
    monkeypatch.setattr(filters.values, "_cast_lexical", original)
    unregister_sparql_pushdown()
    try:
        assert rows == run(graph, sparql)
    finally:
        register_sparql_pushdown()


def test_a_comparison_over_joined_rows_is_decided_by_value(tmp_path, monkeypatch):
    """BSBM BI Q8's FILTER shape, a cast of one variable against an average,
    over the rows a pattern joined with a grouped sub-SELECT gives: each of
    the 400 rows is decided by one comparison of two decimals, none by the
    conjunct's predicate. The answer is rdflib's."""
    graph = three_predicate_graph(tmp_path, "t", lambda i: i + 5, n=20)
    sparql = """PREFIX xsd: <http://www.w3.org/2001/XMLSchema#>
        SELECT ?s ?t WHERE {
            ?s <http://ex.org/p> ?a .
            { SELECT ?t (AVG(?b) AS ?avg) WHERE { ?t <http://ex.org/q> ?b } GROUP BY ?t }
            FILTER(xsd:decimal(STR(?a)) < ?avg) }"""
    decided: list = []
    original = filters.Conjunct.decide
    monkeypatch.setattr(
        filters.Conjunct,
        "decide",
        lambda self, views, key, decode=None: (
            decided.append(key) or original(self, views, key, decode)
        ),
    )
    register_sparql_pushdown()
    rows = run(graph, sparql)
    assert decided == []
    assert len(rows) == 20 * 20 - sum(range(1, 16))
    monkeypatch.setattr(filters.Conjunct, "decide", original)
    unregister_sparql_pushdown()
    try:
        assert rows == run(graph, sparql)
    finally:
        register_sparql_pushdown()


#: The average price of each product's offers, cast as BSBM BI Q8 casts it.
_AVERAGE_PRICE = """{ SELECT ?product (AVG(xsd:float(xsd:string(?price))) AS ?avg)
    WHERE { ?offer <http://ex.org/product> ?product ; <http://ex.org/price> ?price }
    GROUP BY ?product }"""

#: FILTERs of a cast of a price's string, vortex-rdflib#94: over the rows a
#: pattern streams, and over those a join with a grouped sub-SELECT holds
#: in full, as one comparison or within another conjunct, each a cast the
#: average did not compute.
CAST_FILTERS = {
    "streamed": """SELECT ?offer WHERE { ?offer <http://ex.org/price> ?price ;
        <http://ex.org/limit> ?limit FILTER(xsd:float(xsd:string(?price)) < ?limit) }""",
    "compared": f"""SELECT ?offer WHERE {{ ?offer <http://ex.org/product> ?product ;
        <http://ex.org/price> ?price {_AVERAGE_PRICE} FILTER(xsd:double(STR(?price)) < ?avg) }}""",
    "within": f"""SELECT ?offer WHERE {{ ?offer <http://ex.org/product> ?product ;
        <http://ex.org/price> ?price {_AVERAGE_PRICE}
        FILTER(xsd:double(STR(?price)) < ?avg || ?avg = 0) }}""",
}


@pytest.mark.parametrize("sparql", CAST_FILTERS.values(), ids=CAST_FILTERS.keys())
def test_a_filter_reads_a_cast_of_a_string_from_the_spellings(tmp_path, monkeypatch, sparql):
    """A FILTER operand that casts a price's string reads each price's value
    from its spelling, without a term view, as the average beside it does:
    no price is parsed. Each answers as where every value is read from its
    view."""
    lines = []
    for i in range(40):
        offer = f"<http://ex.org/o{i}>"
        lines.append(f"{offer} <http://ex.org/product> <http://ex.org/p{i % 4}> .\n")
        lines.append(f'{offer} <http://ex.org/price> "{i}.5"^^<http://ex.org/USD> .\n')
        lines.append(f'{offer} <http://ex.org/limit> "{(i * 7) % 40}"^^<{XSD}integer> .\n')
    graph = Graph(store=VortexRdflibStore(store_file(tmp_path, lines)))
    sparql = f"PREFIX xsd: <{XSD}> {sparql}"
    spelled: list = []
    read = filters.parse_spelling
    monkeypatch.setattr(filters, "parse_spelling", lambda s: spelled.append(s) or read(s))
    register_sparql_pushdown()
    rows = run(graph, sparql)
    assert rows
    assert [s for s in spelled if s.endswith("<http://ex.org/USD>")] == []
    monkeypatch.setattr(filters.compiler, "spelled_value", lambda node, var: None)
    assert sorted(map(row_key, rows)) == sorted(map(row_key, run(graph, sparql)))


def test_filter_is_pushed_into_the_pattern_scan(graph, monkeypatch):
    """A single-variable conjunct restricts the pattern before any row is
    built, on the fast route: rdflib's evaluator is never consulted."""
    restrictions = []
    original = pd.matching._restrict_pattern
    monkeypatch.setattr(
        pd.matching, "_restrict_pattern", lambda *a: restrictions.append(1) or original(*a)
    )
    generic_calls = []
    original_generic = filters.Conjunct.generic
    monkeypatch.setattr(
        filters.Conjunct,
        "generic",
        lambda self, b: generic_calls.append(1) or original_generic(self, b),
    )
    register_sparql_pushdown()
    rows = run(graph, "SELECT ?x ?v WHERE { ?x <http://ex.org/score> ?v FILTER(?v > 1) }")
    assert {row[0] for row in rows} == {URIRef("http://ex.org/erin"), URIRef("http://ex.org/frank")}
    assert restrictions and not generic_calls


def test_str_of_a_number_is_answered_by_the_fast_route(graph, monkeypatch):
    """``str(?a)`` of a numeric literal is its lexical form as written: the
    fast route answers every value itself, so dave's "042" is no "42", and no
    value goes to rdflib's evaluator."""
    generic_calls = []
    original_generic = filters.Conjunct.generic
    monkeypatch.setattr(
        filters.Conjunct,
        "generic",
        lambda self, b: generic_calls.append(b) or original_generic(self, b),
    )
    register_sparql_pushdown()
    rows = run(graph, 'SELECT ?x WHERE { ?x <http://ex.org/age> ?a FILTER(str(?a) = "42") }')
    assert {row[0] for row in rows} == {URIRef("http://ex.org/bob")}
    assert generic_calls == []


def test_a_filter_over_a_block_rdflib_solves_answers_as_the_pushdown(graph, monkeypatch, capsys):
    """A join over the pair budget sends its block back to rdflib, which
    solves the pattern; the FILTER above it is still the pushdown's, over
    rdflib's terms, so the answer does not depend on how large the join got:
    erin's ill-typed age orders against nothing (§17.3)."""
    sparql = (
        "SELECT ?a ?b WHERE { ?x <http://ex.org/age> ?a . ?y <http://ex.org/age> ?b "
        "FILTER(?a < ?b) }"
    )
    register_sparql_pushdown()
    expected = run(graph, sparql)
    monkeypatch.setattr(SETTINGS, "pair_budget", 0)
    monkeypatch.setenv("VORTEX_RDF_TRACE_QUERY", "1")
    capsys.readouterr()
    assert run(graph, sparql) == expected
    events = [e["event"] for e in trace_events(capsys.readouterr().err)]
    assert "bgp_over_budget" in events and "filter_over_rdflib_rows" in events
    integer = URIRef("http://www.w3.org/2001/XMLSchema#integer")
    assert not any(Literal("abc", datatype=integer) in row for row in expected)


def test_init_bindings_are_visible_to_filters(graph):
    sparql = "SELECT ?a WHERE { ?x <http://ex.org/age> ?a FILTER(?x = ?who && ?a > 0) }"
    init = {"who": URIRef("http://ex.org/bob")}
    register_sparql_pushdown()
    with_pushdown = sorted((tuple(r) for r in graph.query(sparql, initBindings=init)), key=row_key)
    try:
        unregister_sparql_pushdown()
        without_pushdown = sorted(
            (tuple(r) for r in graph.query(sparql, initBindings=init)), key=row_key
        )
    finally:
        register_sparql_pushdown()
    assert with_pushdown == without_pushdown == [(Literal(42),)]


#: Per path of an IRI keep, a query whose answer changes if the path breaks:
#: ``(query, IRIs bound through initBindings, rows rdflib answers)``.
IRI_KEEP_PATHS = {
    "column-tested-on-probed-rows": (
        """SELECT * WHERE {
            <http://ex.org/alice> <http://ex.org/knows> ?v . ?v <http://ex.org/knows> ?w
            FILTER(?w IN (<http://ex.org/bob>, <http://ex.org/carol>)) }""",
        None,
        1,
    ),
    "columns-matched-apart": (
        """SELECT * WHERE { ?a ?p ?x . ?b ?q ?y
            FILTER(?x IN (<http://ex.org/bob>)) FILTER(?y IN (<http://ex.org/carol>)) }""",
        None,
        8,
    ),
    "columns-intersect": (
        """SELECT ?s ?o WHERE { ?s ?p ?o
            FILTER(?o IN (<http://ex.org/bob>, <http://ex.org/carol>)
                && ?o IN (<http://ex.org/carol>, <http://ex.org/dave>)) }""",
        None,
        4,
    ),
    "columns-intersect-to-nothing": (
        """SELECT ?s ?o WHERE { ?s ?p ?o
            FILTER(?o IN (<http://ex.org/bob>) && ?o IN (<http://ex.org/carol>)) }""",
        None,
        0,
    ),
    "iri-that-is-no-iriref": (
        "SELECT ?s ?o WHERE { ?s ?p ?o FILTER(?o = ?y) }",
        {"y": "http://ex.org/bob>"},
        0,
    ),
}


@pytest.mark.parametrize("fanout", [100, 0])
@pytest.mark.parametrize(
    ("sparql", "init", "expected"), list(IRI_KEEP_PATHS.values()), ids=list(IRI_KEEP_PATHS)
)
def test_iri_keep_paths_agree_with_rdflib(file_graph, monkeypatch, fanout, sparql, init, expected):
    """The paths an IRI keep takes, each with a query whose answer changes if
    the path breaks, hash-joined (``SETTINGS.probe_fanout`` 100) and probed (0):

    - a probed pattern's free variable tests the keep's codes on the rows each
      probe returns (``keep_member``);
    - two patterns narrowed by different code sets at one position are two
      matches, not one (``_pattern_key``);
    - code sets on one variable intersect (``intersect_keeps``);
    - an IRI that is no N-Triples IRIREF makes no keep (``_SPELLABLE_IRI``):
      a bound variable's here, which ``encode_many`` would read as another
      IRI."""
    monkeypatch.setattr(SETTINGS, "probe_fanout", fanout)
    bindings = None if init is None else {name: URIRef(iri) for name, iri in init.items()}

    def answer(graph, sparql):
        rows = graph.query(sparql, initBindings=bindings)
        return sorted((tuple(row) for row in rows), key=row_key)

    with_pushdown, without_pushdown = both_ways(file_graph, sparql, answer)
    assert with_pushdown == without_pushdown
    assert len(without_pushdown) == expected
