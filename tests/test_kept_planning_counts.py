"""Planning counts narrowed by each pattern's native keep
(``SETTINGS.kept_counts``, vortex-rdf 0.17 on), exactly and memoized by the
pattern and its keep, where the native layer settles the keep without testing
rows one by one: a bound subject's rows, or a ``secondary-by-copy`` run that
no subject range narrows. Elsewhere the pattern is counted without its keep."""

import pytest
from rdflib import Graph
from tests.support import file_codes, native_spy, run, store_file, trace_events

import vortex_rdflib.pushdown as pd
from vortex_rdflib import VortexRdflibStore, register_sparql_pushdown, settings
from vortex_rdflib.settings import SETTINGS

EX = "http://ex.org/"
#: 300 subjects, ten for each of 30 objects of ``<p>``, and 200 of them with
#: a ``<q>`` value.
_LINES = [f"<{EX}s{i}> <{EX}p> <{EX}o{i % 30}> .\n" for i in range(300)] + [
    f'<{EX}s{i}> <{EX}q> "v{i}" .\n' for i in range(200)
]
_INDEXES = [(), ("secondary-by-copy",), ("secondary-by-reference",)]
_IDS = ["none", "by-copy", "by-reference"]
_RESIDENCY = pytest.mark.parametrize("in_memory", [False, True], ids=["file", "mem"])


def _graph(tmp_path, indexes, in_memory) -> Graph:
    path = store_file(tmp_path, _LINES, indexes=list(indexes))
    return Graph(store=VortexRdflibStore(path, in_memory=in_memory))


def _query(objects: int) -> str:
    """``?s <p> ?o`` narrowed to ``objects`` objects (ten rows each) by an
    ``IN`` filter, joined to ``?s <q> ?z`` (200 rows)."""
    listed = ", ".join(f"<{EX}o{k}>" for k in range(objects))
    return f"SELECT ?s ?z WHERE {{ ?s <{EX}p> ?o . ?s <{EX}q> ?z . FILTER(?o IN ({listed})) }}"


def _plan(graph, sparql, monkeypatch, capsys) -> tuple:
    """The seed's pattern index, estimate and matched rows; ``<p>``'s
    estimate, as its seed or its join step planned it; and the rows."""
    register_sparql_pushdown()
    monkeypatch.setenv("VORTEX_RDF_TRACE_QUERY", "1")
    rows = run(graph, sparql)
    events = trace_events(capsys.readouterr().err)
    seed = next(e for e in events if e["event"] == "bgp_seed_complete")
    p = next(
        e["estimated_rows"]
        for e in events
        if e["event"] in ("bgp_seed_complete", "bgp_join_step_complete")
        and e["original_pattern_index"] == 0
    )
    return (seed["original_pattern_index"], seed["estimated_rows"], seed["matched_rows"]), p, rows


@_RESIDENCY
@pytest.mark.parametrize("objects", [2, 15])
def test_a_keep_a_copy_run_settles_is_planned_at_its_kept_count(
    tmp_path, monkeypatch, capsys, objects, in_memory
):
    """Two objects keep 20 of ``<p>``'s 300 rows, fifteen keep 150: counted
    exactly with its keep through the ``secondary-by-copy`` run, the pattern
    seeds the plan at those rows, past the planner's small/large split too.
    Counted without it, ``<q>``'s 200 rows seed it. The rows, the subjects of
    those with a ``<q>`` value, are the same."""
    graph = _graph(tmp_path, ("secondary-by-copy",), in_memory)
    monkeypatch.setattr(SETTINGS, "kept_counts", True)
    kept, _, rows = _plan(graph, _query(objects), monkeypatch, capsys)
    assert kept == (0, objects * 10, objects * 10)
    monkeypatch.setattr(SETTINGS, "kept_counts", False)
    unkept, p, unkept_rows = _plan(graph, _query(objects), monkeypatch, capsys)
    assert unkept == (1, 200, 200) and p == 300
    assert len(rows) == objects * 7 and rows == unkept_rows


@_RESIDENCY
@pytest.mark.parametrize("indexes", [(), ("secondary-by-reference",)], ids=["none", "by-reference"])
def test_a_keep_that_tests_rows_is_planned_unkept(
    tmp_path, monkeypatch, capsys, indexes, in_memory
):
    """Without a ``secondary-by-copy`` run, a count narrowed by the keep on
    ``?o`` would test ``<p>``'s rows one by one, a scan's or each read by
    reference: the pattern is planned at its 300 unkept rows, and ``<q>``'s
    200 seed the plan, as without kept counts."""
    graph = _graph(tmp_path, indexes, in_memory)
    monkeypatch.setattr(SETTINGS, "kept_counts", True)
    seed, p, rows = _plan(graph, _query(2), monkeypatch, capsys)
    assert seed == (1, 200, 200) and p == 300
    assert len(rows) == 14


