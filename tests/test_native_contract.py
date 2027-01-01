"""The vortex-rdf 0.17 API this package relies on, pinned where it relies on
it. A failure here means the installed vortex-rdf differs from that API."""

import ctypes
import math
from array import array
from itertools import accumulate, chain
from typing import Any

import pytest
import vortex_rdf
from vortex_rdf import TermDict, TermPredicate, U64Column, VortexRdfStore, serialize_rdf

XSD = "http://www.w3.org/2001/XMLSchema#"


@pytest.fixture(scope="module")
def contract_store(tmp_path_factory) -> str:
    directory = tmp_path_factory.mktemp("contract")
    nt = directory / "contract.nt"
    nt.write_text(
        '<http://ex.org/a> <http://ex.org/p> "abc" .\n'
        '<http://ex.org/a> <http://ex.org/p> "Abc"@en .\n'
        '<http://ex.org/a> <http://ex.org/p> "x\\n"@en .\n'
        f'<http://ex.org/a> <http://ex.org/p> "042"^^<{XSD}integer> .\n'
        f'<http://ex.org/a> <http://ex.org/p> "9223372036854775808"^^<{XSD}long> .\n'
        "<http://ex.org/a> <http://ex.org/p> <http://ex.org/abc> .\n"
        "<http://ex.org/a> <http://ex.org/p> _:abc .\n",
        encoding="utf-8",
    )
    out = directory / "contract.vortex"
    serialize_rdf(str(nt), str(out), layout="dictionary")
    return str(out)


def _codes(column: U64Column) -> list[int]:
    return memoryview(column).cast("Q").tolist()


def _dictionary(store: VortexRdfStore) -> TermDict:
    dictionary = store.term_dict()
    assert dictionary is not None
    return dictionary


def _encode(dictionary: TermDict, term: str) -> int:
    code = dictionary.encode(term)
    assert code != VortexRdfStore.ABSENT
    return code


def _columns(answer) -> list[list[int]]:
    """The codes of each column of a native answer."""
    assert answer is not None
    return [_codes(column) for column in answer]


class _PyBuffer(ctypes.Structure):
    """CPython's ``Py_buffer``, what a buffer export fills in."""

    _fields_ = [
        ("buf", ctypes.c_void_p),
        ("obj", ctypes.py_object),
        ("len", ctypes.c_ssize_t),
        ("itemsize", ctypes.c_ssize_t),
        ("readonly", ctypes.c_int),
        ("ndim", ctypes.c_int),
        ("format", ctypes.c_char_p),
        ("shape", ctypes.POINTER(ctypes.c_ssize_t)),
        ("strides", ctypes.POINTER(ctypes.c_ssize_t)),
        ("suboffsets", ctypes.POINTER(ctypes.c_ssize_t)),
        ("internal", ctypes.c_void_p),
    ]


def _address(column: U64Column) -> int:
    """Where the column's exported buffer starts in memory."""
    view = _PyBuffer()
    ctypes.pythonapi.PyObject_GetBuffer(ctypes.py_object(column), ctypes.byref(view), 0)
    try:
        assert view.buf is not None
        return view.buf
    finally:
        ctypes.pythonapi.PyBuffer_Release(ctypes.byref(view))


def test_version_is_0_17():
    assert vortex_rdf.__version__.split(".")[:2] == ["0", "17"]


