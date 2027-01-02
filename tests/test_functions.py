"""SPARQL's functions (§17.4) over terms of every kind, as a query's ``BIND``
and ``FILTER`` evaluate them: against Oxigraph's answer where it follows the
specification, and the specification's where it does not."""

import re

import pytest
from rdflib import Graph, Literal, URIRef, Variable
from rdflib.plugins.sparql import operators
from rdflib.plugins.sparql.sparql import SPARQLError
from tests import oracle
from tests.support import captured_trace, left_to_rdflib, store_file, typed

from vortex_rdflib import VortexRdflibStore

PREFIX = (
    "PREFIX : <http://ex.org/> PREFIX ex: <http://ex.org/ns#> "
    "PREFIX xsd: <http://www.w3.org/2001/XMLSchema#> "
)

#: Terms of every kind and datatype, by the spelling the data gives them.
TERMS = [
    '"abc"',
    '"Hello World"@en',
    '""',
    '"\u00df\u0130"',
    '"a b/c?d=e&f"',
    '"\U0001f600x"',
    *(typed(n, "integer") for n in ("7", "-7", "07", "2", "0", "abc")),
    typed("7", "byte"),
    typed("300", "byte"),
    *(typed(n, "decimal") for n in ("2.5", "-2.5", "-0.4", "3.50", "-0.0")),
    *(typed(n, "double") for n in ("2.5", "-2.5", "-0.4", "1e20", "INF", "-INF", "NaN")),
    *(typed(n, "float") for n in ("2.5", "0.1")),
    *(
        typed(at, "dateTime")
        for at in (
            "2020-03-04T05:06:07.89Z",
            "2020-03-04T05:06:07",
            "2020-03-04T05:06:07+05:30",
            "2020-03-04T05:06:07-05:00",
            "2020-03-04T05:06:07+00:00",
            "-0044-03-15T00:00:00Z",
            "2020-02-30T00:00:00Z",
            "2020-12-31T24:00:00",
            "12020-01-01T00:00:00",
        )
    ),
    *(typed(on, "date") for on in ("2020-03-04", "2020-03-04Z", "2020-13-04")),
    typed("05:06:07", "time"),
    typed("2020", "gYear"),
    typed("P1D", "duration"),
    typed("true", "boolean"),
    typed("TRUE", "boolean"),
    "<http://ex.org/a>",
    '"x"^^<http://ex.org/dt>',
]

FUNCTIONS = [
    "ABS(?v)",
    "CEIL(?v)",
    "FLOOR(?v)",
    "ROUND(?v)",
    "-?v",
    "+?v",
    "YEAR(?v)",
    "MONTH(?v)",
    "DAY(?v)",
    "HOURS(?v)",
    "MINUTES(?v)",
    "SECONDS(?v)",
    "TIMEZONE(?v)",
    "TZ(?v)",
    "STRLEN(?v)",
    "UCASE(?v)",
    "LCASE(?v)",
    "ENCODE_FOR_URI(?v)",
    "SUBSTR(?v, 2)",
    "SUBSTR(?v, 0, 2)",
    "SUBSTR(?v, -1)",
    "SUBSTR(?v, 2, 0)",
    "SUBSTR(?v, 3, 100)",
    "SUBSTR(?v, 2, -1)",
    'SUBSTR("abcdef", ?v)',
    'SUBSTR("abcdef", 2, ?v)',
    'STRBEFORE(?v, "o")',
    'STRAFTER(?v, "o")',
    'STRBEFORE(?v, "")',
    'STRAFTER(?v, "")',
    'STRBEFORE("Hello World"@en, ?v)',
    'STRAFTER("Hello World"@en, ?v)',
    "CONCAT()",
    "CONCAT(?v)",
    "CONCAT(?v, ?v)",
    'CONCAT(?v, "x")',
    'CONCAT(?v, "x"@en, "y"@en)',
    "STRDT(?v, xsd:integer)",
    "STRDT(?v, xsd:token)",
    'STRDT("x", ?v)',
    'STRLANG(?v, "EN-gb")',
    'STRLANG("x", ?v)',
    "MD5(?v)",
    "SHA1(?v)",
    "SHA256(?v)",
    "SHA384(?v)",
    "SHA512(?v)",
    'REPLACE(?v, "l", "[$0]")',
    'REPLACE(?v, "(l)(o)?", "($1$2)")',
    'REPLACE(?v, "L", "_", "i")',
    'REPLACE(?v, "l", "$3")',
    'REPLACE("abc", "b", ?v)',
    'REPLACE("abc", ?v, "-")',
    'IF(?v, "yes", "no")',
    "IF(?v > 1, ?v, 0)",
    "IF(?v > 1, ?v + 1, ?v - 1)",
    "COALESCE(?v)",
    'COALESCE(?v + 1, "none")',
    "COALESCE(?v + 1, 1 / 0)",
    "STRLEN(STR(?v)) + 1",
    "UCASE(SUBSTR(STR(?v), 1, 1))",
    "ABS(CEIL(?v) - 1)",
]

