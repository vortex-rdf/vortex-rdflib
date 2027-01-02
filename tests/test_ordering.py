"""One order of terms, for ORDER BY, MIN and MAX (``filters/ordering.py``).

rdflib's comparator is no order of all terms. ``"5"^^xsd:byte`` comes before
``"2020-01-01"^^xsd:date``, by datatype, and the date before
``"3"^^xsd:integer``, but 5 comes after 3: what a sort, a MIN or a MAX
answered turned on the order of the rows. A decimal beside a NaN ended the
query with ``decimal.InvalidOperation``.
"""

import itertools
import random

import pytest
from bench.generic.expressions import TERMS
from rdflib import Graph
from tests.support import run_ordered, store_file, typed

from vortex_rdflib import VortexRdflibStore, register_sparql_pushdown
from vortex_rdflib.filters import ordering, values
from vortex_rdflib.terms import parse_spelling, term_of

#: Terms of every kind in the order they sort, those of one line as equals.
ORDERED = [
    ["_:a"],
    ["_:b1"],
    ["_:b10"],
    ["_:b2"],
    ["<http://ex/a>"],
    ["<http://ex/a#c>"],
    ["<http://ex/a/b>"],
    ["<http://ex/ab>"],
    # Literals, by datatype: one nobody reads a value in, by its text.
    ['"10"^^<http://ex/dt>'],
    ['"9"^^<http://ex/dt>'],
    [typed("0", "boolean"), typed("false", "boolean")],
    [typed("1", "boolean"), typed("true", "boolean")],
    [typed("TRUE", "boolean")],
    [typed("2019-12-31", "date")],
    [typed("2020-01-01", "date")],
    [typed("2020-01-01Z", "date"), typed("2020-01-01+00:00", "date")],
    [typed("2019-02-30", "date")],
    # A dateTime without a timezone is read in UTC.
    [typed("2019-01-01T00:00:00Z", "dateTime")],
    [typed("2020-01-01T00:00:00", "dateTime"), typed("2019-12-31T24:00:00", "dateTime")],
    [typed("2020-01-01T00:00:00Z", "dateTime"), typed("2020-01-01T01:00:00+01:00", "dateTime")],
    [typed("12020-01-01T00:00:00", "dateTime")],
    [typed("2019-02-30T00:00:00Z", "dateTime")],
    # Durations by their length, a month as the mean one.
    [typed("-P1Y", "duration")],
    [typed("P2D", "duration"), typed("PT48H", "duration")],
    [typed("P10D", "duration")],
    [typed("P30D", "duration")],
    [typed("P1M", "duration")],
    [typed("P31D", "duration")],
    [typed("P1Y", "duration"), typed("P12M", "duration")],
    [typed("1 year", "duration")],
    [typed("12020", "gYear")],
    [typed("2020", "gYear")],
    # Every number in one place, a NaN before the others.
    [typed("NaN", "double"), typed("NaN", "float")],
    [typed("-INF", "double")],
    [typed("-2.5", "decimal"), typed("-2.5", "double")],
    [typed("0", "integer"), typed("-0.0", "decimal"), typed("-0.0", "double")],
    [typed("1", "integer"), typed("01", "byte"), typed("1.0", "decimal"), typed("1e0", "float")],
    [typed("5", "byte")],
    [typed("10", "integer")],
    [typed("1e400", "decimal").replace("1e400", "1" + 400 * "0")],
    [typed("INF", "double"), typed("INF", "float")],
    [typed("1x", "integer")],
    [typed("300", "byte")],
    [typed("y", "decimal")],
    # Strings by their text, then the tagged ones by tag and text.
    ['""'],
    ['"B"'],
    ['"a"', '"a"^^<http://www.w3.org/2001/XMLSchema#string>'],
    ['"ab"'],
    ['"b"@en', '"b"@EN'],
    ['"a"@fr'],
    [typed("08:00:00", "time")],
    [typed("10:00:00+01:00", "time")],
    [typed("09:30:00", "time")],
    [typed("10:00:00Z", "time")],
    [typed("25:00:00", "time")],
]


def _ranks(spellings) -> dict:
    return ordering.ranks({}, ((spelling, spelling) for spelling in spellings))