#: The 0.17 names, and the members of each that the batch, chunk, join,
#: union, FILTER and aggregate code of this package calls.
_SURFACE_0_17 = {
    "VortexRdfStore": (
        "ABSENT",
        "match_codes_many",
        "count_quads_many",
        "match_code_chunks",
        "match_column_chunks",
    ),
    "TermDict": (
        "filter_codes",
        "filter_codes_all",
        "filter_ranges_all",
        "sections",
        "values_of_codes",
    ),
    "TypeSections": ("section_of_code",),
    "TypeSection": ("column",),
    "CodeValues": ("format", "validity", "to_list"),
    "TermPredicate": ("kind", "arg", "flags", "case", "as_str"),
    "ColumnChunks": ("__iter__", "__next__"),
    "ProbeAnswers": ("__iter__", "__next__", "__len__"),
    "CodeChunks": ("__iter__", "__next__", "columns", "batch_rows"),
    "U64Column": (
        "slice",
        "take",
        "run_starts",
        "join_count",
        "join_indices",
        "groups",
        "group_ids",
        "equal_rows",
    ),
    "CodeGroups": ("__len__", "count", "join", "gather"),
    "SelectionSums": ("sums", "nulls"),
    "sum_selections": (),
    "GroupFold": ("counts", "nulls", "sums", "overflowed", "least", "greatest"),
    "fold_by_group": (),
    "JoinTooLarge": ("pairs",),
}


def test_surface_is_0_17():
    for name, members in _SURFACE_0_17.items():
        assert hasattr(vortex_rdf, name), name
        for member in members:
            assert hasattr(getattr(vortex_rdf, name), member), f"{name}.{member}"
    assert issubclass(vortex_rdf.JoinTooLarge, vortex_rdf.VortexRdfError)


def test_stores_open_mapped_or_in_memory_without_a_residency_budget(contract_store):
    assert _dictionary(VortexRdfStore(contract_store)).file_backed is True
    assert _dictionary(VortexRdfStore(contract_store, in_memory=True)).file_backed is False
    with pytest.raises(TypeError, match="max_resident_bytes"):
        VortexRdfStore(contract_store, max_resident_bytes=1 << 20)  # ty: ignore[unknown-argument]


def test_filter_codes_answers_subsets_of_sorted_unique_candidates(contract_store):
    dictionary = _dictionary(VortexRdfStore(contract_store))
    tagged = sorted({_encode(dictionary, '"Abc"@en'), _encode(dictionary, '"x\\n"@en')})
    every = U64Column(list(range(len(dictionary))))
    passed, undecided = dictionary.filter_codes("lang", "en", every)
    literals = range(*dictionary.prefix_range('"'))
    assert set(_codes(passed)) == set(tagged)
    # a non-literal code under a literal kind is decided as rdflib does, or undecided:
    # never a literal left undecided here, where `lang` decides every literal
    assert set(_codes(undecided)).isdisjoint(literals)
    passed, _ = dictionary.filter_codes("lang", "en", U64Column(tagged))
    assert _codes(passed) == tagged
    with pytest.raises(ValueError, match="sorted and unique"):
        dictionary.filter_codes("lang", "en", U64Column(tagged[::-1]))
    with pytest.raises(TypeError, match="'codes'"):
        # the candidate codes are required
        dictionary.filter_codes("lang", "en")  # ty: ignore[missing-argument]


@pytest.mark.parametrize(
    ("kind", "arg", "options", "text", "expected"),
    [
        ("regex", "^ab", {}, '"abc"', True),
        ("regex", "^AB", {"flags": "i"}, '"abc"', True),
        # rdflib's string() raises on an IRI, so the FILTER fails: decided false
        ("regex", "^ab", {}, "<http://ex.org/abc>", False),
        ("regex", "^http", {"as_str": True}, "<http://ex.org/abc>", True),
        # rdflib's STR(_:abc) is "abc": undecided under as_str
        ("regex", "^ab", {"as_str": True}, "BLANK", None),
        ("contains", '"bc"', {}, '"abc"', True),
        ("contains", '"bc"@en', {}, '"abc"', False),
        # language tags are compared as written: "b"@EN is not compatible with @en
        ("contains", '"b"@EN', {}, '"Abc"@en', False),
        ("strstarts", '"ab"', {"case": "lower"}, '"Abc"@en', True),
        ("strends", '"BC"', {"case": "upper"}, '"abc"', True),
    ],
)
def test_string_kinds(contract_store, kind, arg, options, text, expected):
    dictionary = _dictionary(VortexRdfStore(contract_store))
    code = dictionary.prefix_range("_:")[0] if text == "BLANK" else _encode(dictionary, text)
    passed, undecided = dictionary.filter_codes(kind, arg, U64Column([code]), **options)
    if expected is None:
        assert _codes(undecided) == [code] and not len(passed)
    else:
        assert not len(undecided)
        assert (code in set(_codes(passed))) is expected


