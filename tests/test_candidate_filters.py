"""FILTER conjuncts with a native shape are evaluated by vortex-rdf over the
codes the query produced: the distinct codes of a matched column, of the join
step that binds the variable, or of the rows the probes reached — never over
the whole dictionary, and nothing is remembered between calls. The codes it
leaves undecided go on to the Python routes, and the match is compacted
natively to the rows that pass."""

import pytest
from rdflib import Graph, Literal, URIRef, Variable
from tests.corpus import FIXTURE_NT
from tests.support import (
    CTX,
    RecordingTermDict,
    V,
    W,
    both_ways,
    captured_trace,
    file_codes,
    filter_expr,
    filter_spy,
    kind_ranges,
    native_call_events,
    native_spy,
    predicate_calls,
    predicates_one_by_one,
    predicates_together,
    products_file,
    run,
    store_file,
    typed,
)
from vortex_rdf import U64Column, serialize_rdf

import vortex_rdflib.pushdown as pd
from vortex_rdflib import VortexRdflibStore, filters, register_sparql_pushdown
from vortex_rdflib.settings import SETTINGS
from vortex_rdflib.terms import BLANK, IRI, parse_spelling

XSD = "http://www.w3.org/2001/XMLSchema#"
PRICE = "<http://ex.org/price>"
#: BSBM Explore Q5's band: the anchor p0 costs 0, so the products under 100.
BAND = f"""SELECT ?s ?v WHERE {{
    <http://ex.org/p0> {PRICE} ?ref .
    ?s {PRICE} ?v
    FILTER(?v < ?ref + 100 && ?v > ?ref - 100) }}"""
S, X, Y, G = (Variable(name) for name in "sxyg")


def _price_code(store, i: int) -> int:
    return file_codes(store).term_dict.encode(f'"{(i * 37) % 1000}"^^<{XSD}integer>')


def _price_match(store):
    """The four code columns of every price quad."""
    return store._opened().native.match_codes(None, PRICE, None, None)


def _under(limit: int) -> int:
    return sum(1 for i in range(200) if (i * 37) % 1000 < limit)


@pytest.fixture(params=["one-by-one", "together"])
def predicates(request, monkeypatch) -> str:
    """How a variable's ``filter_codes`` predicates are decided: each in a
    call of its own, or together, in one ``filter_codes_all`` call (on
    vortex-rdf 0.16, a spy's: ``tests.support.predicates_together``)."""
    if request.param == "together":
        predicates_together(monkeypatch)
    else:
        predicates_one_by_one(monkeypatch)
    return request.param


@pytest.mark.parametrize("in_memory", [True, False], ids=["mem", "file"])
def test_a_single_pattern_filter_is_evaluated_over_its_matched_codes(tmp_path, in_memory):
    graph = Graph(store=VortexRdflibStore(products_file(tmp_path), in_memory=in_memory))
    register_sparql_pushdown()
    expected = sorted(_price_code(graph.store, i) for i in range(200))
    spy = filter_spy(graph)
    query = f"SELECT ?s ?v WHERE {{ ?s {PRICE} ?v FILTER(?v < 300) }}"
    assert len(run(graph, query)) == _under(300)
    [(kind, arg, options, codes)] = predicate_calls(spy)
    assert (kind, arg) == ("num_lt", f'"300"^^<{XSD}integer>')
    assert options == {"flags": "", "case": None, "as_str": False}
    assert codes == expected  # the 200 distinct prices, nothing dictionary-wide
    # The comparison is its one call (vortex-rdf/vortex-rdf#141).
    assert [call[0] for call in spy.calls] == ["num_lt"]
    with_pushdown, without_pushdown = both_ways(graph, query)
    assert with_pushdown == without_pushdown


