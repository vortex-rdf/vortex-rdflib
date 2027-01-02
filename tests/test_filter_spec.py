"""The answers SPARQL 1.1 §17 gives the FILTERs the pushdown evaluates itself
(docs/pushdown.md, "SPARQL semantics"): where rdflib's evaluator differs from
the specification, the pushdown follows the specification.

Two tables: ``SPEC_CASES``, written here, and the FILTER tests of the W3C
SPARQL test suite (``data/w3c_filter_cases.json``; see ``data/W3C-NOTICE.md``).
Every answer is checked with the pushdown on; terms are compared as vortex-rdf
keeps them (language tags in lower case, ``xsd:string`` as a simple literal,
blank nodes as ``_:b``).
"""

import json
import pathlib
from collections import Counter
from dataclasses import dataclass

import pytest
from rdflib import BNode, Dataset, Graph, Literal, URIRef
from rdflib.plugins.sparql import prepareQuery
from tests.support import run, store_file
from vortex_rdf import serialize_rdf

from vortex_rdflib import VortexRdflibStore
from vortex_rdflib.filters import exprs
from vortex_rdflib.pushdown import register_sparql_pushdown
from vortex_rdflib.settings import SETTINGS

EX = "http://ex.org/"
XSD = "http://www.w3.org/2001/XMLSchema#"
PREFIXES = f"PREFIX ex: <{EX}> PREFIX xsd: <{XSD}> "
XSD_STRING = URIRef(XSD + "string")


@dataclass(frozen=True)
class SpecCase:
    """``query`` over ``data`` (N-Triples or N-Quads) answers ``expected``: its
    rows, each a tuple of term spellings in projection order, in any order."""

    name: str
    data: str
    query: str
    expected: list[tuple]


def _integers(*values) -> str:
    return "".join(f'<{EX}s{v}> <{EX}p> "{v}"^^<{XSD}integer> .\n' for v in values)


#: s0..s9 with ex:p their number, and ex:flag false/true/false/true on s0/s3/s6/s9.
NUMBERS = _integers(*range(10)) + "".join(
    f'<{EX}s{i}> <{EX}flag> "{flag}"^^<{XSD}boolean> .\n'
    for i, flag in ((0, "false"), (3, "true"), (6, "false"), (9, "true"))
)

#: s0 = 0, s7 = 7 and b = "300"^^xsd:byte, ill-typed (a byte is at most 127).
ILL_TYPED = _integers(0, 7) + f'<{EX}b> <{EX}p> "300"^^<{XSD}byte> .\n'

#: One subject per effective-boolean-value case (SPARQL 1.1 §17.2.2).
EBV = "".join(
    f"<{EX}{name}> <{EX}q> {term} .\n"
    for name, term in (
        ("nan", f'"NaN"^^<{XSD}double>'),
        ("zero", f'"0"^^<{XSD}integer>'),
        ("ill-int", f'"xyz"^^<{XSD}integer>'),
        ("upper-true", f'"TRUE"^^<{XSD}boolean>'),
        ("one-bool", f'"1"^^<{XSD}boolean>'),
        ("unknown", f'"a"^^<{EX}t>'),
        ("date", f'"2008-01-01"^^<{XSD}date>'),
        ("lang", '"abc"@en'),
        ("empty", '""'),
        ("iri", f"<{EX}i>"),
    )
)


def _terms(**terms) -> str:
    """One ``ex:p`` statement per subject name and object spelling."""
    return "".join(f"<{EX}{name}> <{EX}p> {term} .\n" for name, term in terms.items())


#: One subject per numeric type, and one per operand arithmetic refuses.
ARITH = _terms(
    i5=f'"5"^^<{XSD}integer>',
    d5=f'"5"^^<{XSD}decimal>',
    f5=f'"5"^^<{XSD}float>',
    e5=f'"5"^^<{XSD}double>',
    b7=f'"7"^^<{XSD}byte>',
    nan=f'"NaN"^^<{XSD}double>',
    space=f'" 7"^^<{XSD}integer>',
    big=f'"300"^^<{XSD}byte>',
    str='"5"',
    date=f'"2020-01-01"^^<{XSD}date>',
    iri=f"<{EX}x>",
)