@pytest.mark.parametrize(
    "predicates",
    [
        [("lang", "en", {}), ("regex", "^a", {"flags": "i"})],
        [("num_gt", f'"5"^^<{XSD}integer>', {}), ("num_lt", f'"100"^^<{XSD}integer>', {})],
        [("num_ne", f'"5"^^<{XSD}integer>', {}), ("datatype", XSD + "integer", {})],
        [("regex", "^ab", {"as_str": True}), ("contains", '"c"', {"as_str": True})],
        [("strstarts", '"ab"', {"case": "lower"}), ("lang_matches", "EN", {})],
    ],
    ids=["lang-regex", "range", "ne-datatype", "as_str", "case-lang_matches"],
)
def test_filter_codes_all_answers_as_filter_codes_one_by_one(contract_store, predicates):
    """What deciding a variable's predicates together relies on
    (``filters.native.AllOf``): a code passes when every predicate passes it,
    fails when one fails it, and is undecided otherwise, as the filter_codes
    calls one by one answer it."""
    dictionary = _dictionary(VortexRdfStore(contract_store))
    every = U64Column(list(range(len(dictionary))))
    passed_each, failed_one = set(_codes(every)), set()
    for kind, arg, options in predicates:
        passed, undecided = dictionary.filter_codes(kind, arg, every, **options)
        passed_each &= set(_codes(passed))
        failed_one |= set(_codes(every)) - set(_codes(passed)) - set(_codes(undecided))
    built = [TermPredicate(kind, arg, **options) for kind, arg, options in predicates]
    passed, undecided = dictionary.filter_codes_all(built, every)
    assert _codes(passed) == sorted(passed_each)
    assert _codes(undecided) == sorted(set(_codes(every)) - passed_each - failed_one)


def test_a_term_predicate_refuses_what_filter_codes_refuses(contract_store):
    """A predicate is checked when it is built, so a predicate vortex-rdflib
    cannot build is decided alone (``filters.native.term_predicate``)."""
    dictionary = _dictionary(VortexRdfStore(contract_store))
    code = _encode(dictionary, '"abc"')
    for kind, arg in [("num_lt", f'"1e400"^^<{XSD}double>'), ("contains", '"\ud800"')]:
        with pytest.raises(ValueError):
            dictionary.filter_codes(kind, arg, U64Column([code]))
        with pytest.raises(ValueError):
            TermPredicate(kind, arg)
    lang = TermPredicate("lang", "en")
    assert (lang.kind, lang.arg, lang.flags, lang.case, lang.as_str) == (
        "lang",
        "en",
        "",
        None,
        False,
    )
    with pytest.raises(ValueError, match="sorted and unique"):
        dictionary.filter_codes_all([lang], U64Column([code, code - 1]))
    with pytest.raises(ValueError):
        dictionary.filter_codes_all([], U64Column([code]))