_ERROR = None
_TYPED = re.compile(r'"[^"]*"\^\^<http://www\.w3\.org/2001/XMLSchema#(\w+)>')


def _spec_answer(expression: str, spelling: str) -> str | None:
    """SPARQL 1.1's value of ``expression`` where ``?v`` is the term
    ``spelling``, as Oxigraph holds it, ``None`` for an error: Oxigraph's,
    but where it departs."""
    datatype = found.group(1) if (found := _TYPED.fullmatch(spelling)) else None
    name = expression.partition("(")[0]
    of_term = f"{name}(?v)" == expression
    # The functions on dates take an xsd:dateTime (§17.4.5), and rdflib reads
    # the year, month and day of an xsd:date too; Oxigraph reads any part any
    # of XML Schema's date and time types has.
    if of_term and name in ("YEAR", "MONTH", "DAY") and datatype == "gYear":
        return _ERROR
    if of_term and name in ("HOURS", "MINUTES", "SECONDS", "TIMEZONE", "TZ"):
        if datatype in ("date", "time", "gYear"):
            return _ERROR
    # A sign is a number's (§17.3); Oxigraph gives a duration one.
    if expression in ("-?v", "+?v") and datatype == "duration":
        return _ERROR
    # Oxigraph ignores the range of a type derived from xsd:integer: "300" is
    # no xsd:byte, so it has no value.
    if (
        "?v" in expression
        and spelling == typed("300", "byte")
        and not expression.startswith("IF(?v,")
    ):
        if "STR(?v)" not in expression and "COALESCE(" not in expression:
            return _ERROR
        spelling = typed("x", "integer") if "?v + 1" in expression else spelling
    # The effective boolean value (§17.2.2) of a tagged string is that it is
    # not empty, and of an ill-typed number or boolean false; Oxigraph errs.
    if expression.startswith("IF(?v,"):
        if spelling.endswith("@en"):
            return '"yes"'
        if spelling in (typed("abc", "integer"), typed("300", "byte"), typed("TRUE", "boolean")):
            return '"no"'
    # NaN is greater than nothing (XPath); Oxigraph makes the comparison an
    # error.
    if spelling == typed("NaN", "double"):
        expression = expression.replace("?v > 1", "false")
    # The string of a literal is its lexical form as written; Oxigraph's, of
    # the canonical form it reads the literal into.
    if spelling.startswith('"'):
        expression = expression.replace("STR(?v)", spelling[: spelling.rfind('"') + 1])
    return oracle.bound_value(expression.replace("?v", spelling))


@pytest.fixture(scope="module")
def terms(tmp_path_factory):
    """A graph with a subject per term of :data:`TERMS`."""
    lines = [f"<http://ex.org/t{n}> <http://ex.org/v> {t} .\n" for n, t in enumerate(TERMS)]
    return Graph(store=VortexRdflibStore(store_file(tmp_path_factory.mktemp("terms"), lines)))


def _values(graph, query) -> dict[str, str | None]:
    """The value ``?x`` of each term of the data, by the term's spelling, as
    Oxigraph holds the value, ``None`` where it is unbound."""
    found = {}
    for row in graph.query(PREFIX + query).bindings:
        value = row.get(Variable("x"))
        n = int(row[Variable("s")].removeprefix("http://ex.org/t"))
        found[TERMS[n]] = None if value is None else oracle.held_as(value.n3())
    return found


@pytest.mark.parametrize("expression", FUNCTIONS)
def test_a_function_has_sparqls_value(terms, expression):
    expected = {spelling: _spec_answer(expression, spelling) for spelling in TERMS}
    query = f"SELECT ?s ?x {{ ?s :v ?v BIND({expression} AS ?x) }}"
    assert _values(terms, query) == expected


