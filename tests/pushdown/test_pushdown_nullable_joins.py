"""A join on a variable one side may leave unbound, solved in the block
(vortex-rdflib#85): a sub-SELECT that groups by a variable its pattern never
binds (BSBM BI Q5), a variable only an OPTIONAL binds, or one only some
branches of a UNION bind. SPARQL joins compatible solutions (§18.5): an
unbound variable is compatible with any term, and the merged solution takes
the term the other side binds. The answers are checked against Oxigraph's."""

import random

import pytest
from rdflib import Dataset
from tests import oracle
from tests.support import captured_trace
from vortex_rdf import serialize_rdf

from vortex_rdflib import VortexRdflibStore, register_sparql_pushdown
from vortex_rdflib.pushdown import relation

_INT = "<http://www.w3.org/2001/XMLSchema#integer>"

DATA = f"""
<http://ex/p1> <http://ex/label> "one" .
<http://ex/p2> <http://ex/label> "two" .
<http://ex/p3> <http://ex/label> "three" .
<http://ex/p4> <http://ex/label> "four" .
<http://ex/p1> <http://ex/maker> <http://ex/m1> .
<http://ex/p2> <http://ex/maker> <http://ex/m2> .
<http://ex/p3> <http://ex/maker> <http://ex/m1> .
<http://ex/m1> <http://ex/country> <http://ex/de> .
<http://ex/m2> <http://ex/country> <http://ex/fr> .
<http://ex/m3> <http://ex/country> <http://ex/it> .
<http://ex/o1> <http://ex/product> <http://ex/p1> .
<http://ex/o2> <http://ex/product> <http://ex/p1> .
<http://ex/o3> <http://ex/product> <http://ex/p2> .
<http://ex/o4> <http://ex/product> <http://ex/p4> .
<http://ex/o5> <http://ex/product> <http://ex/p3> .
<http://ex/o1> <http://ex/price> "10"^^{_INT} .
<http://ex/o2> <http://ex/price> "2"^^{_INT} .
<http://ex/o3> <http://ex/price> "5"^^{_INT} .
<http://ex/o4> <http://ex/price> "1"^^{_INT} .
<http://ex/o5> <http://ex/price> "4"^^{_INT} .
<http://ex/o1> <http://ex/seller> <http://ex/m1> .
<http://ex/o2> <http://ex/seller> <http://ex/m2> .
<http://ex/o3> <http://ex/seller> <http://ex/m2> .
<http://ex/o4> <http://ex/seller> <http://ex/m3> .
<http://ex/r1> <http://ex/rating1> "7"^^{_INT} .
<http://ex/r1> <http://ex/reviewer> <http://ex/u1> .
<http://ex/r2> <http://ex/rating1> "9"^^{_INT} .
<http://ex/r2> <http://ex/reviewer> <http://ex/u2> .
<http://ex/x1> <http://ex/rating2> "3"^^{_INT} .
<http://ex/p1> <http://ex/label> "eins" <http://ex/g1> .
<http://ex/p5> <http://ex/label> "fuenf" <http://ex/g1> .
<http://ex/p1> <http://ex/maker> <http://ex/m1> <http://ex/g1> .
<http://ex/m1> <http://ex/country> <http://ex/de> <http://ex/g1> .
<http://ex/m2> <http://ex/country> <http://ex/fr> <http://ex/g1> .
"""

#: Each product's offers, per maker country.
_COUNTS = """SELECT ?c ?p (COUNT(*) AS ?k) WHERE { ?o <http://ex/product> ?p .
    ?p <http://ex/maker> ?m . ?m <http://ex/country> ?c } GROUP BY ?c ?p"""

