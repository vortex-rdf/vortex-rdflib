"""A literal is the term its file holds.

Two literals are one term only when their lexical forms are equal (RDF 1.1
Concepts, §3.3), and SPARQL joins, groups and counts terms: ``"01"`` and
``"1"`` are two ``xsd:integer`` terms of one value. rdflib's ``Literal``
rewrites the lexical form of a datatype it converts, so that
``"2020-01-01T00:00:00Z"`` becomes ``"2020-01-01T00:00:00+00:00"``, a term the
file does not hold. The store keeps each literal as the file writes it: what it
returns it finds again, whichever evaluator asks for it.

The answers are checked against the same data and queries with an IRI in each
literal's place, as Oxigraph answers them: a query that compares terms alone
cannot tell the two apart."""

import logging

import pytest
from rdflib import Dataset, Graph, Literal, URIRef
from tests import oracle
from tests.support import (
    both_ways,
    captured_trace,
    counting_term_dict,
    left_to_rdflib,
    run,
    store_file,
    typed,
)
from vortex_rdf import serialize_rdf

from vortex_rdflib import VortexRdflibStore, register_sparql_pushdown
from vortex_rdflib.terms import canonical_spelling

pytestmark = [
    pytest.mark.filterwarnings("ignore:Parsing weird boolean:UserWarning"),
    pytest.mark.filterwarnings("ignore:Serializing weird numerical:UserWarning"),
]

EX = "http://ex.org/"
RDF = "http://www.w3.org/1999/02/22-rdf-syntax-ns#"

#: Literals as files write them: several spellings of one value, forms rdflib
#: rewrites, ill-typed ones, and some it leaves alone.
SPELLINGS = [
    typed("2020-01-01T00:00:00Z", "dateTime"),
    typed("2020-01-01T00:00:00+00:00", "dateTime"),
    typed("2020-01-01T00:00:00.100", "dateTime"),
    typed("2020-01-01T24:00:00", "dateTime"),
    typed("2020-01-01Z", "date"),
    typed("12:00:00Z", "time"),
    typed("P7D", "duration"),
    typed("P1W", "duration"),
    typed("2020Z", "gYear"),
    typed("01", "integer"),
    typed("1", "integer"),
    typed("+1", "integer"),
    typed("-0", "integer"),
    typed(" 7 ", "integer"),
    typed("abc", "integer"),
    typed("007", "int"),
    typed("1.50", "decimal"),
    typed("1.5", "decimal"),
    typed("1E0", "double"),
    typed("1.0", "double"),
    typed("INF", "double"),
    typed("1.5e0", "float"),
    typed("1", "boolean"),
    typed("true", "boolean"),
    typed("x  y", "token"),
    typed("x\\ty", "normalizedString"),
    typed("0F", "hexBinary"),
    typed("0f", "hexBinary"),
    f"\"<b  a='1'></b>\"^^<{RDF}XMLLiteral>",
    '"01"^^<http://ex.org/dt>',
    '"01"',
    '"x"@en-us',
]
#: Another spelling of a value, which the data does not hold.
ABSENT = typed("001", "integer")


def _lines(value) -> list[str]:
    """The data, literal ``i`` written ``value(i)``: each literal is the
    object of two ``ex:p`` and of one to three ``ex:q`` triples."""
    n = len(SPELLINGS)
    lines = []
    for i in range(2 * n):
        lines.append(f"<{EX}x{i}> <{EX}p> {value(i % n)} .\n")
        lines.append(f"<{EX}x{i}> <{EX}to> <{EX}y{i}> .\n")
        lines.append(f"<{EX}y{i}> <{EX}q> {value(i * i % n)} .\n")
    return lines


def _stand_in(i: int) -> str:
    return f"<{EX}literal/{i}>"


#: The data with an IRI in each literal's place.
TWIN = "".join(_lines(_stand_in))