def _kept_counts(spy) -> list:
    """The ``count_quads`` calls a keep narrows: their limits."""
    return [
        kwargs.get("limit")
        for name, kwargs in spy.calls
        if name == "count_quads" and "keep" in kwargs
    ]


def _codes(store, *names) -> list:
    encode = file_codes(store).term_dict.encode
    return sorted(encode(f"<{EX}{name}>") for name in names)


def test_kept_counts_are_memoized_by_pattern_and_keep(tmp_path, monkeypatch):
    """Two patterns of one quad pattern, each narrowed by its own keep, are
    counted once each, with their keeps; a pattern counted again is not."""
    graph = _graph(tmp_path, ("secondary-by-copy",), False)
    monkeypatch.setattr(SETTINGS, "kept_counts", True)
    store = graph.store
    spy = native_spy(graph)
    (p,) = _codes(store, "p")
    one = pd.matching.Pattern(n3=(None, p, None, None), varpos={"s": (0,), "o": (2,)})
    two = pd.matching.Pattern(n3=(None, p, None, None), varpos={"t": (0,), "u": (2,)})
    pd.matching._set_native_keep(one, 2, pd.matching.U64Column(_codes(store, "o0", "o1")))
    pd.matching._set_native_keep(
        two, 2, pd.matching.U64Column(_codes(store, *(f"o{k}" for k in range(5))))
    )
    counts: dict = {}
    assert pd.matching._count_pattern(store, one, counts) == 20
    assert pd.matching._count_pattern(store, two, counts) == 50
    assert pd.matching._count_pattern(store, one, counts) == 20
    assert _kept_counts(spy) == [None, None]


@pytest.mark.parametrize("indexes", _INDEXES, ids=_IDS)
def test_a_bound_subjects_keep_is_counted_exactly(tmp_path, monkeypatch, indexes):
    """A bound subject's rows settle a keep on every layout: ``<s0> <p> ?o``
    kept to ``o0`` counts its one row, and kept to ``o1`` none."""
    graph = _graph(tmp_path, indexes, False)
    monkeypatch.setattr(SETTINGS, "kept_counts", True)
    store = graph.store
    spy = native_spy(graph)
    s, p = _codes(store, "s0")[0], _codes(store, "p")[0]
    for kept, expected in (("o0", 1), ("o1", 0)):
        pat = pd.matching.Pattern(n3=(s, p, None, None), varpos={"o": (2,)})
        pd.matching._set_native_keep(pat, 2, pd.matching.U64Column(_codes(store, kept)))
        assert pd.matching._count_pattern(store, pat, {}) == expected
    assert _kept_counts(spy) == [None, None]


@pytest.mark.parametrize(
    "indexes", [("secondary-by-copy",), ("secondary-by-reference",)], ids=_IDS[1:]
)
def test_a_subject_range_is_planned_unkept(tmp_path, monkeypatch, indexes):
    """A subject range tests every row of a run, a copy's or one read by
    reference, capped or not (vortex-rdf/vortex-rdf#326): such a pattern is
    counted without its keep."""
    graph = _graph(tmp_path, indexes, False)
    monkeypatch.setattr(SETTINGS, "kept_counts", True)
    store = graph.store
    spy = native_spy(graph)
    (p,) = _codes(store, "p")
    subjects = _codes(store, *(f"s{i}" for i in range(300)))
    pat = pd.matching.Pattern(n3=(None, p, None, None), varpos={"s": (0,), "o": (2,)})
    pd.matching._set_native_keep(pat, 0, (subjects[0], subjects[9] + 1))
    assert pd.matching._count_pattern(store, pat, {}) == 300
    assert _kept_counts(spy) == []


@pytest.mark.parametrize(
    ("version", "expected"), [("0.16.0", False), ("0.17.0", True), ("0.18.1", True)]
)
def test_kept_counts_follow_the_native_version(monkeypatch, version, expected):
    """Planning counts take the keep from vortex-rdf 0.17 on, which counts a
    keep through a ``secondary-by-copy`` run in about the time it counts the
    pattern."""
    import vortex_rdf

    monkeypatch.setattr(vortex_rdf, "__version__", version)
    assert settings.Settings().kept_counts is expected