@pytest.mark.parametrize("fanout", [0, 10**9], ids=["probe", "hash"])
def test_a_join_step_evaluates_the_codes_it_binds(tmp_path, monkeypatch, fanout):
    """In a BGP of several patterns the conjunct waits for the step that binds
    its variable: a hash-joined pattern's matched column, or the rows a probed
    pattern's probes reached — here every product, so 200 prices either way."""
    graph = Graph(store=VortexRdflibStore(products_file(tmp_path), in_memory=True))
    monkeypatch.setattr(SETTINGS, "probe_fanout", fanout)
    register_sparql_pushdown()
    expected = sorted(_price_code(graph.store, i) for i in range(200))
    spy = filter_spy(graph)
    query = f"""SELECT ?s ?v WHERE {{
        ?s <http://ex.org/type> <http://ex.org/Product> .
        ?s {PRICE} ?v FILTER(?v < 300) }}"""
    assert len(run(graph, query)) == _under(300)
    [(kind, _, _, codes)] = predicate_calls(spy)
    assert kind == "num_lt" and codes == expected


def test_a_probe_join_evaluates_only_the_codes_its_probes_reached(tmp_path, monkeypatch):
    store = VortexRdflibStore(products_file(tmp_path), in_memory=True)
    graph = Graph(store=store)
    monkeypatch.setattr(SETTINGS, "probe_fanout", 1)
    register_sparql_pushdown()
    spy = filter_spy(graph)
    query = f"""SELECT ?s ?v WHERE {{
        VALUES ?s {{ <http://ex.org/p1> <http://ex.org/p2> <http://ex.org/p3> }}
        ?s {PRICE} ?v FILTER(?v < 300) }}"""
    rows = run(graph, query)
    [(_, _, _, codes)] = predicate_calls(spy)
    assert codes == sorted(_price_code(store, i) for i in (1, 2, 3))
    file_codes(store).term_dict = spy._inner
    with_pushdown, without_pushdown = both_ways(graph, query)
    assert rows == with_pushdown == without_pushdown


def test_undecided_codes_take_the_python_routes(tmp_path, predicates):
    """Whatever vortex-rdf leaves undecided, the fast route or rdflib answers,
    so the result stands — under predicates decided together, every
    predicate's routes."""
    store = VortexRdflibStore(products_file(tmp_path), in_memory=True)
    graph = Graph(store=store)
    register_sparql_pushdown()

    class _Undecided(RecordingTermDict):
        def filter_codes(self, kind, arg, codes, **options):
            super().filter_codes(kind, arg, codes, **options)
            return U64Column([]), codes

        def filter_codes_all(self, predicates, codes):
            super().filter_codes_all(predicates, codes)
            return U64Column([]), codes

    spy = _Undecided(file_codes(store).term_dict)
    file_codes(store).term_dict = spy
    for query in (
        f"SELECT ?s WHERE {{ ?s {PRICE} ?v FILTER(?v < 300) }}",
        f"SELECT ?s WHERE {{ ?s {PRICE} ?v FILTER(?v < 300 && ?v >= 100) }}",
        'SELECT ?s WHERE { ?s <http://ex.org/label> ?l FILTER(langMatches(lang(?l), "en")) }',
    ):
        with_pushdown, without_pushdown = both_ways(graph, query)
        assert with_pushdown == without_pushdown
    assert spy.calls
    assert bool(spy.batches) is (predicates == "together")


@pytest.mark.parametrize(
    ("query", "expected"),
    [
        (f"SELECT ?s WHERE {{ ?s {PRICE} ?v FILTER(?v < 300) }}", _under(300)),
        (BAND, _under(100)),
    ],
    ids=["single-pattern", "band"],
)
def test_the_native_filters_switch_sends_no_candidates(
    tmp_path, monkeypatch, capsys, query, expected
):
    """VORTEX_RDF_NATIVE_FILTERS=0 is the A/B switch: nothing reaches
    filter_codes — neither a pattern's own conjunct nor a band specialized
    from a tuple conjunct — and the answer is rdflib's."""
    graph = Graph(store=VortexRdflibStore(products_file(tmp_path), in_memory=True))
    monkeypatch.setattr(SETTINGS, "native_filters", False)
    register_sparql_pushdown()
    spy = filter_spy(graph)
    monkeypatch.setenv("VORTEX_RDF_TRACE_QUERY", "1")
    capsys.readouterr()
    rows = run(graph, query)
    events = {e["event"] for e in captured_trace(capsys)}
    assert len(rows) == expected
    assert not events & {"bgp_tuple_specialized", "native_filter_complete"}
    monkeypatch.delenv("VORTEX_RDF_TRACE_QUERY")
    with_pushdown, without_pushdown = both_ways(graph, query)
    assert rows == with_pushdown == without_pushdown
    assert spy.calls == [] and spy.batches == []


