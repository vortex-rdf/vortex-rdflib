"""FILTER (NOT) EXISTS over the rows the pushdown hands back to rdflib — a
sub-SELECT's, a join's the block solver declines — decided a batch of rows at
a time (vortex-rdflib#50): the body solved for the batch's distinct values of
the variables it shares with them, as an EXISTS in a block is, rather than
rdflib's EXISTS once per row. Rows whose bindings a batch cannot carry, an
unbound value rdflib keeps as ``None`` among them, keep the per-row route,
and every answer is rdflib's."""

import pytest
from rdflib import Dataset, Graph, URIRef
from rdflib.plugins.sparql.sparql import FrozenBindings
from tests.support import both_ways, row_key, run, run_ordered, store_file, trace_events
from vortex_rdf import serialize_rdf

from vortex_rdflib import VortexRdflibStore, filters, register_sparql_pushdown
from vortex_rdflib.pushdown import blocks
from vortex_rdflib.settings import ALL_OPS, SETTINGS

EX = "http://ex/"
_TYPE = "<http://www.w3.org/1999/02/22-rdf-syntax-ns#type>"
_INT = "<http://www.w3.org/2001/XMLSchema#integer>"
PREFIX = f"PREFIX : <{EX}> "
#: The products the sub-SELECTs below select: more than one batch.
PRODUCTS = 300

_SUB_SELECT = "{ SELECT ?product WHERE { ?product a :Product } }"


def _lines() -> list[str]:
    """``PRODUCTS`` products; a feature on every second one (five features), a
    review of every third, a rating of every ninth's review; 60 offers of the
    first 40 products from four vendors, one of them in Japan; and terms a
    batch must look up as rdflib's patterns would: a typed literal the store
    holds in a non-canonical spelling, language tags, and a blank node."""
    lines = []
    for i in range(PRODUCTS):
        lines.append(f"<{EX}p{i}> {_TYPE} <{EX}Product> .\n")
        if i % 2 == 0:
            lines.append(f"<{EX}p{i}> <{EX}feature> <{EX}f{i % 5}> .\n")
        if i % 3 == 0:
            lines.append(f"<{EX}r{i}> <{EX}reviewFor> <{EX}p{i}> .\n")
        if i % 9 == 0:
            lines.append(f'<{EX}r{i}> <{EX}rating> "{i % 10}"^^{_INT} .\n')
    for k in range(60):
        lines.append(f"<{EX}o{k}> <{EX}product> <{EX}p{k % 40}> .\n")
        lines.append(f"<{EX}o{k}> <{EX}vendor> <{EX}v{k % 4}> .\n")
    for v in range(4):
        lines.append(f"<{EX}v{v}> <{EX}country> <{EX}{'JP' if v == 0 else 'DE'}> .\n")
    lines += [
        f'<{EX}a> <{EX}val> "042"^^{_INT} .\n',
        f'<{EX}b> <{EX}ref> "042"^^{_INT} .\n',
        f'<{EX}a> <{EX}val> "x"@en .\n',
        f'<{EX}b> <{EX}ref> "x"@en .\n',
        f'<{EX}a> <{EX}val> "y"@fr .\n',
        f"<{EX}a> <{EX}val> _:n1 .\n",
        f"<{EX}b> <{EX}ref> _:n1 .\n",
        f"<{EX}a> <{EX}val> _:n2 .\n",
    ]
    return lines


@pytest.fixture(scope="module")
def data_file(tmp_path_factory) -> str:
    return store_file(tmp_path_factory.mktemp("solution-exists"), _lines())


@pytest.fixture(params=[False, True], ids=["file", "mem"])
def graph(data_file, request) -> Graph:
    return Graph(store=VortexRdflibStore(data_file, in_memory=request.param))


@pytest.fixture
def rdflib_calls(monkeypatch) -> list:
    """The expressions the pushdown hands rdflib's evaluator, one per call:
    an EXISTS decided per row, or per distinct tuple of the values it names."""
    calls: list = []
    evaluate = filters.rdflib_ebv
    monkeypatch.setattr(
        filters, "rdflib_ebv", lambda expr, bound: calls.append(expr) or evaluate(expr, bound)
    )
    return calls


