"""A query's ``HAVING`` over the aggregate the hook answers, decided on the
codes of the groups' results before any solution is made (vortex-rdflib#117).

rdflib's ``Filter`` of a query's ``HAVING`` reads the ``AggregateJoin``'s
solutions, so the hook made a literal of every group's sum and average, and
the ``HAVING`` tested each solution's terms, though few groups pass, as in
BSBM BI Q6, which keeps the reviewers whose average is far above the rest.
The ``HAVING`` is now decided as a sub-SELECT's is (vortex-rdflib#93), over
the codes of the results it reads, and solutions are made of the groups it
keeps alone. An aggregate written twice, as Q6's average is in its
``SELECT`` and its ``HAVING``, is folded once. The answers are checked
against Oxigraph's, and against rdflib's own where the two spell a number
apart."""

import pytest
from rdflib import Dataset, Literal, URIRef, Variable
from tests import oracle
from tests.support import both_ways, captured_trace
from vortex_rdf import serialize_rdf

from vortex_rdflib import VortexRdflibStore, register_sparql_pushdown
from vortex_rdflib.pushdown import folding
from vortex_rdflib.settings import SETTINGS

_XSD = "http://www.w3.org/2001/XMLSchema#"

#: Reviews and their scores, per reviewer: carol's "n/a" makes her sum and
#: her average errors; bob's sum is a decimal; dave and erin have one review.
DATA = f"""
<http://ex/r1> <http://ex/reviewer> <http://ex/alice> .
<http://ex/r1> <http://ex/score> "8"^^<{_XSD}integer> .
<http://ex/r2> <http://ex/reviewer> <http://ex/alice> .
<http://ex/r2> <http://ex/score> "9"^^<{_XSD}integer> .
<http://ex/r3> <http://ex/reviewer> <http://ex/bob> .
<http://ex/r3> <http://ex/score> "3"^^<{_XSD}integer> .
<http://ex/r4> <http://ex/reviewer> <http://ex/bob> .
<http://ex/r4> <http://ex/score> "4.5"^^<{_XSD}decimal> .
<http://ex/r5> <http://ex/reviewer> <http://ex/carol> .
<http://ex/r5> <http://ex/score> "n/a" .
<http://ex/r6> <http://ex/reviewer> <http://ex/carol> .
<http://ex/r6> <http://ex/score> "7"^^<{_XSD}integer> .
<http://ex/r7> <http://ex/reviewer> <http://ex/dave> .
<http://ex/r7> <http://ex/score> "10"^^<{_XSD}integer> .
<http://ex/r8> <http://ex/reviewer> <http://ex/erin> .
<http://ex/r8> <http://ex/score> "6"^^<{_XSD}integer> .
"""

_REVIEWS = "?v <http://ex/reviewer> ?r ; <http://ex/score> ?s"

