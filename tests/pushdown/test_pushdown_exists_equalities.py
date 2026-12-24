"""A (NOT) EXISTS whose body FILTERs a variable of its own equal to one of
the block's (vortex-rdflib#72): ``FILTER (?inner = ?outer)``, either way
round, or ``FILTER sameTerm(?inner, ?outer)``. Where the shared variable
``?outer`` answers alike, the body is read with it, a semi- or anti-join
like any other; elsewhere rdflib's evaluator decides each distinct tuple,
as before. The answers are checked against Oxigraph's."""

import pytest
from rdflib import Graph
from tests import oracle
from tests.support import store_file

from vortex_rdflib import VortexRdflibStore, filters, register_sparql_pushdown
from vortex_rdflib.settings import SETTINGS

_XSD = "http://www.w3.org/2001/XMLSchema#"

DATA = f"""
<http://ex/p1> <http://ex/producer> <http://ex/m1> .
<http://ex/p2> <http://ex/producer> <http://ex/m2> .
<http://ex/p3> <http://ex/producer> <http://ex/m3> .
<http://ex/p4> <http://ex/producer> <http://ex/m1> .
<http://ex/p5> <http://ex/producer> <http://ex/m4> .
<http://ex/m1> <http://ex/country> <http://ex/DE> .
<http://ex/m2> <http://ex/country> <http://ex/US> .
<http://ex/m3> <http://ex/country> _:c .
<http://ex/r1> <http://ex/reviewFor> <http://ex/p1> .
<http://ex/r1> <http://ex/reviewer> <http://ex/u1> .
<http://ex/u1> <http://ex/country> <http://ex/DE> .
<http://ex/r2> <http://ex/reviewFor> <http://ex/p2> .
<http://ex/r2> <http://ex/reviewer> <http://ex/u2> .
<http://ex/u2> <http://ex/country> <http://ex/DE> .
<http://ex/r3> <http://ex/reviewFor> <http://ex/p3> .
<http://ex/r3> <http://ex/reviewer> <http://ex/u3> .
<http://ex/u3> <http://ex/country> _:c .
<http://ex/p1> <http://ex/feature> <http://ex/f1> .
<http://ex/p2> <http://ex/feature> <http://ex/f2> .
<http://ex/p4> <http://ex/feature> <http://ex/f1> .
<http://ex/p1> <http://ex/origin> <http://ex/DE> .
<http://ex/p2> <http://ex/origin> "1"^^<{_XSD}integer> .
<http://ex/p3> <http://ex/origin> "2"^^<{_XSD}integer> .
<http://ex/r1> <http://ex/from> <http://ex/DE> .
<http://ex/r2> <http://ex/from> "1.0"^^<{_XSD}decimal> .
<http://ex/r3> <http://ex/from> "2"^^<{_XSD}integer> .
<http://ex/q1> <http://ex/made> <http://ex/DE> .
<http://ex/q2> <http://ex/made> <http://ex/US> .
<http://ex/q3> <http://ex/madeIn> "1"^^<{_XSD}integer> .
<http://ex/s1> <http://ex/about> <http://ex/q1> .
<http://ex/s1> <http://ex/from> <http://ex/DE> .
<http://ex/s3> <http://ex/about> <http://ex/q3> .
<http://ex/s3> <http://ex/from> "1.0"^^<{_XSD}decimal> .
<http://ex/p6> <http://ex/code> "01"^^<{_XSD}integer> .
<http://ex/p7> <http://ex/code> "7"^^<{_XSD}integer> .
<http://ex/r6> <http://ex/reviewFor> <http://ex/p6> .
<http://ex/r6> <http://ex/code> "1"^^<{_XSD}integer> .
<http://ex/r7> <http://ex/reviewFor> <http://ex/p7> .
<http://ex/r7> <http://ex/code> "7"^^<{_XSD}integer> .
<http://ex/p8> <http://ex/tag> "a"@en .
<http://ex/r8> <http://ex/reviewFor> <http://ex/p8> .
<http://ex/r8> <http://ex/tag> "a"@EN .
<http://ex/p9> <http://ex/tag> "b" .
<http://ex/r9> <http://ex/reviewFor> <http://ex/p9> .
<http://ex/r9> <http://ex/tag> "b"^^<{_XSD}string> .
"""

#: Each product whose producer's country (IRIs and a blank node) ...
_COUNTRIES = "?p <http://ex/producer> ?m . ?m <http://ex/country> ?country ."
#: ... no review of the product was written from.
_REVIEWS = "?r <http://ex/reviewFor> ?p ; <http://ex/reviewer> ?u . ?u <http://ex/country>"


