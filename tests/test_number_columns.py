"""Numbers read by term code from the dictionary's value columns
(:mod:`vortex_rdflib.filters.columns`, vortex-rdflib#69): each is the number
the operand computes from the term itself, bit for bit, and a row the
column does not answer is left to the caller."""

import struct

import pytest
from rdflib.term import Literal, URIRef
from tests.corpus import CAST_SPELLINGS, FLOAT_NUMERALS, SPELLINGS
from tests.support import V, file_codes, filter_expr, store_file, typed
from vortex_rdf import U64Column

from vortex_rdflib import VortexRdflibStore, filters
from vortex_rdflib.filters import columns, errors, numeric
from vortex_rdflib.terms import IRI, parse_spelling

XSD = "http://www.w3.org/2001/XMLSchema#"
USD = "http://www4.wiwiss.fu-berlin.de/bizer/bsbm/v01/vocabulary/USD"

#: Each operand and the value columns that answer it. A cast reads a number
#: (``xsd:float(?v)``) or the text of any literal (``xsd:float(STR(?v))``):
#: the ``number`` column holds the number another datatype's text spells,
#: which is no number to SPARQL; a float column a text's number rounded to
#: single precision, which the double of that text is not; and an integer
#: column no sign of the zero ``"-0"`` spells, which is a float's ``-0.0``.
READS = {
    "?v": {"int", "decimal", "float", "double"},
    "xsd:float(?v)": {"int", "float", "double"},
    "xsd:double(?v)": {"int", "float", "double"},
    "xsd:float(STR(?v))": {"float", "double", "number"},
    "xsd:float(xsd:string(?v))": {"float", "double", "number"},
    "xsd:double(xsd:string(?v))": {"double", "number"},
}

#: Terms of every type a column holds, and of those none does: the corpora of
#: the FILTER routes, the float numerals under the types whose text spells
#: one, and integers a double rounds.
TERMS = [
    *(s for s in SPELLINGS if s is not None),
    *(s for s in CAST_SPELLINGS if s != "<1>"),  # relative: no file holds it
    *(f'"{text}"^^<{USD}>' for text in FLOAT_NUMERALS),
    *(typed(text, "float") for text in FLOAT_NUMERALS[:60]),
    *(typed(text, "double") for text in FLOAT_NUMERALS[:60]),
    *(typed(text, "decimal") for text in FLOAT_NUMERALS[:60]),
    *(typed(text, "double") for text in ("-0.0", "1e300", "-1e-300", "4.9e-324")),
    typed("-0", "integer"),
    typed("-0.0", "decimal"),
    typed("-0", "float"),
    f'"-0"^^<{USD}>',
    *(
        typed(str(n), "integer")
        for n in (0, -1, 2**24 + 1, -(2**24) - 1, 2**53 + 1, 2**54 + 2, 2**62 + 2**38, 2**63 - 1)
    ),
]


@pytest.fixture(scope="module")
def dictionary(tmp_path_factory):
    """A file's term codes, each term of :data:`TERMS` among them, and those
    terms by code."""
    lines = [f"<http://ex.org/s{i}> <http://ex.org/p> {term} .\n" for i, term in enumerate(TERMS)]
    store = VortexRdflibStore(store_file(tmp_path_factory.mktemp("numbers"), lines))
    codes = file_codes(store)
    found = codes.term_dict.encode_many(TERMS)
    return codes, {code: term for code, term in zip(found, TERMS, strict=True)}


def _read(operand: str) -> columns.NumberRead | None:
    expr = filter_expr(f"{operand} = 1").expr
    return filters.compiler.number_read(expr, V)


def _bits(number) -> object:
    """A number as the two routes compare: a float bit for bit, so that
    neither the sign of a zero nor its type is lost."""
    return struct.pack("<d", number) if type(number) is float else (type(number), number)


