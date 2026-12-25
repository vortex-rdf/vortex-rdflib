"""An aggregate over a group that holds a UNION (vortex-rdflib#80): under an
aggregate the UNION is a block, its branches solved in turn and their rows
put one after the other, so the aggregate folds codes as it does over any
block. A variable that some branch does not bind may be unbound. A join
whose right side is a UNION joins each branch to the left rows, a branch of
one pattern as a lazy join's one-pattern side. Outside an aggregate a UNION
keeps the joins over solutions. The answers are checked against
Oxigraph's."""

import pytest
from rdflib import Dataset
from tests import oracle
from tests.support import both_ways, captured_trace
from vortex_rdf import serialize_rdf

from vortex_rdflib import VortexRdflibStore, register_sparql_pushdown

_XSD = "http://www.w3.org/2001/XMLSchema#"
_INT = f"<{_XSD}integer>"

#: Reviews of three products, BSBM BI Q6's shape: each rating of a review a
#: pattern of its own. Each reviewer's ratings, and the producer's, average
#: to a number Oxigraph writes exactly.
DATA = f"""
<http://ex/p1> <http://ex/producer> <http://ex/m1> .
<http://ex/p2> <http://ex/producer> <http://ex/m1> .
<http://ex/p3> <http://ex/producer> <http://ex/m2> .
<http://ex/r1> <http://ex/reviewFor> <http://ex/p1> .
<http://ex/r2> <http://ex/reviewFor> <http://ex/p1> .
<http://ex/r3> <http://ex/reviewFor> <http://ex/p2> .
<http://ex/r4> <http://ex/reviewFor> <http://ex/p3> .
<http://ex/r1> <http://ex/reviewer> <http://ex/u1> .
<http://ex/r2> <http://ex/reviewer> <http://ex/u2> .
<http://ex/r3> <http://ex/reviewer> <http://ex/u1> .
<http://ex/r4> <http://ex/reviewer> <http://ex/u2> .
<http://ex/r1> <http://ex/rating1> "8"^^{_INT} .
<http://ex/r2> <http://ex/rating1> "4"^^{_INT} .
<http://ex/r4> <http://ex/rating1> "7"^^{_INT} .
<http://ex/r1> <http://ex/rating2> "6"^^{_INT} .
<http://ex/r2> <http://ex/rating2> "4"^^{_INT} .
<http://ex/r3> <http://ex/rating2> "10"^^{_INT} .
<http://ex/r3> <http://ex/rating3> "2"^^{_INT} .
<http://ex/r4> <http://ex/rating3> "n/a" .
<http://ex/r1> <http://ex/comment> "good" .
<http://ex/r3> <http://ex/comment> "fine" .
<http://ex/r5> <http://ex/rating1> "1"^^{_INT} <http://ex/g1> .
<http://ex/r5> <http://ex/rating2> "3"^^{_INT} <http://ex/g1> .
<http://ex/r6> <http://ex/rating1> "7"^^{_INT} <http://ex/g2> .
"""

#: 994 more reviews rated once: the first rating's pattern outnumbers a
#: producer's reviews, and the UNION of the first two ratings holds a
#: thousand rows, whose average is exact.
WIDE_DATA = DATA + "".join(
    f'<http://ex/w{i}> <http://ex/rating1> "{i % 10}"^^{_INT} .\n' for i in range(994)
)

_R1 = "{ ?r <http://ex/rating1> ?s }"
_R2 = "{ ?r <http://ex/rating2> ?s }"
_R3 = "{ ?r <http://ex/rating3> ?s }"
#: The first two ratings of the producer's reviews, as BI Q6 joins them.
_PRODUCED = "?p <http://ex/producer> <http://ex/m1> . ?r <http://ex/reviewFor> ?p ."

