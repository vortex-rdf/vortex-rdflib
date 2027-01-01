"""COUNTs over a join counted, not built: a join whose last pattern binds
nothing the aggregate reads weighs each row it joins by the rows it would
make — its probes' native counts, or the match's tally per key — and the
aggregate adds the weights. Where only the rows tell, the rows are built as
before."""

import pytest
from rdflib import Dataset, Graph, Literal, URIRef
from tests.corpus import PROBE_MULTIPLICITY, PROBE_QUADS
from tests.join_corpus import KEEP_SCAN_MULTIPLICITY, KEEP_SCAN_QUADS
from tests.support import both_ways, native_spy, row_key, run, store_file
from vortex_rdf import serialize_rdf

import vortex_rdflib.pushdown as pd
from vortex_rdflib import VortexRdflibStore, register_sparql_pushdown
from vortex_rdflib.open_file import OpenFile
from vortex_rdflib.settings import SETTINGS

EX = "http://ex.org/"
#: Three of the four objects every 1,000 subjects spread over, and one the
#: store lacks.
_OBJECTS = f"<{EX}o0> <{EX}o1> <{EX}o2> <{EX}absent>"
_JOIN = f"VALUES ?o {{ {_OBJECTS} }} ?s <{EX}big> ?o"

_INDEXES = [None, "secondary-by-copy", "secondary-by-reference"]


def _big_graph(tmp_path, index, in_memory) -> Graph:
    """1,000 subjects, each with one of four objects (250 apiece), and an
    anchor on two of them."""
    lines = [f"<{EX}s{i}> <{EX}big> <{EX}o{i % 4}> .\n" for i in range(1000)]
    lines += [f'<{EX}s{i}> <{EX}rare> "anchor" .\n' for i in (0, 5)]
    path = store_file(tmp_path, lines, indexes=[] if index is None else [index])
    return Graph(store=VortexRdflibStore(path, in_memory=in_memory))


def _recording(monkeypatch, module, name, calls) -> None:
    """``module.name``, appending ``name`` to ``calls`` as it is called."""
    original = getattr(module, name)

    def record(*args, **kwargs):
        calls.append(name)
        return original(*args, **kwargs)

    monkeypatch.setattr(module, name, record)


def _row_builders(monkeypatch) -> list:
    """Record the calls that build a join's rows: a probe join's, and the
    block join's over a matched side."""
    built: list = []
    _recording(monkeypatch, pd.probes, "_probe_join", built)
    _recording(monkeypatch, pd.relation, "_join", built)
    return built


@pytest.mark.parametrize("in_memory", [False, True], ids=["file", "mem"])
@pytest.mark.parametrize("index", _INDEXES)
@pytest.mark.parametrize(
    "head, tail, expected",
    [
        ("(COUNT(*) AS ?n)", "", [(Literal(750),)]),
        (
            "?o (COUNT(*) AS ?n)",
            "GROUP BY ?o",
            [(URIRef(f"{EX}o{k}"), Literal(250)) for k in range(3)],
        ),
        ("(COUNT(?o) AS ?n) (COUNT(*) AS ?m)", "", [(Literal(750), Literal(750))]),
    ],
    ids=["count", "grouped", "count-bound"],
)
def test_a_count_over_a_values_join_builds_no_row(
    tmp_path, monkeypatch, in_memory, index, head, tail, expected
):
    """The objects are joined to a 1,000-row predicate. With an index each
    is counted natively and no row is matched; without one, the keep-scan's
    match is tallied per object. By reference, each count checks the
    predicate on every row of its object's run, and the three go through
    one batch call, on a file and in memory. No join row is built either
    way, and the answer is rdflib's."""
    graph = _big_graph(tmp_path, index, in_memory)
    sparql = f"SELECT {head} WHERE {{ {_JOIN} }} {tail}"
    built = _row_builders(monkeypatch)
    spy = native_spy(graph)
    register_sparql_pushdown()
    answer = run(graph, sparql)
    assert not built
    matches = [name for name in spy.names() if name.startswith("match_codes")]
    counts = [kwargs.get("limit") for name, kwargs in spy.calls if name == "count_quads"]
    batches = [
        [probe.get("limit") if isinstance(probe, dict) else None for probe in args[0]]
        for (name, _), args in zip(spy.calls, spy.args, strict=True)
        if name == "count_quads_many"
    ]
    if index is None:
        assert matches == ["match_codes"]
    else:
        assert not matches
        # The step's own count, capped, then one uncapped count per object
        # the store holds.
        expected_counts = {
            "secondary-by-copy": ([401, None, None, None], []),
            "secondary-by-reference": ([401], [[None, None, None]]),
        }
        assert (counts, batches) == expected_counts[index]
    assert answer == sorted(expected, key=row_key)
    assert both_ways(graph, sparql) == (answer, answer)


