"""A pattern that repeats a variable (``?x :knows ?x``): its rows are those
that hold one code at every position the variable takes. vortex-rdf compares
the columns, a chunk of the match at a time (``matching.variable_chunks``),
so of its predicate's rows only those ever become a relation."""

import pytest
from rdflib import Dataset, Graph, URIRef
from tests.support import both_ways, captured_trace, native_spy, run, run_ordered, store_file
from vortex_rdf import serialize_rdf

from vortex_rdflib import VortexRdflibStore, code_columns, register_sparql_pushdown
from vortex_rdflib.pushdown import matching
from vortex_rdflib.settings import SETTINGS

EX = "http://ex.org/"
PREFIX = f"PREFIX ex: <{EX}> "


def _statement(s: str, p: str, o: str) -> str:
    return f"<{EX}{s}> <{EX}{p}> <{EX}{o}>"


def _statements() -> list[str]:
    """150 people who each know the next; every tenth, from `n0`, knows
    themselves too, and so does `k`, which stands twice at each pair of
    positions and three times in one statement. `likes` links nobody to
    themselves."""
    people = [_statement(f"n{i}", "knows", f"n{(i + 1) % 150}") for i in range(150)]
    people += [_statement(f"n{i}", "knows", f"n{i}") for i in range(0, 150, 10)]
    return [
        *people,
        *(_statement("k", "k", o) for o in ("a", "b", "k")),
        *(_statement(s, "k", "k") for s in ("a", "b")),
        *(_statement("k", p, "k") for p in ("a", "knows")),
        *(_statement("a", "likes", o) for o in ("b", "c")),
    ]


#: id -> a query over a pattern that repeats a variable.
QUERIES = {
    "subject and object": "SELECT ?x WHERE { ?x ex:knows ?x }",
    "subject and object of any predicate": "SELECT * WHERE { ?x ?p ?x }",
    "subject and predicate": "SELECT * WHERE { ?x ?x ?o }",
    "predicate and object": "SELECT * WHERE { ?s ?x ?x }",
    "predicate and object of one subject": "SELECT ?x WHERE { ex:k ?x ?x }",
    "all three": "SELECT ?x WHERE { ?x ?x ?x }",
    "nothing equal": "SELECT ?x WHERE { ?x ex:likes ?x }",
    "no rows": "SELECT ?x WHERE { ?x ex:nothing ?x }",
    "a keep": "SELECT ?x WHERE { ?x ex:knows ?x FILTER(?x IN (ex:n10, ex:n11, ex:n20)) }",
    "a condition on its text": (
        'SELECT ?x WHERE { ?x ex:knows ?x FILTER(REGEX(STR(?x), "[12]")) }'
    ),
    "a limit": "SELECT ?x WHERE { ?x ex:knows ?x } LIMIT 2",
    "a limit and an offset": "SELECT ?x WHERE { ?x ex:knows ?x } LIMIT 2 OFFSET 2",
    "a limit of none": "SELECT ?x WHERE { ?x ex:knows ?x } LIMIT 0",
    "a limit past its rows": "SELECT ?x WHERE { ?x ex:knows ?x } LIMIT 50",
    "a limit under a condition": (
        'SELECT ?x WHERE { ?x ex:knows ?x FILTER(REGEX(STR(?x), "[12]")) } LIMIT 2'
    ),
    "a count": "SELECT (COUNT(*) AS ?n) WHERE { ?x ex:knows ?x }",
    "an ask": "ASK { ?x ex:knows ?x }",
    "an ask of nothing": "ASK { ?x ex:likes ?x }",
    "joined to its own predicate": "SELECT * WHERE { ?x ex:knows ?x . ?x ex:knows ?y }",
    "two of them": "SELECT * WHERE { ?x ex:knows ?x . ?y ex:knows ?y }",
    "two of them on one variable": "SELECT * WHERE { ?x ex:knows ?x . ?x ?p ?x }",
    "optional": "SELECT * WHERE { ?x ex:knows ?y OPTIONAL { ?y ex:knows ?y . ?y ?p ?x } }",
    "minus": "SELECT * WHERE { ?x ex:knows ?y MINUS { ?x ex:knows ?x } }",
}