@pytest.fixture(scope="module", params=[(), ("secondary-by-copy",), ("secondary-by-reference",)])
def valued_store(request, tmp_path_factory) -> str:
    """Three subjects, each with numbers, dates, dateTimes, strings with and
    without a language tag and an IRI, behind each kind of index or none."""
    directory = tmp_path_factory.mktemp("valued")
    terms = [
        *(f'"{number}"^^<{XSD}integer>' for number in range(-3, 9)),
        *(f'"{number}.5"^^<{XSD}decimal>' for number in range(4)),
        f'"9223372036854775808"^^<{XSD}integer>',
        *(f'"2008-04-{day:02}"^^<{XSD}date>' for day in range(1, 9)),
        f'"2008-04-04Z"^^<{XSD}date>',
        *(f'"2008-04-0{day}T12:00:00"^^<{XSD}dateTime>' for day in range(1, 5)),
        *(f'"text {tag}"@{tag}' for tag in ("de", "en", "en-gb", "fr")),
        '"text"',
        "<http://ex.org/o>",
    ]
    nt = directory / "valued.nt"
    nt.write_text(
        "".join(
            f"<http://ex.org/s{i % 3}> <http://ex.org/p> {term} .\n" for i, term in enumerate(terms)
        ),
        encoding="utf-8",
    )
    out = directory / "valued.vortex"
    serialize_rdf(str(nt), str(out), layout="dictionary", indexes=list(request.param))
    return str(out)


#: Conjunctions of predicates the order of the codes decides.
_RANGED: list[list[tuple[str, str, dict[str, Any]]]] = [
    [("num_lt", f'"5"^^<{XSD}integer>', {})],
    [("num_ge", f'"1.5"^^<{XSD}decimal>', {}), ("num_le", f'"5"^^<{XSD}integer>', {})],
    [("num_eq", f'"2.0"^^<{XSD}double>', {})],
    [("date_gt", f'"2008-04-02"^^<{XSD}date>', {}), ("date_lt", f'"2008-04-06"^^<{XSD}date>', {})],
    [("datetime_le", f'"2008-04-03T12:00:00"^^<{XSD}dateTime>', {})],
    [("lang", "en", {})],
    [("lang_matches", "en", {})],
    [("datatype", XSD + "date", {})],
    [("str_prefix", "http://ex.org/s", {"as_str": True})],
    [("datatype", XSD + "integer", {}), ("num_lt", f'"5"^^<{XSD}integer>', {})],
    [("lang", "nl", {})],
]


def _in_ranges(ranges) -> list[int]:
    return [code for lo, hi in ranges for code in range(lo, hi)]


@pytest.mark.parametrize("predicates", _RANGED, ids=lambda p: "-".join(kind for kind, _, _ in p))
def test_filter_ranges_all_answers_the_whole_dictionary(valued_store, predicates):
    """What a condition kept inside a match relies on
    (``filters.native.native_restriction``): the codes that pass every
    predicate and the codes none of them settles, as two ascending lists of
    half-open ranges; a code in neither fails one. A definite answer is the
    one ``filter_codes_all`` gives the code as a candidate."""
    dictionary = _dictionary(VortexRdfStore(valued_store))
    built = [TermPredicate(kind, arg, **options) for kind, arg, options in predicates]
    passed, undecided = map(_in_ranges, dictionary.filter_ranges_all(built))
    every = list(range(len(dictionary)))
    assert passed == sorted(set(passed)) and undecided == sorted(set(undecided))
    assert not set(passed) & set(undecided) and {*passed, *undecided} <= set(every)
    passes, unsettled = map(_codes, dictionary.filter_codes_all(built, U64Column(every)))
    assert set(passed) <= set(passes)
    assert {*passes, *unsettled} <= {*passed, *undecided, 0}


