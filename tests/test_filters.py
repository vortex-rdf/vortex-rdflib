"""The fast FILTER predicates answer as SPARQL 1.1 does on every value: a
matrix of literal spellings x expressions, each fast answer compared with
Oxigraph's (:mod:`tests.oracle`), where Oxigraph follows the specification.
Two matrices, one per route — one variable (the per-variable predicate
applied to a pattern scan) and every ordered pair of spellings for two (the
row predicate applied to joined rows). No value is left to rdflib."""

import math
import random
import struct
import sys
from decimal import Decimal, localcontext
from fractions import Fraction

import pytest
import rdflib
from rdflib import Graph
from rdflib.term import Literal, URIRef, Variable
from tests.corpus import SPELLINGS
from tests.oracle import bound_value, departs, spec_answer
from tests.support import V, W, file_codes, filter_expr, store_file, typed

from vortex_rdflib import VortexRdflibStore, filters
from vortex_rdflib.terms import (
    BLANK,
    IRI,
    LITERAL,
    UNREAD,
    KindRanges,
    TermView,
    canonical_spelling,
    parse_spelling,
    view_of,
)

XSD = "http://www.w3.org/2001/XMLSchema#"


EXPRESSIONS = [
    "?v < 5",
    "?v <= 5",
    "?v > 5",
    "?v >= 5",
    "?v = 5",
    "?v != 5",
    "5 < ?v",
    "5 >= ?v",
    "?v < 5.5",
    "?v = 1e1",
    "?v < -1",
    "?v > 1e100",
    '?v < "5"',
    '?v = "5"',
    '?v != "5"',
    '?v = "5"@en',
    '?v = "abc"@EN',
    '?v = "x"^^<http://ex.org/dt>',
    "?v = <http://ex.org/x>",
    "?v != <http://ex.org/x>",
    "?v = true",
    "?v < true",
    '?v IN (5, "5", <http://ex.org/x>)',
    "?v NOT IN (5)",
    "?v IN ()",
    "sameTerm(?v, 5)",
    'sameTerm(?v, "abc"@en)',
    "datatype(?v) = xsd:integer",
    "datatype(?v) != xsd:string",
    "datatype(?v) = rdf:langString",
    'lang(?v) = "en"',
    'lang(?v) = ""',
    'lang(?v) != "en"',
    'langMatches(lang(?v), "EN")',
    'langMatches(lang(?v), "*")',
    'langMatches(lang(?v), "en-US")',
    "isIRI(?v)",
    "isURI(?v)",
    "isBlank(?v)",
    "isLiteral(?v)",
    "isNumeric(?v)",
    "bound(?v)",
    "!bound(?v)",
    'str(?v) = "5"',
    'str(?v) = "http://ex.org/x"',
    'strstarts(?v, "a")',
    'strstarts(str(?v), "http")',
    'contains(?v, "b")',
    'strends(str(?v), "x")',
    'strstarts(?v, "a"@en)',
    'contains(?v, "b"@fr)',
    'regex(?v, "^a")',
    'regex(str(?v), "^A", "i")',
    'regex(?v, "b$", "x")',
    'regex(?v, "a.b", "s")',
    "?v < 5 && isLiteral(?v)",
    "?v < 5 || isIRI(?v)",
    "!(?v < 5)",
    "?v > 1 && ?v < 100",
    "?v < 5 || datatype(?v) = xsd:string",
    "isIRI(?v) || ?v < 5",
    "!isLiteral(?v) && bound(?v)",
    "?v",
    "?v = ?v",
    "?v < ?v",
    "?v != ?v || isBlank(?v)",
    # integer arithmetic: the compiled `+`/`-` route, its result under the
    # builtins that inspect a term, and an operand that is itself a sum
    "?v + 1 > 3",
    "?v - 1 = 4",
    "?v + 1 - 2 > 0",
    "5 - ?v > 0",
    "?v + 1 > ?v",
    "?v + 1",
    "?v + 1 > 3 && ?v < 100",
    "datatype(?v + 1) = xsd:integer",
    "isNumeric(?v - 1)",
    "sameTerm(?v + 1, 6)",
    "?v + 1 IN (6, 7)",
    # XSD casts (§17.5): XPath's casts between the types of SPARQL's table, a
    # string read in the target's lexical space; a cast's value under the
    # operators, and the cast BSBM's prices take (an unknown datatype read
    # through xsd:string)
    'xsd:string(?v) = "5"',
    'strstarts(xsd:string(?v), "a")',
    'xsd:string(?v < 5) = "true"',
    "xsd:float(?v) < 5",
    "xsd:double(?v) >= 100",
    "xsd:decimal(?v) > 1",
    "xsd:integer(?v) = 5",
    "xsd:integer(?v) < 2",
    "xsd:boolean(?v)",
    "!xsd:boolean(?v)",
    "xsd:boolean(?v) = false",
    'xsd:dateTime(?v) < "2021-01-01T00:00:00"^^xsd:dateTime',
    "xsd:float(xsd:string(?v)) < 5",
    "xsd:integer(xsd:string(?v)) = 5",
    "isNumeric(xsd:double(?v))",
    "datatype(xsd:decimal(?v)) = xsd:decimal",
    "xsd:integer(?v) + 1 = 6",
]

#: Expressions over *two* block variables — the `tuple_predicate` route,
#: where a conjunct sees a whole binding tuple rather than one value. The
#: first is BSBM Explore Q5's similarity band, the shape the integer
#: arithmetic route exists for; the rest are the controls it must not break.
TWO_VAR_EXPRESSIONS = [
    "?v < ?w + 120 && ?v > ?w - 120",
    "?v + ?w > 10",
    "?v - ?w = 0",
    "?v - 1 > ?w",
    "?v + ?w + 1 > 10",
    "datatype(?v + ?w) = xsd:integer",
    "?v < ?w",
    "?v = ?w",
    "sameTerm(?v, ?w)",
    # BSBM BI Q8's FILTER: a price of an unknown datatype, cast, against an
    # average
    "xsd:float(xsd:string(?v)) < ?w",
]


def fast_answer(predicate, spelling):
    view = None if spelling is None else parse_spelling(spelling)
    return predicate((view,))


@pytest.mark.parametrize("sparql_expr", EXPRESSIONS)
def test_fast_route_follows_the_spec(sparql_expr):
    expr = filter_expr(sparql_expr)
    predicate = filters.compiler.compile_fast(expr, (V,), {})
    assert predicate is not None, "expression is in the whitelist"
    checked = 0
    for spelling in SPELLINGS:
        fast = fast_answer(predicate, spelling)
        assert fast is not filters.values.UNKNOWN, (sparql_expr, spelling)
        if departs(sparql_expr, spelling):
            continue
        checked += 1
        assert fast == spec_answer(sparql_expr, {"v": spelling}), (sparql_expr, spelling)
    assert checked > 0, sparql_expr


@pytest.mark.parametrize("sparql_expr", TWO_VAR_EXPRESSIONS)
def test_two_variable_fast_route_follows_the_spec(sparql_expr):
    """The same check over every *ordered pair* of spellings — the route a
    conjunct takes when it references two block variables. It is also the
    only route on which one operand can be unbound while another carries a
    value."""
    expr = filter_expr(sparql_expr)
    predicate = filters.compiler.compile_fast(expr, (V, W), {})
    assert predicate is not None, "expression is in the whitelist"
    # 46x46 lookups of each spelling: parse every one once.
    views = {s: None if s is None else parse_spelling(s) for s in SPELLINGS}
    checked = 0
    for left in SPELLINGS:
        for right in SPELLINGS:
            fast = predicate((views[left], views[right]))
            assert fast is not filters.values.UNKNOWN, (sparql_expr, left, right)
            if departs(sparql_expr, left, right):
                continue
            checked += 1
            expected = spec_answer(sparql_expr, {"v": left, "w": right})
            assert fast == expected, (sparql_expr, left, right)
    assert checked > 0, sparql_expr