@pytest.mark.parametrize("in_memory", [False, True], ids=["file", "mem"])
def test_a_count_of_an_object_alone_is_its_run_length(tmp_path, monkeypatch, in_memory):
    """With the predicate free, a count by reference of an object's rows is
    its run's length, read nowhere: the three objects the store holds are
    counted by plain calls, on a file and in memory, and the answer is
    rdflib's."""
    graph = _big_graph(tmp_path, "secondary-by-reference", in_memory)
    sparql = f"SELECT (COUNT(*) AS ?n) WHERE {{ VALUES ?o {{ {_OBJECTS} }} ?s ?p ?o }}"
    built = _row_builders(monkeypatch)
    spy = native_spy(graph)
    register_sparql_pushdown()
    answer = run(graph, sparql)
    assert not built
    counts = [
        kwargs.get("limit")
        for (name, kwargs), args in zip(spy.calls, spy.args, strict=True)
        if name == "count_quads" and args[2] is not None
    ]
    assert counts == [None, None, None]
    assert "count_quads_many" not in spy.names()
    assert answer == [(Literal(750),)]
    assert both_ways(graph, sparql) == (answer, answer)


@pytest.mark.parametrize("in_memory", [False, True], ids=["file", "mem"])
@pytest.mark.parametrize("index", _INDEXES)
@pytest.mark.parametrize(
    "sparql",
    [
        # Repeated rows of the left side each join.
        f"SELECT (COUNT(*) AS ?n) WHERE {{ VALUES ?o {{ <{EX}o0> <{EX}o0> <{EX}o1> }} "
        f"?s <{EX}big> ?o }}",
        # Keeps: a code range rides each count; a code column, and a test
        # only the rows can pass, make the probes' rows (a keep-scan's match
        # takes them before its tally).
        f'SELECT (COUNT(*) AS ?n) WHERE {{ {_JOIN} FILTER(STRSTARTS(STR(?s), "{EX}s1")) }}',
        f"SELECT (COUNT(*) AS ?n) WHERE {{ {_JOIN} FILTER(?s IN (<{EX}s0>, <{EX}s4>, <{EX}s1>)) }}",
        f'SELECT (COUNT(*) AS ?n) WHERE {{ {_JOIN} FILTER(STRENDS(STR(?s), "7")) }}',
        f"SELECT ?o (COUNT(*) AS ?n) WHERE {{ {_JOIN} FILTER(?o != <{EX}o1>) }} GROUP BY ?o",
        # What the aggregate reads of the last pattern's variables: its rows.
        f"SELECT (COUNT(?s) AS ?n) WHERE {{ {_JOIN} }}",
        f"SELECT (COUNT(DISTINCT ?s) AS ?n) WHERE {{ {_JOIN} }}",
        f"SELECT (COUNT(DISTINCT ?o) AS ?n) WHERE {{ {_JOIN} }}",
        f"SELECT (COUNT(DISTINCT *) AS ?n) WHERE {{ {_JOIN} }}",
        f"SELECT ?s (COUNT(*) AS ?n) WHERE {{ {_JOIN} }} GROUP BY ?s",
        # A left join's rows. (rdflib drops a VALUES row the right side does
        # not match: see `_VALUES_RECHECK` in tests/divergences.py.)
        f"SELECT (COUNT(*) AS ?n) WHERE {{ VALUES ?o {{ <{EX}o0> <{EX}o1> <{EX}o2> }} "
        f"OPTIONAL {{ ?s <{EX}big> ?o }} }}",
        # A BGP whose last step probes from its anchor.
        f'SELECT (COUNT(*) AS ?n) WHERE {{ ?s <{EX}rare> "anchor" . ?s <{EX}big> ?o }}',
        f'SELECT ?s (COUNT(*) AS ?n) WHERE {{ ?s <{EX}rare> "anchor" . ?s <{EX}big> ?o }} '
        "GROUP BY ?s",
        # The repeated variable of the last pattern binds it twice.
        f"SELECT (COUNT(*) AS ?n) WHERE {{ VALUES ?p {{ <{EX}big> }} ?s ?p ?s }}",
        # A join with nothing left to bind counts its rows once.
        f"SELECT (COUNT(*) AS ?n) WHERE {{ VALUES (?s ?o) {{ (<{EX}s0> <{EX}o0>) "
        f"(<{EX}s1> <{EX}o0>) (<{EX}s1> <{EX}o1>) }} ?s <{EX}big> ?o }}",
    ],
)
def test_a_count_over_a_join_answers_as_rdflib(tmp_path, index, in_memory, sparql):
    """Counted or built, the answer is the rows' count."""
    graph = _big_graph(tmp_path, index, in_memory)
    with_pushdown, without_pushdown = both_ways(graph, sparql)
    assert with_pushdown == without_pushdown


