"""SUM, AVG, MIN, MAX and SAMPLE over a block, taken as COUNT is: the block
solved and grouped on codes, the argument evaluated once per distinct code
and each group folded as SPARQL 1.1 (§18.5.1) defines. Where rdflib breaks
the specification the answer is the specification's; a MIN or MAX of
values other than numbers is rdflib's own fold of the group's rows, and the
aggregates the route does not take stay with rdflib."""

from array import array
from collections.abc import Generator
from contextlib import contextmanager
from decimal import Decimal

import pyoxigraph
import pytest
from rdflib import Graph, Literal, URIRef
from rdflib.namespace import XSD
from tests import oracle
from tests.support import left_to_rdflib, row_key, run, store_file, trace_events, typed

from vortex_rdflib import VortexRdflibStore, filters, register_sparql_pushdown
from vortex_rdflib.filters import values
from vortex_rdflib.pushdown import relation
from vortex_rdflib.settings import SETTINGS

EX = "http://ex.org/"
PREFIXES = f"PREFIX xsd: <{XSD}> PREFIX ex: <{EX}> "

#: Value sets every aggregate is checked over against Oxigraph: numbers
#: whose sums and averages Oxigraph computes exactly (its integers stop at
#: 64 bits and its decimals at 18 fractional digits).
NUMBERS = {
    "integers": [typed("1", "integer"), typed("2", "integer")],
    "derived integers": [typed("7", "byte"), typed("3", "integer"), typed("2", "long")],
    "decimals": [typed("1.50", "decimal"), typed("2.25", "decimal")],
    "an integer and a decimal": [typed("1", "integer"), typed("1.0", "decimal")],
    "floats": [typed("1.5", "float"), typed("2.25", "float")],
    "floats summed at single precision": [
        typed("0.1", "float"),
        typed("0.10", "float"),
        typed("0.100", "float"),
    ],
    "a decimal and a double": [typed("1.5", "decimal"), typed("1e2", "double")],
    "a float and a double": [typed("0.1", "float"), typed("0.1", "double")],
    "non-canonical spellings": [
        typed("042", "integer"),
        typed("42", "integer"),
        typed("+1.0E0", "double"),
    ],
}

AGGREGATES = [
    "SUM(?v)",
    "AVG(?v)",
    "MIN(?v)",
    "MAX(?v)",
    "SUM(DISTINCT ?v)",
    "AVG(DISTINCT ?v)",
    "AVG(xsd:float(?v))",
    "MAX(xsd:double(?v))",
]


def _lines(values, groups=1) -> list[str]:
    """One subject per value, ``ex:p`` the value and ``ex:g`` one of
    ``groups`` groups, round robin."""
    return [
        f"<{EX}s{i}> <{EX}p> {value} .\n<{EX}s{i}> <{EX}g> <{EX}g{i % groups}> .\n"
        for i, value in enumerate(values)
    ]


def _graph(tmp_path, lines, in_memory=False) -> Graph:
    return Graph(store=VortexRdflibStore(store_file(tmp_path, lines), in_memory=in_memory))


def _taken(graph, sparql, capsys, monkeypatch):
    """The pushdown's answer and whether it took the aggregate itself: no
    ``AggregateJoin`` went back to rdflib."""
    monkeypatch.setenv("VORTEX_RDF_TRACE_QUERY", "1")
    register_sparql_pushdown()
    capsys.readouterr()
    rows = run(graph, PREFIXES + sparql)
    events = trace_events(capsys.readouterr().err)
    monkeypatch.delenv("VORTEX_RDF_TRACE_QUERY")
    offered = [e for e in events if e.get("algebra_node") == "AggregateJoin"]
    assert any(e["event"] == "eval_part_start" for e in offered)
    return rows, "AggregateJoin" not in left_to_rdflib(events)


def _rdflib_over_the_same_rows(graph, sparql, monkeypatch):
    """rdflib's aggregate over the rows the pushdown solves (in the same
    order): every operator but the aggregate pushed down."""
    register_sparql_pushdown()
    with monkeypatch.context() as patched:
        patched.setattr(SETTINGS, "enabled_ops", SETTINGS.enabled_ops - {"AggregateJoin"})
        return run(graph, PREFIXES + sparql)


def _outcome(answer):
    """``answer()``'s rows, or the name of the exception it raises."""
    try:
        return answer()
    except Exception as error:
        return type(error).__name__


def _oxigraph(lines, sparql) -> list:
    """Oxigraph's first solution: each projected term, ``None`` unbound."""
    store = pyoxigraph.Store()
    store.load("".join(lines).encode(), pyoxigraph.RdfFormat.N_TRIPLES)
    solutions = store.query(PREFIXES + sparql)
    assert isinstance(solutions, pyoxigraph.QuerySolutions)
    names = [v.value for v in solutions.variables]
    first = next(iter(solutions))
    return [first[name] for name in names]


def _number(lex: str, datatype: str):
    """A numeric lexical form's value, NaN as the string ``"NaN"`` so that it
    equals itself."""
    if datatype in (str(XSD.float), str(XSD.double)):
        value = float(lex.replace("INF", "inf"))
        return "NaN" if value != value else value
    return Decimal(lex)


def _ours(term):
    return None if term is None else (str(term.datatype), _number(str(term), str(term.datatype)))


def _theirs(term):
    if term is None:
        return None
    return term.datatype.value, _number(term.value, term.datatype.value)


@pytest.mark.parametrize("aggregate", AGGREGATES)
@pytest.mark.parametrize("values", list(NUMBERS))
def test_numbers_fold_as_oxigraph_folds_them(tmp_path, capsys, monkeypatch, values, aggregate):
    """Each aggregate over each value set, taken by the pushdown, has
    Oxigraph's value and datatype; a MIN or MAX the value alone, as Oxigraph
    reads every number into its canonical type (``"7"^^xsd:byte`` comes back
    an ``xsd:integer``), where the pushdown returns the term as written."""
    lines = _lines(NUMBERS[values])
    sparql = f"SELECT ({aggregate} AS ?r) WHERE {{ ?s ex:p ?v }}"
    rows, taken = _taken(_graph(tmp_path, lines), sparql, capsys, monkeypatch)
    assert taken
    [[ours]] = rows
    [theirs] = _oxigraph(lines, sparql)
    if aggregate.startswith(("MIN", "MAX")) and "(?v)" in aggregate:
        assert _ours(ours)[1] == _theirs(theirs)[1]
    else:
        assert _ours(ours) == _theirs(theirs)


