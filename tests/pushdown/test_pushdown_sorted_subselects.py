"""A head that sorts or deduplicates over a sub-SELECT alone
(vortex-rdflib#92).

A head reads every row of its block when it has an ORDER BY or a DISTINCT,
so a sub-SELECT alone below it is the table of its solutions, as under an
aggregate (#83), and so is a UNION: the head sorts and deduplicates their
codes, and rdflib's ``evalOrderBy`` sorts no decoded solution. BSBM BI Q7
ranks a count per product so inside a sub-SELECT, and Q1 at the top of the
query. A head that only slices keeps streaming the sub-SELECT's solutions
to rdflib's ``evalSlice``. The answers are checked against Oxigraph's, in
order where the query has an ORDER BY."""

import pyoxigraph
import pytest
from rdflib import Dataset, URIRef, Variable
from rdflib.plugins.sparql import evaluate
from tests.support import both_ways, captured_trace
from vortex_rdf import serialize_rdf

from vortex_rdflib import VortexRdflibStore, register_sparql_pushdown

EX = "http://ex/"
_INT = "<http://www.w3.org/2001/XMLSchema#integer>"


def _offers(product: str, n: int) -> str:
    return "".join(f"<{EX}o-{product}-{i}> <{EX}product> <{EX}{product}> .\n" for i in range(n))


#: Offers per product — p1 3, p3 and p4 2 each, p2 1 — and the vendor of
#: some: p1's first offer is sold from the US, p4's from France. Each
#: product has a score; p3 has two.
DATA = (
    _offers("p1", 3)
    + _offers("p2", 1)
    + _offers("p3", 2)
    + _offers("p4", 2)
    + f"<{EX}o-p1-0> <{EX}vendor> <{EX}v1> .\n"
    + f"<{EX}o-p4-1> <{EX}vendor> <{EX}v2> .\n"
    + f"<{EX}v1> <{EX}country> <{EX}US> .\n"
    + f"<{EX}v2> <{EX}country> <{EX}FR> .\n"
    + "".join(
        f'<{EX}{product}> <{EX}score> "{score}"^^{_INT} .\n'
        for product, score in (("p1", 7), ("p2", 9), ("p3", 7), ("p3", 2), ("p4", 5))
    )
)

PREFIX = f"PREFIX : <{EX}>\n"

#: The offers of each product.
COUNTS = "SELECT ?p (COUNT(?o) AS ?n) WHERE { ?o :product ?p } GROUP BY ?p"