@pytest.mark.parametrize("position", ["s", "o"])
@pytest.mark.parametrize("in_memory", [False, True], ids=["file", "mem"])
def test_a_keep_of_ranges_narrows_every_native_call(valued_store, in_memory, position):
    """A position's keep is one half-open range, or a list of them, the codes
    of any: a match, a count, a batch of probes and a match in chunks return
    the rows an unkept match holds for those codes, in its order."""
    store = VortexRdfStore(valued_store, in_memory=in_memory)
    pattern = (None, "<http://ex.org/p>", None, None)
    column = "spo".index(position)
    whole = list(zip(*_columns(store.match_codes(*pattern)), strict=True))
    low, high = min(row[column] for row in whole), max(row[column] for row in whole) + 1
    middle = (low + high) // 2
    for ranges in (
        (low, middle),
        [(low, middle)],
        [(low, low + 1), (middle, high)],
        [(low, low + 1), (middle, middle + 1), (high - 1, high)],
        [],
    ):
        admitted = set(_in_ranges([ranges] if isinstance(ranges, tuple) else ranges))
        rows = [row for row in whole if row[column] in admitted]
        keep: dict[str | int, Any] = {column: ranges}
        matched = _columns(store.match_codes(*pattern, keep=keep))
        assert list(zip(*matched, strict=True)) == rows
        limited = _columns(store.match_codes(*pattern, keep=keep, limit=2))
        assert list(zip(*limited, strict=True)) == rows[:2]
        assert store.count_quads(*pattern, keep=keep) == len(rows)
        probe = dict(zip("spog", pattern, strict=True), keep=keep)
        assert store.count_quads_many([probe, probe]) == [len(rows)] * 2
        for answer in store.match_codes_many([probe, probe]):
            assert list(zip(*_columns(answer), strict=True)) == rows
        chunks = store.match_code_chunks(*pattern, batch_rows=4, keep=keep)
        assert chunks is not None
        pulled = [row for chunk in chunks for row in zip(*_columns(chunk), strict=True)]
        assert pulled == rows


def test_an_empty_keep_matches_nothing(contract_store):
    store = VortexRdfStore(contract_store)
    empty: dict[str | int, Any] = {2: U64Column([])}
    assert store.count_quads(None, "<http://ex.org/p>", None, None, keep=empty) == 0


def test_wide_integers_are_undecided(contract_store):
    dictionary = _dictionary(VortexRdfStore(contract_store))
    code = _encode(dictionary, f'"9223372036854775808"^^<{XSD}long>')
    _, undecided = dictionary.filter_codes("num_lt", f'"5"^^<{XSD}integer>', U64Column([code]))
    assert _codes(undecided) == [code]


def test_str_of_a_normalized_typed_literal_is_never_decided_from_its_stored_form(contract_store):
    """rdflib reads STR("042"^^xsd:integer) as "42": a verdict taken from the
    stored "042" would differ, so it must be undecided or rdflib's."""
    dictionary = _dictionary(VortexRdfStore(contract_store))
    code = _encode(dictionary, f'"042"^^<{XSD}integer>')
    passed, _ = dictionary.filter_codes("strstarts", '"0"', U64Column([code]), as_str=True)
    assert code not in set(_codes(passed))
    passed, undecided = dictionary.filter_codes("strstarts", '"4"', U64Column([code]), as_str=True)
    assert code in set(_codes(passed)) | set(_codes(undecided))


def test_counts_honour_limit(contract_store):
    store = VortexRdfStore(contract_store)
    assert store.count_quads(None, "<http://ex.org/p>", None, None) == 7
    assert store.count_quads(None, "<http://ex.org/p>", None, None, limit=3) == 3


def test_an_empty_dictionary_is_not_file_backed(tmp_path):
    """A store without quads has no dictionary child to map, so its
    dictionary reports file_backed False even when opened from a file."""
    nt = tmp_path / "empty.nt"
    nt.write_text("", encoding="utf-8")
    out = tmp_path / "empty.vortex"
    serialize_rdf(str(nt), str(out), layout="dictionary")
    assert _dictionary(VortexRdfStore(str(out))).file_backed is False


#: Patterns for the batch calls: every row of the predicate, one row, no row.
_PROBES = [
    (None, "<http://ex.org/p>", None, None),
    ("<http://ex.org/a>", None, '"abc"', None),
    ("<http://ex.org/none>", None, None, None),
]