#: Where rdflib breaks SPARQL 1.1: the values, the aggregate, the
#: pushdown's answer (``None`` unbound) and rdflib's own (``"raises"`` where
#: the query raises).
DEPARTURES = [
    pytest.param(
        [typed("1.5", "float"), typed("2.25", "float")],
        "AVG(?v)",
        typed("1.875", "float"),
        typed("1.875", "double"),
        id="avg-of-floats-is-a-float",
    ),
    pytest.param(
        [typed("0.1", "float"), typed("0.10", "float"), typed("0.100", "float")],
        "SUM(?v)",
        typed("0.3", "float"),
        typed("0.30000000000000004", "float"),
        id="float-sums-at-single-precision",
    ),
    pytest.param(
        [typed("7", "byte")],
        "SUM(?v)",
        typed("7", "integer"),
        typed("7", "byte"),
        id="sum-of-derived-integers-is-an-integer",
    ),
    pytest.param(
        [typed("1", "integer"), '"abc"'],
        "SUM(?v)",
        None,
        "raises",
        id="sum-of-a-string-is-an-error",
    ),
    pytest.param(
        [typed("1", "integer"), '"abc"'],
        "AVG(?v)",
        None,
        typed("1", "decimal"),
        id="avg-of-a-string-is-an-error",
    ),
    pytest.param(
        [typed("1", "integer"), typed("abc", "integer")],
        "SUM(?v)",
        None,
        "raises",
        id="sum-of-an-ill-typed-literal-is-an-error",
    ),
    pytest.param(
        [typed("1", "integer"), f"<{EX}z>"],
        "AVG(?v)",
        None,
        typed("1", "decimal"),
        id="avg-of-an-iri-is-an-error",
    ),
    pytest.param(
        ['"a"', '"b"'],
        "AVG(?v)",
        None,
        typed("0", "integer"),
        id="avg-of-strings-alone-is-an-error",
    ),
    pytest.param(
        ['"7"', '"x"'],
        "MIN(xsd:integer(?v))",
        None,
        "raises",
        id="min-of-an-error-is-an-error",
    ),
    pytest.param(
        ['"x"', typed("1", "integer")],
        "MAX(?v + 0)",
        None,
        "raises",
        id="max-of-an-error-is-an-error",
    ),
]


@pytest.mark.parametrize(("values", "aggregate", "spec", "rdflib"), DEPARTURES)
def test_departures_from_rdflib_give_the_specification(
    tmp_path, capsys, monkeypatch, values, aggregate, spec, rdflib
):
    """Each row of docs/pushdown.md's aggregate departures: the pushdown's
    answer is the specification's, and rdflib's, over the same rows, is the
    one the table names. (The group key keeps the row of an unbound answer,
    which rdflib's results drop when nothing else is bound.)"""
    graph = _graph(tmp_path, _lines(values))
    sparql = f"SELECT ?g ({aggregate} AS ?r) WHERE {{ ?s ex:p ?v ; ex:g ?g }} GROUP BY ?g"
    rows, taken = _taken(graph, sparql, capsys, monkeypatch)
    assert taken
    [(_, ours)] = rows
    assert (None if ours is None else ours.n3()) == spec
    theirs = _outcome(lambda: _rdflib_over_the_same_rows(graph, sparql, monkeypatch))
    assert ("raises" if isinstance(theirs, str) else theirs[0][1].n3()) == rdflib


#: Where rdflib folds as the specification does: each aggregate's exact
#: term equals rdflib's over the same rows, in the same order — ties and
#: SAMPLE included, which take the first row.
AGREEMENTS = {
    "an average past 28 digits": (
        [typed("1", "integer"), typed("2", "integer"), typed("2", "integer")],
        ["AVG(?v)", "SUM(?v)"],
    ),
    "trailing zeros": (
        [typed("1.0", "decimal"), typed("1", "integer"), typed("2.50", "decimal")],
        ["SUM(?v)", "AVG(?v)", "MIN(?v)", "MAX(?v)", "SAMPLE(?v)"],
    ),
    "integers past 64 bits": (
        [typed(str(2**70), "integer"), typed(str(2**70 + 1), "integer")],
        ["SUM(?v)", "AVG(?v)", "MIN(?v)", "MAX(?v)"],
    ),
    "doubles": (
        [typed("1e2", "double"), typed("-2.5E-1", "double"), typed("INF", "double")],
        ["SUM(?v)", "AVG(?v)", "MIN(?v)", "MAX(?v)", "SUM(DISTINCT ?v)"],
    ),
    "a NaN in a sum": (
        [typed("1", "integer"), typed("NaN", "double")],
        ["SUM(?v)", "AVG(?v)"],
    ),
    "equal values, different terms": (
        [typed("1", "integer"), typed("1.0", "decimal"), typed("01", "integer")],
        ["MIN(?v)", "MAX(?v)", "SUM(DISTINCT ?v)", "AVG(DISTINCT ?v)", "SAMPLE(?v)"],
    ),
    "any term sampled": (
        [f"<{EX}z>", '"x"@en', "_:b"],
        ["SAMPLE(?v)"],
    ),
}


@pytest.mark.parametrize("in_memory", [False, True], ids=["file", "mem"])
@pytest.mark.parametrize("values", list(AGREEMENTS))
def test_agrees_with_rdflib_where_rdflib_folds_as_specified(
    tmp_path, capsys, monkeypatch, values, in_memory
):
    """Grouped and ungrouped, each aggregate of the set (all of them in one
    query, with a COUNT) is the pushdown's own, and its terms are rdflib's
    over the same rows."""
    data, aggregates = AGREEMENTS[values]
    graph = _graph(tmp_path, _lines(data, groups=2), in_memory)
    projected = " ".join(f"({a} AS ?r{i})" for i, a in enumerate(aggregates))
    for sparql in (
        f"SELECT {projected} (COUNT(*) AS ?n) WHERE {{ ?s ex:p ?v }}",
        f"SELECT ?g {projected} WHERE {{ ?s ex:p ?v ; ex:g ?g }} GROUP BY ?g",
        f"SELECT ?g {projected} WHERE {{ ?s ex:g ?g OPTIONAL {{ ?s ex:p ?v }} }} GROUP BY ?g",
    ):
        rows, taken = _taken(graph, sparql, capsys, monkeypatch)
        assert taken, sparql
        assert rows == _rdflib_over_the_same_rows(graph, sparql, monkeypatch), sparql