#: xsd:float values whose single precision shows: 0.1 is not the double 0.1,
#: 16777217 rounds to 16777216, and 3.4028235E38 rounds to the largest float.
FLOATS = _terms(
    f01=f'"0.1"^^<{XSD}float>',
    e01=f'"0.1"^^<{XSD}double>',
    f2p24=f'"16777217"^^<{XSD}float>',
    max=f'"3.4028235E38"^^<{XSD}float>',
    # Just above the midpoint 1 + 2**-24 of the floats 1 and 1 + 2**-23: its
    # nearest double is that midpoint, which rounds to even (1); the float
    # nearest the number itself is 1 + 2**-23.
    above=f'"1.000000059604644775390625000001"^^<{XSD}float>',
)


#: One subject per operand a cast reads differently from rdflib (§17.5): a
#: string with spaces around it, Python's spellings of a number and a
#: boolean, a boolean, a fraction, two doubles, an ill-typed and a
#: language-tagged literal, a date and two date-like strings, and a price of
#: an unknown datatype.
CASTS = _terms(
    spaced='" 7 "',
    under='"1_0"',
    inf='"inf"',
    upper='"TRUE"',
    big='"16777217"',
    true=f'"true"^^<{XSD}boolean>',
    d19=f'"1.9"^^<{XSD}decimal>',
    e2=f'"1e2"^^<{XSD}double>',
    tenth=f'"0.1"^^<{XSD}double>',
    ill=f'" 7"^^<{XSD}integer>',
    en='"5"@en',
    date=f'"2020-01-01"^^<{XSD}date>',
    day='"2020-01-01"',
    midnight='"2020-01-01T24:00:00"',
    usd=f'"1234.56"^^<{EX}USD>',
)


def _subjects(*names) -> list[tuple]:
    return [(f"<{EX}{name}>",) for name in names]


def _s(*numbers) -> list[tuple]:
    return _subjects(*(f"s{n}" for n in numbers))