def test_a_bgp_counts_its_last_probe_step(tmp_path, monkeypatch):
    """The anchor's two subjects probe the 1,000-row predicate, which the
    BGP's last step counts per subject instead of matching."""
    graph = _big_graph(tmp_path, None, False)
    sparql = f'SELECT (COUNT(*) AS ?n) WHERE {{ ?s <{EX}rare> "anchor" . ?s <{EX}big> ?o }}'
    built = _row_builders(monkeypatch)
    spy = native_spy(graph)
    register_sparql_pushdown()
    answer = run(graph, sparql)
    assert not built
    probes = [
        kwargs.get("limit")
        for (name, kwargs), args in zip(spy.calls, spy.args, strict=True)
        if name == "count_quads" and args[0] is not None
    ]
    assert probes == [None, None]
    assert spy.names().count("match_codes") == 1  # the anchor
    assert answer == [(Literal(2),)]
    assert both_ways(graph, sparql) == (answer, answer)


@pytest.fixture(scope="module")
def multiplicity_vortex(tmp_path_factory):
    d = tmp_path_factory.mktemp("count-join-multiplicity")
    nq = d / "probe.nq"
    nq.write_text(PROBE_QUADS + KEEP_SCAN_QUADS, encoding="utf-8")
    out = d / "probe.vortex"
    serialize_rdf(str(nq), str(out), layout="dictionary", format="nquads")
    return out


def _counted(sparql: str) -> str:
    """A multiplicity case's query as a COUNT of its rows."""
    select, where = sparql.split(" WHERE ", 1)
    return select[: select.index("SELECT")] + "SELECT (COUNT(*) AS ?n) WHERE " + where


#: The multiplicity cases, and a last pattern with a new variable over the
#: union default graph, whose triples several graphs hold.
_MULTIPLICITY = {
    **{case: PROBE_MULTIPLICITY[case][:2] for case in PROBE_MULTIPLICITY},
    **{case: KEEP_SCAN_MULTIPLICITY[case][:2] for case in KEEP_SCAN_MULTIPLICITY},
    "new-variable": (True, "PREFIX : <http://ex/> SELECT ?s WHERE { ?s :q :x . ?s :p ?o }"),
    "new-variable-group": (
        True,
        "PREFIX : <http://ex/> SELECT ?s WHERE { { ?s :q :x } { ?s :p ?o } }",
    ),
    "new-variable-graph": (
        True,
        "PREFIX : <http://ex/> SELECT ?s WHERE { GRAPH ?g { ?s :q :x . ?s :p ?o } }",
    ),
}


@pytest.mark.parametrize("in_memory", [False, True], ids=["file", "mem"])
@pytest.mark.parametrize("route", ["probe", "keep_scan", "hash"])
@pytest.mark.parametrize("case", _MULTIPLICITY)
def test_a_count_keeps_the_multiplicity_rdflib_reads(
    multiplicity_vortex, monkeypatch, case, route, in_memory
):
    """Each multiplicity case's rows counted, probed per row, keep-scanned
    or hash-joined: a triple once per graph that holds it, once in the union
    default graph however many hold it."""
    union, sparql = _MULTIPLICITY[case]
    monkeypatch.setattr(SETTINGS, "probe_fanout", 100 if route == "hash" else 0)
    if route == "keep_scan":
        monkeypatch.setattr(OpenFile, "point_lookup", lambda opened, n3: False)
    store = VortexRdflibStore(str(multiplicity_vortex), in_memory=in_memory)
    dataset = Dataset(store=store, default_union=union)
    with_pushdown, without_pushdown = both_ways(dataset, _counted(sparql))
    assert with_pushdown == without_pushdown