#: Aggregates over a group that holds a UNION, each folded over the UNION as
#: a block.
NATIVE = {
    "count": f"SELECT (COUNT(*) AS ?n) WHERE {{ {_R1} UNION {_R2} }}",
    "folds": f"""SELECT (SUM(?s) AS ?sum) (AVG(?s) AS ?avg) (MIN(?s) AS ?lo) (MAX(?s) AS ?hi)
        WHERE {{ {_R1} UNION {_R2} }}""",
    # The 4 that both ratings give r2 counts once.
    "distinct": f"""SELECT (COUNT(DISTINCT ?s) AS ?n) (SUM(DISTINCT ?s) AS ?t)
        WHERE {{ {_R1} UNION {_R2} }}""",
    # A branch twice: each row twice.
    "duplicates": f"SELECT (COUNT(*) AS ?n) (SUM(?s) AS ?t) WHERE {{ {_R1} UNION {_R1} }}",
    "grouped": f"""SELECT ?r (COUNT(*) AS ?n) (SUM(?s) AS ?t) (SAMPLE(?r) AS ?k)
        WHERE {{ {_R1} UNION {_R2} }} GROUP BY ?r""",
    # A key that one branch does not bind: its rows make the unbound key's group.
    "one-branch-key": f"""SELECT ?c (COUNT(*) AS ?n) WHERE {{
        {_R1} UNION {{ ?r <http://ex/comment> ?c }} }} GROUP BY ?c""",
    "one-branch-count": f"""SELECT (COUNT(?c) AS ?n) (COUNT(?s) AS ?m) (COUNT(*) AS ?all) WHERE {{
        {_R1} UNION {{ ?r <http://ex/comment> ?c }} }}""",
    # A sum and an average over rows that leave the variable unbound: errors,
    # where rdflib skips those rows.
    "one-branch-sum": f"""SELECT (SUM(?s) AS ?t) (AVG(?s) AS ?a) (COUNT(?s) AS ?n) WHERE {{
        {_R1} UNION {{ ?r <http://ex/comment> ?c }} }}""",
    # A UNION of three, one value not a number: the sum is an error.
    "three-branches": f"""SELECT (COUNT(*) AS ?n) (SUM(?s) AS ?t) (COUNT(DISTINCT ?s) AS ?d)
        WHERE {{ {_R1} UNION {_R2} UNION {_R3} }}""",
    "empty": """SELECT (COUNT(*) AS ?n) (SUM(?s) AS ?t) (MAX(?s) AS ?hi) WHERE {
        { ?r <http://ex/nothing> ?s } UNION { ?r <http://ex/none> ?s } }""",
    # BI Q6's inner sub-SELECT: a lazy join whose right side is the UNION.
    "joined": f"""SELECT (COUNT(*) AS ?n) (AVG(?s) AS ?avg) WHERE {{
        {_PRODUCED} {_R1} UNION {_R2} }}""",
    # The left side holds a join, so rdflib would not join the UNION lazily.
    "joined-not-lazy": f"""SELECT ?u (COUNT(*) AS ?n) (AVG(?s) AS ?avg) WHERE {{
        ?p <http://ex/producer> <http://ex/m1> .
        {{ ?r <http://ex/reviewFor> ?p ; <http://ex/reviewer> ?u }}
        {_R1} UNION {_R2} }} GROUP BY ?u""",
    "joined-filtered": f"""SELECT (COUNT(*) AS ?n) (SUM(?s) AS ?t) WHERE {{
        {_PRODUCED} {_R1} UNION {_R2} FILTER (?s > 5) }}""",
    "union-first": f"""SELECT ?u (COUNT(*) AS ?n) (SUM(?s) AS ?t) WHERE {{
        {_R1} UNION {_R2} ?r <http://ex/reviewer> ?u }} GROUP BY ?u""",
    # A conjunct over a variable both branches bind filters each branch.
    "filtered": f"SELECT (COUNT(*) AS ?n) WHERE {{ {_R1} UNION {_R2} FILTER (?s > 5) }}",
    # One over a variable one branch binds drops the other branch's rows.
    "filtered-one-branch": f"""SELECT (COUNT(*) AS ?n) WHERE {{
        {_R1} UNION {{ ?r <http://ex/comment> ?c }} FILTER (?s > 5) }}""",
    # An equality one branch's patterns join on, which every row of theirs
    # passes, and the other's VALUES table does not: (p1, p2) fails it.
    "filtered-equality": """SELECT (COUNT(*) AS ?n) (COUNT(DISTINCT ?m) AS ?k) WHERE {
        { ?r <http://ex/reviewFor> ?p . ?q <http://ex/producer> ?m }
        UNION { VALUES (?p ?q) { (<http://ex/p1> <http://ex/p1>) (<http://ex/p1> <http://ex/p2>) } }
        FILTER (?p = ?q) }""",
    "filter-in-branch": f"""SELECT (COUNT(*) AS ?n) WHERE {{
        {{ ?r <http://ex/rating1> ?s FILTER (?s > 5) }} UNION {_R2} }}""",
    # A cross product, folded per reviewer row: the UNION shares no variable
    # with the patterns that bind the group key.
    "product-branch": """SELECT ?u (COUNT(*) AS ?n) (SUM(?s) AS ?t) WHERE {
        ?r <http://ex/reviewer> ?u .
        { ?x <http://ex/rating1> ?s } UNION { ?x <http://ex/rating2> ?s } } GROUP BY ?u""",
    "group-branch": """SELECT ?u (COUNT(*) AS ?n) WHERE {
        { ?r <http://ex/rating1> ?s ; <http://ex/reviewer> ?u }
        UNION { ?r <http://ex/comment> ?c ; <http://ex/reviewer> ?u } } GROUP BY ?u""",
    "values-branch": f"""SELECT (COUNT(*) AS ?n) (SUM(?s) AS ?t) WHERE {{
        {_R1} UNION {{ VALUES ?s {{ 100 }} }} }}""",
    "optional-branch": f"""SELECT (COUNT(?c) AS ?n) (COUNT(*) AS ?m) WHERE {{
        {{ ?r <http://ex/rating1> ?s OPTIONAL {{ ?r <http://ex/comment> ?c }} }} UNION {_R2} }}""",
    "sub-select-branch": f"""SELECT (COUNT(*) AS ?n) (MAX(?s) AS ?hi) WHERE {{
        {{ SELECT ?s WHERE {{ ?r <http://ex/rating1> ?s }} ORDER BY ?s LIMIT 2 }}
        UNION {_R2} }}""",
    # A UNION as an OPTIONAL's right side, and as a MINUS's: r1 and r3 have
    # a comment, r3 and r4 a third rating.
    "optional-union": """SELECT (COUNT(*) AS ?n) (COUNT(?c) AS ?m) WHERE {
        ?r <http://ex/reviewer> ?u
        OPTIONAL { { ?r <http://ex/comment> ?c } UNION { ?r <http://ex/rating3> ?c } } }""",
    "minus-union": """SELECT (COUNT(*) AS ?n) (SAMPLE(?r) AS ?k) WHERE {
        ?r <http://ex/reviewer> ?u
        MINUS { { ?r <http://ex/comment> ?c } UNION { ?r <http://ex/rating3> ?c } } }""",
    "named-graph": f"""SELECT (COUNT(*) AS ?n) (SUM(?s) AS ?t) WHERE {{
        GRAPH <http://ex/g1> {{ {_R1} UNION {_R2} }} }}""",
    "graph-variable": f"""SELECT ?g (COUNT(*) AS ?n) (SUM(?s) AS ?t) WHERE {{
        GRAPH ?g {{ {_R1} UNION {_R2} }} }} GROUP BY ?g""",
    "having": f"""SELECT ?u (AVG(?s) AS ?a) WHERE {{
        {_R1} UNION {_R2} ?r <http://ex/reviewer> ?u }} GROUP BY ?u HAVING (AVG(?s) > 5)""",
    # A join key one branch leaves unbound joins every row of the other side
    # (vortex-rdflib#85).
    "unbound-join-key": f"""SELECT (COUNT(*) AS ?n) WHERE {{
        {_R1} UNION {{ ?x <http://ex/rating2> ?s }} ?r <http://ex/reviewer> ?u }}""",
}