def test_probe_answers_are_an_iterator_with_a_length(contract_store):
    store = VortexRdfStore(contract_store)
    answers = store.match_codes_many(_PROBES)
    assert isinstance(answers, vortex_rdf.ProbeAnswers)
    assert len(answers) == len(_PROBES)
    assert iter(answers) is answers
    pulled = [next(answers), *answers]
    assert len(answers) == len(_PROBES)  # the probes' number, answered or not
    with pytest.raises(StopIteration):
        next(answers)
    assert [len(_columns(answer)[0]) for answer in pulled] == [7, 1, 0]
    assert [_columns(answer) for answer in pulled] == [
        _columns(store.match_codes(*probe)) for probe in _PROBES
    ]


def test_batch_calls_take_a_lookahead(contract_store):
    store = VortexRdfStore(contract_store)
    assert store.count_quads_many(_PROBES, lookahead=1) == [7, 1, 0]
    answers = store.match_codes_many(_PROBES, lookahead=1)
    assert [len(_columns(answer)[0]) for answer in answers] == [7, 1, 0]
    for call in (store.count_quads_many, store.match_codes_many):
        with pytest.raises(ValueError, match="lookahead"):
            call(_PROBES, lookahead=0)


def test_join_too_large_carries_the_pair_count():
    left = U64Column([1, 1, 1, 2])
    right = U64Column([1, 1, 2, 2, 2])  # 3 x 2 pairs on 1, 1 x 3 on 2
    assert left.join_count(right) == 9
    assert len(left.join_indices(right, max_pairs=9)[0]) == 9  # a join at its cap is made
    groups = right.groups()
    for join in (
        lambda: left.join_indices(right, max_pairs=8),
        lambda: groups.join(left, max_pairs=8),
        lambda: groups.gather(left, [left], [right], max_pairs=8),
    ):
        with pytest.raises(vortex_rdf.JoinTooLarge) as caught:
            join()
        assert caught.value.pairs == caught.value.args[1] == 9


def test_equal_rows_are_those_where_two_columns_agree():
    left, right = U64Column([5, 6, 7, 5]), U64Column([5, 7, 7, 5])
    assert _codes(left.equal_rows(right)) == [0, 2, 3]
    with pytest.raises(ValueError, match="length"):
        left.equal_rows(right.slice(0, 3))


def test_groups_gather_equals_join_and_take():
    left_key, left_value = U64Column([3, 1, 2, 3, 9]), U64Column([30, 10, 20, 31, 90])
    right_key, right_value = U64Column([1, 3, 3, 2, 1]), U64Column([100, 300, 301, 200, 101])
    groups = right_key.groups()
    assert isinstance(groups, vortex_rdf.CodeGroups) and len(groups) == len(right_key)
    pairs = [
        (i, j)
        for i, left in enumerate(_codes(left_key))
        for j, right in enumerate(_codes(right_key))
        if left == right
    ]
    left_rows, right_rows = groups.join(left_key)
    assert list(zip(_codes(left_rows), _codes(right_rows), strict=True)) == pairs
    assert groups.count(left_key) == len(pairs) == left_key.join_count(right_key)
    joined = left_key.join_indices(right_key)
    assert [_codes(rows) for rows in joined] == [_codes(left_rows), _codes(right_rows)]
    gathered = groups.gather(left_key, [left_key, left_value], [right_value])
    assert [_codes(column) for column in gathered] == [
        _codes(left_key.take(left_rows)),
        _codes(left_value.take(left_rows)),
        _codes(right_value.take(right_rows)),
    ]
    # the joins of consecutive slices, offset by where each starts, make the whole join
    by_slice = []
    for start, stop in ((0, 2), (2, 5)):
        rows, matches = groups.join(left_key.slice(start, stop))
        by_slice += [(start + i, j) for i, j in zip(_codes(rows), _codes(matches), strict=True)]
    assert by_slice == pairs


