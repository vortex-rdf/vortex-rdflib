"""FILTER (NOT) EXISTS probes, counts capped at one row, sent by what each
reads. Through a ``secondary-by-reference`` index, a probe binding
predicate and object checks one on the rows of the other's run, read from
the base at their ids, until one passes (on vortex-rdf 0.16, the run's
first 4,096 rows before the cap can stop it: vortex-rdf/vortex-rdf#252), so
the probes go through one ``count_quads_many`` call, as reads by reference
do. A probe of the object alone takes its run's length, and a
``secondary-by-copy`` run answers from its own order: those stay plain
calls, however many."""

import pytest
from rdflib import Graph, URIRef
from tests.support import both_ways, native_spy, row_key, run, store_file

from vortex_rdflib import VortexRdflibStore, register_sparql_pushdown

EX = "http://ex.org/"
#: Three of the four objects 1,000 subjects spread over, and one the store
#: lacks, which is never probed: three probes, the fewest a batch by
#: reference takes in memory.
_OBJECTS = f"<{EX}o0> <{EX}o1> <{EX}o2> <{EX}absent>"
_PRESENT = [(URIRef(f"{EX}o{k}"),) for k in range(3)]
_ABSENT = [(URIRef(f"{EX}absent"),)]


def _big_graph(tmp_path, index, in_memory) -> Graph:
    """1,000 subjects, each with one of four objects (250 apiece)."""
    lines = [f"<{EX}s{i}> <{EX}big> <{EX}o{i % 4}> .\n" for i in range(1000)]
    path = store_file(tmp_path, lines, indexes=[index])
    return Graph(store=VortexRdflibStore(path, in_memory=in_memory))


def _filtered(kind: str, pattern: str) -> str:
    """The objects that pass ``FILTER <kind> { <pattern> }``."""
    return f"SELECT ?o WHERE {{ VALUES ?o {{ {_OBJECTS} }} FILTER {kind} {{ {pattern} }} }}"


def _counts(spy) -> tuple[list, list]:
    """The plain ``count_quads`` calls' limits, and each
    ``count_quads_many`` call's probes' limits."""
    plain = [kwargs.get("limit") for name, kwargs in spy.calls if name == "count_quads"]
    batches = [
        [probe.get("limit") if isinstance(probe, dict) else None for probe in args[0]]
        for (name, _), args in zip(spy.calls, spy.args, strict=True)
        if name == "count_quads_many"
    ]
    return plain, batches


@pytest.mark.parametrize("in_memory", [False, True], ids=["file", "mem"])
@pytest.mark.parametrize("index", ["secondary-by-copy", "secondary-by-reference"])
@pytest.mark.parametrize(
    "kind, expected", [("EXISTS", _PRESENT), ("NOT EXISTS", _ABSENT)], ids=["exists", "not"]
)
def test_exists_probes_binding_predicate_and_object(tmp_path, in_memory, index, kind, expected):
    """Each object the store holds is probed with ``?s <big> ?o``, capped at
    one row. By reference, the three probes go through one batch call, on a
    file and in memory; by copy, through plain calls. The answer is
    rdflib's either way."""
    graph = _big_graph(tmp_path, index, in_memory)
    sparql = _filtered(kind, f"?s <{EX}big> ?o")
    spy = native_spy(graph)
    register_sparql_pushdown()
    answer = run(graph, sparql)
    # The step's own count, capped at 4 × probe_fanout + 1, then one probe
    # per object the store holds.
    sent = {"secondary-by-copy": ([401, 1, 1, 1], []), "secondary-by-reference": ([401], [[1] * 3])}
    assert _counts(spy) == sent[index]
    assert answer == sorted(expected, key=row_key)
    assert both_ways(graph, sparql) == (answer, answer)


@pytest.mark.parametrize("in_memory", [False, True], ids=["file", "mem"])
@pytest.mark.parametrize(
    "kind, expected", [("EXISTS", _PRESENT), ("NOT EXISTS", _ABSENT)], ids=["exists", "not"]
)
def test_exists_probes_of_an_object_alone_are_plain_calls(tmp_path, in_memory, kind, expected):
    """With the predicate free, a capped count by reference of an object's
    rows takes its run's length, and the three probes stay plain calls, on
    a file and in memory. The answer is rdflib's."""
    graph = _big_graph(tmp_path, "secondary-by-reference", in_memory)
    sparql = _filtered(kind, "?s ?p ?o")
    spy = native_spy(graph)
    register_sparql_pushdown()
    answer = run(graph, sparql)
    assert _counts(spy) == ([401, 1, 1, 1], [])
    assert answer == sorted(expected, key=row_key)
    assert both_ways(graph, sparql) == (answer, answer)