SPEC_CASES: list[SpecCase] = [
    # §17.2: T || E = T, F && E = F, E && F = F; ! of an error is an error.
    SpecCase(
        "or-unbound",
        NUMBERS,
        "SELECT ?s WHERE { ?s ex:p ?o FILTER(?o > 5 || ?nope) }",
        _s(6, 7, 8, 9),
    ),
    SpecCase(
        "optional-or-bound",
        NUMBERS,
        "SELECT ?s WHERE { ?s ex:p ?o OPTIONAL { ?s ex:flag ?f } FILTER(!bound(?f) || ?f) }",
        _s(1, 2, 3, 4, 5, 7, 8, 9),
    ),
    SpecCase(
        "not-and-unbound",
        NUMBERS,
        "SELECT ?s WHERE { ?s ex:p ?o FILTER(!(?o > 5 && ?nope)) }",
        _s(0, 1, 2, 3, 4, 5),
    ),
    SpecCase(
        "and-error-first",
        NUMBERS,
        "SELECT ?s WHERE { ?s ex:p ?o FILTER(!(?nope && ?o > 5)) }",
        _s(0, 1, 2, 3, 4, 5),
    ),
    # A comparison's value is an xsd:boolean term (§17.3).
    SpecCase(
        "sameTerm-bool",
        NUMBERS,
        "SELECT ?s WHERE { ?s ex:p ?o FILTER(sameTerm(?o < 5, true)) }",
        _s(0, 1, 2, 3, 4),
    ),
    SpecCase(
        "in-bool",
        NUMBERS,
        "SELECT ?s WHERE { ?s ex:p ?o FILTER((?o < 5) IN (true)) }",
        _s(0, 1, 2, 3, 4),
    ),
    SpecCase(
        "eq-bool",
        NUMBERS,
        "SELECT ?s WHERE { ?s ex:p ?o FILTER((?o < 5) = true) }",
        _s(0, 1, 2, 3, 4),
    ),
    SpecCase(
        "builtins-of-bool",
        NUMBERS,
        "SELECT ?s WHERE { ?s ex:p ?o FILTER(datatype(?o < 5) = xsd:boolean "
        '&& str(?o < 5) = "true" && isLiteral(?o < 5) && lang(?o < 5) = "" '
        "&& !isNumeric(?o < 5) && !isIRI(?o < 5)) }",
        _s(0, 1, 2, 3, 4),
    ),
    # IN is `=` over the list (§17.4.1.9): value equality, and an error when
    # nothing matches and some comparison errs; NOT IN is its negation.
    SpecCase(
        "in-numeric-value",
        NUMBERS,
        "SELECT ?s WHERE { ?s ex:p ?o FILTER(?o IN (1.0)) }",
        _s(1),
    ),
    SpecCase(
        "not-in-unknown-type",
        _integers(0, 1) + f'<{EX}u> <{EX}p> "a"^^<{EX}t> .\n',
        "SELECT ?s WHERE { ?s ex:p ?o FILTER(?o NOT IN (1)) }",
        _s(0),
    ),
    # An empty list makes no comparison, so NOT IN () is true for every term,
    # one with no effective boolean value too (Oxigraph errs on those:
    # tests/oracle.py).
    SpecCase(
        "not-in-empty-list",
        _terms(
            iri=f"<{EX}x>",
            blank="_:b",
            tagged='"a"@en',
            ill=f'"x"^^<{XSD}integer>',
            num=f'"1"^^<{XSD}integer>',
        ),
        "SELECT ?s WHERE { ?s ex:p ?o FILTER(?o NOT IN ()) }",
        _subjects("iri", "blank", "tagged", "ill", "num"),
    ),
    # Ill-typed literals have no value: comparing one is a type error (§17.3).
    SpecCase(
        "values-illtyped",
        NUMBERS,
        'SELECT ?n WHERE { VALUES ?n { "300"^^xsd:byte UNDEF } FILTER(?n > 5) }',
        [],
    ),
    SpecCase(
        "values-illtyped-join",
        NUMBERS,
        'SELECT ?n ?s WHERE { VALUES ?n { "300"^^xsd:byte } ?s ex:p ?o FILTER(?n > ?o) }',
        [],
    ),
    SpecCase(
        "values-illtyped-not",
        NUMBERS,
        'SELECT ?n WHERE { VALUES ?n { "300"^^xsd:byte } FILTER(!(?n > 5)) }',
        [],
    ),
    SpecCase(
        "illtyped-data-not-gt",
        ILL_TYPED,
        "SELECT ?s WHERE { ?s ex:p ?o FILTER(!(?o > 5)) }",
        _s(0),
    ),
    SpecCase(
        "illtyped-data-eq",
        ILL_TYPED,
        "SELECT ?s WHERE { ?s ex:p ?o FILTER(?o = 300) }",
        [],
    ),
    SpecCase(
        "illtyped-data-ne",
        ILL_TYPED,
        "SELECT ?s WHERE { ?s ex:p ?o FILTER(?o != 300) }",
        _s(0, 7),
    ),
    SpecCase(
        "illtyped-data-in",
        ILL_TYPED,
        "SELECT ?s WHERE { ?s ex:p ?o FILTER(?o IN (300)) }",
        [],
    ),
    SpecCase(
        "illtyped-data-sameterm",
        ILL_TYPED,
        'SELECT ?s WHERE { ?s ex:p ?o FILTER(sameTerm(?o, "300"^^xsd:byte)) }',
        _subjects("b"),
    ),
    SpecCase(
        "isnumeric-illtyped",
        ILL_TYPED + f'<{EX}x> <{EX}p> "xyz"^^<{XSD}integer> .\n',
        "SELECT ?s WHERE { ?s ex:p ?o FILTER(isNumeric(?o)) }",
        _s(0, 7),
    ),
    # Effective boolean value (§17.2.2): ill-typed and NaN numerics and
    # ill-typed booleans are false; unknown datatypes, dates and IRIs err.
    SpecCase(
        "ebv",
        EBV,
        "SELECT ?s WHERE { ?s ex:q ?v FILTER(?v) }",
        _subjects("lang", "one-bool"),
    ),
    SpecCase(
        "ebv-not",
        EBV,
        "SELECT ?s WHERE { ?s ex:q ?v FILTER(!?v) }",
        _subjects("nan", "zero", "ill-int", "upper-true", "empty"),
    ),
    # Terms are compared as written: "01"^^xsd:integer is not the term
    # "1"^^xsd:integer, and its STR() is "01" (§17.4.1.8, §17.4.2.5).
    SpecCase(
        "sameterm-noncanonical",
        _integers(1) + f'<{EX}s01> <{EX}p> "01"^^<{XSD}integer> .\n',
        "SELECT ?s WHERE { ?s ex:p ?o FILTER(sameTerm(?o, 1)) }",
        _s(1),
    ),
    SpecCase(
        "str-noncanonical",
        _integers(1) + f'<{EX}s01> <{EX}p> "01"^^<{XSD}integer> .\n',
        'SELECT ?s WHERE { ?s ex:p ?o FILTER(STR(?o) = "01") }',
        _s("01"),
    ),
    # Ordering is defined for numerics, strings, booleans and dateTimes, each
    # against its own kind; anything else is a type error (§17.3).
    SpecCase(
        "string-gt-number",
        _integers(7) + f'<{EX}str> <{EX}p> "6" .\n<{EX}lang> <{EX}p> "6"@en .\n',
        "SELECT ?s WHERE { ?s ex:p ?o FILTER(?o > 5) }",
        _s(7),
    ),
    SpecCase(
        "number-lt-string",
        NUMBERS,
        'SELECT ?s WHERE { ?s ex:p ?o FILTER(?o < "abc") }',
        [],
    ),
    SpecCase(
        "lang-lt",
        f'<{EX}a> <{EX}p> "a"@en .\n',
        'SELECT ?s WHERE { ?s ex:p ?o FILTER(?o < "z"@en) }',
        [],
    ),
    SpecCase(
        "constant-comparison",
        NUMBERS,
        'SELECT ?s WHERE { ?s ex:p ?o FILTER("5" > 3) }',
        [],
    ),
    # A typed constant is read as written, so an ill-typed one has no value
    # either (rdflib's parser leaves it unflagged and compares the number).
    SpecCase(
        "illtyped-constant",
        NUMBERS,
        'SELECT ?s WHERE { ?s ex:p ?o FILTER(?o < "300"^^xsd:byte) }',
        [],
    ),
    # xsd:integer is unbounded; a type derived from it is its own datatype, so
    # "5"^^xsd:int is not the term 5 (XML Schema §3.3.13; §17.4.1.8).
    SpecCase(
        "integer-unbounded",
        _terms(big=f'"99999999999999999999"^^<{XSD}integer>'),
        "SELECT ?s WHERE { ?s ex:p ?o FILTER(?o > 9223372036854775807) }",
        _subjects("big"),
    ),
    SpecCase(
        "derived-datatype",
        _terms(int=f'"5"^^<{XSD}int>', integer=f'"5"^^<{XSD}integer>'),
        "SELECT ?s WHERE { ?s ex:p ?o FILTER(datatype(?o) = xsd:int) }",
        _subjects("int"),
    ),
    SpecCase(
        "derived-sameterm",
        _terms(int=f'"5"^^<{XSD}int>', integer=f'"5"^^<{XSD}integer>'),
        "SELECT ?s WHERE { ?s ex:p ?o FILTER(sameTerm(?o, 5)) }",
        _subjects("integer"),
    ),
    # NaN compares false, not in error, so `!` turns it true (XPath
    # op:numeric-less-than).
    SpecCase(
        "nan-not-lt",
        EBV,
        "SELECT ?s WHERE { ?s ex:q ?v FILTER(!(?v < 5)) }",
        _subjects("nan"),
    ),
    # An invalid pattern is an error (§17.4.3.14, XPath FORX0002): `!` of it
    # is an error too, so neither keeps a row.
    SpecCase(
        "regex-invalid",
        f'<{EX}a> <{EX}p> "abc" .\n',
        'SELECT ?s WHERE { ?s ex:p ?o FILTER(regex(?o, "(") || !regex(?o, "a{2,1}")) }',
        [],
    ),
    # A REGEX's pattern and flags are simple literals (§17.4.3.14): a
    # language-tagged one is an error on every route — rdflib reads it as
    # its string.
    SpecCase(
        "regex-tagged-pattern",
        f'<{EX}a> <{EX}p> "abc" .\n',
        'SELECT ?s WHERE { ?s ex:p ?o FILTER(regex(?o, "a"@en)) }',
        [],
    ),
    SpecCase(
        "regex-tagged-flags",
        f'<{EX}a> <{EX}p> "abc" .\n',
        'SELECT ?s WHERE { ?s ex:p ?o FILTER(regex(?o, "A", "i"@en)) }',
        [],
    ),
    # `+` and `-` take numbers (§17.3): XPath promotes both operands to the
    # wider of integer < decimal < float < double (F&O §B.1), and anything
    # else — an ill-typed number, a string, a date, an IRI — is a type error.
    SpecCase(
        "arith-promotion",
        ARITH,
        "SELECT ?s WHERE { ?s ex:p ?o FILTER(?o + 1 IN (6, 8)) }",
        _subjects("i5", "d5", "f5", "e5", "b7"),
    ),
    SpecCase(
        "arith-type",
        ARITH,
        "SELECT ?s WHERE { ?s ex:p ?o FILTER(datatype(?o + 1.0) = xsd:decimal) }",
        _subjects("i5", "d5", "b7"),
    ),
    SpecCase(
        "arith-operands",
        ARITH,
        "SELECT ?s WHERE { ?s ex:p ?o FILTER(?o + 1 > 3) }",
        _subjects("i5", "d5", "f5", "e5", "b7"),
    ),
    SpecCase(
        "arith-ebv",
        ARITH,
        "SELECT ?s WHERE { ?s ex:p ?o FILTER(?o - 5) }",
        _subjects("b7"),
    ),
    # `*` and `/` promote as `+` and `-` do; a quotient of two integers is a
    # decimal (F&O op:numeric-divide). A decimal or an integer divided by
    # zero is an error; a float or a double divided by zero is an infinity
    # (IEEE 754).
    SpecCase(
        "mult-promotion",
        ARITH,
        "SELECT ?s WHERE { ?s ex:p ?o FILTER(?o * 2 IN (10, 14)) }",
        _subjects("i5", "d5", "f5", "e5", "b7"),
    ),
    SpecCase(
        "div-type",
        ARITH,
        "SELECT ?s WHERE { ?s ex:p ?o FILTER(datatype(?o / 1) = xsd:decimal) }",
        _subjects("i5", "d5", "b7"),
    ),
    SpecCase(
        "div-by-zero",
        ARITH,
        "SELECT ?s WHERE { ?s ex:p ?o FILTER(?o / 0 > 0) }",
        _subjects("f5", "e5"),
    ),
    # A float quotient is the float nearest the quotient (a decimal one, 5/3
    # to 28 digits, equals that float too, once promoted to one).
    SpecCase(
        "div-float",
        ARITH,
        "SELECT ?s WHERE { ?s ex:p ?o "
        'FILTER(?o / 3 = "1.6666666"^^xsd:float && datatype(?o / 3) = xsd:float) }',
        _subjects("f5"),
    ),
    # A decimal or an integer meets an xsd:float as the nearest float, and an
    # xsd:float meets an xsd:double as the double it is (F&O §B.1).
    SpecCase(
        "float-decimal-eq",
        FLOATS,
        "SELECT ?s WHERE { ?s ex:p ?o FILTER(?o = 0.1) }",
        _subjects("f01", "e01"),
    ),
    SpecCase(
        "float-double-eq",
        FLOATS,
        'SELECT ?s WHERE { ?s ex:p ?o FILTER(?o = "0.1"^^xsd:double) }',
        _subjects("e01"),
    ),
    SpecCase(
        "float-integer-eq",
        FLOATS,
        "SELECT ?s WHERE { ?s ex:p ?o FILTER(?o = 16777217) }",
        _subjects("f2p24"),
    ),
    SpecCase(
        "float-rounding",
        FLOATS,
        "SELECT ?s WHERE { ?s ex:p ?o FILTER(?o > 1 && ?o < 2) }",
        _subjects("above"),
    ),
    SpecCase(
        "float-rounding-promoted",
        FLOATS,
        'SELECT ?s WHERE { ?s ex:p ?o FILTER(?o = "1.00000011920928955078125"^^xsd:float) }',
        _subjects("above"),
    ),
    SpecCase(
        "decimal-rounding-promoted",
        FLOATS,
        "SELECT ?s WHERE { ?s ex:p ?o FILTER(?o = 1.000000059604644775390625000001) }",
        _subjects("above"),
    ),
    SpecCase(
        "float-max",
        FLOATS,
        'SELECT ?s WHERE { ?s ex:p ?o FILTER(?o > 1e38 && ?o < "INF"^^xsd:double) }',
        _subjects("max"),
    ),
    # A cast reads a string in its target's lexical space once XML Schema's
    # whitespace collapse has run (§17.5, XPath's casts): " 7 " is 7, but
    # Python's "1_0" and "inf" are no numbers, and neither is an ill-typed
    # literal or a language-tagged one (rdflib reads all five).
    SpecCase(
        "cast-lexical-space",
        CASTS,
        "SELECT ?s WHERE { ?s ex:p ?o FILTER(xsd:double(?o) > 5 || xsd:integer(?o) = 10) }",
        _subjects("spaced", "big", "e2"),
    ),
    # XPath casts a value between the types of SPARQL's table: true is 1, a
    # number is truncated to an integer and is true unless zero or NaN, and
    # "TRUE" is no boolean (rdflib refuses the first two, reads the third).
    SpecCase(
        "cast-integer",
        CASTS,
        "SELECT ?s WHERE { ?s ex:p ?o FILTER(xsd:integer(?o) = 1) }",
        _subjects("true", "d19"),
    ),
    SpecCase(
        "cast-boolean",
        CASTS,
        "SELECT ?s WHERE { ?s ex:p ?o FILTER(xsd:boolean(?o)) }",
        _subjects("true", "d19", "e2", "tenth"),
    ),
    # A double is the decimal it holds, exactly: "0.1"^^xsd:double is
    # 0.1000000000000000055511151231257827021181583404541015625 (rdflib reads
    # the double's normalized lexical form, "0.1", as a decimal).
    SpecCase(
        "cast-decimal",
        CASTS,
        "SELECT ?s WHERE { ?s ex:p ?o FILTER(xsd:decimal(?o) = 100) }",
        _subjects("e2"),
    ),
    SpecCase(
        "cast-decimal-exact",
        CASTS,
        "SELECT ?s WHERE { ?s ex:p ?o FILTER(xsd:decimal(?o) < 0.11 && xsd:decimal(?o) != 0.1) }",
        _subjects("tenth"),
    ),
    # xsd:float holds single precision: 16777217 rounds to 16777216.
    SpecCase(
        "cast-float",
        CASTS,
        "SELECT ?s WHERE { ?s ex:p ?o FILTER(xsd:float(?o) = 16777216) }",
        _subjects("big"),
    ),
    # A string is a dateTime in its lexical space alone (a day is not; hour
    # 24 is the next midnight), and a date is that day's midnight.
    SpecCase(
        "cast-dateTime",
        CASTS,
        "SELECT ?s WHERE { ?s ex:p ?o "
        'FILTER(xsd:dateTime(?o) >= "2020-01-01T00:00:00"^^xsd:dateTime) }',
        _subjects("date", "midnight"),
    ),
    # A cast to xsd:string is a literal's lexical form, an xsd:string:
    # rdflib keeps a language tag beside the datatype.
    SpecCase(
        "cast-string-tagged",
        CASTS,
        'SELECT ?s WHERE { ?s ex:p ?o FILTER(xsd:string(?o) = "5") }',
        _subjects("en"),
    ),
    # BSBM's prices: an unknown datatype has no cast but to xsd:string.
    SpecCase(
        "cast-unknown-datatype",
        CASTS,
        "SELECT ?s WHERE { ?s ex:p ?o "
        "FILTER(xsd:float(xsd:string(?o)) > 1000 || xsd:float(?o) > 1000) }",
        _subjects("usd", "big"),
    ),
]


