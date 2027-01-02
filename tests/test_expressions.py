"""An expression has one value, wherever a query puts it: in a FILTER, a BIND,
a SELECT, an ORDER BY, a HAVING or an aggregate, and with its constants
written in it or bound by a VALUES table, a BIND, a sub-SELECT or
``initBindings``."""

import pytest
from bench.generic import expressions
from rdflib import Graph, Literal, URIRef
from tests.support import store_file, typed

from vortex_rdflib import VortexRdflibStore
from vortex_rdflib.terms import parse_spelling

PREFIX = "PREFIX : <http://ex.org/> PREFIX xsd: <http://www.w3.org/2001/XMLSchema#> "


def _graph(tmp_path, rows, name="data") -> Graph:
    """A graph of ``(subject, predicate, object spelling)`` rows."""
    lines = [f"<http://ex.org/{s}> <http://ex.org/{p}> {o} .\n" for s, p, o in rows]
    return Graph(store=VortexRdflibStore(store_file(tmp_path, lines, name)))


def _solutions(graph, query, **options) -> list[tuple]:
    """A query's solutions, sorted: each variable's value, a name of the data
    by its local part, a number by its value, any other literal as it is
    spelled, and ``None`` where it is unbound."""
    result = graph.query(PREFIX + query, **options)

    def shown(term):
        if term is None:
            return None
        if isinstance(term, URIRef):
            return term.removeprefix("http://ex.org/")
        return term.n3()

    rows = [tuple(shown(row.get(var)) for var in result.vars) for row in result.bindings]
    return sorted(rows, key=repr)


# --- a number a query computes ---------------------------------------------------


@pytest.fixture(scope="module")
def ratios(tmp_path_factory):
    """Names with a double ``f`` and the integer zero ``i``, and a limit
    ``l``; ``is`` holds the data's own infinities."""
    rows = []
    for name, f in (("a", "3.0"), ("b", "1.0"), ("c", "-1.0"), ("d", "0.0")):
        rows += [(name, "f", typed(f, "double")), (name, "i", typed("0", "integer"))]
    rows += [(name, "l", typed(str(n), "integer")) for n, name in enumerate("abcd")]
    rows += [("top", "is", typed("INF", "double")), ("low", "is", typed("-INF", "double"))]
    return _graph(tmp_path_factory.mktemp("ratios"), rows)


RATIO = "?s :f ?f ; :i ?i ."


@pytest.mark.parametrize(
    ("condition", "kept"),
    [
        ("{x} > 1", ["a", "b"]),
        ("{x} < 0", ["c"]),
        ("{x} = {x}", ["a", "b", "c"]),
        ("{x} != {x}", ["d"]),
        ("{x} > 1e300", ["a", "b"]),
        ('STR({x}) = "INF"', ["a", "b"]),
        ('STR({x}) = "NaN"', ["d"]),
        ("isNumeric({x})", ["a", "b", "c", "d"]),
    ],
)
def test_a_ratio_is_the_same_number_in_every_place(ratios, condition, kept):
    """A float division by zero is an infinity or NaN. Both are numbers, and
    stay so in a BIND, a sub-SELECT, an aggregate and a HAVING."""
    expected = [(name,) for name in kept]
    forms = {
        "filter": f"SELECT ?s {{ {RATIO} FILTER({condition.format(x='(?f / ?i)')}) }}",
        "bind": f"SELECT ?s {{ {RATIO} BIND(?f / ?i AS ?x) FILTER({condition.format(x='?x')}) }}",
        "subselect": f"SELECT ?s {{ {{ SELECT ?s (?f / ?i AS ?x) {{ {RATIO} }} }} "
        f"FILTER({condition.format(x='?x')}) }}",
        "aggregate": f"SELECT ?s {{ {{ SELECT ?s (SUM(?f / 0) AS ?x) {{ {RATIO} }} GROUP BY ?s }} "
        f"FILTER({condition.format(x='?x')}) }}",
        "having": f"SELECT ?s {{ {RATIO} }} GROUP BY ?s "
        f"HAVING({condition.format(x='(SUM(?f / 0))')})",
    }
    found = {form: _solutions(ratios, query) for form, query in forms.items()}
    assert found == dict.fromkeys(forms, expected)


def test_a_computed_infinity_is_added_up_and_compared(ratios):
    """The sum of a sub-SELECT's sums, and a comparison of data with one."""
    total = (
        f"SELECT (SUM(?x) AS ?t) {{ {{ SELECT ?s (SUM(?f / 0) AS ?x) {{ {RATIO} }} GROUP BY ?s }} "
        "FILTER(?x > 0) }"
    )
    assert _solutions(ratios, total) == [(typed("INF", "double"),)]
    below = (
        f"SELECT ?s ?o {{ ?o :l ?l . {{ SELECT ?s (SUM(?f / 0) AS ?x) {{ {RATIO} }} "
        "GROUP BY ?s } FILTER(?l < ?x && ?x > 2) }"
    )
    assert _solutions(ratios, below) == [(name, other) for name in "ab" for other in "abcd"]