@pytest.mark.parametrize("expression", FUNCTIONS)
def test_a_function_has_one_value_in_every_clause(terms, expression):
    """The value a BIND, a SELECT and an ORDER BY give, and a FILTER reads."""
    bound = _values(terms, f"SELECT ?s ?x {{ ?s :v ?v BIND({expression} AS ?x) }}")
    selected = f"SELECT ?s ({expression} AS ?x) {{ ?s :v ?v }}"
    assert _values(terms, selected) == bound
    assert _values(terms, selected + f" ORDER BY (STR({expression})) ?s") == bound
    kept = (
        f"SELECT ?s ?x {{ ?s :v ?v BIND({expression} AS ?x) FILTER(sameTerm(?x, {expression})) }}"
    )
    assert _values(terms, kept) == {t: value for t, value in bound.items() if value is not None}


def test_the_functions_are_evaluated_by_the_hook(terms, monkeypatch, capsys):
    """Without rdflib's evaluator, in a BIND and in a FILTER."""
    monkeypatch.setenv("VORTEX_RDF_TRACE_QUERY", "1")
    for expression in FUNCTIONS:
        left = f"SELECT ?s ?x {{ ?s :v ?v BIND({expression} AS ?x) }}"
        kept = f"SELECT ?s {{ ?s :v ?v FILTER(sameTerm({expression}, {expression})) }}"
        for query in (left, kept):
            terms.query(PREFIX + query).bindings  # noqa: B018 - evaluated
        trace = captured_trace(capsys)
        assert "Extend" not in left_to_rdflib(trace), expression
        restrictions = [e for e in trace if "generic_only_predicate_count" in e]
        assert all(e["generic_only_predicate_count"] == 0 for e in restrictions), expression


@pytest.mark.parametrize(
    "expression", [e for e in FUNCTIONS if "?v" in e and not e.startswith("COALESCE")]
)
def test_a_function_of_an_unbound_variable_is_an_error(terms, expression):
    """A function is strict but for BOUND, COALESCE and IF's branches
    (§17.2): over no value it has none."""
    [row] = terms.query(f"{PREFIX} SELECT ({expression} AS ?x) {{}}").bindings
    assert len(row) == 0