def _of_term(operand: str):
    """The number an operand computes from a term's view, ``(rank, value)``
    with the value as :func:`_bits`, or ``None``."""
    compiled = filters.compiler.compile_value(filter_expr(f"{operand} = 1").expr, (V,), {})
    assert compiled is not None

    def number(spelling: str):
        value = compiled((parse_spelling(spelling),))
        if value is errors.ERROR or value is errors.UNKNOWN:
            return None
        found = numeric.numeric_operand(value)
        return None if found is None else (found[0], _bits(found[1]))

    return number


def _held_by(codes, terms: dict, column: str) -> list[int]:
    """The codes of ``terms`` whose type's values ``column`` holds."""
    sections = codes.term_dict.sections()
    return [c for c in terms if sections.section_of_code(c).column == column]


_COLUMNS = ["int", "decimal", "float", "double", "number", "boolean", "date", "datetime"]


@pytest.mark.parametrize("column", _COLUMNS)
@pytest.mark.parametrize("operand", READS)
def test_a_column_gives_the_number_the_operand_computes(dictionary, operand, column):
    """Over every term, the first one of the column's type: each row the
    column answers is the operand's number of that term, in its type and bit
    for bit. It answers no row of another column's terms, every term of its
    own that has a value there, and of a cast to xsd:float all but those a
    second rounding could miss: a number halfway between two floats once it
    is a double, and one below the normal floats."""
    codes, terms = dictionary
    held = _held_by(codes, terms, column)
    assert held
    given = held + [c for c in terms if c not in set(held)]
    read = _read(operand)
    assert read is not None
    found = columns.column_numbers(codes, read, U64Column(given))
    if column not in READS[operand]:
        assert found is None
        return
    assert found is not None
    computed = _of_term(operand)
    numbers = found.to_list()
    assert len(numbers) == len(found.valid) == len(given)
    assert [n is not None for n in numbers] == [bool(ok) for ok in found.valid]
    left = []
    for code, number in zip(given, numbers, strict=True):
        if number is None:
            if code in set(held):
                left.append(code)
            continue
        assert code in set(held)
        assert (found.rank, _bits(number)) == computed(terms[code]), (operand, terms[code])
    valued = codes.term_dict.values_of_codes(column, U64Column(held)).validity
    untold = [c for c, ok in zip(held, valued, strict=True) if ok and c in set(left)]
    rounds = operand.startswith("xsd:float") and column != "float"
    for code in untold:
        assert rounds, (operand, terms[code])
        text = parse_spelling(terms[code]).lex
        double = float(text)
        assert 0 < abs(double) < 2.0**-126 or _halfway(double), (operand, terms[code])


def _halfway(double: float) -> bool:
    """Whether a double lies exactly halfway between two floats, or between
    the largest and the infinity past it."""
    (bits,) = struct.unpack("<Q", struct.pack("<d", double))
    return bits & (1 << 29) - 1 == 1 << 28


def test_every_price_is_read(dictionary):
    """BSBM's prices, numbers typed with a currency: a cast of their string
    to xsd:float or xsd:double reads each of them from the column."""
    codes, terms = dictionary
    prices = [f'"{text}"^^<{USD}>' for text in FLOAT_NUMERALS[-2000:]]
    given = codes.term_dict.encode_many(prices)
    for operand in ("xsd:float(xsd:string(?v))", "xsd:double(xsd:string(?v))"):
        read = _read(operand)
        assert read is not None
        found = columns.column_numbers(codes, read, U64Column(given))
        assert found is not None and all(found.valid)
        computed = _of_term(operand)
        assert [(found.rank, _bits(n)) for n in found.to_list()] == [computed(p) for p in prices]


def _column_of(codes: list[int]) -> U64Column:
    """A column of codes of which some are negative, the query's own, held as
    64 bits in two's complement."""
    return U64Column(memoryview(struct.pack(f"<{len(codes)}q", *codes)).cast("Q"))