def test_a_restricted_match_stays_columnar(tmp_path, monkeypatch):
    """The rows that fail are dropped by the native join_indices/take, so the
    single pattern's relation is still the match's columns, compacted, with no
    row predicate left to stream."""
    graph = Graph(store=VortexRdflibStore(products_file(tmp_path), in_memory=True))
    rels = []
    original = pd.matching._rel_from_pattern
    monkeypatch.setattr(
        pd.matching, "_rel_from_pattern", lambda pat: rels.append(original(pat)) or rels[-1]
    )
    register_sparql_pushdown()
    assert len(run(graph, f"SELECT ?s WHERE {{ ?s {PRICE} ?v FILTER(?v < 300) }}")) == _under(300)
    [rel] = rels
    assert rel.cols is not None and rel.preds == () and rel.nrows == _under(300)


def test_count_over_a_candidate_filter_matches_once(tmp_path, predicates):
    """COUNT(*) over a FILTER vortex-rdf decides by candidates: one match of
    the pattern, the conjuncts over the codes still in play — one call each,
    the second over the first one's survivors, or one call for both where
    vortex-rdf decides them together — and the count of the rows that
    pass."""
    graph = Graph(store=VortexRdflibStore(products_file(tmp_path), in_memory=True))
    register_sparql_pushdown()
    native = native_spy(graph)
    filtered = filter_spy(graph)
    count = f"""PREFIX xsd: <{XSD}>
        SELECT (COUNT(*) AS ?n) WHERE {{
        ?s {PRICE} ?v FILTER(?v < 300 && datatype(?v) = xsd:integer) }}"""
    assert run(graph, count) == [(Literal(_under(300)),)]
    assert native.names().count("match_codes") == 1
    if predicates == "together":
        [(calls, codes)] = filtered.batches
        assert [kind for kind, _, _ in calls] == ["num_lt", "datatype"]
        assert len(codes) == 200 and filtered.calls == []
        return
    first, second = predicate_calls(filtered)
    assert (first[0], second[0]) == ("num_lt", "datatype")
    assert len(first[3]) == 200 and len(second[3]) == _under(300)
    assert filtered.batches == []


@pytest.mark.parametrize("in_memory", [True, False], ids=["mem", "file"])
def test_band_around_an_anchor_is_evaluated_over_the_price_codes(
    tmp_path, monkeypatch, capsys, in_memory, predicates
):
    """BSBM Explore Q5's band: once the anchor binds ?ref, the two-variable
    conjuncts are tests of ?v alone, evaluated by vortex-rdf over the price
    codes the scan brings — one call per bound, or one call for the band
    where vortex-rdf decides them together (vortex-rdf/vortex-rdflib#32) —
    decided there, the FILTER above evaluates nothing."""
    store = VortexRdflibStore(products_file(tmp_path), in_memory=in_memory)
    graph = Graph(store=store)
    built = []
    original = filters.tuple_predicate
    monkeypatch.setattr(
        filters, "tuple_predicate", lambda *a, **k: built.append(a[1]) or original(*a, **k)
    )
    register_sparql_pushdown()
    spy = filter_spy(graph)
    monkeypatch.setenv("VORTEX_RDF_TRACE_QUERY", "1")
    capsys.readouterr()
    rows = run(graph, BAND)
    trace = captured_trace(capsys)
    integer = URIRef(XSD + "integer")
    expected = sorted(
        (URIRef(f"http://ex.org/p{i}"), Literal(str((i * 37) % 1000), datatype=integer))
        for i in range(200)
        if (i * 37) % 1000 < 100
    )
    assert sorted(rows) == expected
    specialized = [e for e in trace if e["event"] == "bgp_tuple_specialized"]
    assert sorted(e["native_predicate"] for e in specialized) == ["num_gt", "num_lt"]
    decided = [e for e in trace if e["event"] == "native_filter_complete"]
    if predicates == "together":
        [(calls, codes)] = spy.batches
        assert [kind for kind, _, _ in calls] == ["num_lt", "num_gt"]
        assert len(codes) == 200 and spy.calls == []
        [call] = decided
        assert (call["kind"], call["kinds"]) == ("all", ["num_lt", "num_gt"])
        assert (call["candidate_codes"], call["passed_codes"]) == (200, len(expected))
    else:
        assert sorted(call[0] for call in predicate_calls(spy)) == ["num_gt", "num_lt"]
        assert all(len(call[3]) <= 200 for call in spy.calls)
        assert sorted(e["kind"] for e in decided) == ["num_gt", "num_lt"]
    restriction = next(
        e for e in trace if e["event"] == "bgp_restriction_complete" and e["variable"] == "v"
    )
    assert (restriction["input_rows"], restriction["output_rows"]) == (200, len(expected))
    assert built == []
    monkeypatch.delenv("VORTEX_RDF_TRACE_QUERY")
    file_codes(store).term_dict = spy._inner
    with_pushdown, without_pushdown = both_ways(graph, BAND)
    assert with_pushdown == without_pushdown