def test_groups_without_values(tmp_path, capsys, monkeypatch):
    """Over no row, the implicit group's SUM and AVG are ``0``, its MIN, MAX
    and SAMPLE unbound (§18.5.1). Over rows that leave the argument unbound
    — an error each — SUM is an error and AVG, of no value that is not one,
    ``0``."""
    graph = _graph(tmp_path, _lines([typed("1", "integer")]))
    aggregates = (
        "(SUM(?v) AS ?a) (AVG(?v) AS ?b) (MIN(?v) AS ?c) (MAX(?v) AS ?d) (SAMPLE(?v) AS ?e)"
    )
    zero = Literal(0)
    for body, expected in (
        ("?s ex:nothing ?v", [(zero, zero, None, None, None)]),
        ("?s ex:p ?x OPTIONAL { ?s ex:nothing ?v }", [(None, zero, None, None, None)]),
    ):
        rows, taken = _taken(graph, f"SELECT {aggregates} WHERE {{ {body} }}", capsys, monkeypatch)
        assert taken
        assert rows == expected


#: ``GROUP BY``s over no rows, by name, whose aggregates the hook folds.
NO_GROUPS = {
    "count": "SELECT ?s (COUNT(*) AS ?r) WHERE { ?s ex:nothing ?x } GROUP BY ?s",
    "folds": """SELECT ?s (SUM(?x) AS ?r) (MAX(?x) AS ?m) WHERE { ?s ex:nothing ?x }
        GROUP BY ?s""",
    "key-alone": "SELECT ?s WHERE { ?s ex:nothing ?x } GROUP BY ?s",
    # The 1 is bound above the group's solution, which binds nothing itself.
    "constant": "SELECT (1 AS ?r) WHERE { ?s ex:nothing ?x } GROUP BY ?s",
    "having": """SELECT ?s (MAX(?x) AS ?r) WHERE { ?s ex:nothing ?x } GROUP BY ?s
        HAVING (!BOUND(?s))""",
    # A cross product of no pair, folded per row of one side.
    "product": """SELECT ?s (SUM(?y) AS ?r) WHERE { ?s ex:p ?x . ?t ex:nothing ?y }
        GROUP BY ?s""",
}

#: And those whose aggregates, or keys, are rdflib's.
NO_GROUPS_OF_RDFLIB = {
    "group-concat": "SELECT ?s (GROUP_CONCAT(?x) AS ?r) WHERE { ?s ex:nothing ?x } GROUP BY ?s",
    "two-variables": "SELECT ?s (SUM(?x + ?y) AS ?r) WHERE { ?s ex:nothing ?x, ?y } GROUP BY ?s",
    "expression-key": "SELECT (COUNT(*) AS ?r) WHERE { ?s ex:nothing ?x } GROUP BY STR(?s)",
    "computed-key": """SELECT ?k (COUNT(*) AS ?r) WHERE { ?s ex:nothing ?x }
        GROUP BY (STR(?s) AS ?k)""",
}

_GROUPINGS = NO_GROUPS | NO_GROUPS_OF_RDFLIB

#: Queries with one of them as a sub-SELECT (``{}``), by name: a solution that
#: binds nothing would show in each but the last two.
AROUND = {
    # BSBM BI Q2's shape: the solution would join every row.
    "beside": "SELECT ?t ?r WHERE {{ ?t ex:p ?v {{ {} }} }}",
    "alone": "SELECT (COUNT(*) AS ?n) WHERE {{ {{ {} }} }}",
    "union": "SELECT (COUNT(*) AS ?n) WHERE {{ {{ ?t ex:p ?v }} UNION {{ {} }} }}",
    "exists": "SELECT ?t WHERE {{ ?t ex:p ?v FILTER EXISTS {{ {} }} }}",
    "not-exists": "SELECT ?t WHERE {{ ?t ex:p ?v FILTER NOT EXISTS {{ {} }} }}",
    "optional": "SELECT ?t ?r WHERE {{ ?t ex:p ?v OPTIONAL {{ {} }} }}",
    "minus": "SELECT ?t WHERE {{ ?t ex:p ?v MINUS {{ {} }} }}",
}


@pytest.mark.parametrize("around", AROUND.values(), ids=AROUND.keys())
@pytest.mark.parametrize("grouping", _GROUPINGS.values(), ids=_GROUPINGS.keys())
def test_a_group_by_over_no_rows_has_no_solution(tmp_path, grouping, around):
    """There is a group per key the rows have (§18.5.1), so none of no rows.
    rdflib's evaluator makes one solution instead, which binds nothing and
    so joins every row (vortex-rdflib#122)."""
    lines = _lines([typed("1", "integer"), typed("2", "integer")])
    sparql = PREFIXES + around.format(grouping)
    rows = [row_key(row) for row in run(_graph(tmp_path, lines), sparql)]
    assert rows == oracle.query_rows("".join(lines), sparql)


@pytest.mark.parametrize("grouping", _GROUPINGS.values(), ids=_GROUPINGS.keys())
def test_a_result_of_no_groups_is_empty(tmp_path, grouping):
    """rdflib's results count a solution that binds nothing, and write it to
    JSON and CSV, though iterating over them skips it."""
    graph = _graph(tmp_path, _lines([typed("1", "integer")]))
    assert len(graph.query(PREFIXES + grouping)) == 0


@pytest.mark.parametrize("name", _GROUPINGS)
def test_who_answers_a_group_by_over_no_rows(tmp_path, capsys, monkeypatch, name):
    """The hook, where it folds the aggregates over rows; the others stay
    rdflib's."""
    graph = _graph(tmp_path, _lines([typed("1", "integer")]))
    monkeypatch.setenv("VORTEX_RDF_TRACE_QUERY", "1")
    capsys.readouterr()
    assert run(graph, PREFIXES + _GROUPINGS[name]) == []
    left = "AggregateJoin" in left_to_rdflib(trace_events(capsys.readouterr().err))
    assert left == (name in NO_GROUPS_OF_RDFLIB)


@pytest.mark.parametrize(
    "aggregates",
    ["(COUNT(*) AS ?r) (SUM(?x) AS ?t) (MAX(?x) AS ?m)", "(GROUP_CONCAT(?x) AS ?r)"],
    ids=["hook", "rdflib"],
)
def test_without_a_group_by_no_rows_are_a_group(tmp_path, aggregates):
    lines = _lines([typed("1", "integer")])
    sparql = PREFIXES + f"SELECT {aggregates} WHERE {{ ?s ex:nothing ?x }}"
    rows = [row_key(row) for row in run(_graph(tmp_path, lines), sparql)]
    assert rows == oracle.query_rows("".join(lines), sparql)
    assert len(rows) == 1