def _spelling(term) -> str | None:
    if term is None:
        return None
    if isinstance(term, BNode):
        return "_:b"
    if isinstance(term, Literal):
        if term.language:
            return Literal(str(term), lang=term.language.lower()).n3()
        if term.datatype == XSD_STRING:
            return Literal(str(term)).n3()
    return term.n3()


class _Stores:
    """One dictionary-layout store per distinct dataset, built on demand."""

    def __init__(self, directory: pathlib.Path):
        self.directory = directory
        self.built: dict[str, VortexRdflibStore] = {}

    def __call__(self, data: str) -> VortexRdflibStore:
        store = self.built.get(data)
        if store is None:
            n = len(self.built)
            source = self.directory / f"data-{n}.nq"
            source.write_text(data, encoding="utf-8")
            out = self.directory / f"data-{n}.vortex"
            serialize_rdf(str(source), str(out), layout="dictionary", format="nquads")
            store = self.built[data] = VortexRdflibStore(str(out))
        return store


@pytest.fixture(scope="module")
def stores(tmp_path_factory) -> _Stores:
    return _Stores(tmp_path_factory.mktemp("filter-spec"))


@pytest.mark.parametrize("case", SPEC_CASES, ids=lambda case: case.name)
def test_filter_follows_the_spec(stores, case):
    dataset = Dataset(store=stores(case.data))
    result = dataset.query(PREFIXES + case.query)
    rows = [tuple(_spelling(row[v]) for v in result.vars) for row in result]
    assert sorted(rows, key=str) == sorted(case.expected, key=str)