#: BAND with a group joined in beside its pattern pair: the band is
#: specialized inside the left side of the join.
BAND_JOINED = f"""SELECT ?s ?v ?t WHERE {{
    {{ <http://ex.org/p0> {PRICE} ?ref . ?s {PRICE} ?v }}
    {{ ?s <http://ex.org/type> ?t }}
    FILTER(?v < ?ref + 100 && ?v > ?ref - 100) }}"""


def test_a_band_applied_in_one_side_of_a_join_is_not_evaluated_again(tmp_path, monkeypatch):
    """The band specialized inside the left side of a group join holds for
    every row the join makes: the join reports it applied, so the FILTER
    above the join builds no predicate for it."""
    graph = Graph(store=VortexRdflibStore(products_file(tmp_path), in_memory=True))
    built = []
    original = filters.tuple_predicate
    monkeypatch.setattr(
        filters, "tuple_predicate", lambda *a, **k: built.append(a[1]) or original(*a, **k)
    )
    with_pushdown, without_pushdown = both_ways(graph, BAND_JOINED)
    assert with_pushdown == without_pushdown
    assert len(with_pushdown) == sum((i * 37) % 1000 < 100 for i in range(200))
    assert built == []


def test_iri_equality_between_two_variables_is_evaluated_over_the_codes_it_reaches(
    tmp_path, monkeypatch, capsys
):
    """Once an anchor binds ?y to one IRI, ``?y = ?w`` is a test of ?w alone:
    the conjunct is specialized to the ``iri_in`` shape of that IRI, which
    vortex-rdf decides over the codes the pattern binding ?w brings — the
    literal "Carol" is no IRI — and the FILTER above evaluates nothing.
    That pattern shares ?y with the anchor: one that shares no variable
    with it is joined on the equality instead (tests/joins/test_join_equality.py)."""
    graph = Graph(store=VortexRdflibStore(store_file(tmp_path, [FIXTURE_NT]), in_memory=True))
    built = []
    original = filters.tuple_predicate
    monkeypatch.setattr(
        filters, "tuple_predicate", lambda *a, **k: built.append(a[1]) or original(*a, **k)
    )
    register_sparql_pushdown()
    monkeypatch.setenv("VORTEX_RDF_TRACE_QUERY", "1")
    capsys.readouterr()
    sparql = """SELECT ?p ?w WHERE {
        <http://ex.org/carol> <http://ex.org/likes> ?y . ?y ?p ?w FILTER(?y = ?w) }"""
    rows = run(graph, sparql)
    trace = captured_trace(capsys)
    assert rows == [(URIRef("http://ex.org/likes"), URIRef("http://ex.org/carol"))]
    specialized = [e for e in trace if e["event"] == "bgp_tuple_specialized"]
    assert [(e["variable"], e["native_predicate"]) for e in specialized] == [("w", "iri_in")]
    restriction = next(
        e for e in trace if e["event"] == "bgp_restriction_complete" and e["variable"] == "w"
    )
    assert restriction["output_rows"] == 4 < restriction["input_rows"]
    assert built == []
    monkeypatch.delenv("VORTEX_RDF_TRACE_QUERY")
    with_pushdown, without_pushdown = both_ways(graph, sparql)
    assert rows == with_pushdown == without_pushdown