#: Aggregates whose UNION is no block, answered by rdflib's evaluator.
RDFLIB = {
    # A BIND is no block.
    "bind-branch": f"SELECT (COUNT(*) AS ?n) WHERE {{ {_R1} UNION {{ BIND (3 AS ?s) }} }}",
    # Under GRAPH ?g, a branch with no pattern is the same in every graph:
    # SPARQL (§18.6) joins its row with each graph, as rdflib does, where
    # Oxigraph leaves the graph unbound.
    "graph-values-branch": f"""SELECT ?g (COUNT(*) AS ?n) WHERE {{
        GRAPH ?g {{ {_R1} UNION {{ VALUES ?s {{ 1 }} }} }} }} GROUP BY ?g""",
}

#: BSBM BI Q6 over the reviews: each reviewer whose ratings average over the
#: producer's, as floats.
Q6 = f"""PREFIX xsd: <{_XSD}>
SELECT ?u (AVG(xsd:float(?s)) AS ?ua) WHERE {{
    {{ SELECT (AVG(xsd:float(?s)) AS ?avg) WHERE {{ {_PRODUCED} {_R1} UNION {_R2} }} }}
    {_PRODUCED} ?r <http://ex/reviewer> ?u .
    {_R1} UNION {_R2}
}} GROUP BY ?u HAVING (AVG(xsd:float(?s)) > MIN(?avg) * 1.1)"""


def _serialized(tmp_path_factory, data: str) -> str:
    directory = tmp_path_factory.mktemp("union-aggregates")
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


def _rows(dataset: Dataset, sparql: str) -> list[tuple]:
    return sorted(
        tuple("" if term is None else term.n3() for term in row) for row in dataset.query(sparql)
    )


def _traced(monkeypatch, capsys, dataset: Dataset, sparql: str) -> list[dict]:
    """The query's trace."""
    monkeypatch.setenv("VORTEX_RDF_TRACE_QUERY", "1")
    register_sparql_pushdown()
    capsys.readouterr()
    _rows(dataset, sparql)
    return captured_trace(capsys)