@pytest.mark.parametrize("key", ["?s", "STR(?s)"], ids=["hook", "rdflib"])
def test_a_group_whose_solution_binds_nothing_is_kept(tmp_path, capsys, monkeypatch, key):
    """The solution of a group of rows binds nothing either where only a
    constant is selected, and each is one: a row per subject."""
    lines = _lines([typed("1", "integer"), typed("2", "integer")])
    sparql = f"SELECT (1 AS ?r) WHERE {{ ?s ex:p ?x }} GROUP BY {key}"
    rows, taken = _taken(_graph(tmp_path, lines), sparql, capsys, monkeypatch)
    assert [row_key(row) for row in rows] == oracle.query_rows("".join(lines), PREFIXES + sparql)
    assert len(rows) == 2
    assert taken == (key == "?s")


@pytest.mark.parametrize(
    ("aggregate", "rdflib"),
    [
        ("SUM(?v)", typed("1", "integer")),
        ("AVG(?v)", typed("1", "decimal")),
        ("MIN(xsd:integer(?v))", "raises"),
        ("MAX(?v + 0)", "raises"),
    ],
)
def test_an_unbound_value_is_an_error(tmp_path, capsys, monkeypatch, aggregate, rdflib):
    """A row that leaves the argument unbound gives it an error (§18.5), so
    SUM and AVG of a group holding one are errors, as Oxigraph has them, and
    so are MIN and MAX of an expression of it (vortex-rdflib#100). rdflib
    skips the row in a sum, and its MIN and MAX of the expression raise."""
    lines = [*_lines([typed("1", "integer")]), f"<{EX}t> <{EX}g> <{EX}g0> .\n"]
    graph = _graph(tmp_path, lines)
    body = "?s ex:g ?g OPTIONAL { ?s ex:p ?v }"
    sparql = f"SELECT ?g ({aggregate} AS ?r) WHERE {{ {body} }} GROUP BY ?g"
    rows, taken = _taken(graph, sparql, capsys, monkeypatch)
    assert taken
    assert rows == [(URIRef(f"{EX}g0"), None)]
    assert _oxigraph(lines, sparql)[1] is None
    theirs = _outcome(lambda: _rdflib_over_the_same_rows(graph, sparql, monkeypatch))
    assert ("raises" if isinstance(theirs, str) else theirs[0][1].n3()) == rdflib


_EXTREMA = ("MIN(?v)", "MAX(?v)")

#: MIN and MAX over values other than numbers, which SPARQL orders only in
#: part: rdflib's fold of the group's rows. Each value set with the
#: aggregates that are no error on any of its values (an error is
#: ``ERRORS``').
BEYOND_NUMBERS = [
    pytest.param(['"b"', '"a"', '"c"'], [*_EXTREMA, "MIN(xsd:string(?v))"], id="strings"),
    pytest.param([typed("1", "integer"), f"<{EX}z>", "_:b"], _EXTREMA, id="terms-of-every-kind"),
    pytest.param(
        [typed("2", "integer"), typed("NaN", "double"), typed("1", "integer")],
        [*_EXTREMA, "MIN(xsd:string(?v))", "MAX(?v + 0)"],
        id="nan",
    ),
    pytest.param(
        [typed("1", "integer"), typed("abc", "integer")],
        [*_EXTREMA, "MIN(xsd:string(?v))"],
        id="ill-typed",
    ),
    pytest.param(
        [typed("2020-01-02", "date"), typed("2020-01-01", "date"), typed("1", "integer")],
        [*_EXTREMA, "MIN(xsd:string(?v))"],
        id="dates",
    ),
]


@pytest.mark.parametrize(("values", "aggregates"), BEYOND_NUMBERS)
def test_min_and_max_beyond_numbers_are_rdflibs(tmp_path, capsys, monkeypatch, values, aggregates):
    """The pushdown takes the aggregate, and its answer is rdflib's over the
    same rows."""
    graph = _graph(tmp_path, _lines(values, groups=2))
    for aggregate in aggregates:
        for sparql in (
            f"SELECT ({aggregate} AS ?r) WHERE {{ ?s ex:p ?v }}",
            f"SELECT ?g ({aggregate} AS ?r) WHERE {{ ?s ex:p ?v ; ex:g ?g }} GROUP BY ?g",
        ):
            rows, taken = _taken(graph, sparql, capsys, monkeypatch)
            assert taken, sparql
            assert rows == _rdflib_over_the_same_rows(graph, sparql, monkeypatch), sparql


#: MIN and MAX of an expression that is an error on a row of a group
#: (vortex-rdflib#100): the values, the aggregate, and how many groups the
#: values fall in, round robin. The value sets beyond numbers come back with
#: the aggregates that are an error on some of their values.
ERRORS = [
    pytest.param(['"7"', '"x"', '"3"'], "MIN(xsd:integer(?v))", 1, id="a-cast-that-errs"),
    pytest.param(['"x"', '"7"'], "MAX(xsd:integer(?v))", 1, id="an-error-first"),
    pytest.param(['"x"'], "MIN(xsd:integer(?v))", 1, id="an-error-alone"),
    pytest.param(['"x"', '"y"'], "MAX(xsd:double(STR(?v)))", 1, id="every-value-an-error"),
    pytest.param(['"7"', '"x"', '"3"', '"4"'], "MAX(xsd:integer(?v))", 2, id="one-group-of-two"),
    pytest.param(['"b"', '"a"', '"c"'], "MAX(?v + 0)", 2, id="strings-added"),
    pytest.param(
        [typed("1", "integer"), f"<{EX}z>", "_:b"], "MIN(xsd:string(?v))", 2, id="a-blank-string"
    ),
    pytest.param([typed("1", "integer"), f"<{EX}z>", "_:b"], "MAX(?v + 0)", 2, id="terms-added"),
    pytest.param(
        [typed("1", "integer"), typed("abc", "integer")], "MAX(?v + 0)", 2, id="ill-typed-added"
    ),
    pytest.param(
        [typed("2020-01-02", "date"), typed("2020-01-01", "date"), typed("1", "integer")],
        "MAX(?v + 0)",
        2,
        id="dates-added",
    ),
]