@pytest.mark.parametrize(
    ("expression", "value"),
    [
        # XPath's replacement strings (F&O §7.6.3): "$N" is the Nth group, or
        # nothing where the pattern has none or it matched nothing; digits
        # past the last group are text; "\$" and "\\" are "$" and "\".
        (r'REPLACE("abcd", "(b)(x)?", "[$1$2$3]")', '"a[b]cd"'),
        (r'REPLACE("abcd", "(b)", "$12")', '"ab2cd"'),
        (r'REPLACE("abcd", "b", "$0$0")', '"abbcd"'),
        (r'REPLACE("abcd", "b", "\\$1")', '"a$1cd"'),
        (r'REPLACE("abcd", "b", "\\\\")', r'"a\\cd"'),
        # A "$" before no digit and a lone "\" are no replacement.
        (r'REPLACE("abcd", "b", "$x")', _ERROR),
        (r'REPLACE("abcd", "b", "$")', _ERROR),
        (r'REPLACE("abcd", "b", "\\1")', _ERROR),
        (r'REPLACE("abcd", "x", "$")', _ERROR),
        (r'REPLACE("a.c", ".", "-", "q")', '"a-c"'),
        (r'REPLACE("abcd", "B C", "-", "ix")', '"a-d"'),
        (r'REPLACE("abcd", "b", "-", "y")', _ERROR),
        (r'REPLACE("abcd", "(", "-")', _ERROR),
        # XPath refuses a pattern that matches the empty string; the engines
        # replace at each match.
        ('REPLACE("abc", "x*", "-")', '"-a-b-c-"'),
        ('REPLACE("  abc", "^ *", "")', '"abc"'),
        ('REPLACE("aXbX"@en, "x", "-", "i")', '"a-b-"@en'),
        # IRI resolves its string against BASE, and takes no string that
        # holds a character no IRI does.
        ('IRI("http://ex.org/x")', "<http://ex.org/x>"),
        ('URI("x/y")', "<http://base.example/z/x/y>"),
        ('IRI("#frag")', "<http://base.example/z/#frag>"),
        ("IRI(:x)", "<http://ex.org/x>"),
        ('IRI("http://ex.org/a b")', _ERROR),
        ('IRI("x"@en)', _ERROR),
        ("IRI(1)", _ERROR),
        # A language tag is well-formed, and one tag in any case.
        ('STRLANG("x", "")', _ERROR),
        ('STRLANG("x", "a b")', _ERROR),
        ('STRLANG("x", "EN") = "x"@en', typed("true", "boolean")),
        # An operand that errs is no argument of a strict function.
        ("STRLEN(1 / 0)", _ERROR),
        ("IF(1 / 0, 1, 2)", _ERROR),
        ("IF(true, 1, 1 / 0)", typed("1", "integer")),
        ("IF(false, 1, ?nothing)", _ERROR),
        ("COALESCE(1 / 0, ?nothing, 3)", typed("3", "integer")),
        ("COALESCE(1 / 0, ?nothing)", _ERROR),
        ("COALESCE()", _ERROR),
        ("BOUND(?nothing) || ABS(-1) = 1", typed("true", "boolean")),
        # A cast takes one operand; a function nobody defines is an error.
        ("xsd:integer(DISTINCT 1.5)", typed("1", "integer")),
        ("xsd:integer(1, 2)", _ERROR),
        ("ex:unknown(1)", _ERROR),
        ("COALESCE(ex:unknown(1), 2)", typed("2", "integer")),
        # A half rounds up; a zero keeps its sign as a double, not a decimal.
        ("ROUND(-2.5)", typed("-2", "decimal")),
        ("ROUND(0.49999999999999994e0)", typed("0.0", "double")),
        ("CEIL(-0.5)", typed("0", "decimal")),
        ("CEIL(-0.5e0)", typed("-0.0", "double")),
        ("ABS(-0.0e0)", typed("0.0", "double")),
        ('ABS("-128"^^xsd:byte)', typed("128", "integer")),
        ("-2 + 3", typed("1", "integer")),
    ],
)
def test_a_function_of_constants(terms, expression, value):
    """In a BIND beside a pattern, and in a FILTER over its value."""
    head = f"BASE <http://base.example/z/> {PREFIX} SELECT ?x {{ :t0 :v ?v "
    bind = f"BIND({expression} AS ?x)"
    [row] = terms.query(f"{head} {bind} }}").bindings
    assert row.get(Variable("x")) == (None if value is None else _term(value))
    kept = terms.query(f"{head} {bind} FILTER(sameTerm(?x, {expression})) }}").bindings
    assert len(kept) == (value is not None)


def _term(spelling: str):
    """The rdflib term an N-Triples spelling stands for, as it is spelled."""
    if spelling.startswith("<"):
        return URIRef(spelling[1:-1])
    body, _, suffix = spelling.rpartition('"')
    lexical = body[1:].replace("\\\\", "\\")
    if suffix.startswith("@"):
        return Literal(lexical, lang=suffix[1:])
    datatype = URIRef(suffix[3:-1]) if suffix else None
    return Literal(lexical, datatype=datatype, normalize=False)


def test_iri_without_a_base_stays_as_it_is_written(terms):
    """As rdflib reads ``<x/y>`` in a query without a BASE."""
    [row] = terms.query(f'{PREFIX} SELECT (IRI("x/y") = <x/y> AS ?x) {{}}').bindings
    assert row[Variable("x")] == Literal(True)


# --- the query's time ------------------------------------------------------------


def test_now_is_one_time_in_a_query(terms):
    """NOW() is the same for every solution and wherever the query reads it
    (§17.4.5.1)."""
    query = (
        "SELECT ?n ?m ?o { ?s :v ?v BIND(NOW() AS ?n) { SELECT (NOW() AS ?m) { :t0 :v ?w } } "
        "VALUES ?t { 1 2 } BIND(NOW() AS ?o) FILTER(NOW() = ?n && YEAR(NOW()) > 2000) }"
    )
    rows = terms.query(PREFIX + query).bindings
    assert len(rows) == 2 * len(TERMS)
    assert len({term for row in rows for term in row.values()}) == 1
    later = terms.query(PREFIX + "SELECT (NOW() AS ?n) {}").bindings[0][Variable("n")]
    assert later.value > rows[0][Variable("n")].value