def _handed_back(trace: list[dict]) -> list[str]:
    return [e["algebra_node"] for e in trace if e["event"] == "eval_part_fallback"]


def _unions(trace: list[dict]) -> list[dict]:
    """The UNION blocks the trace reports solved."""
    return [
        e for e in trace if e["event"] == "block_operator_complete" and e["operator"] == "Union"
    ]


@pytest.mark.parametrize("in_memory", [False, True], ids=["file", "mem"])
@pytest.mark.parametrize("sparql", NATIVE.values(), ids=NATIVE.keys())
def test_answers_as_sparql_does(quads_file, in_memory, sparql):
    assert _rows(_dataset(quads_file, in_memory), sparql) == oracle.query_rows(DATA, sparql)


@pytest.mark.parametrize("in_memory", [False, True], ids=["file", "mem"])
@pytest.mark.parametrize("sparql", NATIVE.values(), ids=NATIVE.keys())
def test_answers_as_sparql_does_over_wide_data(wide_file, in_memory, sparql):
    assert _rows(_dataset(wide_file, in_memory), sparql) == oracle.query_rows(WIDE_DATA, sparql)


@pytest.mark.parametrize("sparql", NATIVE.values(), ids=NATIVE.keys())
def test_the_union_is_a_block_of_the_aggregate(quads_file, monkeypatch, capsys, sparql):
    trace = _traced(monkeypatch, capsys, _dataset(quads_file), sparql)
    assert "AggregateJoin" not in _handed_back(trace)


@pytest.mark.parametrize("sparql", RDFLIB.values(), ids=RDFLIB.keys())
def test_other_unions_stay_rdflibs(quads_file, monkeypatch, capsys, sparql):
    """Their aggregate is rdflib's, and so is the answer."""
    dataset = _dataset(quads_file)
    with_pushdown, without = both_ways(dataset, sparql, runner=_rows)
    assert with_pushdown == without
    trace = _traced(monkeypatch, capsys, dataset, sparql)
    assert "AggregateJoin" in _handed_back(trace)


def test_three_branches_are_one_block(quads_file, monkeypatch, capsys):
    """A UNION of three is solved as one block of three branches, their rows
    one after the other."""
    trace = _traced(monkeypatch, capsys, _dataset(quads_file), NATIVE["three-branches"])
    assert [(e["rows"], e["columns"]) for e in _unions(trace)] == [(8, 2)]


@pytest.mark.parametrize("in_memory", [False, True], ids=["file", "mem"])
def test_each_branch_meets_the_left_rows(wide_file, monkeypatch, capsys, in_memory):
    """Each branch of the right side joins the producer's three reviews as a
    lazy join's one-pattern side would: the first rating's pattern, over a
    hundred times as large, is probed for each review, and the second's
    matched whole."""
    trace = _traced(monkeypatch, capsys, _dataset(wide_file, in_memory), NATIVE["joined"])
    plans = [e for e in trace if e["event"] == "join_plan_complete"]
    assert [(e["strategy"], e["input_rows"], e["native_probe_call_count"]) for e in plans] == [
        ("probe", 3, 3),
        ("hash", 3, 0),
    ]
    assert "AggregateJoin" not in _handed_back(trace)


def test_bsbm_q6_answers_as_sparql_does(quads_file, monkeypatch, capsys):
    """BI Q6's two aggregates, each over a join into the UNION, are folded,
    and the reviewer's average is Oxigraph's: an ``xsd:float``, where
    rdflib's evaluator makes an average of floats an ``xsd:double``. Oxigraph
    writes a whole float without a fraction."""
    dataset = _dataset(quads_file)
    answers = [(str(u), str(avg.datatype), float(avg)) for u, avg in dataset.query(Q6)]
    assert answers == [("http://ex/u1", f"{_XSD}float", 8.0)]
    assert oracle.query_rows(DATA, Q6) == [("<http://ex/u1>", f'"8"^^<{_XSD}float>')]
    trace = _traced(monkeypatch, capsys, dataset, Q6)
    assert "AggregateJoin" not in _handed_back(trace)


def test_a_union_outside_an_aggregate_keeps_the_joins_over_solutions(
    quads_file, monkeypatch, capsys
):
    """The same join with no aggregate over it is narrowed over rdflib's
    rows: under a LIMIT those read the left side a batch at a time."""
    sparql = f"SELECT ?r ?s WHERE {{ {_PRODUCED} {_R1} UNION {_R2} }}"
    dataset = _dataset(quads_file)
    assert _rows(dataset, sparql) == oracle.query_rows(DATA, sparql)
    trace = _traced(monkeypatch, capsys, dataset, sparql)
    assert _unions(trace) == []
    assert [e["lazy"] for e in trace if e["event"] == "join_right_narrowed"] == [True]