@pytest.mark.parametrize("switch", ["native_filters", "code_predicates"])
@pytest.mark.parametrize("case", SPEC_CASES, ids=lambda case: case.name)
def test_the_filter_switches_change_no_answer(stores, case, switch, monkeypatch):
    """With vortex-rdf's decisions off (``VORTEX_RDF_NATIVE_FILTERS=0``) or
    the code predicates off (``VORTEX_RDF_CODE_PREDICATES=0``) every FILTER
    still answers as the specification does."""
    monkeypatch.setattr(SETTINGS, switch, False)
    test_filter_follows_the_spec(stores, case)


W3C_CASES = json.loads(
    (pathlib.Path(__file__).parent / "data" / "w3c_filter_cases.json").read_text(encoding="utf-8")
)


@pytest.mark.parametrize("case", W3C_CASES, ids=lambda case: case["name"])
def test_w3c_filter_case(stores, case):
    dataset = Dataset(store=stores(case["data"]))
    result = dataset.query(case["query"], base=case["base"])
    expected = case["expected"]
    if expected["type"] == "ASK":
        assert result.askAnswer == expected["answer"]
        return
    got = Counter(
        tuple(sorted((str(v), _spelling(row[v])) for v in result.vars if row[v] is not None))
        for row in result
    )
    want = Counter()
    for row, n in expected["rows"]:
        want[tuple(sorted((var, spelling) for var, spelling in row))] += n
    assert got == want