def test_both_restriction_modes_trace_the_same_fields(tmp_path, monkeypatch, capsys):
    """A restriction is traced with the same fields whether its pattern was
    matched or probed, the native predicate count included."""
    graph = Graph(store=VortexRdflibStore(products_file(tmp_path), in_memory=True))
    register_sparql_pushdown()
    monkeypatch.setenv("VORTEX_RDF_TRACE_QUERY", "1")
    query = f"""SELECT ?s ?v WHERE {{
        ?s <http://ex.org/type> <http://ex.org/Product> .
        ?s {PRICE} ?v FILTER(?v < 300) }}"""
    records = {}
    for mode, fanout in (("match", 10**9), ("probe", 0)):
        monkeypatch.setattr(SETTINGS, "probe_fanout", fanout)
        capsys.readouterr()
        run(graph, query)
        [record] = [e for e in captured_trace(capsys) if e["event"] == "bgp_restriction_complete"]
        assert record["mode"] == mode
        assert (record["predicate_count"], record["native_predicate_count"]) == (1, 1)
        records[mode] = record
    assert records["match"].keys() == records["probe"].keys()


def test_a_specialized_conjunct_compiles_as_analyze_expr_does():
    """``specialize`` fixes the other variables to terms and compiles the
    conjunct as ``analyze_expr`` does when the context binds them: the same
    shape and routes, the same answers."""
    expr = filter_expr("?v < ?w + 10")
    five = Literal(5)
    [band] = filters.analyze_expr(expr, [V, W], CTX, {}).tuples
    proxy = filters.specialize(band, V, {W: five})
    [analyzed] = filters.analyze_expr(expr, [V], CTX, {W: five}).per_var[V]
    assert proxy is not None and proxy.fast is not None and analyzed.fast is not None
    assert proxy.vars == analyzed.vars == (V,)
    assert (proxy.keep, proxy.decision, proxy.consts) == (
        analyzed.keep,
        analyzed.decision,
        analyzed.consts,
    )
    for spelling in (
        typed("14", "integer"),
        typed("15", "integer"),
        typed("16", "integer"),
        typed("abc", "integer"),
        '"x"',
        "<http://ex.org/x>",
    ):
        view = parse_spelling(spelling)
        assert proxy.fast((view,)) == analyzed.fast((view,)), spelling


#: A match of eight rows over the positions (s, p, o, g): positions 0 and 2
#: agree on some rows only, as a repeated variable's do.
MATCH = [
    [5, 6, 5, 7, 8, 5, 6, 9],
    [1, 2, 1, 2, 1, 2, 1, 2],
    [5, 3, 9, 7, 8, 5, 4, 9],
    [3, 4, 3, 4, 4, 3, 3, 4],
]

#: id -> (variables and their positions, allowed codes per variable, the rows
#: that remain). A position no variable takes holds a constant.
COMPACTIONS = {
    "one variable": ({X: [0]}, {X: {5, 7}}, [0, 2, 3, 5]),
    "two variables": ({X: [0], Y: [2]}, {X: {5, 6, 8}, Y: {5, 9, 4}}, [0, 2, 5, 6]),
    "the other order": ({X: [0], Y: [2]}, {Y: {5, 9, 4}, X: {5, 6, 8}}, [0, 2, 5, 6]),
    "the graph position": ({X: [0], G: [3]}, {X: {5, 6}, G: {3}}, [0, 2, 5, 6]),
    "a repeated variable is tested at its first position": (
        {X: [0, 2]},
        {X: {5, 6}},
        [0, 1, 2, 5, 6],
    ),
    "constants in the other positions": ({Y: [2]}, {Y: {9, 4, 8}}, [2, 4, 6, 7]),
    "an empty set": ({X: [0], Y: [2]}, {X: set()}, []),
    "an empty set after a take": ({X: [0], Y: [2]}, {X: {5}, Y: set()}, []),
    "every code": ({X: [0], Y: [2]}, {X: set(MATCH[0]), Y: set(MATCH[2])}, list(range(8))),
    "a set larger than the column": ({X: [0]}, {X: set(range(6, 1000))}, [1, 3, 4, 6, 7]),
    "a set larger than the column holding every code": (
        {X: [0]},
        {X: set(range(1000))},
        list(range(8)),
    ),
}