#: Groups joined on a variable one side may leave unbound, by name.
SHAPES = {
    # The second sub-SELECT groups by a ?p its pattern never binds: each of
    # its rows joins every row of the first.
    "never-bound-key": """SELECT ?p ?n ?l WHERE {
        { SELECT ?p (COUNT(*) AS ?n) WHERE { ?o <http://ex/product> ?p } GROUP BY ?p }
        { SELECT ?p ?l WHERE { ?q <http://ex/label> ?l } GROUP BY ?p ?l } }""",
    # BSBM BI Q5's shape: a cross product on ?c, then a join on ?c and ?p.
    "q5": f"""SELECT ?c ?p ?k ?a WHERE {{
        {{ SELECT ?c (MAX(?k) AS ?top) WHERE {{ {{ {_COUNTS} }} }} GROUP BY ?c }}
        {{ SELECT ?c ?p (AVG(?x) AS ?a) WHERE {{ ?o <http://ex/product> ?p ;
            <http://ex/price> ?x }} GROUP BY ?c ?p }}
        {{ {_COUNTS} }}
        FILTER(?k = ?top) }} ORDER BY ?c ?p""",
    # Only an OPTIONAL binds ?m: p4's row joins every maker's country.
    "optional-key": """SELECT ?p ?m ?c WHERE { ?p <http://ex/label> ?l
        OPTIONAL { ?p <http://ex/maker> ?m } ?m <http://ex/country> ?c }""",
    # Both sides may leave ?m unbound: the right side's group of products
    # without a maker joins every left row, and p4's row every right row.
    "both-sides": """SELECT ?p ?m ?n WHERE { ?p <http://ex/label> ?l
        OPTIONAL { ?p <http://ex/maker> ?m }
        { SELECT ?m (COUNT(*) AS ?n) WHERE { ?x <http://ex/label> ?y
            OPTIONAL { ?x <http://ex/maker> ?m } } GROUP BY ?m } }""",
    # Two shared variables, of which the left side may leave one unbound.
    "two-keys": """SELECT ?p ?m ?k WHERE { ?p <http://ex/label> ?l
        OPTIONAL { ?p <http://ex/maker> ?m }
        { SELECT ?p ?m (COUNT(*) AS ?k) WHERE { ?o <http://ex/product> ?p ;
            <http://ex/seller> ?m } GROUP BY ?p ?m } }""",
    # A FILTER and an ORDER BY over the joined rows.
    "filtered-ordered": """SELECT ?p ?m ?c WHERE { ?p <http://ex/label> ?l
        OPTIONAL { ?p <http://ex/maker> ?m } ?m <http://ex/country> ?c
        FILTER(?c != <http://ex/it>) } ORDER BY ?p ?m ?c""",
    # The side that leaves the key unbound keeps its duplicate rows.
    "duplicates": """SELECT ?p ?n ?l WHERE {
        { SELECT ?p (COUNT(*) AS ?n) WHERE { ?o <http://ex/product> ?p } GROUP BY ?p }
        { SELECT ?p ?l WHERE { ?q <http://ex/label> ?l . ?o <http://ex/product> ?q } } }""",
    # An aggregate over the joined rows.
    "counted": """SELECT ?c (COUNT(*) AS ?n) WHERE { ?p <http://ex/label> ?l
        OPTIONAL { ?p <http://ex/maker> ?m } ?m <http://ex/country> ?c } GROUP BY ?c""",
    # A UNION branch that leaves the key unbound, under an aggregate.
    "union-branch": """SELECT (COUNT(*) AS ?n) (SUM(?s) AS ?t) WHERE {
        { ?r <http://ex/rating1> ?s } UNION { ?x <http://ex/rating2> ?s }
        ?r <http://ex/reviewer> ?u }""",
    "named-graph": """SELECT ?p ?m ?c WHERE { GRAPH <http://ex/g1> {
        ?p <http://ex/label> ?l OPTIONAL { ?p <http://ex/maker> ?m }
        ?m <http://ex/country> ?c } }""",
    # The group is solved bottom-up, as SPARQL has it: each label row takes
    # each country, none of which is es, so no row joins. (rdflib solves the
    # group under ?c = es, and re-checks each row the OPTIONAL leaves
    # unmatched without that binding, which drops it too.)
    "values-into-optional": """SELECT ?p ?m ?c WHERE { VALUES ?c { <http://ex/es> }
        { ?p <http://ex/label> ?l OPTIONAL { ?m <http://ex/country> ?c } } }""",
    # An OPTIONAL key that every left row binds: each product has a maker.
    "optional-key-always-bound": """SELECT ?p ?m ?c WHERE { ?p <http://ex/maker> ?x
        OPTIONAL { ?p <http://ex/maker> ?m } ?m <http://ex/country> ?c }""",
}


@pytest.fixture(scope="module")
def quads_file(tmp_path_factory):
    directory = tmp_path_factory.mktemp("nullable-joins")
    source = directory / "data.nq"
    source.write_text(DATA, encoding="utf-8")
    path = directory / "data.vortex"
    serialize_rdf(str(source), str(path), layout="dictionary")
    return str(path)


