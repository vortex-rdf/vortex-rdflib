"""SUM, AVG, MIN, MAX and SAMPLE folded by vortex-rdf over the dictionary's
value columns (vortex-rdflib#69): no number is decoded, and each answer is
the term the fold over the decoded terms makes, which the tests of
``test_pushdown_aggregates.py`` check against Oxigraph and rdflib."""

import pytest
from rdflib import Graph, Literal, URIRef
from rdflib.namespace import XSD
from tests.corpus import CAST_SPELLINGS, SPELLINGS
from tests.support import counting_term_dict, run, store_file, typed

from vortex_rdflib import VortexRdflibStore, register_sparql_pushdown
from vortex_rdflib.filters import columns

EX = "http://ex.org/"
PREFIXES = f"PREFIX xsd: <{XSD}> PREFIX ex: <{EX}> "
USD = f"{EX}USD"


def _usd(*texts) -> list[str]:
    return [f'"{text}"^^<{USD}>' for text in texts]


def _typed(datatype: str, *texts) -> list[str]:
    return [typed(text, datatype) for text in texts]


#: The terms of ``?v``, by what about them a native fold must not miss.
VALUES = {
    "integers": _typed("integer", "4", "-2", "4", "7", "0", "-2"),
    "derived integers": [typed("7", "byte"), typed("300", "integer"), typed("2", "long")],
    "an integer past 64 bits": _typed("integer", "1", str(2**64), "3", "5"),
    "a sum past 64 bits": _typed("integer", str(2**63 - 1), "1", "2", str(2**63 - 2)),
    "decimals of several scales": _typed("decimal", "1.50", "2.5", "1.5", "-0.25", "3", "2.50"),
    "integers and decimals": [typed("1", "integer"), typed("1.0", "decimal"), typed("2", "byte")],
    "floats": _typed("float", "0.1", "0.10", "0.7", "1e-3", "0.1", "2.5"),
    "floats single precision loses": _typed("float", "16777216", "1", "1", "-16777216", "1", "0.3"),
    "floats past the largest": _typed("float", "3e38", "3e38", "-3e38", "1", "3.4e38", "2"),
    "special floats": _typed("float", "INF", "1", "-INF", "2", "NaN", "3"),
    "zeros": _typed("double", "-0.0", "0.0", "-0.0", "0", "-0", "-0.0"),
    "doubles": _typed("double", "0.1", "0.2", "1e300", "-1e300", "3.5", "0.1"),
    "floats and doubles": [typed("0.1", "float"), typed("0.1", "double"), typed("2", "float")],
    "prices": _usd("2450.02", "17.5", "9999.99", "17.50", "8", "1e2"),
    "prices a float rounds twice": _usd("16777217", "0.5", "16777219", "7.0000001", "1", "1e-40"),
    "prices and a text": _usd("1.5", "abc", "2.25", "4", "3.1", "5"),
    "other spellings of one number": _typed("integer", "042", "42", "+42", "7", "07", "1"),
    "ill-typed": _typed("integer", "1", "abc", "3", "4", "5", "6"),
    "numbers in strings": ['"1.5"', '"x"', '"2"', '" 3 "', '"4"@en', '"5"'],
    "no literal": [typed("1", "integer"), f"<{EX}i>", "_:b", typed("2", "integer")],
    "every spelling of the FILTER tests": [
        # rdflib cannot order a NaN and a decimal, which MIN and MAX leave to it,
        # and no file holds a relative IRI.
        *(s for s in SPELLINGS + CAST_SPELLINGS if s not in (None, "<1>") and "NaN" not in s),
    ],
}

ARGUMENTS = [
    "?v",
    "xsd:float(?v)",
    "xsd:double(?v)",
    "xsd:float(xsd:string(?v))",
    "xsd:double(STR(?v))",
]
FOLDS = ["SUM", "AVG", "MIN", "MAX"]


def _lines(terms, groups: int) -> list[str]:
    """A subject a term, ``ex:p`` the term and ``ex:g`` one of ``groups``
    groups, round robin; the last subject of each group lacks ``ex:p``."""
    lines = []
    for i, term in enumerate(terms):
        lines.append(f"<{EX}s{i:03}> <{EX}p> {term} .\n")
        lines.append(f"<{EX}s{i:03}> <{EX}g> <{EX}g{i % groups}> .\n")
    lines += [f"<{EX}t{g}> <{EX}g> <{EX}g{g}> .\n" for g in range(groups)]
    return lines


def _graph(tmp_path, lines, in_memory=False) -> Graph:
    return Graph(store=VortexRdflibStore(store_file(tmp_path, lines), in_memory=in_memory))


def _spelled(rows) -> list:
    """The rows' terms as they are written, so that two spellings of one
    number, or its two zeros, are told apart."""
    return [tuple(None if term is None else term.n3() for term in row) for row in rows]