def _traced(graph, monkeypatch, capsys, sparql) -> tuple[list, list]:
    """The pushdown's answer to ``sparql`` and its trace events."""
    register_sparql_pushdown()
    monkeypatch.setenv("VORTEX_RDF_TRACE_QUERY", "1")
    capsys.readouterr()
    answer = run(graph, sparql)
    monkeypatch.delenv("VORTEX_RDF_TRACE_QUERY")
    return answer, trace_events(capsys.readouterr().err)


def _decided(events) -> dict:
    """The one ``exists_over_rdflib_rows`` event's counts."""
    (event,) = [e for e in events if e["event"] == "exists_over_rdflib_rows"]
    return {key: event[key] for key in ("rows", "batched_rows", "per_row_rows", "kept_rows")}


@pytest.mark.parametrize("kind", ["EXISTS", "NOT EXISTS"])
def test_an_exists_over_a_sub_selects_rows_is_decided_in_batches(
    graph, monkeypatch, capsys, rdflib_calls, kind
):
    """vortex-rdflib#50's example: the sub-SELECT's 300 rows are decided by
    the body solved per batch, joined on ?product; rdflib's EXISTS is never
    asked."""
    sparql = f"""{PREFIX}SELECT ?product WHERE {{ {_SUB_SELECT}
        FILTER {kind} {{ ?r :reviewFor ?product }} }}"""
    answer, events = _traced(graph, monkeypatch, capsys, sparql)
    assert rdflib_calls == []
    reviewed = sorted([(URIRef(f"{EX}p{i}"),) for i in range(0, PRODUCTS, 3)], key=row_key)
    if kind == "EXISTS":
        assert answer == reviewed
    else:
        assert len(answer) == PRODUCTS - len(reviewed) and not set(answer) & set(reviewed)
    assert _decided(events) == {
        "rows": PRODUCTS,
        "batched_rows": PRODUCTS,
        "per_row_rows": 0,
        "kept_rows": len(answer),
    }
    assert both_ways(graph, sparql)[1] == answer


def test_a_body_of_several_patterns_is_solved_once_for_every_batch(
    graph, monkeypatch, capsys, rdflib_calls
):
    """BI Q7's shape: a body of three patterns and a FILTER of its own, over
    a sub-SELECT's 300 rows, is solved once, not once per batch, and its
    keys joined with every batch."""
    sparql = f"""{PREFIX}SELECT ?product WHERE {{ {_SUB_SELECT}
        FILTER NOT EXISTS {{ ?offer :product ?product . ?offer :vendor ?vendor .
                             ?vendor :country ?country . FILTER(?country = :JP) }} }}"""
    answer, events = _traced(graph, monkeypatch, capsys, sparql)
    assert rdflib_calls == []
    solved = [e for e in events if e["event"] == "bgp_complete" and e["pattern_count"] == 3]
    assert len(solved) == 1
    # Offers k ≡ 0 (mod 4) are Japanese: of products 0 to 39, those ≡ 0 (mod 4).
    assert len(answer) == PRODUCTS - 10
    assert _decided(events)["batched_rows"] == PRODUCTS
    assert both_ways(graph, sparql)[1] == answer


#: Ten products, p0, p1, p10 and p100 to p106: rdflib's rows end within the
#: first batch.
_FEW = "{ SELECT ?product WHERE { ?product a :Product } ORDER BY ?product LIMIT 10 }"


def test_few_rows_meeting_a_body_of_several_patterns_are_decided_per_row(
    graph, monkeypatch, capsys, rdflib_calls
):
    """rdflib's rows all read within the first batch, fewer than
    ``SETTINGS.chunk_start``, cost less looked up one by one than a body of
    several patterns solved whole (BI Q7 on ProductType299: 5 rows, a body
    of 82,179): each is decided as rdflib does."""
    sparql = f"""{PREFIX}SELECT ?product WHERE {{ {_FEW}
        FILTER NOT EXISTS {{ ?offer :product ?product . ?offer :vendor ?vendor .
                             ?vendor :country ?country . FILTER(?country = :JP) }} }}"""
    answer, events = _traced(graph, monkeypatch, capsys, sparql)
    assert len(rdflib_calls) == 10
    # p0 has a Japanese offer; p1 and p10 German ones; p100 to p106 none.
    assert len(answer) == 9 and (URIRef(f"{EX}p0"),) not in answer
    assert _decided(events) == {"rows": 10, "batched_rows": 0, "per_row_rows": 10, "kept_rows": 9}
    assert both_ways(graph, sparql)[1] == answer