def _dataset(path: str, in_memory: bool = False) -> Dataset:
    register_sparql_pushdown()
    return Dataset(store=VortexRdflibStore(path, in_memory=in_memory), default_union=False)


def _rows(dataset: Dataset, sparql: str) -> list[tuple]:
    return sorted(
        tuple("" if term is None else term.n3() for term in row) for row in dataset.query(sparql)
    )


def _events(trace: list[dict], name: str) -> list[dict]:
    return [event for event in trace if event["event"] == name]


@pytest.mark.parametrize("in_memory", [False, True], ids=["file", "memory"])
@pytest.mark.parametrize("sparql", SHAPES.values(), ids=SHAPES.keys())
def test_answers_as_sparql_does(quads_file, in_memory, sparql):
    assert _rows(_dataset(quads_file, in_memory), sparql) == oracle.query_rows(DATA, sparql)


@pytest.mark.parametrize("sparql", SHAPES.values(), ids=SHAPES.keys())
def test_the_block_joins_on_the_key(quads_file, monkeypatch, capsys, sparql):
    """The join is the block's: it completes as an operator of a block, no
    group goes to the joins over rdflib's solutions, and no join is handed
    back to rdflib."""
    dataset = _dataset(quads_file)
    monkeypatch.setenv("VORTEX_RDF_TRACE_QUERY", "1")
    register_sparql_pushdown()
    capsys.readouterr()
    _rows(dataset, sparql)
    trace = captured_trace(capsys)
    operators = [event["operator"] for event in _events(trace, "block_operator_complete")]
    assert "Join" in operators
    assert _events(trace, "join_over_solutions") == []
    handed_back = [event["algebra_node"] for event in _events(trace, "eval_part_fallback")]
    assert "Join" not in handed_back


def test_a_key_every_left_row_binds_keys_the_side(quads_file, monkeypatch, capsys):
    """A variable the left side may leave unbound, but that each of its rows
    binds, keys the one-pattern side as any shared variable does: the side
    is planned by the left rows, not matched whole."""
    dataset = _dataset(quads_file)
    monkeypatch.setenv("VORTEX_RDF_TRACE_QUERY", "1")
    register_sparql_pushdown()
    capsys.readouterr()
    _rows(dataset, SHAPES["optional-key-always-bound"])
    trace = captured_trace(capsys)
    assert [event["input_rows"] for event in _events(trace, "join_plan_complete")] == [3]


def _random_rows(rng: random.Random, schema: tuple, count: int) -> list[tuple]:
    """Rows of codes over ``schema``, some unbound (``None``), with repeats."""
    return [
        tuple(None if rng.random() < 0.3 else rng.randrange(1, 4) for _ in schema)
        for _ in range(count)
    ]


def _nested_loop(schema_a, rows_a, schema_b, rows_b) -> list[tuple]:
    """SPARQL's join of two bags of code rows, as a nested loop in order:
    ``None`` is unbound, compatible with any code, and the merged row takes
    the code the other side binds."""
    shared = [v for v in schema_b if v in schema_a]
    out = []
    for a in rows_a:
        for b in rows_b:
            pairs = [(schema_a.index(v), schema_b.index(v)) for v in shared]
            if all(a[i] is None or b[j] is None or a[i] == b[j] for i, j in pairs):
                merged = list(a)
                for i, j in pairs:
                    if merged[i] is None:
                        merged[i] = b[j]
                tail = tuple(b[j] for j, v in enumerate(schema_b) if v not in schema_a)
                out.append(tuple(merged) + tail)
    return out


@pytest.mark.parametrize("seed", range(60))
def test_the_compatible_join_joins_like_a_nested_loop(seed):
    """Over random rows with unbound values, the join keeps the rows a
    nested loop keeps, in its order: each left row's, in right-row order."""
    rng = random.Random(seed)
    names = ["x", "y", "z", "w"]
    schema_a = tuple(rng.sample(names, rng.randrange(1, 4)))
    schema_b = tuple(rng.sample(names, rng.randrange(1, 4)))
    rows_a = _random_rows(rng, schema_a, rng.randrange(10))
    rows_b = _random_rows(rng, schema_b, rng.randrange(10))
    schema, rows = relation._compatible_join(schema_a, rows_a, schema_b, rows_b)
    tail = tuple(v for v in schema_b if v not in schema_a)
    assert schema == schema_a + tail
    assert rows == _nested_loop(schema_a, rows_a, schema_b, rows_b)