@pytest.mark.parametrize("sparql_expr", TWO_VAR_EXPRESSIONS)
def test_a_derived_value_answers_as_its_subexpression(sparql_expr):
    """A subexpression of one of a conjunct's variables is compiled apart
    (``derived``): the predicate answers alike whether the caller puts that
    subexpression's value in the env, past the variables' views, or leaves
    the predicate to compute it; and where the caller puts the values, it
    needs no view of a variable only such subexpressions read."""
    expr = filter_expr(sparql_expr)
    derived: list = []
    predicate = filters.compiler.compile_fast(expr, (V, W), {}, derived)
    assert predicate is not None
    unviewed = {d.index for d in derived if not d.viewed}
    views = {s: None if s is None else parse_spelling(s) for s in SPELLINGS}
    for left in SPELLINGS:
        for right in SPELLINGS:
            env = (views[left], views[right])
            supplied = tuple(None if i in unviewed else view for i, view in enumerate(env))
            supplied += tuple(d.value((env[d.index],)) for d in derived)
            assert predicate(supplied) == predicate(env), (sparql_expr, left, right)


@pytest.mark.parametrize(
    ("sparql_expr", "operands"),
    [
        ("xsd:float(xsd:string(?v)) < ?w", [(0, False)]),
        ("?v - 1 > ?w", [(0, False)]),
        ("?v < ?w + 120 && ?v > ?w - 120", [(1, False), (1, False)]),
        ("datatype(?v) = datatype(?w)", [(0, False), (1, False)]),
        ("?v - 1 > ?w || ?v = ?w", [(0, True)]),  # ?v is read itself too
        ("?v < ?w", []),  # a variable is its view already
        ("?v + ?w > 10", []),  # an operand of both
    ],
)
def test_the_operands_of_one_variable_are_derived(sparql_expr, operands):
    """The subexpressions a conjunct compiles apart: each largest one that
    reads one of its variables and nothing else the row binds, with whether
    the predicate reads that variable's view elsewhere too."""
    derived: list = []
    assert filters.compiler.compile_fast(filter_expr(sparql_expr), (V, W), {}, derived)
    assert [(d.index, d.viewed) for d in derived] == operands


def test_a_derived_value_is_keyed_by_its_expression_alone():
    """A derived subexpression's key names the expression, not the variable
    it reads: BSBM BI Q8's FILTER, over ``?v``, and an AVG of the same cast of
    another variable read one table of values."""
    derived: list = []
    filters.compiler.compile_fast(
        filter_expr("xsd:float(xsd:string(?v)) < ?w"), (V, W), {}, derived
    )
    argument = filter_expr("xsd:float(xsd:string(?w)) < 1").expr
    assert derived[0].key == filters.exprs.value_key(argument, W)
    other = filter_expr("xsd:double(xsd:string(?w)) < 1").expr
    assert derived[0].key != filters.exprs.value_key(other, W)


def test_an_operand_without_a_hashable_key_is_computed_in_place():
    """A subexpression whose key holds a leaf that does not hash, which
    the query's tables cannot be keyed by, is not compiled apart: the
    predicate computes it from the view, as it does every other operand."""
    expr = filter_expr("STR(?v) = ?w")
    dict.__getitem__(expr, "expr")["note"] = {"not": "hashable"}
    derived: list = []
    predicate = filters.compiler.compile_fast(expr, (V, W), {}, derived)
    assert predicate is not None
    assert derived == []
    env = (parse_spelling('"a"'), parse_spelling('"a"'))
    assert predicate(env) is True


def test_a_literal_is_parsed_once_however_often_it_is_compared(monkeypatch):
    """A term view keeps the number its lexical form reads as, or that it
    reads as none: a stored literal a FILTER compares on many rows, and the
    FILTER's own constant, are each parsed once."""
    parsed: list = []
    original = filters.values._parsed_number
    monkeypatch.setattr(
        filters.values,
        "_parsed_number",
        lambda dt, lex: parsed.append(lex) or original(dt, lex),
    )
    predicate = filters.compiler.compile_fast(filter_expr("?v < 5.5"), (V,), {})
    assert predicate is not None
    number = parse_spelling(typed("2.5", "decimal"))
    ill_typed = parse_spelling(typed("x", "integer"))
    assert [predicate((number,)) for _ in range(3)] == [True] * 3
    assert [predicate((ill_typed,)) for _ in range(3)] == [False] * 3
    assert parsed == ["2.5", "5.5", "x"]


@pytest.mark.parametrize(
    "datatype, low, high, inside, after, ill_typed",
    [
        ("date", "2008-04-26", "2008-05-24", "2008-05-01", "2008-06-01", "2008-02-30"),
        (
            "dateTime",
            "2008-04-26T00:00:00Z",
            "2008-05-24T00:00:00Z",
            "2008-05-01T12:30:00Z",
            "2008-06-01T08:00:00Z",
            "2008-02-30T00:00:00Z",
        ),
    ],
)
def test_a_date_is_parsed_once_however_often_it_is_compared(
    monkeypatch, datatype, low, high, inside, after, ill_typed
):
    """A term view keeps the value a date or a dateTime compares as, as it
    keeps a number's (vortex-rdflib#112): a stored date a FILTER's range
    compares twice on each of many rows, and each of its constants, are each
    parsed once, an ill-typed one too."""
    parsed: list = []
    values = filters.values
    for dt in (values._XSD_DATE, values._XSD_DATETIME):
        space, read = values._SPACES[dt]
        monkeypatch.setitem(
            values._SPACES,
            dt,
            (space, lambda view, read=read: parsed.append(view.lex) or read(view)),
        )
    predicate = filters.compiler.compile_fast(
        filter_expr(f'?v >= "{low}"^^xsd:{datatype} && ?v < "{high}"^^xsd:{datatype}'),
        (V,),
        {},
    )
    assert predicate is not None
    rows = [(parse_spelling(typed(lex, datatype)),) for lex in (inside, after, ill_typed)]
    assert [predicate(row) for row in rows for _ in range(3)] == [True] * 3 + [False] * 6
    assert sorted(parsed) == sorted([low, high, inside, after, ill_typed])


#: Comparisons of two operands of one variable each, which a FILTER over
#: rows decides by value (:func:`filters.filter_rows`): every operator, an
#: operand computed from one variable on either side, and BSBM BI Q8's
#: FILTER.
COMPARED_EXPRESSIONS = [
    "?v < ?w",
    "?v <= ?w",
    "?v > ?w",
    "?v >= ?w",
    "?v = ?w",
    "?v != ?w",
    "?v - 1 > ?w",
    "?v < ?w + 120",
    "xsd:float(xsd:string(?v)) < ?w",
]

#: Numbers whose comparisons promote with rounding: integers past a float's
#: and a double's precision, and a decimal neither holds, next to the float
#: and the double they round to; zeros of both signs; a float NaN and
#: infinity.
PROMOTED = [
    typed("16777217", "integer"),
    typed("16777216", "float"),
    typed("9007199254740993", "integer"),
    typed("9007199254740992", "double"),
    typed("0.1", "decimal"),
    typed("0.1", "float"),
    typed("0.1", "double"),
    typed("-0", "double"),
    typed("-0", "float"),
    typed("0", "integer"),
    typed("NaN", "float"),
    typed("-INF", "float"),
]


def spelling_codes(tmp_path, spellings) -> tuple:
    """A store holding each spelling as an object, and the spellings' codes
    in order, ``None`` for an unbound one."""
    lines = [
        f"<http://ex.org/s{i}> <http://ex.org/p> {spelling} .\n"
        for i, spelling in enumerate(spellings)
        if spelling is not None
    ]
    store = VortexRdflibStore(store_file(tmp_path, lines))
    dictionary = file_codes(store).term_dict
    return store, [None if s is None else dictionary.encode(s) for s in spellings]


@pytest.mark.parametrize("sparql_expr", COMPARED_EXPRESSIONS)
def test_a_comparison_over_rows_keeps_the_rows_its_predicate_keeps(tmp_path, sparql_expr):
    """A conjunct comparing two operands of one variable each is decided by
    value where both are numbers of one kind — integers and decimals, or
    floats and doubles, which promote to each other without rounding — and
    by its predicate elsewhere: over every ordered pair of the spellings and
    of numbers whose promotion rounds, it keeps the rows the predicate
    keeps, in order."""
    store, codes = spelling_codes(tmp_path, SPELLINGS + PROMOTED)
    conjunct = filters._compile_conjunct(filter_expr(sparql_expr), (V, W), {}, None)
    assert conjunct.compared is not None
    rows = [(a, b) for a in codes for b in codes]
    predicate = filters.tuple_predicate(store, conjunct, [0, 1])
    expected = [row for row in rows if predicate(row)]
    assert filters.filter_rows(store, rows, [conjunct], [[0, 1]], {}) == expected