#: Queries that compare terms alone, by name. Each joins a literal another
#: part of the query returned, or groups, counts or lists literals.
QUERIES = {
    "pattern": "SELECT ?x ?t ?y { ?x ex:p ?t . ?y ex:q ?t }",
    "distinct-joined": "SELECT ?t ?y { { SELECT DISTINCT ?t { ?x ex:p ?t } } ?y ex:q ?t }",
    "all-joined": "SELECT ?t ?y { { SELECT ?t { ?x ex:p ?t } LIMIT 1000 } ?y ex:q ?t }",
    "group-joined": """SELECT ?t ?n ?y {
        { SELECT ?t (COUNT(*) AS ?n) { ?x ex:p ?t } GROUP BY ?t } ?y ex:q ?t }""",
    "sample-joined": """SELECT ?t ?y {
        { SELECT ?x (SAMPLE(?u) AS ?t) { ?x ex:p ?u } GROUP BY ?x } ?y ex:q ?t }""",
    "union-joined": "SELECT ?x ?t ?y { { ?x ex:p ?t } UNION { ?x ex:q ?t } ?y ex:q ?t }",
    "path-joined": "SELECT ?x ?t ?y { ?x ex:to/ex:q ?t . ?y ex:p ?t }",
    "bind-joined": "SELECT ?x ?t ?y { ?x ex:p ?u BIND(?u AS ?t) ?y ex:q ?t }",
    "optional": "SELECT ?x ?t ?y { ?x ex:p ?t OPTIONAL { ?y ex:q ?t } }",
    "minus": "SELECT ?x ?t { ?x ex:p ?t MINUS { ?y ex:q ?t } }",
    "not-exists": "SELECT ?x ?t { ?x ex:p ?t FILTER NOT EXISTS { ?y ex:q ?t } }",
    "same-term": "SELECT ?x ?y { ?x ex:p ?t . ?y ex:q ?u FILTER(sameTerm(?t, ?u)) }",
    "looked-up": "SELECT ?u ?y { ex:x0 ex:p ?t . ?y ex:p ?u FILTER(sameTerm(?t, ?u)) }",
    "distinct": "SELECT DISTINCT ?t { ?x ex:p ?t }",
    "group": "SELECT ?t (COUNT(*) AS ?n) { ?x ex:q ?t } GROUP BY ?t",
    "count-distinct": "SELECT (COUNT(DISTINCT ?t) AS ?n) { ?x ex:p ?t }",
    "count-distinct-per-key": "SELECT ?x (COUNT(DISTINCT ?t) AS ?n) { ?x ?p ?t } GROUP BY ?x",
    "count-distinct-product": "SELECT ?x (COUNT(DISTINCT ?t) AS ?n) { ?x ex:p ?u . ?y ex:q ?t } "
    "GROUP BY ?x",
}


@pytest.fixture(scope="module", params=[False, True], ids=["file", "mem"])
def graph(request, tmp_path_factory) -> Graph:
    path = store_file(tmp_path_factory.mktemp("exact"), _lines(SPELLINGS.__getitem__))
    return Graph(store=VortexRdflibStore(path, in_memory=request.param))


@pytest.fixture(autouse=True)
def _quiet(caplog):
    caplog.set_level(logging.ERROR, logger="rdflib.term")  # an ill-typed form logs a warning


def _rows(answer) -> list[tuple]:
    return sorted(
        tuple("" if term is None else canonical_spelling(term) for term in row) for row in answer
    )


def _expected(sparql: str) -> list[tuple]:
    """Oxigraph's rows over the twin, each stand-in read as its literal."""
    literal = {_stand_in(i): spelling for i, spelling in enumerate([*SPELLINGS, ABSENT])}
    rows = oracle.query_rows(TWIN, sparql)
    return sorted(tuple(literal.get(term, term) for term in row) for row in rows)


@pytest.mark.parametrize("name", QUERIES)
def test_a_literal_joins_and_groups_as_the_term_it_is(graph, name):
    """With the pushdown and under rdflib's evaluator alone: neither loses or
    merges a row, and every literal comes back as the file spells it."""
    sparql = f"PREFIX ex: <{EX}> {QUERIES[name]}"
    expected = _expected(sparql)
    assert expected
    with_pushdown, without_pushdown = both_ways(graph, sparql)
    assert _rows(with_pushdown) == expected
    assert _rows(without_pushdown) == expected


def test_a_literal_the_store_returns_is_found_again(graph):
    """By ``triples()``, ``in``, and a query it is bound into."""
    p = URIRef(f"{EX}p")
    register_sparql_pushdown()
    spelled = []
    for subject, _, literal in graph.triples((None, p, None)):
        assert (subject, p, literal) in graph
        found = set(graph.subjects(p, literal))
        assert subject in found and len(found) == 2
        bound = graph.query(f"SELECT ?s {{ ?s <{p}> ?o }}", initBindings={"o": literal})
        assert {row.s for row in bound} == found
        spelled.append(canonical_spelling(literal))
    assert sorted(spelled) == sorted(SPELLINGS * 2)


@pytest.mark.parametrize("spelling", SPELLINGS)
def test_a_literal_keeps_its_value_and_its_spelling(graph, spelling):
    """A literal has the value, the datatype, the language and the
    ill-typedness rdflib's constructor gives it, and the file's lexical form."""
    literal = VortexRdflibStore._from_n3_safe(spelling)
    assert isinstance(literal, Literal)
    assert canonical_spelling(literal) == spelling
    lexical = str(literal)
    by_rdflib = (
        Literal(lexical, lang=literal.language)
        if literal.language
        else Literal(lexical, datatype=literal.datatype)
    )
    for name in ("datatype", "language", "ill_typed"):
        assert getattr(literal, name) == getattr(by_rdflib, name), name
    if literal.datatype == URIRef(f"{RDF}XMLLiteral"):
        assert literal.value.toxml() == by_rdflib.value.toxml()
    else:
        assert type(literal.value) is type(by_rdflib.value)
        assert literal.value == by_rdflib.value