#: Heads that sort or deduplicate a sub-SELECT alone, or a UNION, by name.
SORTED = {
    "ranked": f"SELECT ?p ?n WHERE {{ {{ {COUNTS} }} }} ORDER BY DESC(?n) ?p",
    "top-two": f"SELECT ?p ?n WHERE {{ {{ {COUNTS} }} }} ORDER BY DESC(?n) ?p LIMIT 2",
    "offset": f"SELECT ?p ?n WHERE {{ {{ {COUNTS} }} }} ORDER BY DESC(?n) ?p LIMIT 2 OFFSET 1",
    "key-not-projected": f"SELECT ?p WHERE {{ {{ {COUNTS} }} }} ORDER BY DESC(?n) ?p",
    "computed-key": f"SELECT ?p WHERE {{ {{ {COUNTS} }} }} ORDER BY DESC(?n * 2) ?p",
    "distinct-sorted": f"SELECT DISTINCT ?n WHERE {{ {{ {COUNTS} }} }} ORDER BY ?n",
    "distinct": f"SELECT DISTINCT ?n WHERE {{ {{ {COUNTS} }} }}",
    # BSBM BI Q7's shape: the products ranked in a sub-SELECT, then those
    # with no offer from the US.
    "ranked-inside": f"""SELECT ?p WHERE {{
        {{ SELECT ?p WHERE {{ {{ {COUNTS} }} }} ORDER BY DESC(?n) ?p LIMIT 3 }}
        FILTER NOT EXISTS {{ ?o :product ?p ; :vendor ?v . ?v :country :US }} }}""",
    # A GROUP BY key the pattern never binds: unbound in every row, it sorts
    # first and ties (§15.1).
    "unbound-key": """SELECT ?c ?p ?n WHERE {
        { SELECT ?c ?p (COUNT(?o) AS ?n) WHERE { ?o :product ?p } GROUP BY ?c ?p } }
        ORDER BY ?c DESC(?n) ?p""",
    # A sub-SELECT of no aggregate: its solutions, encoded again, p3 twice.
    "plain": """SELECT ?p ?s WHERE { { SELECT ?p ?s WHERE { ?p :score ?s } } }
        ORDER BY DESC(?s) ?p""",
    "distinct-plain": "SELECT DISTINCT ?s WHERE { { SELECT ?s WHERE { ?p :score ?s } } }",
    # A key the sub-SELECT does not project is unbound outside it: the rows
    # tie on it.
    "hidden-key": """SELECT ?p ?s WHERE { { SELECT ?p WHERE { ?p :score ?s } } }
        ORDER BY DESC(?s) ?p""",
    # A sub-SELECT ranked inside another, sorted again outside.
    "nested-sorts": f"""SELECT ?p ?n WHERE {{
        {{ SELECT ?p ?n WHERE {{ {{ {COUNTS} }} }} ORDER BY DESC(?n) ?p LIMIT 3 }} }}
        ORDER BY ?p""",
    "filtered": f"""SELECT ?p WHERE {{ {{ {COUNTS} }} FILTER(?n > 1) }}
        ORDER BY DESC(?p)""",
    "union": """SELECT ?o WHERE { { ?o :product :p1 } UNION { ?o :product :p3 } }
        ORDER BY DESC(?o)""",
    # A variable one branch leaves unbound sorts last in a descending order.
    "union-unbound": """SELECT ?x ?s WHERE { { ?x :score ?s } UNION { ?x :country ?c } }
        ORDER BY DESC(?s) ?x""",
    "union-of-sub-selects": f"""SELECT DISTINCT ?p WHERE {{ {{ {COUNTS} }}
        UNION {{ SELECT ?p WHERE {{ ?p :score ?s }} }} }} ORDER BY ?p""",
}

#: A head that only slices: rdflib's, over the sub-SELECT's streamed solutions.
SLICED = f"SELECT ?p ?n WHERE {{ {{ {COUNTS} }} }} LIMIT 2"


@pytest.fixture(scope="module")
def store_path(tmp_path_factory) -> str:
    directory = tmp_path_factory.mktemp("sorted-subselects")
    source = directory / "data.nt"
    source.write_text(DATA, encoding="utf-8")
    path = directory / "data.vortex"
    serialize_rdf(str(source), str(path), layout="dictionary")
    return str(path)


def _dataset(path: str, in_memory: bool = False) -> Dataset:
    register_sparql_pushdown()
    return Dataset(store=VortexRdflibStore(path, in_memory=in_memory))


def _ordered(sparql: str, rows: list[tuple]) -> list[tuple]:
    """The rows in the query's order where its outermost head sorts — an
    ORDER BY after its last brace — and sorted otherwise."""
    return rows if sparql.rstrip().split("}")[-1].count("ORDER BY") else sorted(rows)


def _rows(dataset: Dataset, sparql: str) -> list[tuple]:
    rows = [
        tuple("" if term is None else term.n3() for term in row)
        for row in dataset.query(PREFIX + sparql)
    ]
    return _ordered(sparql, rows)