#: Numbers of each kind alone: exact ones, integers of several types and
#: decimals, and binary ones, floats and doubles with zeros of both signs,
#: NaN and infinities.
ONE_KIND = {
    "exact": [
        typed("5", "integer"),
        typed("-3", "byte"),
        typed("9007199254740993", "integer"),
        typed("1.5", "decimal"),
        typed("0.1", "decimal"),
        typed("-0.0", "decimal"),
        typed("0", "integer"),
    ],
    "binary": [
        typed("5", "float"),
        typed("1e2", "double"),
        typed("0.1", "float"),
        typed("0.1", "double"),
        typed("-0", "double"),
        typed("0", "float"),
        typed("NaN", "float"),
        typed("NaN", "double"),
        typed("INF", "double"),
        typed("-INF", "float"),
    ],
}


@pytest.mark.parametrize("kind", sorted(ONE_KIND))
@pytest.mark.parametrize("sparql_expr", COMPARED_EXPRESSIONS)
def test_rows_of_numbers_of_one_kind_keep_the_rows_their_predicate_keeps(
    tmp_path, sparql_expr, kind
):
    """Rows whose operands are all numbers, of one kind, are decided alike:
    over every ordered pair of integers and decimals, or of floats and
    doubles, a comparison keeps the rows its predicate keeps, in order."""
    store, codes = spelling_codes(tmp_path, ONE_KIND[kind])
    conjunct = filters._compile_conjunct(filter_expr(sparql_expr), (V, W), {}, None)
    rows = [(a, b) for a in codes for b in codes]
    predicate = filters.tuple_predicate(store, conjunct, [0, 1])
    expected = [row for row in rows if predicate(row)]
    assert filters.filter_rows(store, rows, [conjunct], [[0, 1]], {}) == expected


def test_numbers_of_one_kind_are_compared_without_the_predicate(tmp_path, monkeypatch):
    """A row whose two operands are numbers of one kind is decided by one
    comparison: the conjunct's predicate decides only the pairs of an
    integer or a decimal with a float or a double, whose promotion rounds,
    and those holding anything but a number."""
    exact = [typed("5", "integer"), typed("1.5", "decimal"), typed("7", "byte")]
    binary = [typed("5", "float"), typed("1e2", "double"), typed("NaN", "double")]
    store, codes = spelling_codes(tmp_path, [*exact, *binary, '"5"'])
    exact_codes, binary_codes, string = codes[:3], codes[3:6], codes[6]
    conjunct = filters._compile_conjunct(filter_expr("?v < ?w"), (V, W), {}, None)
    decided: list = []
    original = filters.Conjunct.decide
    monkeypatch.setattr(
        filters.Conjunct,
        "decide",
        lambda self, views, key, decode=None: (
            decided.append(key) or original(self, views, key, decode)
        ),
    )
    one_kind = [(a, b) for kind in (exact_codes, binary_codes) for a in kind for b in kind]
    filters.filter_rows(store, one_kind, [conjunct], [[0, 1]], {})
    assert decided == []
    mixed = [(a, b) for a in exact_codes for b in binary_codes] + [(string, exact_codes[0])]
    filters.filter_rows(store, one_kind + mixed, [conjunct], [[0, 1]], {})
    assert decided == mixed


@pytest.mark.parametrize(
    ("sparql_expr", "compared"),
    [
        ("?v < ?w", ("<", (0, False), (1, False))),
        ("?w >= ?v", (">=", (1, False), (0, False))),
        ("xsd:float(xsd:string(?v)) < ?w", ("<", (0, True), (1, False))),
        ("?v != ?w * 2", ("!=", (0, False), (1, True))),
        ("?v < ?w && ?v > 0", None),  # a conjunction
        ("?v + ?w > 10", None),  # an operand of both variables
        ("?v IN (?w)", None),
        ("STR(?v) < STR(?w)", ("<", (0, True), (1, True))),
    ],
)
def test_a_comparison_of_two_operands_of_one_variable_each_is_recognized(sparql_expr, compared):
    """The conjuncts a FILTER over rows may decide by value: one comparison
    whose two operands each read one of the conjunct's two variables — the
    variable itself, or an operand of it compiled apart — with the place of
    each operand's variable and whether the operand is computed."""
    conjunct = filters._compile_conjunct(filter_expr(sparql_expr), (V, W), {}, None)
    found = conjunct.compared
    if compared is None:
        assert found is None
        return
    assert found is not None
    op, left, right = found
    assert (
        op,
        (left.index, left.derived is not None),
        (right.index, right.derived is not None),
    ) == compared


@pytest.mark.parametrize(
    ("sparql_expr", "spelling", "expected"),
    [
        ("?v < 5", typed("5", "integer"), False),
        ("?v <= 5", typed("5", "integer"), True),
        ("?v < 5", typed("01", "integer"), True),
        ("?v < 5", typed("1.5", "decimal"), True),
        ("?v < 5", typed("NaN", "double"), False),  # NaN is less than nothing
        ("?v > 1", typed("1e2", "double"), True),
        ("?v = 5", typed("5", "decimal"), True),
        ("?v < 5", '"abc"', False),  # a string and a number do not order: an error
        ("?v > 5", '"abc"', False),
        ("?v = <http://ex.org/x>", "<http://ex.org/x>", True),
        ("?v = <http://ex.org/x>", '"http://ex.org/x"', False),
        ("datatype(?v) = xsd:integer", typed("abc", "integer"), True),
        ('lang(?v) = "en"', '"abc"@en', True),
        ('langMatches(lang(?v), "EN")', '"abc"@en-us', True),
        ("isNumeric(?v)", typed("abc", "integer"), False),  # ill-typed: no number
        ("isNumeric(?v)", None, False),
        ("bound(?v)", None, False),
        ('regex(str(?v), "^A", "i")', '"abc"', True),
        ('strstarts(str(?v), "http")', "<http://ex.org/x>", True),
        ("?v < 5 && isLiteral(?v)", "<http://ex.org/x>", False),
        ("?v + 1 > 3", typed("5", "integer"), True),
        ("?v - 10 < 0", typed("7", "byte"), True),  # a derived type sums as xsd:integer
        ("?v + 1 = 6", typed("5", "unsignedInt"), True),
        # BSBM's prices: an unknown datatype, cast through xsd:string
        ("xsd:float(xsd:string(?v)) < 5000", '"1234.56"^^<http://ex.org/USD>', True),
        ("xsd:float(xsd:string(?v)) < 1000", '"1234.56"^^<http://ex.org/USD>', False),
        ("xsd:float(?v) < 5000", '"1234.56"^^<http://ex.org/USD>', False),  # no such cast
        ("xsd:integer(?v) > 3", '"5"', True),
    ],
)
def test_fast_route_answers_the_common_shapes(sparql_expr, spelling, expected):
    """The shapes the benchmark queries use must not fall back to rdflib."""
    predicate = filters.compiler.compile_fast(filter_expr(sparql_expr), (V,), {})
    assert predicate is not None
    assert fast_answer(predicate, spelling) is expected


@pytest.mark.parametrize(
    "sparql_expr",
    [
        "coalesce(?v, 0) = 1",
        "regex(?v, str(?v))",
        'ucase(?v) = "A"',
        # a cast rdflib registers no function for, another function, and a
        # cast of two arguments, which rdflib's cast refuses per row
        "xsd:int(?v) = 1",
        "<http://ex.org/f>(?v) = 1",
        "xsd:float(?v, 1) = 1",
    ],
)
def test_outside_the_whitelist_is_not_compiled(sparql_expr):
    assert filters.compiler.compile_fast(filter_expr(sparql_expr), (V,), {}) is None