#: Queries whose HAVING the hook decides over the codes, by name; Oxigraph's
#: answers are theirs.
HAVING = {
    "average": f"""SELECT ?r (AVG(?s) AS ?a) WHERE {{ {_REVIEWS} }} GROUP BY ?r
        HAVING (AVG(?s) > 5)""",
    # BSBM BI Q6's shape: one aggregate against another.
    "two-aggregates": f"""SELECT ?r (AVG(?s) AS ?a) WHERE {{ {_REVIEWS} }} GROUP BY ?r
        HAVING (AVG(?s) > MIN(?s) * 1.05)""",
    "sum": f"SELECT ?r (SUM(?s) AS ?t) WHERE {{ {_REVIEWS} }} GROUP BY ?r HAVING (SUM(?s) >= 10)",
    "not-projected": f"SELECT ?r WHERE {{ {_REVIEWS} }} GROUP BY ?r HAVING (AVG(?s) > 5)",
    "count": f"""SELECT ?r (COUNT(*) AS ?n) WHERE {{ {_REVIEWS} }} GROUP BY ?r
        HAVING (COUNT(*) > 1)""",
    "count-distinct": f"""SELECT ?r WHERE {{ {_REVIEWS} }} GROUP BY ?r
        HAVING (COUNT(DISTINCT ?s) = 2)""",
    "spread": f"""SELECT ?r (MAX(?s) AS ?hi) WHERE {{ {_REVIEWS} }} GROUP BY ?r
        HAVING (MAX(?s) - MIN(?s) > 1)""",
    # A group key, which rdflib reads as a SAMPLE of it.
    "group-key": f"""SELECT ?r (COUNT(*) AS ?n) WHERE {{ {_REVIEWS} }} GROUP BY ?r
        HAVING (COUNT(*) > 0 && isIRI(?r) && ?r != <http://ex/bob>)""",
    # A HAVING of no aggregate, whose key rdflib reads as a SAMPLE all the same.
    "key-alone": f"SELECT ?r WHERE {{ {_REVIEWS} }} GROUP BY ?r HAVING (?r IN (<http://ex/bob>))",
    # BSBM BI Q6, whose floats rdflib and Oxigraph spell alike here.
    "q6": f"""PREFIX xsd: <{_XSD}>
        SELECT ?r (AVG(xsd:float(?s)) AS ?a) WHERE {{ {_REVIEWS} }} GROUP BY ?r
        HAVING (AVG(xsd:float(?s)) > MIN(xsd:float(?s)) * 1.05)""",
    # DISTINCT and plain averages are two aggregates, not one.
    "distinct-and-plain": f"""SELECT ?r (AVG(DISTINCT ?s) AS ?d) (AVG(?s) AS ?a)
        WHERE {{ {_REVIEWS} }} GROUP BY ?r HAVING (AVG(?s) > 4)""",
    # carol's "n/a" leaves the average unbound; rdflib drops a solution
    # that binds nothing, so the count is projected too.
    "no-group-by": f"""SELECT (AVG(?s) AS ?a) (COUNT(*) AS ?n) WHERE {{ {_REVIEWS} }}
        HAVING (COUNT(*) > 3)""",
    "no-group-by-fails": f"SELECT (COUNT(*) AS ?n) WHERE {{ {_REVIEWS} }} HAVING (COUNT(*) > 99)",
    # The group of no rows: its sum is 0.
    "no-rows": "SELECT (SUM(?s) AS ?t) WHERE { ?v <http://ex/nothing> ?s } HAVING (SUM(?s) = 0)",
    "no-groups": """SELECT ?r (COUNT(*) AS ?n) WHERE { ?v <http://ex/nothing> ?r }
        GROUP BY ?r HAVING (COUNT(*) >= 0)""",
    "false": f"SELECT ?r WHERE {{ {_REVIEWS} }} GROUP BY ?r HAVING (false)",
    # The alias is bound after the HAVING, which sees it unbound.
    "alias": f"SELECT ?r (AVG(?s) AS ?a) WHERE {{ {_REVIEWS} }} GROUP BY ?r HAVING (?a > 5)",
    "sorted": f"""SELECT ?r (AVG(?s) AS ?a) WHERE {{ {_REVIEWS} }} GROUP BY ?r
        HAVING (AVG(?s) > 5) ORDER BY DESC(?a) LIMIT 2""",
    # The ORDER BY reads an aggregate of its own, which the solutions bind.
    "sorted-by-aggregate": f"""SELECT ?r WHERE {{ {_REVIEWS} }} GROUP BY ?r
        HAVING (AVG(?s) > 5) ORDER BY DESC(SUM(?s)) LIMIT 2""",
}

#: Without carol, whose "n/a" rdflib's SUM raises on and its AVG skips,
#: where SPARQL makes them errors.
_SCORED = f"{_REVIEWS} FILTER(?r != <http://ex/carol>)"

#: Numbers rdflib and Oxigraph spell apart (the double "10.0" and "10", the
#: decimal "17.0" and "17"): rdflib's answer is the hook's.
FLOATS = {
    "doubles": f"""SELECT ?r (AVG(?s * 1.0E0) AS ?a) WHERE {{ {_SCORED} }} GROUP BY ?r
        HAVING (AVG(?s * 1.0E0) > 5.5)""",
    # A computed number keeps the sub-SELECT's solutions rdflib's terms
    # (vortex-rdflib#93): rdflib's evaluation hands the HAVING to the hook.
    "sub-select-computed": f"""SELECT ?r ?x WHERE {{
        {{ SELECT ?r (AVG(?s) * 2 AS ?x) WHERE {{ {_SCORED} }} GROUP BY ?r
           HAVING (AVG(?s) > 5) }} }}""",
    "twice-no-having": f"""SELECT ?r (AVG(?s * 1.0E0) AS ?a) (AVG(?s * 1.0E0) AS ?b)
        (SUM(?s) AS ?t) (SUM(?s) AS ?u) WHERE {{ {_SCORED} }} GROUP BY ?r""",
}