@pytest.mark.parametrize(
    ("varpos", "keep", "remaining"), list(COMPACTIONS.values()), ids=list(COMPACTIONS)
)
def test_compacting_a_match_keeps_the_allowed_rows_in_match_order(varpos, keep, remaining):
    """Every column a variable reads holds exactly the rows whose code at each
    kept variable's first position is allowed, in match order; the columns of
    constant positions are dropped, and the match's own columns are untouched."""
    columns = tuple(U64Column(column) for column in MATCH)
    pat = pd.matching.Pattern((None,) * 4, varpos)
    pat.set_match(columns, len(MATCH[0]))
    kept = [
        i
        for i in range(len(MATCH[0]))
        if all(MATCH[varpos[var][0]][i] in allowed for var, allowed in keep.items())
    ]
    assert kept == remaining
    pd.matching._compact_pattern(pat, keep)
    assert pat.nrows == len(kept) and pat.cols is not None
    read = {idx for positions in varpos.values() for idx in positions}
    for idx in range(4):
        if idx in read:
            assert memoryview(pat.cols[idx]).cast("Q").tolist() == [MATCH[idx][i] for i in kept]
        else:
            assert pat.cols[idx] is None
    assert [memoryview(column).cast("Q").tolist() for column in columns] == MATCH


@pytest.mark.parametrize(
    ("limit", "compacted"), [(300, True), (5000, False)], ids=["narrowed", "every-row-passes"]
)
def test_restricting_a_match_compacts_it_to_the_rows_that_pass(tmp_path, limit, compacted):
    """The restriction compacts the match once, in match order, to the rows
    whose code passes the conjunct, dropping the columns of constant
    positions; a match whose rows all pass keeps its own columns."""
    store = VortexRdflibStore(products_file(tmp_path), in_memory=True)
    columns = _price_match(store)
    subjects, prices = (memoryview(columns[i]).cast("Q").tolist() for i in (0, 2))
    passing = {_price_code(store, i) for i in range(200) if (i * 37) % 1000 < limit}
    pat = pd.matching.Pattern((None,) * 4, {S: [0], V: [2]}, index=0)
    pat.set_match(columns, len(subjects))
    [conjunct] = filters.analyze_expr(filter_expr(f"?v < {limit}"), [V], CTX, {}).per_var[V]
    pd.matching._restrict_pattern(store, pat, {V: [conjunct]})
    rows = [i for i, price in enumerate(prices) if price in passing]
    assert 0 < len(rows) and (len(rows) < len(subjects)) == compacted
    assert pat.nrows == len(rows) and pat.cols is not None
    assert memoryview(pat.cols[0]).cast("Q").tolist() == [subjects[i] for i in rows]
    assert memoryview(pat.cols[2]).cast("Q").tolist() == [prices[i] for i in rows]
    if compacted:
        assert pat.cols[1] is None and pat.cols[3] is None
    else:
        assert pat.cols is columns