@pytest.mark.parametrize("call", ["RAND()", "UUID()", "STRUUID()", "BNODE()", "BNODE(?o)"])
@pytest.mark.parametrize(
    "condition", ["{0} = ?o", "!EXISTS {{ ?s ex:p ?x FILTER({0} = ?x) }}"], ids=["filter", "exists"]
)
def test_a_call_that_draws_anew_is_seen(call, condition):
    """RAND(), UUID(), STRUUID() and BNODE() draw anew per row, so a FILTER
    holding one is left to rdflib, which evaluates it per row — one in an
    EXISTS body included, whose FILTERs rdflib keeps only in the translated
    body."""
    query = prepareQuery(
        PREFIXES + f"SELECT ?s WHERE {{ ?s ex:p ?o FILTER({condition.format(call)}) }}"
    )
    assert exprs.is_impure(query.algebra.p.p.expr)


def test_a_filter_that_draws_draws_for_each_row(tmp_path):
    """Alone, compared with a row's value, over what a BIND computes, and in
    the body of an EXISTS: one draw for all rows, or for all rows of one
    value, keeps all or none of the 100 rows whose value is 1."""
    lines = [f'<{EX}s{i}> <{EX}v> "{i % 2}"^^<{XSD}integer> .\n' for i in range(200)]
    graph = Graph(store=VortexRdflibStore(store_file(tmp_path, lines)))
    register_sparql_pushdown()
    for condition in (
        "?s ex:v ?v FILTER(RAND() < 0.5)",
        "?s ex:v ?v FILTER(?v = 1 && ?v < 2 * RAND())",
        "?s ex:v ?v BIND(?v + 1 AS ?w) FILTER(RAND() < 0.5)",
        "?s ex:v ?v FILTER EXISTS { ?s ex:v ?w FILTER(RAND() < 0.5) }",
        "?s ex:v ?v FILTER(?v > 5 || EXISTS { ?s ex:v ?w FILTER(RAND() < 0.5) })",
    ):
        rows = run(graph, PREFIXES + f"SELECT ?v WHERE {{ {condition} }}")
        assert 0 < rows.count((Literal(1),)) < 100, condition