@pytest.mark.parametrize("in_memory", [False, True], ids=["file", "mem"])
def test_chunks_concatenate_to_match_codes(contract_store, in_memory):
    store = VortexRdfStore(contract_store, in_memory=in_memory)
    dictionary = _dictionary(store)
    wanted = sorted({_encode(dictionary, '"abc"'), _encode(dictionary, "<http://ex.org/abc>")})
    pattern = (None, "<http://ex.org/p>", None, None)
    narrowings: list[dict[str, Any]] = [
        {},
        {"limit": 5, "offset": 1},
        {"keep": {"o": U64Column(wanted)}},
    ]
    for narrowing in narrowings:
        whole = _columns(store.match_codes(*pattern, **narrowing))
        chunks = store.match_code_chunks(*pattern, batch_rows=3, **narrowing)
        assert isinstance(chunks, vortex_rdf.CodeChunks)
        assert chunks.columns == ("s", "p", "o", "g") and chunks.batch_rows == 3
        pulled = [_columns(chunk) for chunk in chunks]
        assert all(len(chunk[0]) <= 3 for chunk in pulled)
        assert [[code for chunk in pulled for code in chunk[i]] for i in range(4)] == whole
    chosen = store.match_code_chunks(*pattern, columns=("o", "s"), batch_rows=4)
    assert chosen is not None and chosen.columns == ("o", "s")
    pulled = [_columns(chunk) for chunk in chosen]
    whole = _columns(store.match_codes(*pattern))
    assert [[code for chunk in pulled for code in chunk[i]] for i in range(2)] == [
        whole[2],
        whole[0],
    ]


def test_slice_shares_memory():
    column = U64Column(list(range(100)))
    part = column.slice(10, 20)
    assert _codes(part) == list(range(10, 20))
    assert _address(part) == _address(column) + 10 * 8
    assert _address(part.slice(2, 4)) == _address(column) + 12 * 8
    assert len(column.slice(5, 5)) == 0
    with pytest.raises(IndexError):
        column.slice(20, 10)
    with pytest.raises(IndexError):
        column.slice(0, 101)


@pytest.mark.parametrize("code", ["f", "d"])
@pytest.mark.parametrize("all_but", [False, True], ids=["listed", "all_but"])
def test_sum_selections_adds_in_order_at_the_values_precision(code, all_but):
    """Each selection's sum starts at 0 and takes one value after another, in
    the order listed (in row order under ``all_but``), rounded to the values'
    own type at each addition; a NaN is counted as a null and added nowhere."""
    rounded = array(code, [0.0])

    def added(numbers) -> float:
        rounded[0] = 0.0
        for number in numbers:
            rounded[0] += number
        return rounded[0]

    values = array(code, [1e8, 0.1, -1e8, 3.3, 0.7, math.nan, 1e-3])
    selections = [[0, 1, 2, 3], [], [5], [1, 2, 4]]
    if not all_but:
        selections += [[3, 2, 1, 0], [4, 4, 4]]  # any order, and a row twice
    rows = array("Q", chain.from_iterable(selections))
    offsets = array("Q", accumulate(map(len, selections), initial=0))
    found = vortex_rdf.sum_selections(values, rows, offsets, all_but=all_but)
    assert isinstance(found, vortex_rdf.SelectionSums) and found.sums is not None
    taken = [
        [n for row, n in enumerate(values) if row not in selection]
        if all_but
        else [values[row] for row in selection]
        for selection in selections
    ]
    nans = [sum(map(math.isnan, numbers)) for numbers in taken]
    assert memoryview(found.nulls).cast("Q").tolist() == nans
    wanted = [added([n for n in numbers if not math.isnan(n)]) for numbers in taken]
    assert found.sums.to_list() == wanted
    assert added(values[:4]) != added(reversed(values[:4]))  # the order shows in the sums