#: Queries whose HAVING the route leaves to the FILTER over rdflib's
#: solutions, or to rdflib, by name: rdflib's answers are theirs.
LEFT = {
    "impure": f"SELECT ?r WHERE {{ {_REVIEWS} }} GROUP BY ?r HAVING (RAND() < 2)",
    # An aggregate the hook does not answer.
    "group-concat": f"""SELECT ?r (GROUP_CONCAT(?s) AS ?g) WHERE {{ {_REVIEWS} }} GROUP BY ?r
        HAVING (COUNT(*) > 1)""",
    # A key renamed below the HAVING.
    "renamed-key": f"""SELECT ?who (COUNT(*) AS ?n) WHERE {{ {_REVIEWS} }}
        GROUP BY (?r AS ?who) HAVING (COUNT(*) > 1)""",
}


@pytest.fixture(scope="module")
def quads_file(tmp_path_factory):
    directory = tmp_path_factory.mktemp("having")
    source = directory / "data.nq"
    source.write_text(DATA, encoding="utf-8")
    path = directory / "data.vortex"
    serialize_rdf(str(source), str(path), layout="dictionary")
    return str(path)


def _dataset(path: str, in_memory: bool = False) -> Dataset:
    register_sparql_pushdown()
    return Dataset(store=VortexRdflibStore(path, in_memory=in_memory), default_union=False)


def _rows(dataset: Dataset, sparql: str, **options) -> list[tuple]:
    return sorted(
        tuple("" if term is None else term.n3() for term in row)
        for row in dataset.query(sparql, **options)
    )


def _traced(monkeypatch, capsys) -> None:
    monkeypatch.setenv("VORTEX_RDF_TRACE_QUERY", "1")
    register_sparql_pushdown()
    capsys.readouterr()


def _events(trace: list[dict], name: str) -> list[dict]:
    return [event for event in trace if event["event"] == name]


@pytest.mark.parametrize("in_memory", [False, True], ids=["file", "mem"])
@pytest.mark.parametrize("sparql", HAVING.values(), ids=HAVING.keys())
def test_answers_as_sparql_does(quads_file, in_memory, sparql):
    assert _rows(_dataset(quads_file, in_memory), sparql) == oracle.query_rows(DATA, sparql)


@pytest.mark.parametrize("sparql", [*FLOATS.values(), *LEFT.values()], ids=[*FLOATS, *LEFT])
def test_answers_as_rdflib_does(quads_file, sparql):
    with_pushdown, without_pushdown = both_ways(_dataset(quads_file), sparql)
    assert with_pushdown == without_pushdown


_DECIDED = {
    **HAVING,
    "doubles": FLOATS["doubles"],
    "sub-select-computed": FLOATS["sub-select-computed"],
}


@pytest.mark.parametrize("sparql", _DECIDED.values(), ids=_DECIDED.keys())
def test_a_having_is_decided_over_the_codes(quads_file, monkeypatch, capsys, sparql):
    """The HAVING is decided over the codes of the groups' results, once,
    and not over rdflib's solutions of the aggregate."""
    dataset = _dataset(quads_file)
    _traced(monkeypatch, capsys)
    _rows(dataset, sparql)
    trace = captured_trace(capsys)
    assert _events(trace, "filter_over_rdflib_rows") == []
    assert len(_events(trace, "having_over_codes")) == 1


@pytest.mark.parametrize("sparql", LEFT.values(), ids=LEFT.keys())
def test_a_having_the_route_leaves_is_not_decided_over_the_codes(
    quads_file, monkeypatch, capsys, sparql
):
    dataset = _dataset(quads_file)
    _traced(monkeypatch, capsys)
    _rows(dataset, sparql)
    assert _events(captured_trace(capsys), "having_over_codes") == []


def _literals(monkeypatch) -> list:
    """The literal made of each computed number, in order."""
    made: list = []
    number_literal = folding._number_literal

    def spy(view):
        made.append(literal := number_literal(view))
        return literal

    monkeypatch.setattr(folding, "_number_literal", spy)
    return made