def test_few_rows_meeting_a_body_of_one_pattern_are_decided_in_a_batch(
    graph, monkeypatch, capsys, rdflib_calls
):
    """A body of one pattern costs what the rows' probes cost, however few
    they are: the batch decides them."""
    sparql = f"""{PREFIX}SELECT ?product WHERE {{ {_FEW}
        FILTER NOT EXISTS {{ ?r :reviewFor ?product }} }}"""
    answer, events = _traced(graph, monkeypatch, capsys, sparql)
    assert rdflib_calls == []
    # Reviewed: p0, p102 and p105.
    assert len(answer) == 7
    assert _decided(events) == {"rows": 10, "batched_rows": 10, "per_row_rows": 0, "kept_rows": 7}
    assert both_ways(graph, sparql)[1] == answer


def test_bi_q4s_filter_is_an_anti_join_in_its_block(graph, monkeypatch, capsys, rdflib_calls):
    """BI Q4's shape: the FILTER is over the join of a sub-SELECT and a
    pattern, a block whose leaf is the sub-SELECT's table
    (vortex-rdflib#63), so the NOT EXISTS is an anti-join there: no row is
    handed back to rdflib."""
    sparql = f"""{PREFIX}SELECT ?feature ?product WHERE {{
        {{ SELECT DISTINCT ?feature WHERE {{ ?p :feature ?feature }} }}
        ?product a :Product .
        FILTER NOT EXISTS {{ ?product :feature ?feature }} }}"""
    answer, events = _traced(graph, monkeypatch, capsys, sparql)
    assert rdflib_calls == []
    assert len(answer) == 5 * PRODUCTS - PRODUCTS // 2
    assert [e for e in events if e["event"] == "exists_over_rdflib_rows"] == []
    assert both_ways(graph, sparql)[1] == answer


def test_a_filter_over_a_join_rdflib_hands_back_is_decided_in_batches(
    graph, monkeypatch, capsys, rdflib_calls
):
    """BI Q4's shape, its pattern in a UNION: the FILTER is over the join of
    a sub-SELECT and the UNION, which the block solver declines; its 1,500
    rows, each product with each feature, are decided in batches."""
    sparql = f"""{PREFIX}SELECT ?feature ?product WHERE {{
        {{ SELECT DISTINCT ?feature WHERE {{ ?p :feature ?feature }} }}
        {{ ?product a :Product }} UNION {{ ?product a :Service }}
        FILTER NOT EXISTS {{ ?product :feature ?feature }} }}"""
    answer, events = _traced(graph, monkeypatch, capsys, sparql)
    assert rdflib_calls == []
    rows = 5 * PRODUCTS
    assert len(answer) == rows - PRODUCTS // 2
    assert _decided(events) == {
        "rows": rows,
        "batched_rows": rows,
        "per_row_rows": 0,
        "kept_rows": len(answer),
    }
    assert both_ways(graph, sparql)[1] == answer


def test_rows_leaving_a_variable_unbound_are_decided_in_a_batch_of_their_own(
    graph, monkeypatch, capsys, rdflib_calls
):
    """An OPTIONAL in the sub-SELECT leaves ?r unbound in two rows of three:
    the body sees it unbound there, so any rated review fails NOT EXISTS for
    them, and ?r's own rating decides the others. Each kind of row is a
    batch of its own."""
    sparql = f"""{PREFIX}SELECT ?product ?r WHERE {{
        {{ SELECT ?product ?r WHERE {{
             ?product a :Product OPTIONAL {{ ?r :reviewFor ?product }} }} }}
        FILTER NOT EXISTS {{ ?r :rating ?rating }} }}"""
    answer, events = _traced(graph, monkeypatch, capsys, sparql)
    assert rdflib_calls == []
    unrated = [i for i in range(0, PRODUCTS, 3) if i % 9]
    assert answer == sorted(
        [(URIRef(f"{EX}p{i}"), URIRef(f"{EX}r{i}")) for i in unrated], key=row_key
    )
    assert _decided(events) == {
        "rows": PRODUCTS,
        "batched_rows": PRODUCTS,
        "per_row_rows": 0,
        "kept_rows": len(answer),
    }
    assert both_ways(graph, sparql)[1] == answer