def test_iri_equality_is_a_keep_on_the_match(tmp_path, monkeypatch, capsys):
    """?v IN (<iri>, ...) is the IRIs' codes — one encode_many — riding the
    native match as a keep: no candidate is evaluated and only the matching
    rows leave vortex-rdf."""
    store = VortexRdflibStore(products_file(tmp_path), in_memory=True)
    graph = Graph(store=store)
    register_sparql_pushdown()
    spy = filter_spy(graph)
    store._union_has_repeats()  # the file's one-time bookkeeping is not a query's cost
    monkeypatch.setenv("VORTEX_RDF_TRACE_QUERY", "1")
    capsys.readouterr()
    rows = run(
        graph,
        """SELECT ?s WHERE { ?s <http://ex.org/type> ?t
        FILTER(?s IN (<http://ex.org/p1>, <http://ex.org/p2>, <http://ex.org/nobody>)) }""",
    )
    trace = captured_trace(capsys)
    assert rows == [(URIRef("http://ex.org/p1"),), (URIRef("http://ex.org/p2"),)]
    assert spy.calls == []
    pushed = next(e for e in trace if e["event"] == "bgp_native_restriction")
    assert pushed["keep"] == {"0": {"codes": 2}}
    match = native_call_events(trace, "match_codes")[0]
    assert match["keep"] == {"0": {"codes": 2}} and match["returned_rows"] == 2


def test_iri_constants_the_dictionary_lacks_match_nothing(tmp_path):
    """An IRI equality whose constants are all absent keeps no code: the
    pattern matches nothing, so nothing is counted or matched."""
    graph = Graph(store=VortexRdflibStore(products_file(tmp_path), in_memory=True))
    register_sparql_pushdown()
    native = native_spy(graph)
    assert run(graph, "SELECT ?s WHERE { ?s ?p ?o FILTER(?o = <http://ex.org/nobody>) }") == []
    assert run(graph, "ASK { ?s ?p ?o FILTER(?o IN ()) }") is False
    count = """SELECT (COUNT(*) AS ?n) WHERE {
        ?s ?p ?o FILTER(sameTerm(?o, <http://ex.org/nobody>)) }"""
    assert run(graph, count) == [(Literal(0),)]
    assert [name for name in native.names() if name in ("match_codes", "count_quads")] == []


def test_in_the_empty_list_is_false_even_for_rdf_nil(tmp_path, monkeypatch):
    """rdflib spells `IN ()` as rdf:nil and reads it back as the empty list:
    nothing is in it, rdf:nil included — as a keep and on the fast route."""
    nil = "http://www.w3.org/1999/02/22-rdf-syntax-ns#nil"
    nt = tmp_path / "list.nt"
    nt.write_text(
        f"<http://ex.org/l> <http://www.w3.org/1999/02/22-rdf-syntax-ns#rest> <{nil}> .\n",
        encoding="utf-8",
    )
    out = tmp_path / "list.vortex"
    serialize_rdf(str(nt), str(out), layout="dictionary")
    graph = Graph(store=VortexRdflibStore(str(out)))
    cases = [
        ("SELECT ?o WHERE { ?s ?p ?o FILTER(?o IN ()) }", []),
        (f"SELECT ?o WHERE {{ ?s ?p ?o FILTER(?o IN (<{nil}>)) }}", [(URIRef(nil),)]),
        ("SELECT ?o WHERE { ?s ?p ?o FILTER(?o NOT IN ()) }", [(URIRef(nil),)]),
    ]
    for native in (True, False):
        monkeypatch.setattr(SETTINGS, "native_filters", native)
        for query, expected in cases:
            with_pushdown, without_pushdown = both_ways(graph, query)
            assert with_pushdown == without_pushdown == expected, (native, query)


def test_values_only_rdflib_answers_are_decoded_in_one_batch(tmp_path, monkeypatch):
    """A conjunct rdflib's evaluator answers decodes the values it reads in
    one decode_many, not one decode per value."""
    graph = Graph(store=VortexRdflibStore(products_file(tmp_path), in_memory=True))
    monkeypatch.setattr(SETTINGS, "fast_filters", False)
    register_sparql_pushdown()
    inner = file_codes(graph.store).term_dict
    calls: list[str] = []

    class _Calls:
        def decode(self, code):
            calls.append("decode")
            return inner.decode(code)

        def decode_many(self, codes):
            calls.append("decode_many")
            return inner.decode_many(codes)

        def __getattr__(self, name):
            return getattr(inner, name)

    # The file's one-time bookkeeping is not a query's cost.
    graph.store._union_has_repeats()  # ty: ignore[unresolved-attribute]
    file_codes(graph.store).term_dict = _Calls()
    query = "SELECT ?s WHERE { ?s <http://ex.org/label> ?l FILTER(strlen(?l) > 10) }"
    assert len(run(graph, query)) == sum(1 for i in range(200) if len(f"product {i}") > 10)
    assert "decode" not in calls
    assert "decode_many" in calls


