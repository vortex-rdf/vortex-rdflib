"""Native columns of a query's term codes (:mod:`vortex_rdflib.code_columns`):
what a list of codes holds, a column of them gives back."""

import pytest
from vortex_rdf import U64Column

from vortex_rdflib.code_columns import bound_rows, code_column, column_codes, first_stored

#: Lists of codes: a dictionary's, foreign terms' (negative, counted down from
#: -1) and unbound values.
CODES = [
    pytest.param([], id="none"),
    pytest.param([5, 0, 5, (1 << 40) + 3], id="the dictionary's"),
    pytest.param([5, -1, -2, 0], id="foreign ones too"),
    pytest.param([None, 5, None, -1, 0], id="unbound ones too"),
    pytest.param([None, None], id="unbound alone"),
]


@pytest.mark.parametrize("codes", CODES)
def test_a_column_gives_its_codes_back(codes):
    column = code_column(codes)
    assert isinstance(column, U64Column)
    assert column_codes(column) == codes


@pytest.mark.parametrize("codes", CODES)
def test_the_bound_rows_are_those_with_a_code(codes):
    """A byte a row, 0 where it is unbound; ``None`` where every row is
    bound, so that a caller need not ask the native call to test them."""
    bound = bound_rows(code_column(codes))
    if None in codes:
        assert bound is not None
        assert list(bound) == [code is not None for code in codes]
    else:
        assert bound is None


@pytest.mark.parametrize("codes", CODES)
def test_the_first_stored_code_is_the_first_of_the_dictionary_s(codes):
    """Neither a foreign term's code nor an unbound value is the
    dictionary's; a column of those alone has no stored code."""
    stored = [code for code in codes if code is not None and code >= 0]
    assert first_stored(code_column(codes)) == (stored[0] if stored else None)


def test_codes_that_differ_differ_in_the_column():
    """What a native kernel compares, the 64 bits, tells every two codes
    apart: an unbound value from each foreign term's code."""
    codes = [None, -1, -2, 0, 1, (1 << 62)]
    assert len(code_column(codes).distinct()) == len(codes)


def test_a_match_s_column_is_read_as_it_is():
    """A column the native layer made holds the dictionary's codes alone."""
    column = U64Column([3, 1, 2])
    assert column_codes(column) == [3, 1, 2]
    assert bound_rows(column) is None