def test_a_computed_infinity_is_the_datas_infinity(ratios):
    """A computed term is the data's term of its spelling: they join."""
    for query in (
        f"SELECT ?s ?o {{ {{ SELECT ?s (SUM(?f / 0) AS ?x) {{ {RATIO} }} GROUP BY ?s }} "
        "?o :is ?x }",
        f"SELECT ?s ?o {{ {RATIO} BIND(?f / ?i AS ?x) ?o :is ?x }}",
        f"SELECT ?s ?o {{ {RATIO} ?o :is ?x FILTER(sameTerm(?x, ?f / ?i)) }}",
    ):
        assert _solutions(ratios, query) == [("a", "top"), ("b", "top"), ("c", "low")], query


def test_an_infinity_is_written_as_xml_schema_spells_it(ratios):
    for query in (
        f"SELECT ?s (?f / ?i AS ?x) {{ {RATIO} }}",
        f"SELECT ?s (SUM(?f / 0) AS ?x) {{ {RATIO} }} GROUP BY ?s",
        f"SELECT ?s (MAX(?f / 0) AS ?x) {{ {RATIO} FILTER(?s != :d) }} GROUP BY ?s",
        f"SELECT ?s ?x {{ {RATIO} BIND(?f / ?i AS ?x) }} ORDER BY ?x",
    ):
        found = dict(_solutions(ratios, query))
        assert found["b"] == typed("INF", "double"), query
        assert found["c"] == typed("-INF", "double"), query
        assert found.get("d", typed("NaN", "double")) == typed("NaN", "double"), query


def test_a_float_keeps_its_spelling(tmp_path):
    """A float is written with the fewest digits that read back as it, as
    Python writes a double."""
    spelled = {"9250": "9250.0", "0.1": "0.1", "1e-3": "0.001", "1e20": "1e+20", "0": "0.0"}
    graph = _graph(tmp_path, [(f"s{n}", "v", typed(v, "float")) for n, v in enumerate(spelled)])
    query = "SELECT (?v * 1 AS ?x) { ?s :v ?v }"
    assert _solutions(graph, query) == sorted([(typed(x, "float"),) for x in spelled.values()])
    query = "SELECT (SUM(?v) AS ?x) { ?s :v ?v } GROUP BY ?s"
    assert _solutions(graph, query) == sorted([(typed(x, "float"),) for x in spelled.values()])


# --- a constant, wherever the query binds it ----------------------------------------


@pytest.fixture(scope="module")
def dated(tmp_path_factory):
    """Events with a dateTime, a duration, a time, a year, a float and a
    string."""
    rows = []
    for n in range(12):
        rows += [
            (f"e{n}", "at", typed(f"2020-{n + 1:02}-15T12:00:00Z", "dateTime")),
            (f"e{n}", "on", typed(f"2020-{n + 1:02}-15", "date")),
            (f"e{n}", "for", typed(f"P{n}D", "dayTimeDuration")),
            (f"e{n}", "time", typed(f"{n + 8:02}:30:00", "time")),
            (f"e{n}", "year", typed(f"{2010 + n}", "gYear")),
            (f"e{n}", "f", typed(f"{n}.1", "float")),
            (f"e{n}", "d", typed(f"{n}.1", "double")),
            (f"e{n}", "s", f'"n{n}"'),
        ]
    return _graph(tmp_path_factory.mktemp("dated"), rows)


#: A property, a condition on its value ?v and on a constant ?c, the constant,
#: and the events it keeps. SPARQL 1.1 leaves durations, times and years open,
#: and a date plus a duration: rdflib's operators answer those.
CONSTANTS = [
    (
        "at",
        '?v < ?c + "P30D"^^xsd:dayTimeDuration',
        typed("2020-03-01T00:00:00Z", "dateTime"),
        range(3),
    ),
    (
        "at",
        '?v >= ?c - "P30D"^^xsd:duration',
        typed("2020-12-01T00:00:00Z", "dateTime"),
        (10, 11),
    ),
    (
        "at",
        '?v + "P1D"^^xsd:duration + ?c = "2020-03-17T12:00:00Z"^^xsd:dateTime',
        typed("P1D", "duration"),
        (2,),
    ),
    (
        "at",
        '?v - ?c = "P14DT12H"^^xsd:duration',
        typed("2020-06-01T00:00:00Z", "dateTime"),
        (5,),
    ),
    ("at", "?v > ?c", typed("2020-11-15T13:00:00+01:00", "dateTime"), (11,)),
    ("on", '?v + ?c > "2020-12-20"^^xsd:date', typed("P7D", "dayTimeDuration"), (11,)),
    ("for", "?v = ?c", typed("PT216H", "dayTimeDuration"), (9,)),
    ("time", "?v = ?c", typed("09:30:00", "time"), (1,)),
    ("year", "?v = ?c", typed("2012", "gYear"), (2,)),
    ("year", "?v IN (?c, 5)", typed("2012", "gYear"), (2,)),
    ("f", "?v = ?c", typed("2.1", "decimal"), (2,)),
    ("f", "?v + 0.5 = ?c", typed("3.6", "float"), (3,)),
    ("d", "?v > ?c / 2", typed("20.2", "double"), (11,)),
    ("d", "?v < 1e0 / ?c", typed("0", "double"), range(12)),
    ("d", "?v > ABS(?c)", typed("-9.5", "decimal"), (10, 11)),
    ("d", "FLOOR(?v) = ROUND(?c)", typed("3.5", "decimal"), (4,)),
    ("s", '?v = CONCAT("n", ?c)', '"7"', (7,)),
    ("s", 'REGEX(?v, CONCAT(?c, "$"))', '"1"', (1, 11)),
    ("s", "STRLEN(?v) > STRLEN(?c)", '"ab"', (10, 11)),
]