def test_a_context_bound_operand_takes_the_fast_route(tmp_path, monkeypatch, capsys):
    """An operand that reads only context-bound variables is evaluated once,
    for the fast route as for the native one: ``?v < ?w * 2`` with ``?w``
    bound compiles to a fast predicate over the codes vortex-rdf leaves,
    where rdflib's evaluator took them before."""
    store = VortexRdflibStore(products_file(tmp_path), in_memory=True)
    graph = Graph(store=store)
    register_sparql_pushdown()
    store._union_has_repeats()  # the file's one-time bookkeeping is not a query's cost
    query = "SELECT ?s WHERE { ?s <http://ex.org/price> ?v FILTER(?v < ?w * 2) }"
    monkeypatch.setenv("VORTEX_RDF_TRACE_QUERY", "1")
    capsys.readouterr()
    rows = list(graph.query(query, initBindings={"w": Literal(50)}))
    events = captured_trace(capsys)
    assert len(rows) == sum((i * 37) % 1000 < 100 for i in range(200))
    [record] = [e for e in events if e["event"] == "bgp_restriction_complete"]
    assert record["native_predicate_count"] == 1
    assert (record["fast_predicate_count"], record["generic_only_predicate_count"]) == (1, 0)


_KIND_LINES = [
    f"<http://ex.org/s{i}> <http://ex.org/p> {obj} .\n"
    for i, obj in enumerate(
        ['"a"', '"b"@en', "<http://ex.org/o>", "_:b1", f'"1"^^<{XSD}integer>', "<http://ex.org/q>"]
    )
]


def _kind_query(tmp_path, monkeypatch, capsys, test: str):
    """Both answers to a kind test of ``?o`` and the pushdown's trace."""
    store = VortexRdflibStore(store_file(tmp_path, _KIND_LINES), in_memory=True)
    graph = Graph(store=store)
    register_sparql_pushdown()
    store._union_has_repeats()  # the file's one-time bookkeeping is not a query's cost
    monkeypatch.setenv("VORTEX_RDF_TRACE_QUERY", "1")
    capsys.readouterr()
    query = f"SELECT ?s WHERE {{ ?s <http://ex.org/p> ?o FILTER({test}) }}"
    answers = both_ways(graph, query)
    return store, answers, captured_trace(capsys)


def test_a_kind_union_gets_one_range_keep(tmp_path, monkeypatch, capsys):
    """``isIRI(?o) || isBlank(?o)`` holds for two kinds whose codes run
    together: one code range, a keep on the native match, so the literals'
    rows never leave vortex-rdf."""
    store, (with_pushdown, without_pushdown), events = _kind_query(
        tmp_path, monkeypatch, capsys, "isIRI(?o) || isBlank(?o)"
    )
    assert with_pushdown == without_pushdown and len(with_pushdown) == 3
    [pushed] = [e for e in events if e["event"] == "bgp_native_restriction"]
    ranges = kind_ranges(store)
    assert pushed["keep"] == {"2": {"range": [ranges.range(IRI)[0], ranges.range(BLANK)[1]]}}


def test_kinds_that_are_no_range_are_decided_by_kind(tmp_path, monkeypatch, capsys):
    """``isLiteral(?o) || isBlank(?o)`` holds for kinds whose codes do not
    run together: no keep, each code decided by its kind alone."""
    _, (with_pushdown, without_pushdown), events = _kind_query(
        tmp_path, monkeypatch, capsys, "isLiteral(?o) || isBlank(?o)"
    )
    assert with_pushdown == without_pushdown and len(with_pushdown) == 4
    assert not [e for e in events if e["event"] == "bgp_native_restriction"]
    [record] = [e for e in events if e["event"] == "bgp_restriction_complete"]
    assert (record["kind_only_predicate_count"], record["native_predicate_count"]) == (1, 0)