#: The same over named graphs, whose union is the default graph.
GRAPH_QUERIES = {
    "the union": "SELECT ?x WHERE { ?x ex:knows ?x }",
    "the union, limited": "SELECT ?x WHERE { ?x ex:knows ?x } LIMIT 2",
    "the union, counted": "SELECT (COUNT(*) AS ?n) WHERE { ?x ex:knows ?x }",
    "the union, all three": "SELECT ?x WHERE { ?x ?x ?x }",
    "the union, joined": "SELECT * WHERE { ?x ex:knows ?y . ?x ex:knows ?x }",
    "one graph": "SELECT ?x WHERE { GRAPH ex:g1 { ?x ex:knows ?x } }",
    "each graph": "SELECT ?g ?x WHERE { GRAPH ?g { ?x ex:knows ?x } }",
    "the graph's name as its subject": "SELECT * WHERE { GRAPH ?g { ?g ?p ?o } }",
    "the graph's name as its object": "SELECT * WHERE { GRAPH ?g { ?s ?p ?g } }",
    "the graph's name twice more": "SELECT * WHERE { GRAPH ?g { ?g ?p ?g } }",
    "two variables twice": "SELECT * WHERE { GRAPH ?g { ?g ?x ?x } }",
}


@pytest.fixture(scope="module")
def triples_file(tmp_path_factory) -> str:
    lines = [f"{statement} .\n" for statement in _statements()]
    return store_file(tmp_path_factory.mktemp("repeated"), lines)


@pytest.fixture(scope="module")
def quads_file(tmp_path_factory) -> str:
    """`_statements` in `g1`, every other one in `g2` too; statements that
    name their graph; and two people who know themselves in the default
    graph."""
    directory = tmp_path_factory.mktemp("repeated-quads")
    named = [
        (_statement("g1", "knows", "a"), "g1"),
        (_statement("a", "knows", "g1"), "g1"),
        (_statement("g1", "knows", "g1"), "g1"),
        (_statement("g1", "knows", "g1"), "g2"),
        (_statement("g2", "k", "k"), "g2"),
        (_statement("g1", "k", "k"), "g2"),
    ]
    statements = _statements()
    quads = [f"{statement} <{EX}g1> ." for statement in statements]
    quads += [f"{statement} <{EX}g2> ." for statement in statements[::2]]
    quads += [f"{statement} <{EX}{graph}> ." for statement, graph in named]
    quads += [f"{_statement(name, 'knows', name)} ." for name in ("n0", "n10")]
    source = directory / "data.nq"
    source.write_text("\n".join(quads) + "\n", encoding="utf-8")
    out = directory / "data.vortex"
    serialize_rdf(str(source), str(out), layout="dictionary", format="nquads")
    return str(out)


@pytest.fixture(params=[False, True], ids=["file", "mem"])
def graph(triples_file, request) -> Graph:
    return Graph(store=VortexRdflibStore(triples_file, in_memory=request.param))


@pytest.fixture(params=[False, True], ids=["file", "mem"])
def dataset(quads_file, request) -> Dataset:
    store = VortexRdflibStore(quads_file, in_memory=request.param)
    return Dataset(store=store, default_union=True)


@pytest.mark.parametrize("chunk_rows", [1, 7, 8_192])
@pytest.mark.parametrize("query", list(QUERIES.values()), ids=list(QUERIES))
def test_its_rows_are_rdflibs(graph, monkeypatch, query, chunk_rows):
    """The rows, and for one pattern their order, whatever chunk they come
    in."""
    monkeypatch.setattr(SETTINGS, "piece_rows", chunk_rows)
    runner = run if query.startswith("ASK") or " . " in query else run_ordered
    with_pushdown, without_pushdown = both_ways(graph, PREFIX + query, runner)
    assert with_pushdown == without_pushdown


@pytest.mark.parametrize("chunk_rows", [1, 7, 8_192])
@pytest.mark.parametrize("query", list(GRAPH_QUERIES.values()), ids=list(GRAPH_QUERIES))
def test_its_rows_over_named_graphs_are_rdflibs(dataset, monkeypatch, query, chunk_rows):
    """A triple several graphs hold is one triple of their union, in one chunk
    or over two, and the graph's name is a position like another."""
    monkeypatch.setattr(SETTINGS, "piece_rows", chunk_rows)
    with_pushdown, without_pushdown = both_ways(dataset, PREFIX + query)
    assert with_pushdown == without_pushdown
    assert with_pushdown


def test_it_reads_only_the_columns_of_its_variables_in_chunks(graph):
    """One chunked read of the two columns `?x` takes: no column of a
    constant, and no match held whole."""
    register_sparql_pushdown()
    spy = native_spy(graph)
    assert len(run(graph, PREFIX + "SELECT ?x WHERE { ?x ex:knows ?x }")) == 16
    [(name, options)] = spy.calls
    assert name == "match_code_chunks"
    assert options["columns"] == ["s", "o"]
    assert options["batch_rows"] == SETTINGS.piece_rows