#: A query's constants in another spelling than rdflib would give them, and a
#: query that carries each into its answer.
CONSTANTS = {
    "values": "SELECT ?x ?t { VALUES ?t { %s } ?x ex:p ?t }",
    "values-last": "SELECT ?x ?t { ?x ex:p ?t VALUES ?t { %s } }",
    "values-grouped": "SELECT ?t (COUNT(*) AS ?n) { VALUES ?t { %s } ?x ex:p ?t } GROUP BY ?t",
    "values-united": "SELECT DISTINCT ?t { { VALUES ?t { %s } } UNION { ?x ex:p ?t } }",
}


@pytest.mark.parametrize("name", CONSTANTS)
def test_a_query_s_constant_is_the_term_it_writes(graph, name, monkeypatch, capsys):
    """A literal of a VALUES table joins the same term of the file alone, one
    the file does not hold joins nothing, and the query stays on codes: of an
    aggregate, rdflib projects the answer."""
    wanted = [typed("01", "integer"), SPELLINGS[0], typed("1E0", "double"), ABSENT]
    sparql = f"PREFIX ex: <{EX}> {CONSTANTS[name]}"
    stand_ins = " ".join(_stand_in([*SPELLINGS, ABSENT].index(spelling)) for spelling in wanted)
    monkeypatch.setenv("VORTEX_RDF_TRACE_QUERY", "1")
    register_sparql_pushdown()
    rows = _rows(run(graph, sparql % " ".join(wanted)))
    assert rows == _expected(sparql % stand_ins)
    assert set(left_to_rdflib(captured_trace(capsys))) <= {"Project"}


def test_the_greatest_date_finds_its_rows(tmp_path):
    """The newest rows, by a ``MAX`` in a sub-SELECT, where dates are written
    with a ``Z``: the value the aggregate answers is a term of the file."""
    lines = [f"<{EX}s{i}> <{EX}at> {typed(f'2020-01-0{i % 4 + 1}T00:00:00Z', 'dateTime')} .\n"
             for i in range(12)]  # fmt: skip
    graph = Graph(store=VortexRdflibStore(store_file(tmp_path, lines)))
    sparql = f"""PREFIX ex: <{EX}>
        SELECT ?s {{ {{ SELECT (MAX(?t) AS ?at) {{ ?x ex:at ?t }} }} ?s ex:at ?at }}"""
    for answer in both_ways(graph, sparql):
        assert [str(row[0]) for row in answer] == [f"{EX}s{i}" for i in (11, 3, 7)]


def test_distinct_literals_are_counted_without_decoding_them(graph):
    """One code is one term, so telling terms apart reads codes alone."""
    register_sparql_pushdown()
    counting = counting_term_dict(graph)
    sparql = f"SELECT (COUNT(DISTINCT ?t) AS ?n) {{ ?x <{EX}p> ?t }}"
    assert run(graph, sparql) == [(Literal(len(SPELLINGS)),)]
    sparql = f"SELECT ?x (COUNT(DISTINCT ?t) AS ?n) {{ ?x <{EX}p> ?t }} GROUP BY ?x"
    assert len(run(graph, sparql)) == 2 * len(SPELLINGS)
    assert counting.decoded == 2 * len(SPELLINGS)  # the subjects the groups are of


def test_a_named_graph_s_literals_are_exact_too(tmp_path):
    """In a ``Dataset``, by ``GRAPH ?g`` and by ``quads()``."""
    spelling = SPELLINGS[0]
    nq = tmp_path / "data.nq"
    nq.write_text(f"<{EX}s> <{EX}p> {spelling} <{EX}g> .\n", encoding="utf-8")
    serialize_rdf(str(nq), str(tmp_path / "data.vortex"), layout="dictionary", format="nquads")
    dataset = Dataset(store=VortexRdflibStore(str(tmp_path / "data.vortex")))
    [(_, _, literal, g)] = dataset.quads((None, None, None, None))
    assert canonical_spelling(literal) == spelling
    sparql = f"""PREFIX ex: <{EX}> SELECT ?g {{
        {{ SELECT DISTINCT ?t {{ GRAPH ?h {{ ?x ex:p ?t }} }} }} GRAPH ?g {{ ?s ex:p ?t }} }}"""
    for answer in both_ways(dataset, sparql):
        assert answer == [(g,)]