def test_a_value_rdflib_carries_as_none_is_decided_per_row(
    graph, monkeypatch, capsys, rdflib_calls
):
    """rdflib's own sub-SELECT (the hook's leaves it rdflib's here) carries a
    GROUP BY key its pattern leaves unbound as ``None``, which the body must
    see as rdflib's evaluator does: that row keeps the per-row route, the
    other 100 are batched."""
    monkeypatch.setattr(SETTINGS, "enabled_ops", ALL_OPS - {"ToMultiSet"})
    sparql = f"""{PREFIX}SELECT ?r ?n WHERE {{
        {{ SELECT ?r (COUNT(*) AS ?n) WHERE {{
             ?product a :Product OPTIONAL {{ ?r :reviewFor ?product }} }} GROUP BY ?r }}
        FILTER NOT EXISTS {{ ?r :rating ?rating }} }}"""
    answer, events = _traced(graph, monkeypatch, capsys, sparql)
    assert len(rdflib_calls) == 1
    reviews = PRODUCTS // 3
    assert _decided(events) == {
        "rows": reviews + 1,
        "batched_rows": reviews,
        "per_row_rows": 1,
        "kept_rows": len(answer),
    }
    assert both_ways(graph, sparql)[1] == answer


def test_an_exists_under_another_operator_stays_per_row(graph, monkeypatch, capsys, rdflib_calls):
    """An EXISTS under ``||`` is no semi-join: rdflib decides it, once per
    row, as before."""
    sparql = f"""{PREFIX}SELECT ?product WHERE {{ {_SUB_SELECT}
        FILTER(NOT EXISTS {{ ?r :reviewFor ?product }} || ?product = :p3) }}"""
    answer, events = _traced(graph, monkeypatch, capsys, sparql)
    assert len(rdflib_calls) == PRODUCTS
    assert not [e for e in events if e["event"] == "exists_over_rdflib_rows"]
    assert both_ways(graph, sparql)[1] == answer


@pytest.mark.parametrize(
    "body",
    [
        "?offer :product ?product MINUS { ?offer :vendor :v0 }",
        "?offer :product ?product MINUS { ?v :country :JP }",
        "?offer :product ?product MINUS { ?offer :vendor ?product }",
    ],
    ids=["shared", "disjoint", "row-variable"],
)
def test_a_minus_in_the_body_answers_as_rdflib_does(graph, body):
    """rdflib binds the whole row in the body, so its MINUS always shares a
    binding of the row: where a batch could not say the same, rdflib
    decides, per distinct value."""
    sparql = f"{PREFIX}SELECT ?product WHERE {{ {_SUB_SELECT} FILTER NOT EXISTS {{ {body} }} }}"
    pushed, plain = both_ways(graph, sparql)
    assert pushed == plain


@pytest.mark.parametrize(
    "kind, expected",
    [("EXISTS", ['"x"@en', "_:n1"]), ("NOT EXISTS", ['"42"^^xsd:integer', '"y"@fr', "_:n2"])],
    ids=["exists", "not"],
)
def test_literal_and_blank_node_values_are_looked_up_as_rdflibs_patterns_would(
    graph, kind, expected
):
    """A batch looks each value up by the spelling rdflib's pattern would
    match: a language tag and a blank node the body binds find their rows;
    the typed literal stored as "042" reads "42" once rdflib has decoded it,
    and a pattern finds no "42"."""
    sparql = f"""{PREFIX}SELECT ?v WHERE {{ {{ SELECT ?v WHERE {{ :a :val ?v }} }}
        FILTER {kind} {{ :b :ref ?v }} }}"""
    pushed, plain = both_ways(graph, sparql)
    assert pushed == plain
    assert sorted(row[0].n3() for row in pushed) == sorted(
        term.replace("xsd:integer", f"{_INT}") for term in expected
    )