def test_a_join_sees_only_the_rows_that_agree(graph, monkeypatch, capsys):
    """The step that joins it has 16 rows to join, not the 166 of its
    predicate, and joins them natively."""
    register_sparql_pushdown()
    monkeypatch.setenv("VORTEX_RDF_TRACE_QUERY", "1")
    capsys.readouterr()
    rows = run(graph, PREFIX + "SELECT ?x ?o WHERE { ?x ex:k ?o . ?x ex:knows ?x }")
    assert rows == [(URIRef(EX + "k"), URIRef(EX + name)) for name in ("a", "b", "k")]
    events = captured_trace(capsys)
    [step] = [event for event in events if event["event"] == "bgp_join_step_complete"]
    assert (step["strategy"], step["pattern_match_rows"]) == ("hash_columns", 16)


@pytest.mark.parametrize(
    ("fanout", "strategies"),
    [(6, {"?x": "probe", "?y": "probe"}), (7, {"?x": "hash_columns", "?y": "probe"})],
)
def test_it_is_read_where_another_pattern_is_probed(graph, monkeypatch, capsys, fanout, strategies):
    """Three rows join the 166 of `knows`. A row that is only compared costs
    an eighth of one that is joined, so the three probe `?x ex:knows ?y` at
    either fanout, and `?x ex:knows ?x` only up to 166 / 3 / 8."""
    register_sparql_pushdown()
    monkeypatch.setattr(matching, "REPEATED_ROWS_PER_ROW", 8)
    monkeypatch.setattr(SETTINGS, "probe_fanout", fanout)
    monkeypatch.setenv("VORTEX_RDF_TRACE_QUERY", "1")
    for object_, strategy in strategies.items():
        query = f"SELECT * WHERE {{ ex:k ex:k ?x . ?x ex:knows {object_} }}"
        with_pushdown, without_pushdown = both_ways(graph, PREFIX + query)
        assert with_pushdown == without_pushdown
        events = captured_trace(capsys)
        [step] = [event for event in events if event["event"] == "bgp_join_step_complete"]
        assert (step["input_rows"], step["strategy"]) == (3, strategy)


@pytest.mark.parametrize(
    ("query", "answer", "chunks"),
    [
        ("SELECT ?x WHERE { ?x ex:knows ?x } LIMIT 3", 3, 5),
        ("SELECT ?x WHERE { ?x ex:knows ?x } LIMIT 1 OFFSET 1", 1, 2),
        ("ASK { ?x ex:knows ?x }", True, 1),
    ],
    ids=["limit", "offset", "ask"],
)
def test_what_stops_early_reads_no_further_chunk(graph, monkeypatch, query, answer, chunks):
    """In chunks of one row, subject by subject, the predicate's rows start
    with `k` `k`, `n0` `n0`, `n0` `n1`, `n1` `n2` and `n10` `n10`."""
    register_sparql_pushdown()
    monkeypatch.setattr(SETTINGS, "piece_rows", 1)
    spy = native_spy(graph)
    rows = run(graph, PREFIX + query)
    assert (rows if isinstance(rows, bool) else len(rows)) == answer
    assert spy.pulls == [chunks]


def test_two_patterns_that_read_alike_share_a_match_only_when_they_repeat_alike(graph):
    """`?x :k ?x` and `?y :k ?y` are one read; `?a :k ?b` holds other rows of
    the same quads, and is read on its own."""
    query = PREFIX + "SELECT * WHERE { ?x ex:k ?x . ?y ex:k ?y . ?a ex:k ?b }"
    with_pushdown, without_pushdown = both_ways(graph, query)
    assert with_pushdown == without_pushdown
    assert len(with_pushdown) == 5
    spy = native_spy(graph)
    run(graph, query)
    reads = [name for name in spy.names() if name.startswith("match_code")]
    assert sorted(reads) == ["match_code_chunks", "match_codes"]


@pytest.mark.parametrize("chunk_rows", [1, 7, 8_192])
def test_python_compares_where_vortex_rdf_cannot(graph, monkeypatch, chunk_rows):
    """On a vortex-rdf without ``U64Column.equal_rows`` the codes are compared
    in Python, over the same chunks."""
    monkeypatch.setattr(SETTINGS, "piece_rows", chunk_rows)
    monkeypatch.setattr(matching, "equal_rows", code_columns._equal_rows_in_python)
    for query in ("SELECT * WHERE { ?x ?p ?x }", "SELECT * WHERE { ?x ?x ?x }"):
        with_pushdown, without_pushdown = both_ways(graph, PREFIX + query, run_ordered)
        assert with_pushdown == without_pushdown
        assert with_pushdown