def _lines(ranks: dict) -> list[set]:
    """The keys of ``ranks``, those of one rank together, in order."""
    ordered = sorted(ranks, key=ranks.__getitem__)
    return [set(line) for _, line in itertools.groupby(ordered, key=ranks.__getitem__)]


@pytest.mark.parametrize("seed", range(20))
def test_terms_have_one_order_whatever_order_they_come_in(seed):
    spellings = [spelling for line in ORDERED for spelling in line]
    random.Random(seed).shuffle(spellings)
    assert _lines(_ranks(spellings)) == [set(line) for line in ORDERED]


@pytest.mark.parametrize("seed", range(20))
def test_the_order_of_some_terms_is_that_of_all(seed):
    """What else is sorted with two terms does not move them."""
    some = set(random.Random(seed).sample([s for line in ORDERED for s in line], 12))
    assert _lines(_ranks(some)) == [found for line in ORDERED if (found := some & set(line))]


def test_an_unbound_value_comes_first():
    ranks = ordering.ranks({2: None, 3: None}, [(1, "_:a")])
    assert ranks[2] == ranks[3] < ranks[1]


@pytest.mark.parametrize("spelling", ['"a\\"b"', '"a\\nb"', '"\\u0001"', '"a\\\\"', *TERMS])
def test_a_spelling_says_the_place_of_its_term(spelling):
    assert ordering.ranks({1: parse_spelling(spelling)}, [(2, spelling)]) == {1: 0, 2: 0}


def test_no_terms_have_no_ranks():
    assert ordering.ranks({}) == {}


def test_the_order_is_the_one_less_than_gives():
    """SPARQL's ``<`` is the order wherever it compares two terms (§15.1)."""
    spellings = list(dict.fromkeys([*TERMS, *(s for line in ORDERED for s in line)]))
    ranks = _ranks(spellings)
    less = [
        (a, b)
        for a, b in itertools.permutations(spellings, 2)
        if values.compare("<", parse_spelling(a), parse_spelling(b)) is True
    ]
    assert len(less) > 400
    assert [(a, b) for a, b in less if ranks[a] >= ranks[b]] == []


#: Kinds of terms of which rdflib's comparator is an order.
RDFLIB_ORDERS = {
    "blank nodes": ["_:a", "_:b1", "_:b10", "_:b2"],
    "IRIs": [f"<http://ex/{name}>" for name in ("a", "a#c", "a/b", "ab")],
    "strings": ['""', '"B"', '"a"', '"ab"', '"b"@en', '"a"@fr', '"c"@fr'],
    "numbers": [
        typed("-INF", "double"),
        typed("-3", "integer"),
        typed("0.5", "decimal"),
        typed("1", "byte"),
        typed("1.5", "float"),
        typed("10", "integer"),
    ],
    "dateTimes": [typed(f"{y}-01-01T00:00:00Z", "dateTime") for y in (1999, 2019, 2020)],
    "dates": [typed(f"{y}-01-01", "date") for y in (1999, 2019, 2020)],
    "times": [typed(f"{at}:00:00", "time") for at in ("08", "09", "10")],
    "days": [typed(f"P{n}D", "duration") for n in (2, 10, 100)],
    "booleans": [typed("false", "boolean"), typed("true", "boolean")],
    "datatypes": ['"b"^^<http://ex/d1>', '"a"^^<http://ex/d2>', typed("2020", "gYear"), '"a"'],
}


@pytest.mark.parametrize("kind", RDFLIB_ORDERS)
def test_the_order_is_rdflibs_where_that_is_one(kind):
    spellings = RDFLIB_ORDERS[kind]
    ranks = _ranks(spellings)
    terms = {spelling: term_of(parse_spelling(spelling)) for spelling in spellings}
    for a, b in itertools.permutations(spellings, 2):
        assert (ranks[a] < ranks[b]) == (terms[a] < terms[b]), (a, b)


# --- A query's answers ---------------------------------------------------------------