@pytest.mark.parametrize(
    ("spelling", "expected"),
    [
        (typed("2.5", "decimal"), True),  # 3.5, an xsd:decimal
        (typed("1e2", "double"), True),
        (typed("2.5", "float"), True),
        (typed("NaN", "double"), False),  # NaN + 1 is NaN, greater than nothing
        (typed("abc", "integer"), False),  # ill-typed: no number, an error
        (typed("300", "byte"), False),  # out of range: ill-typed
        (typed("2020-01-01", "date"), False),  # no date arithmetic in SPARQL 1.1
        ('"5"', False),
        ("<http://ex.org/x>", False),
        (None, False),
    ],
)
def test_additive_follows_the_numeric_tower(spelling, expected):
    """``+`` and ``-`` answer every operand themselves (§17.3): numbers in the
    wider of their types, anything else an error. None goes to rdflib."""
    predicate = filters.compiler.compile_fast(filter_expr("?v + 1 > 3"), (V,), {})
    assert predicate is not None
    assert fast_answer(predicate, spelling) is expected


#: Sums the specification types but leaves the lexical form of open: the
#: fast route writes the form rdflib's evaluator writes for the same value.
SUMS = [
    (typed("1.5", "decimal"), typed("4.5", "decimal")),
    (typed("5", "decimal"), typed("1", "integer")),
    (typed("5", "float"), typed("1", "integer")),
    (typed("0.25", "float"), typed("0", "integer")),
    (typed("1e2", "double"), typed("1", "integer")),
    (typed("1e100", "double"), typed("0", "integer")),
    (typed("7", "byte"), typed("1", "byte")),
    (typed("-3", "integer"), typed("10", "integer")),
]


@pytest.mark.parametrize(("left", "right"), SUMS)
def test_a_sum_is_spelled_as_rdflib_spells_it(left, right):
    values = filters.values
    total = values.add(
        values.numeric_operand(parse_spelling(left)),
        values.numeric_operand(parse_spelling(right)),
        False,
    )
    [row] = Graph().query(f"SELECT ?r WHERE {{ BIND({left} + {right} AS ?r) }}")
    assert values.number_term(total) == parse_spelling(row[0].n3())


def _single_sum(numbers) -> float:
    """A float sum as xsd:float adds: rounded to single precision at each
    addition, from zero."""
    total = 0.0
    for number in numbers:
        total = filters.values._single(total + number)
    return total


#: Floats, as xsd:float holds them, whose sum rounds at many of its
#: additions: by its magnitude, a near-tie, and the largest float, past
#: which a sum is infinite.
_LARGEST_FLOAT = 3.4028234663852886e38
FLOAT_SUMS = {
    "tenths": [0.10000000149011612] * 1000,
    "prices": [filters.values._single(1000 + i * 0.37) for i in range(2000)],
    "near-ties": [16777216.0, 1.0, 1.0, -16777216.0, 1.0],
    "overflow": [_LARGEST_FLOAT, _LARGEST_FLOAT, -_LARGEST_FLOAT],
    "negative-overflow": [-_LARGEST_FLOAT, -_LARGEST_FLOAT, 1.0],
}


@pytest.mark.parametrize("numbers", FLOAT_SUMS.values(), ids=FLOAT_SUMS.keys())
def test_float_sums_round_at_each_addition(numbers):
    """``numeric_sum`` and ``uniform_sum`` — a segment after another — add
    xsd:floats as ``_single`` rounds each addition."""
    values = filters.values
    rank = values.numeric_operand(parse_spelling(typed("1", "float")))[0]
    expected = _single_sum(numbers)
    assert values.numeric_sum([(rank, n) for n in numbers]) == (rank, expected)
    middle = len(numbers) // 2
    segments = [numbers[:middle], [], numbers[middle:]]
    assert values.uniform_sum(rank, segments) == (rank, expected)


#: Numbers whose sum depends on what it adds, and in which order: signed
#: zeros, the special values, each rank's largest number, and magnitudes so
#: far apart that most additions round.
_SPECIAL = [-0.0, 0.0, math.inf, -math.inf, math.nan, 1.0, -1.0]
SELECTED_SUMS = {
    "zeros": [-0.0, -0.0, 0.0],
    "infinities": [1.0, math.inf, 2.0, -math.inf],
    "a-nan": [1.0, math.nan, 2.0],
    "special": _SPECIAL,
    "largest-floats": [_LARGEST_FLOAT, _LARGEST_FLOAT, -_LARGEST_FLOAT],
    "largest-doubles": [sys.float_info.max, sys.float_info.max, -sys.float_info.max],
    "magnitudes": [random.Random(69).uniform(-1, 1) * 10.0 ** (i % 13 - 6) for i in range(200)],
}


@pytest.mark.parametrize("datatype", ["float", "double"])
@pytest.mark.parametrize("numbers", SELECTED_SUMS.values(), ids=SELECTED_SUMS.keys())
def test_selected_sums_add_as_one_sum_each(numbers, datatype):
    """``selected_sums`` adds the floats or doubles of each selection, or all
    but those, as ``uniform_sum`` adds those numbers in order: the same bits,
    a NaN's sum NaN."""
    values = filters.values
    rank = values.numeric_operand(parse_spelling(typed("1", datatype)))[0]
    if datatype == "float":
        numbers = [values._single(number) for number in numbers]
    rng = random.Random(len(numbers))
    size = len(numbers)
    selections = [[], list(range(size)), [0], [size - 1]]
    selections += [sorted(rng.sample(range(size), rng.randrange(size))) for _ in range(20)]

    def bits(totals):
        return ["NaN" if math.isnan(n) else struct.pack("<d", n) for _, n in totals]

    for all_but in (False, True):
        kept = [
            [n for i, n in enumerate(numbers) if (i in selected) is not all_but]
            for selected in selections
        ]
        expected = [values.uniform_sum(rank, [segment]) for segment in kept]
        found = values.selected_sums(rank, numbers, selections, all_but)
        assert [r for r, _ in found] == [rank] * len(selections)
        assert bits(found) == bits(expected)
    assert values.selected_sums(rank, numbers, [], True) == []


def _nearest_float(text: str) -> float:
    """The float nearest the unsigned decimal ``text``, from its exact value:
    ties to even, and infinity from the largest float's half step past it
    (IEEE 754 single precision, as xsd:float reads a lexical form)."""
    exact = Fraction(Decimal(text))
    if exact == 0:
        return 0.0
    exponent = exact.numerator.bit_length() - exact.denominator.bit_length()
    if exact < Fraction(2) ** exponent:
        exponent -= 1
    step = Fraction(2) ** (max(exponent, -126) - 23)
    nearest = round(exact / step) * step  # a Fraction rounds half to even
    return math.inf if nearest >= 2**128 else float(nearest)


def _plain(number: Fraction) -> str:
    """The decimal numeral, digits and a point, of a number whose decimal
    expansion ends."""
    with localcontext(prec=4000):
        return format(Decimal(number.numerator) / Decimal(number.denominator), "f")


def _float_at(bits: int) -> float:
    return struct.unpack("<f", struct.pack("<I", bits))[0]


def _halfway_numerals() -> list[str]:
    """Plain numerals at each halfway point between two neighbouring floats
    of several magnitudes, and a hair above and below it: so near that their
    nearest double is the halfway point, which rounding to single again
    would round to even, the wrong way for one of the two."""
    numerals = []
    for bits in (
        0x3F800000,  # 1
        0x41A1C28F,  # 20.22, a price
        0x449A51EC,  # 1234.56
        0x4B7FFFFF,  # 16777215, the last float of its binade
        0x4B800000,  # 2**24
        0x00800000,  # the smallest normal float
        0x007FFFFF,  # the largest subnormal one
        0x00000001,  # the smallest
        0x7F7FFFFE,  # next to the largest float
    ):
        low, high = Fraction(_float_at(bits)), Fraction(_float_at(bits + 1))
        half = (low + high) / 2
        hair = half / 10**60
        numerals += [_plain(half), _plain(half + hair), _plain(half - hair)]
    return numerals