@pytest.mark.parametrize(("prop", "condition", "constant", "kept"), CONSTANTS)
def test_a_constant_answers_alike_wherever_it_is_bound(dated, prop, condition, constant, kept):
    """A condition on a constant written in the FILTER, and on one a VALUES
    table, a BIND, a sub-SELECT or ``initBindings`` binds."""
    pattern = f"?s :{prop} ?v"
    literal = parse_spelling(constant)
    term = Literal(literal.lex, datatype=literal.dt, normalize=False)
    found = {
        "written": _solutions(
            dated, f"SELECT ?s {{ {pattern} FILTER({condition.replace('?c', constant)}) }}"
        ),
        "values": _solutions(
            dated, f"SELECT ?s {{ {pattern} VALUES ?c {{ {constant} }} FILTER({condition}) }}"
        ),
        "bind": _solutions(
            dated, f"SELECT ?s {{ {pattern} BIND({constant} AS ?c) FILTER({condition}) }}"
        ),
        "subselect": _solutions(
            dated,
            f"SELECT ?s {{ {pattern} {{ SELECT ({constant} AS ?c) {{}} }} FILTER({condition}) }}",
        ),
        "optional": _solutions(
            dated,
            f"SELECT ?s {{ VALUES ?c {{ {constant} }} "
            f"OPTIONAL {{ {pattern} FILTER({condition}) }} }}",
        ),
        "initBindings": _solutions(
            dated, f"SELECT ?s {{ {pattern} FILTER({condition}) }}", initBindings={"c": term}
        ),
    }
    assert found == dict.fromkeys(found, sorted([(f"e{n}",) for n in kept], key=repr))


# --- a part outside the operators ----------------------------------------------------


@pytest.mark.parametrize(
    ("condition", "kept"),
    [
        # IN compares values, and "042" is 42, whatever stands beside it.
        ("?v IN (42, 7) || ABS(?v) > 100", ["byte", "deep", "padded"]),
        ("?v IN (42, 7) || STRLEN(STR(?v)) > 3", ["byte", "deep", "padded"]),
        ("?v NOT IN (42, 7) && ROUND(?v) = ?v", ["deep"]),
        ("IF(?v IN (42), true, ?v < -100)", ["deep", "padded"]),
        ("COALESCE(?v < 10, false)", ["byte", "deep"]),
        # An ill-typed literal is no number: its comparison is an error.
        ("?v > 1 || YEAR(?v) > 2000", ["byte", "padded"]),
        ("!(ABS(?v) > 10) || ?v = 42", ["byte", "nan", "padded"]),
    ],
)
def test_a_function_leaves_the_operators_beside_it_as_they_are(tmp_path, condition, kept):
    graph = _graph(
        tmp_path,
        [
            ("padded", "v", typed("042", "integer")),
            ("byte", "v", typed("7", "byte")),
            ("deep", "v", typed("-500", "decimal")),
            ("nan", "v", typed("NaN", "double")),
            ("bad", "v", typed("abc", "integer")),
        ],
    )
    filtered = f"SELECT ?s {{ ?s :v ?v FILTER({condition}) }}"
    bound = f"SELECT ?s {{ ?s :v ?v BIND(({condition}) AS ?r) FILTER(?r) }}"
    expected = [(name,) for name in kept]
    assert _solutions(graph, filtered) == expected
    assert _solutions(graph, bound) == expected


# --- expressions nobody would think of ------------------------------------------------


@pytest.fixture(scope="module")
def terms(tmp_path_factory) -> Graph:
    """Terms of every kind, two to a subject."""
    path = store_file(tmp_path_factory.mktemp("terms"), expressions.statements())
    return Graph(store=VortexRdflibStore(path))


@pytest.mark.parametrize("seed", range(1, 101))
def test_a_random_expression_has_one_value(terms, seed):
    assert expressions.differing(terms, seed) == {}