@pytest.mark.filterwarnings("ignore:Parsing weird boolean")  # rdflib's, of an ill-typed one
@pytest.mark.parametrize("argument", ARGUMENTS)
@pytest.mark.parametrize("terms", list(VALUES))
def test_a_native_fold_answers_as_the_fold_of_the_terms(tmp_path, monkeypatch, terms, argument):
    """Every aggregate, DISTINCT or not, of every argument: over one group of
    all, two and four groups, and over rows that leave the argument
    unbound, each answer is the term, as it is written, of the fold that
    reads each term."""
    register_sparql_pushdown()
    folds = [f"{fold}({argument})" for fold in FOLDS]
    folds += [f"{fold}(DISTINCT {argument})" for fold in FOLDS]
    if argument == "?v":
        folds.append("SAMPLE(?v)")
    projected = " ".join(f"({fold} AS ?r{i})" for i, fold in enumerate(folds))
    queries = [
        f"SELECT (COUNT(*) AS ?n) {projected} WHERE {{ ?s ex:p ?v }}",
        f"SELECT ?g {projected} WHERE {{ ?s ex:p ?v ; ex:g ?g }} GROUP BY ?g",
        f"SELECT ?g {projected} WHERE {{ ?s ex:g ?g OPTIONAL {{ ?s ex:p ?v }} }} GROUP BY ?g",
    ]
    for groups in (2, 4):
        graph = _graph(tmp_path, _lines(VALUES[terms], groups))
        answers = [_spelled(run(graph, PREFIXES + sparql)) for sparql in queries]
        with monkeypatch.context() as patched:
            patched.setattr(columns, "column_numbers", lambda *args: None)
            assert answers == [_spelled(run(graph, PREFIXES + sparql)) for sparql in queries]


#: BSBM BI Q8's sub-SELECT: each product's average price.
_AVERAGE = (
    "SELECT ?g (AVG(xsd:float(xsd:string(?v))) AS ?avg) WHERE { ?s ex:p ?v ; ex:g ?g } GROUP BY ?g"
)


@pytest.mark.parametrize("in_memory", [False, True], ids=["file", "mem"])
def test_an_average_of_prices_decodes_no_price(tmp_path, in_memory):
    """BSBM BI Q8's average of a cast of a price's string: the dictionary
    holds the numbers, so the query decodes its group keys and nothing
    else."""
    prices = _usd(*(f"{(i * 7919) % 4000 / 4:.2f}" for i in range(60)))
    graph = _graph(tmp_path, _lines(prices, 7), in_memory)
    counting = counting_term_dict(graph)
    register_sparql_pushdown()
    assert len(run(graph, PREFIXES + _AVERAGE)) == 7
    assert counting.decoded == 7


@pytest.mark.parametrize(
    ("aggregate", "terms"),
    [("SUM(?v)", 0), ("AVG(?v)", 0), ("SUM(DISTINCT ?v)", 0), ("MIN(?v)", 1), ("MAX(?v)", 1)],
)
def test_a_fold_of_numbers_decodes_the_terms_it_answers(tmp_path, aggregate, terms):
    """A sum or an average of a variable's numbers decodes none of them, and
    a MIN or a MAX the one term a group answers. (DISTINCT compares terms:
    of integers, only those rdflib writes otherwise need a term.)"""
    integers = [typed(str(i % 11), "integer") for i in range(60)]
    graph = _graph(tmp_path, _lines(integers, 3))
    counting = counting_term_dict(graph)
    register_sparql_pushdown()
    sparql = f"SELECT ?g ({aggregate} AS ?r) WHERE {{ ?s ex:p ?v ; ex:g ?g }} GROUP BY ?g"
    rows = run(graph, PREFIXES + sparql)
    answered = {term for _, term in rows if terms}
    if "DISTINCT" in aggregate:
        assert counting.decoded == 3 + 11  # each integer's spelling, to compare it
    else:
        assert counting.decoded == 3 + len(answered)


def test_a_price_no_number_reads_is_the_only_one_decoded(tmp_path):
    """One price of a group is no number: the group's average is unbound, an
    error's, and the other groups' are theirs. No other price is decoded."""
    prices = [f"{i}.25" for i in range(30)]
    prices[7] = "n/a"
    graph = _graph(tmp_path, _lines(_usd(*prices), 3))
    counting = counting_term_dict(graph)
    register_sparql_pushdown()
    rows = dict(run(graph, PREFIXES + _AVERAGE))
    assert rows[URIRef(f"{EX}g1")] is None
    assert rows[URIRef(f"{EX}g0")] == Literal("13.75", datatype=XSD.float)
    assert counting.decoded == 3 + 1


def test_a_sample_decodes_the_terms_it_answers(tmp_path):
    """SAMPLE is a group's first bound value, of any type, found by its
    code."""
    terms = ['"a"', f"<{EX}i>", typed("3", "integer"), '"d"@en', "_:e", '"f"']
    graph = _graph(tmp_path, _lines(terms, 2))
    counting = counting_term_dict(graph)
    register_sparql_pushdown()
    sparql = "SELECT ?g (SAMPLE(?v) AS ?r) WHERE { ?s ex:g ?g OPTIONAL { ?s ex:p ?v } } GROUP BY ?g"
    rows = dict(run(graph, PREFIXES + sparql))
    assert set(rows) == {URIRef(f"{EX}g0"), URIRef(f"{EX}g1")}
    assert all(term is not None for term in rows.values())
    assert counting.decoded == 2 + 2