_LARGEST = Fraction(2**24 - 1) * 2**104
#: Plain numerals read as xsd:float: halfway points, the edges of the float
#: range, zeros, long numerals and prices. The general lexical forms ride
#: along.
FLOAT_NUMERALS = [
    *_halfway_numerals(),
    _plain(_LARGEST),
    _plain(_LARGEST + 2**103 - 1),  # below the half step past it: the largest
    _plain(_LARGEST + 2**103),  # the half step: infinite
    _plain(Fraction(2) ** 128),
    "0",
    "0.0",
    "000.000",
    "0.",
    ".5",
    "1.",
    "16777217",
    "0." + "0" * 44 + "7",  # a subnormal float
    "0." + "0" * 46 + "1",  # under half the smallest float: zero
    "123456789012345678901234567890.123456789012345678901234567890",
    *(f"{n // 100}.{n % 100:02d}" for n in random.Random(103).sample(range(10**7), 2000)),
]


@pytest.mark.parametrize("dt", [XSD + "float", XSD + "double"])
def test_float_numerals_read_as_their_nearest_float(dt):
    """Every plain numeral, digits with a point or without, reads as the
    float nearest its exact value, ties to even, or as the nearest double
    for xsd:double; a general lexical form as before."""
    values = filters.values
    for text in FLOAT_NUMERALS:
        expected = _nearest_float(text) if dt == XSD + "float" else float(text)
        assert values._parsed_number(dt, text) == expected, text
    assert values._parsed_number(dt, "-1.5E1") == -15.0
    assert values._parsed_number(dt, "INF") == math.inf
    assert values._parsed_number(dt, " 1.5") is None
    assert values._parsed_number(dt, "1_5") is None
    assert values._parsed_number(dt, "\u0661") is None
    assert values._parsed_number(dt, "\u0661.5") is None
    assert values._parsed_number(dt, ".") is None


class _Recorded:
    """A compiled pattern whose ``fullmatch`` calls are recorded."""

    def __init__(self, pattern) -> None:
        self.pattern = pattern
        self.calls: list = []

    def fullmatch(self, text):
        self.calls.append(text)
        return self.pattern.fullmatch(text)


def test_a_plain_numeral_reads_without_the_lexical_pattern(monkeypatch):
    """A plain numeral is in every float lexical space, so it is read without
    the lexical pattern; and away from a halfway point between two floats, its
    double rounds to the nearest float without the floats around it being
    built (vortex-rdflib#103)."""
    values = filters.values
    pattern = _Recorded(values._FLOAT_LEX)
    monkeypatch.setattr(values, "_FLOAT_LEX", pattern)
    adjacent: list = []
    original = values._adjacent_single
    monkeypatch.setattr(
        values,
        "_adjacent_single",
        lambda single, toward: adjacent.append(single) or original(single, toward),
    )
    numerals = ["10.11", "1234.56", "0.1", "7", "1.", ".25", "16777215"]
    for text in numerals:
        assert values._parsed_number(XSD + "float", text) == _nearest_float(text)
        assert values._parsed_number(XSD + "double", text) == float(text)
    assert pattern.calls == []
    assert adjacent == []


#: Decimals of several exponents, ``None`` where a row holds none.
_DECIMALS = ["1.10", None, "2.5", "0.001", "-2.5"]


@pytest.mark.parametrize("taken", [[], [3], [0, 3], [2, 4], [1, 3], [0, 1, 2, 3, 4]])
def test_exact_sums_are_written_as_sums_in_order(taken):
    """``ExactSums`` writes the sum of what remains of some decimals once
    some are taken away (``without``), of those taken (``only``), and of
    several parts (``join``) as ``uniform_sum`` writes the sum of those
    operands in order: 3.601 less 0.001 is "3.60", not "3.600"."""
    values = filters.values
    rank = values.numeric_operand(parse_spelling(typed("1.5", "decimal")))[0]
    numbers = [None if n is None else Decimal(n) for n in _DECIMALS]
    sums = values.ExactSums(rank, numbers)
    left = [n for i, n in enumerate(numbers) if i not in taken and n is not None]
    gone = [numbers[i] for i in taken if numbers[i] is not None]

    def spelled(total):
        return values.number_term(total).lex

    assert spelled(sums.join([sums.without(taken)])) == spelled(values.uniform_sum(rank, [left]))
    assert spelled(sums.join([sums.only(taken)])) == spelled(values.uniform_sum(rank, [gone]))
    parts = [sums.only(taken), sums.without(taken)]
    assert spelled(sums.join(parts)) == spelled(values.uniform_sum(rank, [gone, left]))


def test_exact_sums_of_integers():
    values = filters.values
    rank = values.numeric_operand(parse_spelling(typed("1", "integer")))[0]
    sums = values.ExactSums(rank, [5, None, -2, 10])
    assert sums.join([sums.every()]) == (rank, 13)
    assert sums.join([sums.without([0, 1]), sums.only([3])]) == (rank, 18)


def _computed_numbers() -> list[tuple]:
    """Numbers of every rank a sum, an average or a cast computes: integers;
    decimals of several exponents, a 28-digit quotient among them; every
    float the float numerals read as (halfway points, the edges of the
    range, infinity), averages whose shortest spelling has an exponent, and
    the special values; doubles, the special values among them."""
    values = filters.values
    integer, decimal, single, double = range(4)
    floats = {values._parsed_number(XSD + "float", text) for text in FLOAT_NUMERALS}
    floats |= {9250.0, 1e20, 0.1 + 0.2, -0.0, -math.inf, math.nan, values._single(16777217.5)}
    floats |= {values._single(1.4e-45), values._single(3.4028235e38)}
    return [
        *((integer, n) for n in (0, -5, 7, 10**30)),
        *(
            (decimal, Decimal(text))
            for text in ("2.5", "2.50", "-0.0", "0E-28", "100", "1E+2", "-12.0625")
        ),
        values.numeric_average((integer, 10), 3),
        values.numeric_average((integer, 5), 2),
        *((single, values._single(value)) for value in sorted(floats, key=repr)),
        values.numeric_average((single, values._single(3e38) * 2), 2),
        *(
            (double, value)
            for value in (0.1 + 0.2, 1e16, 1e300, 5e-324, -0.0, 9250.0, math.inf, math.nan)
        ),
    ]


@pytest.mark.parametrize("normalize", [True, False], ids=["normalized", "as spelled"])
def test_a_number_s_written_view_is_the_view_of_the_literal_rdflib_makes(normalize, monkeypatch):
    """A computed number's literal is made only where a solution holds it
    (vortex-rdflib#111); until then its term view stands for it: the view
    of ``Literal(lex, datatype=dt)``, which rdflib writes otherwise for a
    float or a double ("9.25e+03" as "9250.0", "INF" as "inf") unless
    ``rdflib.NORMALIZE_LITERALS`` is off, with the number that literal reads
    as already known, the very one a parse of it gives."""
    monkeypatch.setattr(rdflib, "NORMALIZE_LITERALS", normalize)
    values = filters.values
    for operand in _computed_numbers():
        number = values.number_term(operand)
        literal = Literal(number.lex, datatype=number.dt)
        made = view_of(literal)
        written = values.written_number(number)
        assert (written.kind, written.lex, written.dt, written.lang) == (
            made.kind,
            made.lex,
            made.dt,
            made.lang,
        ), operand
        assert written.operand is not UNREAD, operand
        assert repr(written.operand) == repr(values.numeric_operand(made)), operand
        assert values.written_spelling(written) == canonical_spelling(literal), operand


#: Casts whose value rdflib's evaluator agrees on. The specification leaves
#: the lexical form of a cast to a number open, so the fast route writes the
#: one rdflib writes; a cast to xsd:string is the operand's lexical form, as
#: written; a cast to xsd:dateTime keeps the operand's lexical form.
CASTS = [
    ("float", '"5"'),
    ("float", '"0.1"'),
    ("float", '"-0"'),
    ("double", typed("1e2", "double")),
    ("double", typed("1.5", "decimal")),
    ("double", typed("123456789012345678", "integer")),
    ("decimal", '"+01.50"'),
    ("decimal", typed("5", "integer")),
    ("integer", '"+05"'),
    ("integer", typed("-0", "integer")),
    ("boolean", typed("1", "boolean")),
    ("boolean", '"0"'),
    ("string", typed("01", "integer")),
    ("string", typed("1e2", "double")),
    ("string", "<http://ex.org/x>"),
    ("string", '"x"^^<http://ex.org/dt>'),
    ("dateTime", '"2020-01-01T00:00:00"'),
]