# --- an application's functions ---------------------------------------------------


@pytest.fixture
def register():
    """Registers a function for one test."""
    names = []

    def add(name, function, **options):
        iri = URIRef(f"http://ex.org/ns#{name}")
        operators.register_custom_function(iri, function, **options)
        names.append(iri)

    yield add
    for iri in names:
        operators.unregister_custom_function(iri)


def _kept(graph, condition) -> list[str]:
    rows = graph.query(f"{PREFIX} SELECT ?v {{ ?s :v ?v FILTER({condition}) }}").bindings
    return sorted(row[Variable("v")].n3() for row in rows)


def test_an_applications_function_is_called_with_terms(terms, register):
    """Its value is an operand like any other, and the operators beside it
    stay SPARQL's (``IN`` compares values)."""
    calls = []

    def half(term):
        calls.append(term)
        number = getattr(term, "value", None)
        if type(number) is not int:
            raise SPARQLError("no integer")
        return Literal(number // 2)

    register("half", half)
    assert _kept(terms, "ex:half(?v) = 3 && ?v IN (7.0)") == [
        typed("07", "integer"),
        typed("7", "byte"),
        typed("7", "integer"),
    ]
    assert len(calls) == len(set(calls)), "once per term"


@pytest.mark.parametrize("answer", [5, None, "x", Variable("x"), (Literal(1),)])
def test_an_applications_answer_that_is_no_term_is_an_error(terms, register, answer):
    register("odd", lambda term: answer)
    assert _kept(terms, "ex:odd(?v) = ex:odd(?v) || ?v = 2") == [typed("2", "integer")]
    assert _kept(terms, "!BOUND(?none) && COALESCE(ex:odd(?v), ?v) = 2") == [typed("2", "integer")]


def test_an_applications_type_error_is_an_error(terms, register):
    """As rdflib makes a call of the wrong arity one; another exception is the
    application's own."""
    register("none", lambda: Literal(1))
    assert _kept(terms, "ex:none(?v) = 1 || ?v = 2") == [typed("2", "integer")]
    register("fails", lambda term: [][1])
    with pytest.raises(IndexError):
        _kept(terms, "ex:fails(?v) = 1")


def test_a_function_that_takes_the_expression_is_rdflibs_to_call(terms, register):
    """A raw function reads the call and the solution themselves."""
    seen = []

    def raw(call, solution):
        seen.append((call.name, len(solution)))
        return Literal(solution.get(Variable("v")) == Literal(2))

    register("raw", raw, raw=True)
    assert _kept(terms, "ex:raw(?v)") == [typed("2", "integer")]
    assert set(seen) == {("Function", 1)}


@pytest.mark.parametrize("call", ["ex:next()", "ex:next(1)", "ex:next(1) + 1", "ex:next(?s)"])
def test_a_bound_call_is_made_for_each_solution(terms, register, call):
    """An application's function may answer anew on each call."""
    count = iter(range(1000))
    register("next", lambda *terms: Literal(next(count)))
    for query in (
        f"SELECT ({call} AS ?x) {{ ?s :v ?v }}",
        f"SELECT ?x {{ ?s :v ?v . ?s :v ?w BIND({call} AS ?x) }}",
        f"SELECT ({call} AS ?x) {{ ?s :v ?v }} ORDER BY DESC(?x) ?s",
    ):
        rows = terms.query(PREFIX + query).bindings
        assert len({row[Variable("x")] for row in rows}) == len(TERMS), query


def test_the_operators_beside_a_bound_call_are_sparqls(terms, register):
    """``IN`` compares values, as it does in a FILTER."""
    register("same", lambda term: term)
    for query in (
        "SELECT ?v { ?s :v ?v FILTER(ex:same(?v) IN (2.5)) }",
        "SELECT ?v { ?s :v ?v BIND(ex:same(?v) IN (2.5) AS ?x) FILTER(?x) }",
        "SELECT ?v { { SELECT ?v (ex:same(?v) IN (2.5) AS ?x) { ?s :v ?v } } FILTER(?x) }",
    ):
        kept = sorted(row[Variable("v")].n3() for row in terms.query(PREFIX + query).bindings)
        assert kept == [typed("2.5", t) for t in ("decimal", "double", "float")], query