def test_group_ids_number_the_groups_as_first_seen():
    """Rows with equal codes in every column are one group, the 64 bits
    compared, a negative code's in two's complement among them; the groups
    are numbered in the order of their first rows, which come back too."""
    first = U64Column([7, 7, 3, 7, 3])
    second = U64Column(memoryview(array("q", [-1, 2, -1, -1, 5])).cast("B"))
    ids, firsts = first.group_ids()
    assert (_codes(ids), _codes(firsts)) == ([0, 0, 1, 0, 1], [0, 2])
    ids, firsts = first.group_ids(second)
    assert (_codes(ids), _codes(firsts)) == ([0, 1, 2, 0, 3], [0, 1, 2, 4])


#: The row of a group without a value, as ``least`` and ``greatest`` give it.
_NO_ROW = (1 << 64) - 1


@pytest.mark.parametrize("code", ["q", "f", "d"])
def test_fold_by_group_folds_each_group_in_row_order(code):
    """Each group's count, nulls, sum, and the first rows of its least and of
    its greatest value. A sum is rounded to the values' own type at each
    addition, one of integers past 64 bits is marked, and a NaN is a null.
    ``0.0`` and ``-0.0`` are equal: the first is the least."""
    big = 1 << 62
    numbers = [1e8, 0.1, -1e8, math.nan, 0.0, -0.0] if code != "q" else [big, big, 5, 3, 0, 0]
    values = array(code, numbers)
    ids = U64Column([0, 0, 0, 1, 2, 2])
    valid = bytes([1, 1, 1, code != "q", 1, 1])
    found = vortex_rdf.fold_by_group(values, ids, 4, validity=valid)
    assert isinstance(found, vortex_rdf.GroupFold) and found.sums is not None
    assert _codes(found.counts) == [3, 0, 2, 0]
    assert _codes(found.nulls) == [0, 1, 0, 0]
    assert _codes(found.least) == [2, _NO_ROW, 4, _NO_ROW]
    assert _codes(found.greatest) == [0, _NO_ROW, 4, _NO_ROW]
    sums = found.sums.to_list()
    if code == "q":
        assert found.overflowed == bytes([1, 0, 0, 0])
        assert sums[2] == 0
    else:
        rounded = array(code, [1e8])
        rounded[0] += values[1]
        rounded[0] += values[2]
        assert sums[0] == rounded[0]
        assert not any(found.overflowed)


def test_fold_by_group_counts_rows_and_orders_flags():
    """A row's weight sums to its group's count; of flags, the greatest is the
    first one set."""
    ids = U64Column([0, 1, 0, 1, 0])
    counted = vortex_rdf.fold_by_group(array("q", [1, 2, 3, 4, 5]), ids, 2).sums
    assert counted is not None and counted.to_list() == [9, 6]
    flags = memoryview(bytes([0, 0, 1, 0, 1])).cast("?")
    assert _codes(vortex_rdf.fold_by_group(flags, ids, 2).greatest) == [2, 1]


def test_values_of_codes_gives_a_number_a_row(contract_store):
    """A dictionary's literals lie in sections by type, each with the column
    that holds its values. Of a column of codes, each row has its term's value
    there, or is null; a code that is not the dictionary's is refused."""
    dictionary = _dictionary(VortexRdfStore(contract_store))
    integer = _encode(dictionary, f'"042"^^<{XSD}integer>')
    wide = _encode(dictionary, f'"9223372036854775808"^^<{XSD}long>')
    iri = _encode(dictionary, "<http://ex.org/abc>")
    sections = dictionary.sections()
    held_in = [sections.section_of_code(code) for code in (integer, iri)]
    assert [None if section is None else section.column for section in held_in] == ["int", None]
    held = dictionary.values_of_codes("int", U64Column([iri, integer, wide, integer]))
    assert held.to_list() == [None, 42, None, 42]
    assert bytes(held.validity) == bytes([0, 1, 0, 1])
    assert memoryview(held).cast(held.format).tolist()[1::2] == [42, 42]
    with pytest.raises(ValueError):
        dictionary.values_of_codes("int", array("q", [-1]))