@pytest.mark.parametrize(("values", "aggregate", "groups"), ERRORS)
def test_min_and_max_of_an_error_are_unbound(
    tmp_path, capsys, monkeypatch, values, aggregate, groups
):
    """The pushdown takes the aggregate, and each group's answer is
    Oxigraph's: unbound where the expression is an error on one of its rows,
    the least or the greatest value elsewhere. rdflib's fold answers
    otherwise: it raises, or binds the error's message where the error is
    the group's only value. (The COUNT keeps the row of an unbound answer,
    which rdflib's results drop when nothing else is bound.)"""
    lines = _lines(values, groups)
    graph = _graph(tmp_path, lines)
    for sparql in (
        f"SELECT (COUNT(*) AS ?n) ({aggregate} AS ?r) WHERE {{ ?s ex:p ?v }}",
        f"SELECT ?g ({aggregate} AS ?r) WHERE {{ ?s ex:p ?v ; ex:g ?g }} GROUP BY ?g ORDER BY ?g",
    ):
        rows, taken = _taken(graph, sparql, capsys, monkeypatch)
        assert taken, sparql
        assert [tuple(_spelled(t) for t in row) for row in rows] == _oxigraph_rows(lines, sparql), (
            sparql
        )
        theirs = _outcome(
            lambda sparql=sparql: _rdflib_over_the_same_rows(graph, sparql, monkeypatch)
        )
        assert theirs != rows, sparql


def _spelled(term):
    """A term's N-Triples spelling, ``None`` unbound: an xsd:string literal
    spelled as the simple literal it is in RDF 1.1, as Oxigraph writes it."""
    if term is None:
        return None
    if isinstance(term, Literal) and term.datatype == XSD.string:
        term = Literal(str(term))
    return term.n3()


def _oxigraph_rows(lines, sparql) -> list:
    """Oxigraph's solutions, each a tuple of its projected terms' N-Triples
    spellings, ``None`` unbound."""
    store = pyoxigraph.Store()
    store.load("".join(lines).encode(), pyoxigraph.RdfFormat.N_TRIPLES)
    solutions = store.query(PREFIXES + sparql)
    assert isinstance(solutions, pyoxigraph.QuerySolutions)
    names = [v.value for v in solutions.variables]
    return [
        tuple(None if solution[name] is None else str(solution[name]) for name in names)
        for solution in solutions
    ]


#: The aggregates the route leaves to rdflib.
LEFT_TO_RDFLIB = [
    pytest.param("GROUP_CONCAT(?v)", id="group-concat"),
    pytest.param("SAMPLE(xsd:string(?v))", id="sample-of-expression"),
    pytest.param("SUM(?v + STRLEN(STR(?s)))", id="two-variables"),
    pytest.param("SUM(1)", id="no-variable"),
    pytest.param("MAX(RAND())", id="impure"),
]


@pytest.mark.parametrize("aggregate", LEFT_TO_RDFLIB)
def test_left_to_rdflib(tmp_path, capsys, monkeypatch, aggregate):
    graph = _graph(tmp_path, _lines([typed("1", "integer"), typed("2", "integer")]))
    sparql = f"SELECT ({aggregate} AS ?r) WHERE {{ ?s ex:p ?v }}"
    rows, taken = _taken(graph, sparql, capsys, monkeypatch)
    assert not taken
    if "RAND" not in aggregate:
        assert rows == _rdflib_over_the_same_rows(graph, sparql, monkeypatch)


def test_average_of_casts_per_group(tmp_path, capsys, monkeypatch):
    """BSBM BI Q8's inner sub-SELECT: the average of each product's offer
    prices, cast through ``xsd:string`` from a datatype XML Schema does not
    know to ``xsd:float``. Each group is Oxigraph's, an ``xsd:float``. (The
    prices are quarters, which single precision sums exactly in any order:
    a group's order is the implementation's.)"""
    usd = "http://ex.org/USD"
    lines = []
    for i in range(60):
        offer, product = f"<{EX}o{i}>", f"<{EX}p{i % 7}>"
        price = f"{(i * 7919) % 4000 / 4:.2f}"
        lines.append(f"{offer} <{EX}product> {product} .\n")
        lines.append(f'{offer} <{EX}price> "{price}"^^<{usd}> .\n')
    sparql = (
        "SELECT ?product (AVG(xsd:float(xsd:string(?price))) AS ?avg) "
        "WHERE { ?offer ex:product ?product ; ex:price ?price } GROUP BY ?product"
    )
    rows, taken = _taken(_graph(tmp_path, lines), sparql, capsys, monkeypatch)
    assert taken
    store = pyoxigraph.Store()
    store.load("".join(lines).encode(), pyoxigraph.RdfFormat.N_TRIPLES)
    solutions = store.query(PREFIXES + sparql)
    assert isinstance(solutions, pyoxigraph.QuerySolutions)
    theirs = {s["product"].value: _theirs(s["avg"]) for s in solutions}
    assert {str(product): _ours(avg) for product, avg in rows} == theirs
    assert all(avg.datatype == XSD.float for _, avg in rows)


def _term(term):
    """A term of either engine's answer as the two compare: a literal's
    datatype and value (:func:`_ours`, :func:`_theirs`), an IRI's string."""
    if term is None or isinstance(term, Literal):
        return _ours(term)
    if isinstance(term, URIRef | pyoxigraph.NamedNode):
        return str(term) if isinstance(term, URIRef) else term.value
    return _theirs(term)


def _oxigraph_solutions(lines, sparql) -> list:
    """Oxigraph's solutions, each projected term as :func:`_term` has it,
    sorted."""
    store = pyoxigraph.Store()
    store.load("".join(lines).encode(), pyoxigraph.RdfFormat.N_TRIPLES)
    solutions = store.query(PREFIXES + sparql)
    assert isinstance(solutions, pyoxigraph.QuerySolutions)
    names = [v.value for v in solutions.variables]
    return sorted(tuple(_term(s[name]) for name in names) for s in solutions)


#: Folds beside COUNTs over a columnar body grouped by one variable or by
#: none (vortex-rdflib#102). Groups of eight rows, so that Oxigraph's
#: averages are exact.
COLUMNAR = [
    "SELECT ?g (SUM(?v) AS ?a) (AVG(?v) AS ?b) WHERE { ?s ex:p ?v ; ex:g ?g } GROUP BY ?g",
    "SELECT (SUM(?v) AS ?a) (MAX(?v) AS ?b) WHERE { ?s ex:p ?v ; ex:g ?g }",
    "SELECT ?g (MIN(?v) AS ?a) (COUNT(?v) AS ?n) WHERE { ?s ex:p ?v ; ex:g ?g } GROUP BY ?g",
    "SELECT ?g (SUM(DISTINCT ?v) AS ?a) (COUNT(DISTINCT ?v) AS ?n) "
    "WHERE { ?s ex:p ?v ; ex:g ?g } GROUP BY ?g",
    "SELECT ?g (AVG(xsd:float(?v)) AS ?a) (COUNT(DISTINCT *) AS ?n) "
    "WHERE { ?s ex:p ?v ; ex:g ?g } GROUP BY ?g",
]


