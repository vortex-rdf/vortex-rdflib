"""A block's join with a side it matched whole, paired on the side's key
column natively (vortex-rdflib#91).

A lazy join's side of one pattern that holds too few rows to probe is
matched whole (``hash``), and so is each branch of such a UNION. The block
joined it as rows: a Python tuple per matched row and a dict over them. A
columnar side that shares one variable with the left rows, bound in every
row of both, is now joined on its key column: ``join_indices`` pairs the
left rows' key codes with it, and the side's other columns are gathered by
those pairs. BSBM BI Q6 joins a producer's reviews so with a UNION of four
rating patterns. Only the key column is native, so the left rows' other
values may be unbound, or terms outside the dictionary. The answers are
checked against Oxigraph's."""

import pytest
from rdflib import Dataset
from tests import oracle
from tests.support import captured_trace
from vortex_rdf import serialize_rdf

from vortex_rdflib import VortexRdflibStore, register_sparql_pushdown
from vortex_rdflib.pushdown import relation

EX = "http://ex/"
_INT = "<http://www.w3.org/2001/XMLSchema#integer>"


def _triple(s: str, p: str, o: str, graph: str = "") -> str:
    o = o if o.startswith('"') else f"<{EX}{o}>"
    return f"<{EX}{s}> <{EX}{p}> {o}{f' <{EX}{graph}>' if graph else ''} .\n"


#: Products by two producers, their reviews, the reviewers and the ratings
#: — r3 has two rating1 scores, r4 none, r5 only a rating2 — and comments
#: on some reviews. g1 holds two reviews of its own.
DATA = "".join(
    [
        *(_triple(p, "producer", m) for p, m in (("p1", "m1"), ("p2", "m1"), ("p3", "m2"))),
        *(_triple(p, "type", "Product") for p in ("p1", "p2", "p3", "p4")),
        *(
            _triple(r, "reviewFor", p) + _triple(r, "reviewer", u) + _triple(r, "type", "Review")
            for r, p, u in (
                ("r1", "p1", "u1"),
                ("r2", "p1", "u2"),
                ("r3", "p2", "u1"),
                ("r4", "p2", "u3"),
                ("r5", "p1", "u2"),
                ("r6", "p3", "u3"),
            )
        ),
        *(
            _triple(r, rating, f'"{score}"^^{_INT}')
            for r, rating, score in (
                ("r1", "rating1", 7),
                ("r1", "rating2", 4),
                ("r2", "rating1", 9),
                ("r3", "rating1", 5),
                ("r3", "rating1", 6),
                ("r3", "rating2", 6),
                ("r5", "rating2", 8),
                ("r6", "rating1", 3),
            )
        ),
        _triple("r1", "comment", '"good"'),
        _triple("r3", "comment", '"fine"'),
        _triple("m1", "country", "de"),
        _triple("r7", "reviewer", "u1", "g1"),
        _triple("r7", "rating1", f'"2"^^{_INT}', "g1"),
        _triple("r8", "reviewer", "u2", "g1"),
    ]
)

#: Joins with a side matched whole, paired on its key column, by name.
PAIRED = {
    # BSBM BI Q6's shape: each branch of the UNION matched whole.
    "q6": """SELECT ?u (AVG(?s) AS ?a) (COUNT(*) AS ?n) WHERE {
        ?p :producer :m1 . ?r :reviewFor ?p ; :reviewer ?u .
        { ?r :rating1 ?s } UNION { ?r :rating2 ?s } } GROUP BY ?u""",
    "one-pattern": """SELECT ?r ?u WHERE { ?p :producer :m1 . ?r :reviewFor ?p .
        { ?r :reviewer ?u } }""",
    "nothing-new": "SELECT ?r ?u WHERE { ?r :reviewer ?u . { ?r :type :Review } }",
    "two-new": "SELECT ?r ?q ?o WHERE { ?r :reviewFor :p2 . { ?r ?q ?o } }",
    # The left rows' ?r repeats, and so does the side's.
    "duplicates": "SELECT ?r ?s WHERE { VALUES ?r { :r3 :r1 :r3 :r4 } { ?r :rating1 ?s } }",
    # The left rows' ?c may be unbound: only the key column is native.
    "unbound-value": """SELECT ?r ?c ?s WHERE { ?r :reviewer ?u
        OPTIONAL { ?r :comment ?c } { ?r :rating1 ?s } }""",
    # The left rows' ?x holds terms outside the dictionary.
    "foreign-value": """SELECT ?r ?x ?s WHERE {
        VALUES (?r ?x) { (:r1 "zz") (:r2 :elsewhere) (:r3 3) } { ?r :rating1 ?s } }""",
    "count-by-key": """SELECT ?u (COUNT(?s) AS ?n) WHERE {
        ?r :reviewer ?u . { ?r :rating1 ?s } UNION { ?r :rating2 ?s } } GROUP BY ?u""",
}