#: Values rdflib's comparator fails on, or answers by the order of the rows;
#: and IRIs, whose MIN rdflib answers with a literal of the IRI's text.
VALUES = {
    "decimals and a NaN": [
        typed("1.5", "decimal"),
        typed("NaN", "double"),
        typed("0.5", "decimal"),
        typed("2.5", "decimal"),
    ],
    "numbers and dates": [
        typed("5", "byte"),
        typed("2020-01-01", "date"),
        typed("3", "integer"),
    ],
    "durations": [typed(span, "duration") for span in ("P10D", "P2D", "P1Y")],
    "ill-typed numbers": [typed(n, "integer") for n in ("10", "9", "1x")],
    "dateTimes": [
        typed("2020-01-01T00:00:00", "dateTime"),
        typed("2019-01-01T00:00:00Z", "dateTime"),
        typed("2021-01-01T00:00:00Z", "dateTime"),
    ],
    "IRIs": ["<http://ex/b>", "<http://ex/a>", "<http://ex/c>"],
    "every kind": [line[0] for line in ORDERED if not line[0].startswith("_:")],
}


def _terms_in_order(spellings) -> list:
    ranks = _ranks(spellings)
    return [term_of(parse_spelling(s)) for s in sorted(spellings, key=ranks.__getitem__)]


@pytest.mark.parametrize("kind", VALUES)
def test_order_by_min_and_max_follow_the_order_in_any_order_of_the_rows(tmp_path, kind):
    register_sparql_pushdown()
    path = store_file(tmp_path, ["<http://ex/s> <http://ex/p> <http://ex/o> .\n"])
    graph = Graph(store=VortexRdflibStore(path))
    expected = _terms_in_order(VALUES[kind])
    orders = list(itertools.islice(itertools.permutations(VALUES[kind]), 6))
    for values_in_order in [*orders, VALUES[kind][::-1]]:
        table = f"VALUES ?v {{ {' '.join(values_in_order)} }}"
        ascending = run_ordered(graph, f"SELECT ?v WHERE {{ {table} }} ORDER BY ?v")
        assert [term for (term,) in ascending] == expected
        descending = run_ordered(graph, f"SELECT ?v WHERE {{ {table} }} ORDER BY DESC(?v)")
        assert [term for (term,) in descending] == expected[::-1]
        ends = run_ordered(graph, f"SELECT (MIN(?v) AS ?a) (MAX(?v) AS ?b) WHERE {{ {table} }}")
        assert ends == [(expected[0], expected[-1])]


@pytest.mark.parametrize("kind", VALUES)
def test_every_value_of_the_data_has_its_place(tmp_path, kind):
    """Over a pattern, grouped, by a computed value and in a sub-SELECT."""
    register_sparql_pushdown()
    found = [
        f"<http://ex/s{i}> <http://ex/p> {term} .\n<http://ex/s{i}> <http://ex/g> <http://ex/o> .\n"
        for i, term in enumerate(VALUES[kind])
    ]
    graph = Graph(store=VortexRdflibStore(store_file(tmp_path, found)))
    expected = _terms_in_order(VALUES[kind])
    pattern = "?s <http://ex/p> ?v"
    ends = [(expected[0], expected[-1])]
    for order_by in (
        f"SELECT ?v WHERE {{ {pattern} }} ORDER BY ?v",
        f"SELECT ?v WHERE {{ {pattern} }} ORDER BY (COALESCE(?v))",
        f"SELECT ?v WHERE {{ {pattern} BIND(COALESCE(?v) AS ?w) }} ORDER BY ?w",
        f"SELECT ?v WHERE {{ {{ SELECT ?v WHERE {{ {pattern} }} }} }} ORDER BY ?v",
        f"SELECT ?v WHERE {{ {pattern} }} ORDER BY ?v LIMIT 100",
    ):
        assert [term for (term,) in run_ordered(graph, order_by)] == expected, order_by
    for extrema in (
        f"SELECT (MIN(?v) AS ?a) (MAX(?v) AS ?b) WHERE {{ {pattern} }}",
        f"SELECT (MIN(COALESCE(?v)) AS ?a) (MAX(COALESCE(?v)) AS ?b) WHERE {{ {pattern} }}",
        f"SELECT (MIN(?v) AS ?a) (MAX(?v) AS ?b) WHERE {{ {pattern} ; <http://ex/g> ?g }}"
        " GROUP BY ?g",
    ):
        assert run_ordered(graph, extrema) == ends, extrema