@pytest.mark.parametrize("sparql", COLUMNAR)
def test_folds_group_a_columnar_body_a_column_at_a_time(tmp_path, capsys, monkeypatch, sparql):
    """A columnar body grouped by at most one variable is grouped a column
    at a time with SUM, AVG, MIN, MAX and SAMPLE beside the COUNTs, as with
    COUNTs alone (vortex-rdflib#102): no row of it is read one by one. Each
    group is Oxigraph's."""
    lines = _lines([typed(str(i % 7), "integer") for i in range(32)], groups=4)
    graph = _graph(tmp_path, lines)
    read: list = []
    original = relation._code_rows
    monkeypatch.setattr(
        relation, "_code_rows", lambda rel: read.append(rel.schema) or original(rel)
    )
    rows, taken = _taken(graph, sparql, capsys, monkeypatch)
    assert taken
    assert read == []
    assert sorted(tuple(map(_term, row)) for row in rows) == _oxigraph_solutions(lines, sparql)


def test_a_columnar_group_folds_its_rows_in_order(tmp_path, capsys, monkeypatch):
    """Grouped a column at a time, a group's values fold in the order its
    rows come in, the order of the same pattern's solutions
    (vortex-rdflib#102): SAMPLE is a group's first value, and a sum at
    single precision that the order changes is that order's (2^24 + 1 is
    2^24 there)."""
    spellings = ["16777216", "1", "1", "-16777216", "1", "0.25", "1", "3"]
    floats = [typed(spellings[i % 8], "float") for i in range(32)]
    graph = _graph(tmp_path, _lines(floats, groups=4))
    register_sparql_pushdown()
    sums: dict = {}
    firsts: dict = {}
    for group, value in graph.query(PREFIXES + "SELECT ?g ?v WHERE { ?s ex:p ?v ; ex:g ?g }"):
        held = sums.setdefault(group, array("f", [0.0]))
        held[0] += float(value)
        firsts.setdefault(group, value)
    sparql = (
        "SELECT ?g (SUM(?v) AS ?a) (SAMPLE(?v) AS ?b) WHERE { ?s ex:p ?v ; ex:g ?g } GROUP BY ?g"
    )
    rows, taken = _taken(graph, sparql, capsys, monkeypatch)
    assert taken
    expected = {group: (held[0], firsts[group]) for group, held in sums.items()}
    # A float's shortest spelling reads back as that float at single precision.
    found = {group: (values._single(float(total)), first) for group, total, first in rows}
    assert found == expected


def test_a_filter_reads_the_values_its_average_read(tmp_path, monkeypatch):
    """BSBM BI Q8: each product's offers cheaper than its average price. The
    FILTER's cast of ``?price`` is the AVG's argument, so the FILTER reads
    the value the AVG computed at each price code, without the price's
    spelling; and it keeps each average's number, reading it once, not once
    per row. The query decodes each price once, for the AVG, which reads its
    number from the spelling without a term view (vortex-rdflib#94), in one
    batch with the other prices (vortex-rdflib#110), parsing none. An
    average keeps its number with its code, so the FILTER parses none either
    (vortex-rdflib#111). The answer is Oxigraph's."""
    lines, _ = _bsbm_offers()
    graph = _graph(tmp_path, lines)
    register_sparql_pushdown()
    averages = {str(avg) for _, avg in run(graph, PREFIXES + _BSBM_AVERAGE)}
    assert averages
    sparql = _BSBM_Q8
    parsed: list = []
    original = values._parsed_number
    monkeypatch.setattr(
        values, "_parsed_number", lambda dt, lex: parsed.append(lex) or original(dt, lex)
    )
    spelled: list = []
    read = filters.parse_spelling
    monkeypatch.setattr(filters, "parse_spelling", lambda s: spelled.append(s) or read(s))
    rows = run(graph, PREFIXES + sparql)
    assert parsed == []
    assert spelled == []
    assert {str(product): int(below) for product, below in rows} == _oxigraph_counts(lines, sparql)


#: BSBM's prices, as BSBM writes them: a number typed with a currency.
_USD = f"{EX}USD"

#: BSBM BI Q8's sub-SELECT: each product's average price, a float.
_BSBM_AVERAGE = (
    "SELECT ?product (AVG(xsd:float(xsd:string(?price))) AS ?avg) "
    "WHERE { ?offer ex:product ?product ; ex:price ?price } GROUP BY ?product"
)

#: BSBM BI Q8's shape: each product's offers cheaper than its average price,
#: which only the FILTER reads.
_BSBM_Q8 = (
    "SELECT ?product (COUNT(?offer) AS ?below) WHERE { "
    f"?offer ex:product ?product ; ex:price ?price {{ {_BSBM_AVERAGE} }} "
    "FILTER(xsd:float(xsd:string(?price)) < ?avg) } GROUP BY ?product"
)


def _bsbm_offers(count: int = 60, products: int = 7) -> tuple[list[str], list[str]]:
    """``count`` offers of ``products`` products, each with a price in
    dollars: the N-Triples lines and the prices."""
    lines, prices = [], []
    for i in range(count):
        offer, product = f"<{EX}o{i}>", f"<{EX}p{i % products}>"
        price = f"{(i * 7919) % 4000 / 4:.2f}"
        prices.append(price)
        lines.append(f"{offer} <{EX}product> {product} .\n")
        lines.append(f'{offer} <{EX}price> "{price}"^^<{_USD}> .\n')
    return lines, prices


def _oxigraph_counts(lines: list[str], sparql: str) -> dict[str, int]:
    """Oxigraph's answer to a query of products and a count, per product."""
    store = pyoxigraph.Store()
    store.load("".join(lines).encode(), pyoxigraph.RdfFormat.N_TRIPLES)
    solutions = store.query(PREFIXES + sparql)
    assert isinstance(solutions, pyoxigraph.QuerySolutions)
    return {s["product"].value: int(s["below"].value) for s in solutions}