def test_literals_are_made_for_the_groups_kept_alone(quads_file, monkeypatch):
    """BSBM BI Q6's shape: of the five reviewers' averages, a literal is
    made of the three the HAVING keeps, and of no other."""
    dataset = _dataset(quads_file)
    made = _literals(monkeypatch)
    answer = list(dataset.query(HAVING["average"]))
    assert len(answer) == 3
    assert set(made) == {row[1] for row in answer}


def _folds(monkeypatch) -> list[str]:
    """The name of each aggregate folded, over every group, in order."""
    folded: list = []
    original = folding._folded

    def spy(ctx, store, fold, groups, column):
        folded.append(fold.agg.name.removeprefix("Aggregate_"))
        return original(ctx, store, fold, groups, column)

    monkeypatch.setattr(folding, "_folded", spy)
    return folded


@pytest.mark.parametrize(
    "sparql, folds",
    [
        (HAVING["average"], ["Avg"]),
        (HAVING["q6"], ["Avg", "Min"]),
        (FLOATS["twice-no-having"], ["Avg", "Sum"]),
    ],
    ids=["average", "q6", "twice-no-having"],
)
def test_an_aggregate_written_twice_is_folded_once(quads_file, monkeypatch, sparql, folds):
    """An average in the SELECT and the HAVING, or twice in the SELECT, is
    folded once, and so is a sum written twice (the answers are checked
    above)."""
    dataset = _dataset(quads_file)
    folded = _folds(monkeypatch)
    _rows(dataset, sparql)
    assert sorted(folded) == folds


def test_distinct_and_plain_averages_are_folded_apart(quads_file, monkeypatch):
    """``AVG(DISTINCT ?s)`` and ``AVG(?s)`` are folded apart, and the
    HAVING's ``AVG(?s)`` is the SELECT's: two folds, not three."""
    dataset = _dataset(quads_file)
    folded = _folds(monkeypatch)
    _rows(dataset, HAVING["distinct-and-plain"])
    assert folded == ["Avg", "Avg"]


def test_a_having_under_init_bindings_is_decided_over_the_codes(quads_file, monkeypatch, capsys):
    """The query's ``initBindings`` bind a variable of the pattern: the
    aggregate is folded under them, and its HAVING decided over the codes."""
    sparql = HAVING["average"]
    dataset = _dataset(quads_file)
    _traced(monkeypatch, capsys)
    for review in ("r1", "r3", "r5"):
        options = {"initBindings": {Variable("v"): URIRef(f"http://ex/{review}")}}
        expected = oracle.query_rows(DATA, sparql.replace("?v", f"<http://ex/{review}>"))
        assert _rows(dataset, sparql, **options) == expected
    assert len(_events(captured_trace(capsys), "having_over_codes")) == 3


def test_init_bindings_a_having_reads_stay_rdflib_s(quads_file):
    """rdflib reads every variable of a HAVING as a SAMPLE of it, and one
    of a variable the ``initBindings`` bind it folds itself, with the whole
    aggregate: the answer is rdflib's."""
    sparql = f"SELECT ?r WHERE {{ {_SCORED} }} GROUP BY ?r HAVING (AVG(?s) > ?least)"
    options = {"initBindings": {Variable("least"): Literal(5)}}
    with_pushdown, without_pushdown = both_ways(
        _dataset(quads_file), sparql, runner=lambda graph, query: _rows(graph, query, **options)
    )
    assert with_pushdown == without_pushdown


def test_a_having_with_aggregates_left_to_rdflib_stays_rdflib_s(quads_file, monkeypatch, capsys):
    """With the aggregate left to rdflib (``VORTEX_RDF_PUSHDOWN_OPS``), the
    HAVING is the FILTER's over rdflib's solutions, and the answer SPARQL's."""
    monkeypatch.setattr(SETTINGS, "enabled_ops", SETTINGS.enabled_ops - {"AggregateJoin"})
    dataset = _dataset(quads_file)
    _traced(monkeypatch, capsys)
    sparql = HAVING["two-aggregates"].replace(_REVIEWS, _SCORED)
    with_pushdown, without_pushdown = both_ways(dataset, sparql)
    assert with_pushdown == without_pushdown
    assert _events(captured_trace(capsys), "having_over_codes") == []