@pytest.mark.parametrize(("target", "operand"), CASTS)
def test_a_cast_is_spelled_as_rdflib_spells_it(target, operand):
    values = filters.values
    cast = values.cast(XSD + target, parse_spelling(operand))
    [row] = Graph().query(
        f"PREFIX xsd: <{XSD}> SELECT ?r WHERE {{ BIND(xsd:{target}({operand}) AS ?r) }}"
    )
    expected = parse_spelling(row[0].n3())
    assert values.same_term(cast, expected) and cast.dt in (expected.dt, None), (cast, expected)


def test_a_cast_an_application_registered_is_left_to_rdflib():
    """rdflib's evaluator calls whatever function is registered under a
    cast's IRI: once an application registers its own, the fast route leaves
    the cast to it."""
    from rdflib.plugins.sparql import operators

    expr = filter_expr("xsd:float(?v) < 5")
    iri = URIRef(XSD + "float")
    rdflib_cast = operators._CUSTOM_FUNCTIONS[iri]
    operators.register_custom_function(iri, lambda expr, ctx: Literal(0.0), override=True, raw=True)
    try:
        assert filters.compiler.compile_fast(expr, (V,), {}) is None
    finally:
        operators._CUSTOM_FUNCTIONS[iri] = rdflib_cast
    assert filters.compiler.compile_fast(expr, (V,), {}) is not None


#: Casts of a variable's string, which a term's spelling answers without its
#: view (vortex-rdflib#94): BSBM BI Q5's and Q8's ``xsd:float(xsd:string(?price))``
#: among them.
SPELLED_CASTS = [
    f"xsd:{target}({string}(?v))"
    for target in ("integer", "decimal", "float", "double", "boolean", "dateTime")
    for string in ("xsd:string", "STR")
]

#: Spellings a cast of a string reads besides the corpus's: XML Schema's
#: whitespace around a value, the edges of the lexical spaces, values past
#: a float's range, an unknown datatype as BSBM writes prices, a tag, dates,
#: IRIs whose string is or is not a number, and a tab the spelling escapes.
CAST_SPELLINGS = [
    '" 12 "',
    '"1."',
    '".5"',
    '"-.5e-3"',
    '"1e"',
    '"+INF"',
    '"inf"',
    '"-0"',
    '"0001"',
    '"3.4028235e38"',
    '"1e400"',
    '"10.11"^^<http://www4.wiwiss.fu-berlin.de/bizer/bsbm/v01/vocabulary/USD>',
    '"1"@en',
    '"true"',
    '"2008-04-26T00:00:00Z"',
    '"2008-04-26"',
    "<1>",
    "<http://ex.org/1>",
    "<urn:x:2>",
    '"\\t5"',
]


def _seen(value):
    """A value as SPARQL sees it: a term view's kind, datatype, tag and
    lexical form, or the sentinel it is."""
    if isinstance(value, TermView):
        return (value.kind, value.dt, value.lang, value.lex)
    return value


@pytest.mark.parametrize("cast", SPELLED_CASTS)
def test_a_cast_of_a_string_is_read_from_the_spelling(cast):
    """A cast of a variable's string reads a literal's lexical form or an
    IRI's string from the term's spelling, without the term's view: at
    every spelling it is the value the compiled expression computes over the
    view. A spelling that escapes a character is left to the view."""
    expr = filter_expr(f"{cast} = 1").expr
    spelled = filters.compiler.spelled_value(expr, V)
    value = filters.compiler.compile_value(expr, (V,), {})
    assert spelled is not None and value is not None
    for spelling in [s for s in SPELLINGS if s is not None] + CAST_SPELLINGS:
        read = spelled(spelling)
        if "\\" in spelling:
            assert read is None, spelling
        else:
            expected = value((parse_spelling(spelling),))
            assert _seen(read) == _seen(expected), (cast, spelling, read, expected)


def _plain_string(spelling: str) -> str | None:
    """A term's string — a literal's lexical form, an IRI — where it is a
    plain numeral, digits with at most one point, and the spelling escapes
    no character; ``None`` otherwise."""
    if "\\" in spelling:
        return None
    try:
        view = parse_spelling(spelling)
    except ValueError:
        return None
    if view.kind == BLANK:
        return None
    digits = view.lex.replace(".", "", 1)
    return view.lex if digits.isascii() and digits.isdigit() else None


_BSBM_USD = "http://www4.wiwiss.fu-berlin.de/bizer/bsbm/v01/vocabulary/USD"


@pytest.mark.parametrize("target", ["float", "double", "integer", "decimal"])
def test_a_batch_reads_plain_numerals_as_the_cast_does(target):
    """A cast of a string to a float or a double reads, in one batch, the
    number of each spelling whose string is a plain numeral, as the cast of
    that spelling alone reads it, with no term view (vortex-rdflib#110): the
    float numerals' halfway points, edges, long numerals and prices, written
    as BSBM writes a price, as simple literals, tagged and as IRIs. It reads
    no other spelling, which the cast of the spelling alone reads; and for
    another target it reads none."""
    spelled = filters.compiler.spelled_value(
        filter_expr(f"xsd:{target}(xsd:string(?v)) = 1").expr, V
    )
    assert spelled is not None
    forms = (f'"{{}}"^^<{_BSBM_USD}>', '"{}"', '"{}"@en', "<{}>")
    plain = [form.format(text) for text in FLOAT_NUMERALS for form in forms]
    others = [s for s in SPELLINGS if s is not None] + CAST_SPELLINGS
    spellings = plain + others
    numbers = spelled.numbers(spellings)
    assert len(numbers) == len(spellings)
    if target in ("integer", "decimal"):
        assert numbers == [None] * len(spellings)
        return
    read = 0
    for spelling, number in zip(spellings, numbers, strict=True):
        if _plain_string(spelling) is None:
            assert number is None, spelling
        else:
            alone = spelled(spelling)
            assert isinstance(alone, TermView), spelling
            assert number == filters.values.numeric_operand(alone), spelling
            assert type(number[1]) is float, spelling
            read += 1
    assert read >= len(plain)


@pytest.mark.parametrize(
    "sparql_expr",
    [
        "xsd:float(?v)",  # the term's value, not its string
        "xsd:string(?v)",
        "STR(?v)",
        "xsd:string(xsd:string(?v))",
        "xsd:float(xsd:string(?v)) + 1",
        "xsd:float(LCASE(?v))",
        "xsd:float(STR(LCASE(?v)))",
        "xsd:float(xsd:string(?w))",  # another variable's string
    ],
)
def test_only_a_cast_of_the_variables_string_is_read_from_the_spelling(sparql_expr):
    assert filters.compiler.spelled_value(filter_expr(f"{sparql_expr} = 1").expr, V) is None


@pytest.mark.parametrize("registered", ["float", "string"])
def test_a_cast_an_application_registered_is_not_read_from_the_spelling(registered):
    """Where an application registers its own function under the cast's IRI,
    or under xsd:string's, rdflib's evaluator calls it: the spelling answers
    neither."""
    from rdflib.plugins.sparql import operators

    expr = filter_expr("xsd:float(xsd:string(?v)) < 5").expr
    iri = URIRef(XSD + registered)
    rdflib_cast = operators._CUSTOM_FUNCTIONS[iri]
    operators.register_custom_function(iri, lambda expr, ctx: Literal(0.0), override=True, raw=True)
    try:
        assert filters.compiler.spelled_value(expr, V) is None
    finally:
        operators._CUSTOM_FUNCTIONS[iri] = rdflib_cast
    assert filters.compiler.spelled_value(expr, V) is not None


@pytest.mark.parametrize("sparql_expr", ["?v * 2 > 3", "?v / 2 > 1"])
@pytest.mark.parametrize(
    ("spelling", "expected"),
    [
        (typed("2.5", "decimal"), True),
        (typed("1e2", "double"), True),
        (typed("2.5", "float"), True),
        (typed("NaN", "double"), False),  # NaN is greater than nothing
        (typed("abc", "integer"), False),  # ill-typed: no number, an error
        (typed("300", "byte"), False),  # out of range: ill-typed
        (typed("2020-01-01", "date"), False),
        ('"5"', False),
        ("<http://ex.org/x>", False),
        (None, False),
    ],
)
def test_multiplicative_follows_the_numeric_tower(sparql_expr, spelling, expected):
    """``*`` and ``/`` answer every operand themselves (§17.3), as ``+`` and
    ``-`` do: numbers in the wider of their types, anything else an error.
    None goes to rdflib."""
    predicate = filters.compiler.compile_fast(filter_expr(sparql_expr), (V,), {})
    assert predicate is not None
    assert fast_answer(predicate, spelling) is expected