def _not_reviewed_from(test: str) -> str:
    return f"SELECT ?p WHERE {{ {_COUNTRIES} FILTER NOT EXISTS {{ {_REVIEWS} ?c . {test} }} }}"


#: The shared form, which these answer alike: p2 and p4.
SHARED = f"SELECT ?p WHERE {{ {_COUNTRIES} FILTER NOT EXISTS {{ {_REVIEWS} ?country }} }}"

#: Bodies the shared variable answers alike, by name.
SHARED_ALIKE = {
    "equal": _not_reviewed_from("FILTER (?c = ?country)"),
    "equal-turned": _not_reviewed_from("FILTER (?country = ?c)"),
    "same-term": _not_reviewed_from("FILTER sameTerm(?c, ?country)"),
    "same-term-turned": _not_reviewed_from("FILTER sameTerm(?country, ?c)"),
    "with-another-test": _not_reviewed_from("FILTER (?c = ?country && ?r != <http://ex/r9>)"),
}

#: More bodies the shared variable answers alike, by name.
REWRITTEN = {
    **SHARED_ALIKE,
    "exists": f"""SELECT ?p WHERE {{ {_COUNTRIES}
        FILTER EXISTS {{ {_REVIEWS} ?c . FILTER (?c = ?country) }} }}""",
    # BSBM BI Q4's body: one pattern once the FILTER is read as a join.
    "one-pattern": """SELECT ?p ?f WHERE { ?p <http://ex/producer> ?m . ?x <http://ex/feature> ?f
        FILTER NOT EXISTS { ?p <http://ex/feature> ?g FILTER (?g = ?f) } }""",
    # Literals are one term exactly where sameTerm holds: p1 and p3.
    # Twins are one term, and one code: "a"@EN is "a"@en, "b"^^xsd:string is
    # "b" (RDF 1.1). p8 and p9.
    "same-term-twins": """SELECT ?p WHERE { ?p <http://ex/tag> ?t
        FILTER EXISTS { ?r <http://ex/reviewFor> ?p ; <http://ex/tag> ?c
            FILTER sameTerm(?c, ?t) } }""",
    "same-term-literals": """SELECT ?p WHERE { ?p <http://ex/origin> ?o
        FILTER EXISTS { ?r <http://ex/reviewFor> ?p ; <http://ex/from> ?c
            FILTER sameTerm(?c, ?o) } }""",
}

#: "01" and "1" spell one integer as two terms: p7 alone, where Oxigraph
#: and rdflib find p6 too (:func:`test_same_term_compares_terms_as_written`).
SAME_TERM_SPELLINGS = """SELECT ?p WHERE { ?p <http://ex/code> ?k
    FILTER EXISTS { ?r <http://ex/reviewFor> ?p ; <http://ex/code> ?c FILTER sameTerm(?c, ?k) } }"""

#: Bodies rdflib's evaluator still decides, by name.
KEPT = {
    # "1"^^xsd:integer = "1.0"^^xsd:decimal: p1, p2 and p3, where sameTerm keeps p1 and p3.
    "equal-literals": """SELECT ?p WHERE { ?p <http://ex/origin> ?o
        FILTER EXISTS { ?r <http://ex/reviewFor> ?p ; <http://ex/from> ?c FILTER (?c = ?o) } }""",
    "inner-in-another-test": _not_reviewed_from('FILTER (?c = ?country && STR(?c) != "")'),
    # p5's producer has no country: ?c = ?country is an error there, so no review matches.
    "nullable-outer": """SELECT ?p WHERE { ?p <http://ex/producer> ?m
        OPTIONAL { ?m <http://ex/country> ?country }
        FILTER NOT EXISTS { ?r <http://ex/reviewFor> ?p ; <http://ex/reviewer> ?u .
            ?u <http://ex/country> ?c FILTER (?c = ?country) } }""",
    "inner-optional": f"""SELECT ?p WHERE {{ {_COUNTRIES}
        FILTER NOT EXISTS {{ ?r <http://ex/reviewFor> ?p OPTIONAL {{ ?r <http://ex/reviewer> ?u .
            ?u <http://ex/country> ?c }} FILTER (?c = ?country) }} }}""",
}


@pytest.fixture(scope="module")
def data_file(tmp_path_factory):
    return store_file(tmp_path_factory.mktemp("exists-equalities"), [DATA])