def test_a_limit_decides_the_first_batch_alone(graph, monkeypatch):
    """A consumer that stops early reads one batch: the first 64 of the 300
    ordered rows are decided, and the first of them passes."""
    sizes: list = []
    apply_exists = blocks._apply_exists

    def spy(ctx, store, rel, *args, **kwargs):
        sizes.append(len(rel.rows))
        return apply_exists(ctx, store, rel, *args, **kwargs)

    monkeypatch.setattr(blocks, "_apply_exists", spy)
    sparql = f"""{PREFIX}SELECT ?product WHERE {{
        {{ SELECT ?product WHERE {{ ?product a :Product }} ORDER BY ?product }}
        FILTER NOT EXISTS {{ ?r :reviewFor ?product }} }} LIMIT 1"""
    pushed, plain = both_ways(graph, sparql, run_ordered)
    assert pushed == plain == [(URIRef(f"{EX}p1"),)]
    assert sizes == [64]


def test_init_bindings_the_rows_lack_are_seen_by_the_body(graph, rdflib_calls):
    """rdflib binds the query's ``initBindings`` in every EXISTS body, whether
    the rows bind them or not: so does a batch, as constants."""
    sparql = f"""{PREFIX}SELECT ?product WHERE {{ {_SUB_SELECT}
        FILTER NOT EXISTS {{ ?r :reviewFor ?product }} }}"""
    init = {"r": URIRef(f"{EX}r3")}

    def bound(graph, sparql):
        rows = graph.query(sparql, initBindings=init)
        return sorted((tuple(row) for row in rows), key=row_key)

    pushed, plain = both_ways(graph, sparql, bound)
    assert rdflib_calls == []
    assert pushed == plain
    assert len(pushed) == PRODUCTS - 1 and (URIRef(f"{EX}p3"),) not in pushed


@pytest.mark.parametrize("init", [None, {"r": URIRef(f"{EX}r3")}], ids=["unbound", "init"])
def test_rows_are_read_as_they_are_where_the_context_binds_nothing(graph, monkeypatch, init):
    """rdflib's ``evalFilter`` forgets the context's bindings outside the
    FILTER's variables. Where the context binds nothing, that keeps every
    binding: each row is read as it is, not copied without them."""
    copied: list = []
    forget = FrozenBindings.forget
    monkeypatch.setattr(
        FrozenBindings,
        "forget",
        lambda self, *args, **kwargs: copied.append(self) or forget(self, *args, **kwargs),
    )
    register_sparql_pushdown()
    sparql = f"""{PREFIX}SELECT ?product WHERE {{ {_SUB_SELECT}
        FILTER NOT EXISTS {{ ?r :reviewFor ?product }} }}"""
    rows = list(graph.query(sparql, initBindings=init))
    assert len(rows) == (PRODUCTS * 2 // 3 if init is None else PRODUCTS - 1)
    assert len(copied) == (0 if init is None else PRODUCTS)


_QUADS = f"""<{EX}s1> <{EX}p> "a" <{EX}g1> .
<{EX}s2> <{EX}p> "b" <{EX}g1> .
<{EX}s3> <{EX}p> "c" <{EX}g2> .
<{EX}s1> <{EX}q> <{EX}x1> <{EX}g1> .
<{EX}s2> <{EX}q> <{EX}x2> <{EX}g2> .
<{EX}s3> <{EX}q> <{EX}x3> <{EX}g1> .
"""


@pytest.mark.parametrize("in_memory", [False, True], ids=["file", "mem"])
def test_a_body_under_a_graph_rdflib_evaluates_is_matched_in_that_graph(
    tmp_path, in_memory, rdflib_calls
):
    """rdflib evaluates the GRAPH over a sub-SELECT, and the FILTER in it
    with that graph active: the body is matched there, not in the union."""
    source = tmp_path / "data.nq"
    source.write_text(_QUADS, encoding="utf-8")
    out = tmp_path / "data.vortex"
    serialize_rdf(str(source), str(out), layout="dictionary", format="nquads")
    dataset = Dataset(store=VortexRdflibStore(str(out), in_memory=in_memory), default_union=True)
    sparql = f"""{PREFIX}SELECT ?s WHERE {{ GRAPH :g1 {{
        {{ SELECT ?s WHERE {{ ?s :p ?o }} }} FILTER NOT EXISTS {{ ?s :q ?x }} }} }}"""
    pushed, plain = both_ways(dataset, sparql)
    assert pushed == plain == [(URIRef(f"{EX}s2"),)]
    assert rdflib_calls == []