def _oxigraph_rows(sparql: str) -> list[tuple]:
    store = pyoxigraph.Store()
    store.load(DATA.encode(), pyoxigraph.RdfFormat.N_TRIPLES)
    solutions = store.query(PREFIX + sparql)
    assert isinstance(solutions, pyoxigraph.QuerySolutions)
    names = [variable.value for variable in solutions.variables]
    rows = [
        tuple("" if solution[name] is None else str(solution[name]) for name in names)
        for solution in solutions
    ]
    return _ordered(sparql, rows)


@pytest.fixture
def rdflib_heads(monkeypatch) -> list:
    """The ``OrderBy``, ``Distinct`` and ``Slice`` nodes rdflib's own
    evaluator runs."""
    calls: list = []
    for name in ("evalOrderBy", "evalDistinct", "evalSlice"):
        plain = getattr(evaluate, name)
        monkeypatch.setattr(
            evaluate,
            name,
            lambda ctx, part, plain=plain: calls.append(part.name) or plain(ctx, part),
        )
    return calls


@pytest.mark.parametrize("in_memory", [False, True], ids=["file", "mem"])
@pytest.mark.parametrize("name", list(SORTED))
def test_answers_as_sparql_does(store_path, in_memory, name):
    sparql = SORTED[name]
    assert _rows(_dataset(store_path, in_memory), sparql) == _oxigraph_rows(sparql)


@pytest.mark.parametrize("name", list(SORTED))
def test_the_head_sorts_the_codes(store_path, monkeypatch, capsys, rdflib_heads, name):
    """rdflib runs no ORDER BY, DISTINCT or slice of these heads: the hook
    answers each whole, its sub-SELECT or UNION a leaf of the block below
    it. Only the outer projection of the query that ranks inside a
    sub-SELECT is rdflib's: it sorts nothing."""
    dataset = _dataset(store_path)
    monkeypatch.setenv("VORTEX_RDF_TRACE_QUERY", "1")
    capsys.readouterr()
    _rows(dataset, SORTED[name])
    trace = captured_trace(capsys)
    handed_back = [e["algebra_node"] for e in trace if e["event"] == "eval_part_fallback"]
    assert rdflib_heads == []
    assert handed_back == (["Project"] if name == "ranked-inside" else [])


def test_a_head_that_only_slices_streams_the_sub_select(store_path, rdflib_heads):
    """Without an ORDER BY or a DISTINCT, the head is rdflib's, which stops
    reading the sub-SELECT's solutions at the LIMIT."""
    rows = _rows(_dataset(store_path), SLICED)
    assert len(rows) == 2
    assert set(rows) <= set(_oxigraph_rows(SORTED["ranked"]))
    assert rdflib_heads == ["Slice"]


def test_a_distinct_head_with_a_limit_deduplicates_the_codes(store_path, rdflib_heads):
    """A DISTINCT reads every row of its block even under a LIMIT, as the
    hook's head deduplicates (``_eval_head`` streams no block under it):
    its sub-SELECT is a leaf, and rdflib runs no head."""
    sparql = f"SELECT DISTINCT ?n WHERE {{ {{ {COUNTS} }} }} LIMIT 2"
    rows = _rows(_dataset(store_path), sparql)
    assert len(rows) == len(set(rows)) == 2
    assert set(rows) <= set(_oxigraph_rows(SORTED["distinct"]))
    assert rdflib_heads == []


def test_init_bindings_reach_the_sub_select(store_path):
    """The query's initBindings bind in the sub-SELECT's own context, as
    rdflib has them: its aggregate counts p1's first offer alone."""
    first_offer = {Variable("o"): URIRef(f"{EX}o-p1-0")}

    def ranked(dataset, sparql):
        return [tuple(row) for row in dataset.query(PREFIX + sparql, initBindings=first_offer)]

    with_pushdown, without_pushdown = both_ways(_dataset(store_path), SORTED["ranked"], ranked)
    assert with_pushdown == without_pushdown
    assert [(p.n3(), n.n3()) for p, n in with_pushdown] == [(f"<{EX}p1>", f'"1"^^{_INT}')]