@contextmanager
def _floats_made(monkeypatch) -> Generator[list[str]]:
    """The lexical forms of the rdflib literals typed ``xsd:float`` made
    while the block runs, whoever makes them."""
    made: list[str] = []
    original = Literal.__new__

    def new(cls, lexical_or_value, lang=None, datatype=None, normalize=None):
        if datatype is not None and str(datatype) == str(XSD.float):
            made.append(str(lexical_or_value))
        return original(cls, lexical_or_value, lang, datatype, normalize)

    with monkeypatch.context() as patched:
        patched.setattr(Literal, "__new__", new)
        yield made


def test_an_average_only_a_filter_reads_is_kept_as_its_number(tmp_path, monkeypatch):
    """BSBM BI Q8 (vortex-rdflib#111): the sub-SELECT's averages are read
    only by the FILTER and never written out. Each keeps its number with
    its code: no rdflib literal is made of it, its spelling is looked up in
    the dictionary without one, and the FILTER reads its number without
    parsing it. The answer is Oxigraph's."""
    lines, _ = _bsbm_offers()
    graph = _graph(tmp_path, lines)
    register_sparql_pushdown()
    averages = {str(avg) for _, avg in run(graph, PREFIXES + _BSBM_AVERAGE)}
    parsed: list = []
    original = values._parsed_number
    monkeypatch.setattr(
        values, "_parsed_number", lambda dt, lex: parsed.append(lex) or original(dt, lex)
    )
    with _floats_made(monkeypatch) as made:
        rows = run(graph, PREFIXES + _BSBM_Q8)
    assert made == []
    assert averages.isdisjoint(parsed)
    assert {str(product): int(below) for product, below in rows} == _oxigraph_counts(
        lines, _BSBM_Q8
    )


def test_a_having_reads_its_averages_as_numbers(tmp_path, monkeypatch):
    """A sub-SELECT's HAVING over an average, decided over the codes of its
    groups (vortex-rdflib#93), reads each average as the number it keeps
    with its code: no rdflib literal is made of it and none is parsed
    (vortex-rdflib#111). The answer is Oxigraph's."""
    lines, _ = _bsbm_offers()
    graph = _graph(tmp_path, lines)
    sparql = (
        "SELECT ?product (COUNT(?offer) AS ?below) WHERE { ?offer ex:product ?product "
        "{ SELECT ?product WHERE { ?o ex:product ?product ; ex:price ?price } GROUP BY ?product "
        "HAVING (AVG(xsd:float(xsd:string(?price))) > 550) } } GROUP BY ?product"
    )
    register_sparql_pushdown()
    averages = {str(avg) for _, avg in run(graph, PREFIXES + _BSBM_AVERAGE)}
    parsed: list = []
    original = values._parsed_number
    monkeypatch.setattr(
        values, "_parsed_number", lambda dt, lex: parsed.append(lex) or original(dt, lex)
    )
    with _floats_made(monkeypatch) as made:
        rows = run(graph, PREFIXES + sparql)
    assert made == []
    assert averages.isdisjoint(parsed)
    theirs = _oxigraph_counts(lines, sparql)
    assert 0 < len(theirs) < 7
    assert {str(product): int(below) for product, below in rows} == theirs


#: Groups whose sums and averages rdflib writes otherwise than the number's
#: shortest spelling: an average whose shortest float spelling has an
#: exponent (``"9.25e+03"``, which rdflib writes ``"9250.0"``), a float sum
#: past the float range (``"INF"``, written ``"inf"``), a double, a
#: decimal average and an integer sum.
WRITTEN = {
    "g0": [typed("9250", "float"), typed("9250", "float")],
    "g1": [typed("3e38", "float"), typed("3e38", "float")],
    "g2": [typed("0.1", "double"), typed("0.2", "double")],
    "g3": [typed("1", "integer"), typed("2", "integer")],
}


def test_an_aggregate_s_number_is_written_as_rdflib_writes_its_literal(tmp_path):
    """A sub-SELECT's sums and averages, kept as codes and joined, are
    written out as the literals rdflib makes of them, the terms the
    aggregate alone answers: a number given its code without its literal
    (vortex-rdflib#111) has it made, as rdflib writes it, once a solution
    holds it."""
    lines = []
    for group, held in WRITTEN.items():
        for i, value in enumerate(held):
            lines.append(f"<{EX}{group}s{i}> <{EX}p> {value} .\n")
            lines.append(f"<{EX}{group}s{i}> <{EX}g> <{EX}{group}> .\n")
        lines.append(f'<{EX}{group}> <{EX}label> "{group}" .\n')
    graph = _graph(tmp_path, lines)
    register_sparql_pushdown()
    aggregate = (
        "SELECT ?g (SUM(?v) AS ?sum) (AVG(?v) AS ?avg) WHERE { ?s ex:p ?v ; ex:g ?g } GROUP BY ?g"
    )
    alone = run(graph, PREFIXES + aggregate)
    joined = run(
        graph, PREFIXES + f"SELECT ?g ?sum ?avg WHERE {{ {{ {aggregate} }} ?g ex:label ?l }}"
    )
    assert joined == alone
    written = {str(g)[len(EX) :]: (total, average) for g, total, average in joined}
    assert written["g0"][1] == Literal("9250.0", datatype=XSD.float)
    assert str(written["g0"][1]) == "9250.0"
    assert str(written["g1"][0]) == str(written["g1"][1]) == "inf"
    assert written["g2"][0] == Literal(repr(0.1 + 0.2), datatype=XSD.double)
    assert written["g3"] == (Literal(3), Literal("1.5", datatype=XSD.decimal))