#: Products and quotients whose value and type Oxigraph gives as XPath's
#: op:numeric-multiply and op:numeric-divide do: both operands promoted to
#: the wider type, a quotient of integers a decimal, IEEE arithmetic for
#: floats and doubles (a division by zero an infinity or NaN), and an error
#: for a decimal or an integer divided by zero and for anything but numbers.
PRODUCTS = [
    "2 * 3",
    "2 * 1.5",
    "1.5 * 1.5",
    "7 / 2",
    "6 / 3",
    "2 * 3 * 4 / 5",
    "xsd:float(1.1) * xsd:float(1.1)",
    "1.1e0 * 1.1e0",
    "xsd:float(16777217) * 1",
    "xsd:float(7) / 3",
    "xsd:float(1) / xsd:float(3)",
    "1 / xsd:float(3)",
    "xsd:float(7) / 0",
    "xsd:float(-7) / 0",
    "xsd:float(0) / 0",
    "1e0 / 0",
    "1 / -0.0e0",
    '2 * xsd:float("NaN")',
    'xsd:float("INF") * 0',
    "-0.0e0 * 1",
    "7 / 0",
    "7.0 / 0.0",
    '"a" * 2',
    "2 * <http://ex.org/x>",
]


def _number(view) -> tuple:
    """A numeric term view as ``(rank, value)``, comparable whatever the
    value: NaN as itself, a zero with its sign."""
    rank, number = filters.values.numeric_operand(view)
    if isinstance(number, float):
        return rank, "NaN" if math.isnan(number) else (number, math.copysign(1, number))
    return rank, number


@pytest.mark.parametrize("sparql_expr", PRODUCTS)
def test_a_product_or_a_quotient_is_sparqls(sparql_expr):
    value = filters.compiler.compile_value(filter_expr(sparql_expr), (), {})
    assert value is not None
    expected = bound_value(sparql_expr)
    if expected is None:
        assert value(()) is filters.values.ERROR
    else:
        assert _number(value(())) == _number(parse_spelling(expected))


def test_an_integer_product_is_exact():
    """xsd:integer is unbounded (Oxigraph holds 64 bits and errs past them)."""
    values = filters.values
    assert values.multiply((0, 10**20), (0, 10**20)) == (0, 10**40)


#: Quotients of decimals and integers, whose precision XPath leaves to the
#: implementation: the fast route divides as rdflib and the hook's AVG do,
#: to 28 digits, and writes rdflib's lexical form.
QUOTIENTS = [
    ('"1"^^xsd:integer', '"3"^^xsd:integer'),
    ('"1.0"^^xsd:decimal', '"3.0"^^xsd:decimal'),
    ('"2"^^xsd:integer', '"3.0"^^xsd:decimal'),
    ('"10"^^xsd:integer', '"4"^^xsd:integer'),
    ('"6"^^xsd:integer', '"3"^^xsd:integer'),
    ('"-7"^^xsd:integer', '"2"^^xsd:integer'),
]


@pytest.mark.parametrize(("left", "right"), QUOTIENTS)
def test_a_decimal_quotient_is_spelled_as_rdflib_spells_it(left, right):
    values = filters.values
    left, right = (spelling.replace("xsd:", f"<{XSD}") + ">" for spelling in (left, right))
    quotient = values.divide(
        values.numeric_operand(parse_spelling(left)),
        values.numeric_operand(parse_spelling(right)),
    )
    [row] = Graph().query(f"SELECT ?r WHERE {{ BIND({left} / {right} AS ?r) }}")
    assert values.number_term(quotient) == parse_spelling(row[0].n3())


#: One expression per leaf the fast route compiles, each a test of ``?v``.
LEAVES = [
    "isIRI(?v)",
    "isBlank(?v)",
    "isLiteral(?v)",
    "isNumeric(?v)",
    "datatype(?v) = xsd:string",
    'lang(?v) = ""',
    'str(?v) = ""',
    "sameTerm(?v, <http://ex.org/x>)",
    "?v = 5",
    "?v < 5",
    "?v IN (5, 6)",
    "?v NOT IN (5, 6)",
    "?v + 1 = 2",
    'contains(?v, "a")',
    'strstarts(?v, "a")',
    'regex(?v, "a")',
    'langMatches(?v, "*")',
    "xsd:float(?v) = 1",
    'xsd:string(?v) = ""',
]


@pytest.mark.parametrize("sparql_expr", LEAVES)
def test_every_leaf_answers_the_operand_protocol_alike(sparql_expr):
    """An unbound operand or an error makes a leaf an error — negated, still
    an error, so no row passes — and an operand the fast route cannot
    evaluate leaves the leaf to rdflib's evaluator."""
    predicate = filters.compiler.compile_fast(filter_expr(f"!({sparql_expr})"), (V,), {})
    assert predicate is not None
    unknown = filters.values.UNKNOWN
    assert predicate((None,)) is False
    assert predicate((filters.values.ERROR,)) is False
    assert predicate((unknown,)) is unknown


@pytest.mark.parametrize(
    "sparql_expr",
    [
        "sameTerm(?v, ?w)",
        "?v = ?w",
        "?v < ?w",
        "contains(?v, ?w)",
        "strends(?v, ?w)",
        "langMatches(?v, ?w)",
    ],
)
def test_an_error_operand_decides_before_an_unknown_one(sparql_expr):
    """A function of an error is an error (§17.3), whatever its other
    operand is: an error beside an operand the fast route cannot evaluate
    is decided here, in either order."""
    predicate = filters.compiler.compile_fast(filter_expr(sparql_expr), (V, W), {})
    assert predicate is not None
    error, unknown = filters.values.ERROR, filters.values.UNKNOWN
    for env in ((error, unknown), (unknown, error), (None, unknown), (unknown, None)):
        assert predicate(env) is False, env


@pytest.mark.parametrize(
    "sparql_expr",
    [
        '?v < "300"^^xsd:byte',
        '?v > "-1"^^xsd:nonNegativeInteger',
        '"256"^^xsd:unsignedByte >= ?v',
    ],
)
def test_an_out_of_range_typed_constant_orders_nothing(sparql_expr):
    """A typed constant is read as written, so one outside its type's range is
    ill-typed: it has no value, and every ordering with it is an error (rdflib's
    parser leaves it unflagged and compares the number)."""
    predicate = filters.compiler.compile_fast(filter_expr(sparql_expr), (V,), {})
    assert predicate is not None
    for spelling in SPELLINGS:
        assert fast_answer(predicate, spelling) is False, spelling


def test_an_out_of_range_typed_constant_equals_only_itself():
    predicate = filters.compiler.compile_fast(filter_expr('?v = "300"^^xsd:byte'), (V,), {})
    assert predicate is not None
    for spelling in SPELLINGS:
        assert fast_answer(predicate, spelling) is (spelling == typed("300", "byte")), spelling


def test_ctx_bound_constants_are_substituted():
    expr = filter_expr("?v = ?w")
    five = Literal("5", datatype=URIRef(f"{XSD}integer"))
    predicate = filters.compiler.compile_fast(expr, (V,), {Variable("w"): five})
    assert predicate is not None
    assert fast_answer(predicate, typed("05", "integer")) is True
    assert fast_answer(predicate, typed("6", "integer")) is False
    unbound = filters.compiler.compile_fast(expr, (V,), {})
    assert unbound is not None
    assert fast_answer(unbound, typed("5", "integer")) is False  # unbound ?w is an error