def _graph(path: str, in_memory: bool = False) -> Graph:
    register_sparql_pushdown()
    return Graph(store=VortexRdflibStore(path, in_memory=in_memory))


def _rows(graph: Graph, sparql: str) -> list[tuple]:
    return sorted(
        tuple("" if term is None else term.n3() for term in row) for row in graph.query(sparql)
    )


def _evaluated(monkeypatch) -> list:
    """The calls of rdflib's evaluator on a FILTER expression, collected."""
    calls: list = []
    original = filters.rdflib_ebv
    monkeypatch.setattr(filters, "rdflib_ebv", lambda *a: calls.append(1) or original(*a))
    return calls


@pytest.mark.parametrize("in_memory", [False, True], ids=["file", "mem"])
@pytest.mark.parametrize("sparql", {**REWRITTEN, **KEPT}.values(), ids={**REWRITTEN, **KEPT}.keys())
def test_answers_as_sparql_does(data_file, in_memory, sparql):
    assert _rows(_graph(data_file, in_memory), sparql) == oracle.query_rows(DATA, sparql)


@pytest.mark.parametrize(
    "sparql",
    [*REWRITTEN.values(), SAME_TERM_SPELLINGS],
    ids=[*REWRITTEN.keys(), "same-term-spellings"],
)
def test_an_equality_with_the_block_is_a_shared_variable(data_file, monkeypatch, sparql):
    """The body is a semi- or anti-join on ``?outer``: rdflib's evaluator
    decides no tuple."""
    graph = _graph(data_file)
    calls = _evaluated(monkeypatch)
    _rows(graph, sparql)
    assert calls == []


@pytest.mark.parametrize("sparql", SHARED_ALIKE.values(), ids=SHARED_ALIKE.keys())
def test_it_answers_as_the_shared_variable_does(data_file, sparql):
    graph = _graph(data_file)
    assert (
        _rows(graph, sparql) == _rows(graph, SHARED) == [("<http://ex/p2>",), ("<http://ex/p4>",)]
    )


@pytest.mark.parametrize("sparql", KEPT.values(), ids=KEPT.keys())
def test_other_equalities_stay_with_rdflibs_evaluator(data_file, monkeypatch, sparql):
    """``=`` over literals compares values, not terms; an inner variable
    another test reads, or one an OPTIONAL alone binds, or an outer one the
    block may leave unbound, keep rdflib's evaluator."""
    graph = _graph(data_file)
    calls = _evaluated(monkeypatch)
    _rows(graph, sparql)
    assert calls


def test_same_term_compares_terms_as_written(data_file):
    """``sameTerm`` of "01"^^xsd:integer and "1"^^xsd:integer, two terms of
    one value, is false (SPARQL 1.1; docs/pushdown.md, SPARQL semantics), in
    an EXISTS body as in a FILTER over the rows. Oxigraph holds "01" as "1"
    (:func:`oracle.held_as`), and rdflib normalizes the literals it builds,
    so both keep p6 too."""
    assert oracle.held_as(f'"01"^^<{_XSD}integer>') == f'"1"^^<{_XSD}integer>'
    graph = _graph(data_file)
    assert _rows(graph, SAME_TERM_SPELLINGS) == [("<http://ex/p7>",)]
    over_rows = """SELECT ?p WHERE { ?p <http://ex/code> ?k .
        ?r <http://ex/reviewFor> ?p ; <http://ex/code> ?c FILTER sameTerm(?c, ?k) }"""
    assert _rows(graph, over_rows) == [("<http://ex/p7>",)]


def test_a_batch_of_rdflibs_rows_holds_the_keys_of_its_own_reading(data_file, monkeypatch):
    """Over rdflib's rows (a UNION), batch by batch: the first batch's
    countries are IRIs, so its body is read with the shared variable and
    solved once; the second's is a literal, "1"^^xsd:integer, which
    ``FILTER (?c = ?o)`` finds equal to a review's "1.0"^^xsd:decimal. That
    batch does not reuse the first batch's keys: q3 is not kept."""
    monkeypatch.setattr(SETTINGS, "chunk_start", 2)
    sparql = """SELECT ?p WHERE {
        { ?p <http://ex/made> ?o } UNION { ?p <http://ex/madeIn> ?o }
        FILTER NOT EXISTS { ?s <http://ex/about> ?p ; <http://ex/from> ?c FILTER (?c = ?o) } }"""
    rows = _rows(_graph(data_file), sparql)
    assert rows == oracle.query_rows(DATA, sparql) == [("<http://ex/q2>",)]