def test_codes_repeat_in_any_order_and_the_query_s_own_are_left(dictionary):
    """A row a code: repeated codes repeat their number, in the order given.
    A negative code, a term of the query's the dictionary lacks or an unbound
    value, is no row of a value column, first or later."""
    codes, _ = dictionary
    two, five = codes.term_dict.encode_many([typed("-1", "integer"), typed("5", "integer")])
    read = _read("?v")
    assert read is not None
    found = columns.column_numbers(codes, read, U64Column([five, two, two, five]))
    assert found is not None
    assert found.to_list() == [5, -1, -1, 5]
    found = columns.column_numbers(codes, read, _column_of([-1, five, -(2**63), two, -7]))
    assert found is not None
    assert found.to_list() == [None, 5, None, -1, None]
    assert columns.column_numbers(codes, read, _column_of([-1, -2])) is None
    assert columns.column_numbers(codes, read, U64Column([])) is None


@pytest.mark.parametrize(
    ("operand", "datatype"),
    [
        ("?v", f"{XSD}integer"),
        ("?v", f"{XSD}float"),
        ("xsd:float(?v)", f"{XSD}integer"),
        ("xsd:double(xsd:string(?v))", USD),
    ],
)
def test_the_numbers_of_rows_and_of_groups(tmp_path, operand, datatype):
    """The same column read three ways: by code, leaving out an unbound value
    and the codes it does not answer; at some of its rows; and folded by
    group, where a row without a number is a null."""
    terms = [f'"{n}"^^<{datatype}>' for n in (5, 1, 7)]
    lines = [f"<http://ex.org/s> <http://ex.org/p> {term} .\n" for term in terms]
    codes = file_codes(VortexRdflibStore(store_file(tmp_path, lines)))
    five, one, seven = codes.term_dict.encode_many(terms)
    iri, _ = codes.kind_ranges.range(IRI)
    read = _read(operand)
    assert read is not None
    rank, numbers = columns.numbers_by_code(codes, read, [five, None, seven, iri, -3, one])
    assert numbers == {five: 5, seven: 7, one: 1}
    found = columns.column_numbers(codes, read, U64Column([five, one, iri, seven, one]))
    assert found is not None and found.rank == rank
    assert found.at([3, 0, 1]) == [7, 5, 1]
    folded = found.fold(U64Column([0, 1, 1, 0, 0]), 2)
    assert folded.sums is not None
    assert folded.sums.to_list() == [13, 1]
    assert memoryview(folded.counts).cast("Q").tolist() == [3, 1]
    assert memoryview(folded.nulls).cast("Q").tolist() == [0, 1]
    assert columns.numbers_by_code(codes, read, [None, -1])[1] == {}


@pytest.mark.parametrize(
    "operand",
    [
        "?w",  # another variable
        "STR(?v)",
        "xsd:string(?v)",
        "xsd:integer(?v)",  # truncates, and errs on what no integer holds
        "xsd:decimal(xsd:string(?v))",  # written as the text writes it
        "xsd:boolean(?v)",
        "xsd:float(?w)",
        "xsd:float(?v * 2)",
        "xsd:float(xsd:string(?w))",
        "xsd:float(LCASE(?v))",
        "xsd:float(xsd:string(xsd:string(?v)))",
        "?v + 1",
    ],
)
def test_other_operands_read_no_column(operand):
    """Any operand but the variable, and a cast of it or of its string to
    xsd:float or xsd:double, is computed from the term."""
    assert _read(operand) is None


@pytest.mark.parametrize("registered", ["float", "string"])
def test_a_cast_an_application_registered_reads_no_column(registered):
    """Where an application registers its own function under the cast's IRI,
    or under xsd:string's, rdflib's evaluator calls it: no column answers
    it."""
    from rdflib.plugins.sparql import operators

    iri = URIRef(XSD + registered)
    rdflib_cast = operators._CUSTOM_FUNCTIONS[iri]
    operators.register_custom_function(iri, lambda expr, ctx: Literal(0.0), override=True, raw=True)
    try:
        assert _read("xsd:float(xsd:string(?v))") is None
    finally:
        operators._CUSTOM_FUNCTIONS[iri] = rdflib_cast
    assert _read("xsd:float(xsd:string(?v))") is not None