#: Two dateTimes without a timezone: one within 14 hours of the instant
#: 2020-01-01T00:00:00Z, one two days after it.
_LOCAL_TIMES = (
    f'<{EX}near> <{EX}t> "2020-01-01T00:00:00"^^<{XSD}dateTime> .\n'
    f'<{EX}far> <{EX}t> "2020-01-03T00:00:00"^^<{XSD}dateTime> .\n'
)


@pytest.mark.parametrize("op", ["=", "!=", "<", ">"])
def test_a_local_time_near_a_timezoned_one_is_incomparable(stores, op):
    """A dateTime without a timezone and one with a timezone are ordered by
    XML Schema's partial order: within 14 hours of each other neither is
    less, equal or greater, so every comparison is an error — the answer the
    W3C suite's open-world date-1 and date-2 give for dates (rdflib's
    evaluator compares them; Oxigraph answers ``!=`` true). Two days apart
    they are ordered on the time line, where rdflib's evaluator orders them
    wrongly."""
    from tests.support import both_ways

    query = (
        PREFIXES
        + f'SELECT ?s WHERE {{ ?s ex:t ?d FILTER(?d {op} "2020-01-01T00:00:00Z"^^xsd:dateTime) }}'
    )
    dataset = Dataset(store=stores(_LOCAL_TIMES))
    with_pushdown, _ = both_ways(dataset, query)
    near, far = (URIRef(f"{EX}near"),), (URIRef(f"{EX}far"),)
    assert near not in with_pushdown
    assert (far in with_pushdown) == (op in ("!=", ">"))