@pytest.mark.parametrize(
    "joined",
    [
        # A literal of the file equal to an average: its dictionary code.
        "?x ex:same ?avg",
        # Query constants the file lacks: their codes, the query's own.
        'VALUES ?avg { "3.5"^^xsd:decimal "9250.0"^^xsd:float }',
    ],
)
@pytest.mark.parametrize("first", [True, False], ids=["joined first", "joined last"])
def test_an_aggregate_s_number_joins_the_terms_equal_to_it(tmp_path, joined, first):
    """A sub-SELECT's average, given its code by its spelling without its
    literal (vortex-rdflib#111), has the code of every term equal to that
    literal: a term of the file, or a constant of the query, whichever is
    coded first. The answer is Oxigraph's."""
    held_by = {
        "p1": [typed("2", "integer"), typed("3", "integer")],  # 2.5, which the file holds
        "p2": [typed("3", "integer"), typed("4", "integer")],  # 3.5
        "p3": [typed("9250", "float"), typed("9250", "float")],  # "9250.0"
        "p4": [typed("1", "integer"), typed("1", "integer")],  # 1.0, joined by nothing
    }
    lines = [f'<{EX}x> <{EX}same> "2.5"^^<{XSD}decimal> .\n']
    for product, held in held_by.items():
        for i, value in enumerate(held):
            lines.append(f"<{EX}{product}o{i}> <{EX}product> <{EX}{product}> .\n")
            lines.append(f"<{EX}{product}o{i}> <{EX}n> {value} .\n")
    average = (
        "{ SELECT ?product (AVG(?n) AS ?avg) WHERE { ?o ex:product ?product ; ex:n ?n } "
        "GROUP BY ?product }"
    )
    body = f"{joined} {average}" if first else f"{average} {joined}"
    sparql = f"SELECT ?product WHERE {{ {body} }}"
    graph = _graph(tmp_path, lines)
    register_sparql_pushdown()
    rows = run(graph, PREFIXES + sparql)
    store = pyoxigraph.Store()
    store.load("".join(lines).encode(), pyoxigraph.RdfFormat.N_TRIPLES)
    solutions = store.query(PREFIXES + sparql)
    assert isinstance(solutions, pyoxigraph.QuerySolutions)
    theirs = sorted(s["product"].value for s in solutions)
    assert theirs
    assert sorted(str(product) for (product,) in rows) == theirs


def test_bi_q8s_casts_read_plain_numerals_in_one_batch(tmp_path, monkeypatch):
    """BSBM BI Q8's AVG and FILTER read the number of each price whose
    string is a plain numeral in one batch, from the prices' spellings, with
    no term view: the cast of one spelling reads only the prices written
    otherwise, each once. The batch reads each price once, for the AVG,
    whose numbers the FILTER reads (vortex-rdflib#110). The answer is the
    one every price's view reads."""
    usd = "http://ex.org/USD"
    lines, spellings = [], set()
    for i in range(60):
        offer, product = f"<{EX}o{i}>", f"<{EX}p{i % 7}>"
        price = f"{(i * 7919) % 4000 / 4:.2f}"
        if i in (5, 6):
            price = ("1.25E2", " 30 ")[i - 5]  # no plain numeral
        spelling = f'"{price}"^^<{usd}>'
        spellings.add(spelling)
        lines.append(f"{offer} <{EX}product> {product} .\n")
        lines.append(f"{offer} <{EX}price> {spelling} .\n")
    sparql = PREFIXES + (
        "SELECT ?product (COUNT(?offer) AS ?below) WHERE { "
        "?offer ex:product ?product ; ex:price ?price "
        "{ SELECT ?product (AVG(xsd:float(xsd:string(?price))) AS ?avg) "
        "WHERE { ?offer ex:product ?product ; ex:price ?price } GROUP BY ?product } "
        "FILTER(xsd:float(xsd:string(?price)) < ?avg) } GROUP BY ?product"
    )
    graph = _graph(tmp_path, lines)
    register_sparql_pushdown()
    cast: list = []
    original = values._cast_lexical
    monkeypatch.setattr(
        values, "_cast_lexical", lambda target, text: cast.append(text) or original(target, text)
    )
    batched: list = []
    numbers = values.SpelledCast.numbers
    monkeypatch.setattr(
        values.SpelledCast,
        "numbers",
        lambda self, given: batched.extend(given) or numbers(self, given),
    )
    spelled: list = []
    read = filters.parse_spelling
    monkeypatch.setattr(filters, "parse_spelling", lambda s: spelled.append(s) or read(s))
    rows = run(graph, sparql)
    assert sorted(cast) == ["1.25E2", "30"]
    assert sorted(batched) == sorted(spellings)
    assert [s for s in spelled if s.endswith(f"<{usd}>")] == []
    monkeypatch.setattr(filters.compiler, "spelled_value", lambda node, var: None)
    assert rows == run(graph, sparql)


#: Terms a cast of a string reads, three groups round robin: a group of
#: integers however written (an unknown datatype, as BSBM writes prices,
#: XML Schema's whitespace, a tab the spelling escapes), one of other
#: numbers, a tag and an IRI, and one of what no number reads.
CAST_TERMS = [
    f'"7"^^<{EX}USD>',
    f'"2.5"^^<{EX}USD>',
    '"x"',
    '" 12 "',
    '"1e1"',
    "_:b",
    typed("4", "integer"),
    '"3"@en',
    typed("1.5", "decimal"),
    '"\\t5"',
    f"<{EX}i>",
    '"-0"',
]


@pytest.mark.parametrize(
    "argument",
    [
        "xsd:integer(xsd:string(?v))",
        "xsd:decimal(STR(?v))",
        "xsd:float(xsd:string(?v))",
        "xsd:double(STR(?v))",
    ],
)
def test_a_fold_reads_a_cast_of_a_string_from_the_spellings(
    tmp_path, capsys, monkeypatch, argument
):
    """vortex-rdflib#94: the folds of a cast of a variable's string read each
    value from the term's spelling, decoded in one batch, and parse no term
    view but that of the spelling that escapes a character. Each group
    answers as it does where every value is read from its view. (MIN and
    MAX read the group of numbers alone: over a group where the cast errs
    they are rdflib's fold, which raises on such a group.)"""
    queries = [
        f"SELECT ?g (SUM({argument}) AS ?s) (AVG({argument}) AS ?a) "
        "WHERE { ?x ex:p ?v ; ex:g ?g } GROUP BY ?g ORDER BY ?g",
        f"SELECT (MIN({argument}) AS ?lo) (MAX({argument}) AS ?hi) "
        "WHERE { ?x ex:p ?v ; ex:g ex:g0 }",
    ]
    graph = _graph(tmp_path, _lines(CAST_TERMS, groups=3))
    read = filters.parse_spelling
    answers = []
    for sparql in queries:
        spelled: list = []
        monkeypatch.setattr(
            filters, "parse_spelling", lambda s, seen=spelled: seen.append(s) or read(s)
        )
        rows, taken = _taken(graph, sparql, capsys, monkeypatch)
        assert taken
        assert spelled == ['"\\t5"']
        answers.append(rows)
    assert answers[0][0][1] is not None  # the sum of the integers
    monkeypatch.setattr(filters.compiler, "spelled_value", lambda node, var: None)
    assert answers == [run(graph, PREFIXES + sparql) for sparql in queries]