def test_fast_reject_predicate_keeps_a_row_the_filter_keeps_over_an_unbound_variable(tmp_path):
    """The mid-join pre-filter may drop only rows the FILTER drops. With `?w`
    unbound, `!bound(?w) || ?v < ?w` holds, so the row is kept — the
    missing code is not looked up as a term."""
    from vortex_rdf import serialize_rdf

    from vortex_rdflib import VortexRdflibStore

    five = typed("5", "integer")
    nt = tmp_path / "five.nt"
    nt.write_text(f"<http://ex.org/s> <http://ex.org/p> {five} .\n", encoding="utf-8")
    out = tmp_path / "five.vortex"
    serialize_rdf(str(nt), str(out), layout="dictionary")
    store = VortexRdflibStore(str(out))
    dictionary = file_codes(store).term_dict
    assert dictionary is not None  # the code path is active
    expr = filter_expr("!bound(?w) || ?v < ?w")
    conjunct = filters.Conjunct(expr, (V, W), filters.compiler.compile_fast(expr, (V, W), {}))
    keep = filters.tuple_fast_reject_predicate(store, conjunct, [0, 1])
    assert keep((dictionary.encode(five), None)) is True


def test_parse_spelling_round_trips_escapes():
    assert parse_spelling('"a\\"b\\n\\u0041"') == TermView(LITERAL, 'a"b\nA')
    assert parse_spelling('"x"@en-us') == TermView(LITERAL, "x", lang="en-us")
    assert parse_spelling(typed("5", "integer")) == TermView(LITERAL, "5", dt=XSD + "integer")
    assert parse_spelling('"a\\"^^<b"^^<http://ex.org/dt>') == TermView(
        LITERAL, 'a"^^<b', dt="http://ex.org/dt"
    )
    assert parse_spelling("<http://ex.org/x>") == TermView(IRI, "http://ex.org/x")
    assert parse_spelling("_:b0") == TermView(BLANK, "b0")


def test_canonical_spelling_round_trips_every_dictionary_term(tmp_path):
    """For every code of a store with escapes, tags and non-ASCII terms:
    encode(canonical_spelling(decoded term)) is the code again."""
    from vortex_rdf import serialize_rdf

    from vortex_rdflib import VortexRdflibStore
    from vortex_rdflib.terms import canonical_spelling

    nt = tmp_path / "spellings.nt"
    nt.write_text(
        '<http://ex.org/a> <http://ex.org/p> "tab\\there" .\n'
        '<http://ex.org/a> <http://ex.org/p> "line\\nbreak\\r" .\n'
        '<http://ex.org/a> <http://ex.org/p> "quote\\"q\\\\bs" .\n'
        '<http://ex.org/a> <http://ex.org/p> "\\u0001\\u001Fcontrols\\u007F" .\n'
        '<http://ex.org/a> <http://ex.org/p> "\u00fcn\u00efc\u00f6d\u00e9 \U0001f600" .\n'
        '<http://ex.org/a> <http://ex.org/p> "x"@EN-us .\n'
        '<http://ex.org/a> <http://ex.org/p> "x"^^<http://www.w3.org/2001/XMLSchema#string> .\n'
        '<http://ex.org/a> <http://ex.org/p> "042"^^<http://www.w3.org/2001/XMLSchema#integer> .\n'
        '<http://ex.org/a> <http://ex.org/p> "1.50"^^<http://www.w3.org/2001/XMLSchema#decimal> .\n'
        '<http://ex.org/a> <http://ex.org/p> "true"^^<http://www.w3.org/2001/XMLSchema#boolean> .\n'
        '<http://ex.org/a> <http://ex.org/p> "x"^^<http://ex.org/dt> .\n'
        "<http://ex.org/\u00fc> <http://ex.org/p> _:b0 .\n"
        '_:b0 <http://ex.org/p> "" .\n',
        encoding="utf-8",
    )
    out = tmp_path / "spellings.vortex"
    serialize_rdf(str(nt), str(out), layout="dictionary")
    store = VortexRdflibStore(str(out))
    term_dict = file_codes(store).term_dict
    assert term_dict is not None
    for code in range(len(term_dict)):
        spelling = term_dict.decode(code)
        assert spelling is not None
        if spelling == "":
            continue  # the default graph name is no RDF term
        term = store._from_n3_safe(spelling)
        if str(term) != parse_spelling(spelling).lex:
            continue  # rdflib normalized the lexical form ("042" -> "42"): no round trip
        assert canonical_spelling(term) == spelling, (code, spelling, term)
        assert term_dict.encode(canonical_spelling(term)) == code


def test_kind_ranges_partition_the_dictionary(tmp_path):
    from vortex_rdf import serialize_rdf

    from vortex_rdflib import VortexRdflibStore

    nt = tmp_path / "kinds.nt"
    nt.write_text(
        '<http://ex.org/a> <http://ex.org/p> "lit" .\n'
        "<http://ex.org/a> <http://ex.org/p> <http://ex.org/b> .\n"
        "_:x <http://ex.org/p> _:y .\n"
        '<http://ex.org/a> <http://ex.org/q> "z"@en .\n',
        encoding="utf-8",
    )
    out = tmp_path / "kinds.vortex"
    serialize_rdf(str(nt), str(out), layout="dictionary")
    store = VortexRdflibStore(str(out))
    term_dict = file_codes(store).term_dict
    assert term_dict is not None
    ranges = KindRanges.from_dictionary(term_dict)
    codes = store._opened().codes
    assert codes is not None
    assert [codes.kind_ranges.range(k) for k in (LITERAL, IRI, BLANK)] == [
        ranges.range(k) for k in (LITERAL, IRI, BLANK)
    ]
    for code in range(len(term_dict)):
        spelling = term_dict.decode(code)
        assert spelling is not None
        expected = {'"': LITERAL, "<": IRI, "_": BLANK}.get(spelling[:1], "")
        assert ranges.kind_of(code) == expected, (code, spelling)


#: An XML Schema type SPARQL 1.1 names no operator for: what its values equal
#: and how they order is left to the implementation (§17.4.1.7), and rdflib's
#: evaluator decides it, as it always has. What SPARQL 1.1 does fix holds:
#: no ordering against another type, no effective boolean value.
YEAR = typed("2020", "gYear")


@pytest.mark.parametrize(
    ("sparql_expr", "expected"),
    [
        ("?v != 5", filters.values.UNKNOWN),
        ('?v = "2020"', filters.values.UNKNOWN),
        ('?v = "2021"^^xsd:gYear', filters.values.UNKNOWN),
        ('?v < "2021"^^xsd:gYear', filters.values.UNKNOWN),
        ("?v IN (1, 2)", filters.values.UNKNOWN),
        ('?v = "2020"^^xsd:gYear', True),  # the same term
        ('?v = "x"@en', False),  # a language-tagged string equals no other literal
        ("?v = <http://ex.org/x>", False),
        ('?v = "x"^^<http://ex.org/dt>', False),  # an error: an unknown datatype
        ("?v < 5", False),  # no ordering across types: an error
        ('?v < "12:00:00"^^xsd:time', False),
        ("?v", False),  # no effective boolean value: an error
        ("datatype(?v) = xsd:gYear", True),
    ],
)
def test_a_type_sparql_leaves_open_is_compared_by_rdflib(sparql_expr, expected):
    predicate = filters.compiler.compile_fast(filter_expr(sparql_expr), (V,), {})
    assert predicate is not None
    assert fast_answer(predicate, YEAR) is expected


def test_a_filter_over_rdflib_rows_keeps_nothing_per_row(vortex_files):
    """The FILTER above a block rdflib solved tests each solution from its
    own terms: it registers none of them with the query and memoizes no
    answer, so the query's memory does not grow with the rows it filters."""
    from rdflib.plugins.sparql.algebra import translateQuery
    from rdflib.plugins.sparql.parser import parseQuery
    from rdflib.plugins.sparql.sparql import FrozenBindings, QueryContext

    from vortex_rdflib import VortexRdflibStore, filters, query_scope

    store = VortexRdflibStore(str(vortex_files["dictionary"]))
    node = translateQuery(parseQuery("SELECT * WHERE { ?s ?p ?v FILTER(?v > 10) }")).algebra.p.p
    ctx = QueryContext(graph=Graph(store=store), initBindings={})
    v = Variable("v")
    token = query_scope.enter(query_scope.QueryScope())
    try:
        keep = filters.solution_filter(store, node, ctx)
        kept = [n for n in range(100) if keep(FrozenBindings(ctx, {v: Literal(n)}))]
        terms = store._terms()
        assert kept == list(range(11, 100))
        assert terms.foreign == {} and terms.foreign_codes == {}
    finally:
        query_scope.leave(token)