#: Joins the row join keeps, by name: a left key outside the dictionary, a
#: key the left rows may leave unbound, two shared variables (the graph's
#: and the review's), and a join on a type, whose 52 pairs outnumber the 20
#: rows of both sides.
ROWS = {
    "many-pairs": "SELECT ?x ?y WHERE { ?x :type ?t . { ?y :type ?t } }",
    "foreign-key": """SELECT ?r ?s WHERE {
        VALUES ?r { :r1 :elsewhere :r2 } { ?r :rating1 ?s } }""",
    "nullable-key": """SELECT ?p ?m ?c WHERE { ?p :type :Product
        OPTIONAL { ?p :producer ?m } { ?m :country ?c } }""",
    "graph-variable": """SELECT ?g ?r ?s WHERE { GRAPH ?g {
        ?r :reviewer ?u . { ?r :rating1 ?s } } }""",
}

PREFIX = f"PREFIX : <{EX}>\n"


@pytest.fixture(scope="module")
def store_path(tmp_path_factory) -> str:
    directory = tmp_path_factory.mktemp("side-columns")
    source = directory / "data.nq"
    source.write_text(DATA, encoding="utf-8")
    path = directory / "data.vortex"
    serialize_rdf(str(source), str(path), layout="dictionary", format="nquads")
    return str(path)


def _dataset(path: str, in_memory: bool = False) -> Dataset:
    register_sparql_pushdown()
    return Dataset(store=VortexRdflibStore(path, in_memory=in_memory), default_union=False)


def _rows(dataset: Dataset, sparql: str) -> list[tuple]:
    return sorted(
        tuple("" if term is None else term.n3() for term in row)
        for row in dataset.query(PREFIX + sparql)
    )


@pytest.fixture
def row_joins(monkeypatch) -> list:
    """The block's row joins, by name, as they are called."""
    calls: list = []
    for name in ("_join", "_compatible_join"):
        plain = getattr(relation, name)
        monkeypatch.setattr(
            relation,
            name,
            lambda *args, plain=plain, name=name: calls.append(name) or plain(*args),
        )
    return calls


@pytest.mark.parametrize("in_memory", [False, True], ids=["file", "mem"])
@pytest.mark.parametrize("sparql", {**PAIRED, **ROWS}.values(), ids={**PAIRED, **ROWS}.keys())
def test_answers_as_sparql_does(store_path, in_memory, sparql):
    expected = oracle.query_rows(DATA, PREFIX + sparql)
    assert _rows(_dataset(store_path, in_memory), sparql) == expected


@pytest.mark.parametrize("sparql", PAIRED.values(), ids=PAIRED.keys())
def test_a_side_matched_whole_is_paired_on_its_key_column(
    store_path, monkeypatch, capsys, row_joins, sparql
):
    """Each side is matched whole, and no row join builds the joined rows:
    the side's key column is paired natively."""
    dataset = _dataset(store_path)
    monkeypatch.setenv("VORTEX_RDF_TRACE_QUERY", "1")
    capsys.readouterr()
    _rows(dataset, sparql)
    plans = [e["strategy"] for e in captured_trace(capsys) if e["event"] == "join_plan_complete"]
    assert plans and set(plans) == {"hash"}
    assert row_joins == []


@pytest.mark.parametrize(
    ("name", "join"),
    [
        ("foreign-key", "_join"),
        ("nullable-key", "_compatible_join"),
        ("graph-variable", "_join"),
        ("many-pairs", "_join"),
    ],
)
def test_the_row_join_keeps_what_no_key_column_holds(store_path, row_joins, name, join):
    _rows(_dataset(store_path), ROWS[name])
    assert row_joins == [join]
