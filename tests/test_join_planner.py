"""The join planner's parts, each on its own: the readers of a relation's
body, the probes' batches, a pattern's match and counts, and the union's
distinct rows."""

import sys
from dataclasses import replace

import pytest
from rdflib.term import Variable
from tests.support import file_codes, store_file

from vortex_rdflib.pushdown.relation import Relation

V = Variable("v")


def test_row_and_column_readers_refuse_pending_predicates_and_rest():
    """``row_list`` and ``native_column`` read a body as it is held: a
    relation with row predicates still to apply, or with patterns rdflib
    still finishes per row, is not theirs to read."""
    rel = Relation.from_rows((V,), [(1,), (2,)])
    assert rel.row_list() == [(1,), (2,)] and len(rel.native_column(0)) == 2
    for pending in (replace(rel, preds=(lambda row: True,)), replace(rel, rest=((V, V, V),))):
        with pytest.raises(AssertionError):
            pending.row_list()
        with pytest.raises(AssertionError):
            pending.native_column(0)


class _Answers:
    """A batch's native iterator: ``answers`` in turn, ``closed`` once
    closed."""

    def __init__(self, answers):
        self._answers = iter(answers)
        self.closed = False

    def __iter__(self):
        return self

    def __next__(self):
        return next(self._answers)

    def close(self):
        self.closed = True


def test_a_checked_batch_answers_each_probe_once():
    """A batch call's answers, one per probe given: one short raises at the
    first probe left without an answer, one over raises with its last probe,
    and the batch's iterator is closed however its answers end."""
    from vortex_rdflib.pushdown.probes import _checked_batch

    exact = _Answers("abc")
    assert list(_checked_batch(exact, 3)) == ["a", "b", "c"] and exact.closed
    short = _Answers("ab")
    pulled = []
    with pytest.raises(ValueError, match="fewer than its 3 probes"):
        pulled.extend(_checked_batch(short, 3))
    assert pulled == ["a", "b"] and short.closed
    over = _Answers("abcd")
    pulled = []
    with pytest.raises(ValueError, match="more than its 3 probes"):
        pulled.extend(_checked_batch(over, 3))
    assert pulled == ["a", "b"] and over.closed
    stopped = _Answers("abc")
    checked = _checked_batch(stopped, 3)
    assert next(checked) == "a"
    checked.close()
    assert stopped.closed


#: A probe binding its predicate and object, one binding its object alone,
#: and one binding its subject: the quad patterns ``_batches`` is given,
#: each row's code in place.
_BY_OBJECT = [None, "<http://ex.org/p>", 7, None]
_OBJECT_ALONE = [None, None, 7, None]
_BY_SUBJECT = [7, "<http://ex.org/p>", None, None]

#: The narrowing of a match or an uncapped count, and of a capped count,
#: with and without a keep on the free subject.
_UNCAPPED: dict = {}
_CAPPED = {"limit": 1}
_KEPT = {"keep": {0: (1, 5)}, "limit": 1}

#: Whether 1, 2, 3, 255 and 256 probes batch, file-backed and in memory:
#: probes that scan, and lookups that read their rows by reference, from two
#: on a file and three in memory; other lookups that read rows from 256 on a
#: file, never in memory; counts an index answers from its run alone, never.
_LIKE_SCANS = {False: [False, True, True, True, True], True: [False, False, True, True, True]}
_CHEAP = {False: [False, False, False, False, True], True: [False] * 5}
_NEVER = {False: [False] * 5, True: [False] * 5}

#: Each kind of probe, by its store's indexes, its quad pattern, whether it
#: counts or reads its rows, its narrowing, and how it batches.
_PROBE_KINDS = [
    ((), _BY_OBJECT, False, _UNCAPPED, _LIKE_SCANS),  # a scan
    ((), _BY_SUBJECT, False, _UNCAPPED, _CHEAP),  # a bound subject
    ((), _BY_SUBJECT, True, _CAPPED, _CHEAP),  # a bound subject's rows, searched
    (("secondary-by-copy",), _BY_OBJECT, False, _UNCAPPED, _CHEAP),  # a copy's run
    (("secondary-by-copy",), _BY_OBJECT, True, _CAPPED, _NEVER),  # a copy's run, its length
    (("secondary-by-copy",), _BY_OBJECT, True, _UNCAPPED, _NEVER),  # a copy's run, its length
    (("secondary-by-copy",), _BY_OBJECT, True, _KEPT, _CHEAP),  # its rows, tested
    (("secondary-by-reference",), _BY_OBJECT, False, _UNCAPPED, _LIKE_SCANS),  # rows read by id
    (("secondary-by-reference",), _OBJECT_ALONE, False, _UNCAPPED, _LIKE_SCANS),  # rows read by id
    (("secondary-by-reference",), _BY_OBJECT, True, _CAPPED, _LIKE_SCANS),  # rows read by id
    (("secondary-by-reference",), _BY_OBJECT, True, _UNCAPPED, _LIKE_SCANS),  # checks every row
    (("secondary-by-reference",), _OBJECT_ALONE, True, _CAPPED, _NEVER),  # its run's length
    (("secondary-by-reference",), _OBJECT_ALONE, True, _UNCAPPED, _NEVER),  # its run's length
    (("secondary-by-reference",), _BY_SUBJECT, False, _UNCAPPED, _CHEAP),  # the base's own order
    (("secondary-by-copy", "secondary-by-reference"), _BY_OBJECT, False, _UNCAPPED, _CHEAP),  # copy
    (("secondary-by-copy", "secondary-by-reference"), _BY_OBJECT, True, _CAPPED, _NEVER),  # copy
]


def _kind_stores(tmp_path, in_memory: bool) -> dict:
    """A one-triple store per set of indexes :data:`_PROBE_KINDS` names."""
    from vortex_rdflib import VortexRdflibStore

    line = "<http://ex.org/s> <http://ex.org/p> <http://ex.org/o> .\n"
    return {
        indexes: VortexRdflibStore(
            store_file(tmp_path / ("-".join(indexes) or "none"), [line], indexes=indexes),
            in_memory=in_memory,
        )
        for indexes in dict.fromkeys(kind[0] for kind in _PROBE_KINDS)
    }


@pytest.mark.parametrize("in_memory", [False, True], ids=["file", "mem"])
def test_probes_batch_by_their_kind(tmp_path, in_memory):
    """How many of a join's probes go through one batch call rather than
    plain calls (``_batches``), by their kind. A batch pays a fixed cost
    before its probes run concurrently: probes that scan repay it from two
    on a file and three in memory, and so do lookups through a
    ``secondary-by-reference`` index that read each row from the base at
    its id — a match, and a count binding predicate and object, which
    checks one on the rows of the other's run, capped at one row (as
    ``FILTER EXISTS`` probes) or not. Another lookup that reads rows — a
    bound subject's, or a ``secondary-by-copy`` run's (the index that serves
    first when a file holds both) for a match or a count a keep narrows —
    repays it only on a file and from 256 on. A count an index answers
    from its run alone — a copy's run, or one bound slot by reference,
    capped or not: its length — never does."""
    from vortex_rdflib.pushdown.probes import _batches

    stores = _kind_stores(tmp_path, in_memory)
    for indexes, n3, count, narrowing, expected in _PROBE_KINDS:
        probes = [(n3, narrowing)]
        batched = [_batches(stores[indexes], probes * n, count) for n in (1, 2, 3, 255, 256)]
        assert batched == expected[in_memory], (indexes, n3, count, narrowing)


@pytest.mark.parametrize("in_memory", [False, True], ids=["file", "mem"])
def test_the_probe_batch_switch_batches_every_probe(tmp_path, monkeypatch, in_memory):
    """``VORTEX_RDF_PROBE_BATCH`` batches every probe step, a lone probe of
    each kind included, on a file and in memory."""
    from vortex_rdflib import settings
    from vortex_rdflib.pushdown.probes import _batches
    from vortex_rdflib.settings import SETTINGS, Settings

    monkeypatch.setenv("VORTEX_RDF_PROBE_BATCH", "3")
    switched = Settings()
    settings.apply_switches(switched)
    for field in switched.__slots__:
        monkeypatch.setattr(SETTINGS, field, getattr(switched, field))
    stores = _kind_stores(tmp_path, in_memory)
    for indexes, n3, count, narrowing, _ in _PROBE_KINDS:
        assert _batches(stores[indexes], [(n3, narrowing)], count), (indexes, n3, count)


def test_a_left_probe_join_takes_no_deferred_restriction():
    """A left join keeps the rows a probe does not extend, padded: deferred
    restrictions, evaluated over the joined rows, would drop them, so a
    pattern with any is never probed as a left join."""
    from vortex_rdflib.pushdown import probes
    from vortex_rdflib.pushdown.matching import Pattern

    pat = Pattern((None, "<http://ex.org/p>", None, None), {V: [0]}, deferred={V: ["x"]})
    with pytest.raises(AssertionError):
        probes._probe_join(None, (), [()], pat, keep_unmatched=True)


def test_probe_join_drops_union_repeats_per_answer(tmp_path, monkeypatch):
    """A probe of a pattern over the union of a store where some triple is
    in two graphs is made a set once per answer (``union.distinct_rows``),
    not row by row: each subject's triple joins once."""
    from vortex_rdf import serialize_rdf

    from vortex_rdflib import VortexRdflibStore, union
    from vortex_rdflib.pushdown import probes
    from vortex_rdflib.pushdown.matching import Pattern

    source = tmp_path / "repeats.nq"
    source.write_text(
        "<http://ex.org/s1> <http://ex.org/p> <http://ex.org/o> <http://ex.org/g1> .\n"
        "<http://ex.org/s1> <http://ex.org/p> <http://ex.org/o> <http://ex.org/g2> .\n"
        "<http://ex.org/s2> <http://ex.org/p> <http://ex.org/o2> <http://ex.org/g1> .\n",
        encoding="utf-8",
    )
    out = tmp_path / "repeats.vortex"
    serialize_rdf(str(source), str(out), layout="dictionary", format="nquads")
    store = VortexRdflibStore(str(out))
    assert store._union_has_repeats()
    term_dict = file_codes(store).term_dict
    assert term_dict is not None
    s1, s2 = (term_dict.encode(f"<http://ex.org/{name}>") for name in ("s1", "s2"))
    calls = []
    distinct_rows = union.distinct_rows
    monkeypatch.setattr(union, "distinct_rows", lambda cols: calls.append(1) or distinct_rows(cols))
    o = Variable("o")
    pat = Pattern((None, "<http://ex.org/p>", None, None), {V: [0], o: [2]}, distinct=True)
    schema, rows = probes._probe_join(store, (V,), [(s1,), (s2,)], pat)
    assert schema == (V, o) and len(rows) == 2 and {row[0] for row in rows} == {s1, s2}
    assert len(calls) == 2


def _fanout_store(tmp_path):
    """A store whose ``<p>`` probes return one row for ``s0``, 300 for
    ``s1`` and none for ``s2``; ``<r>`` gives ``s3`` itself and ``o0``.
    The store and the codes of the terms the probe-join tests bind."""
    from vortex_rdflib import VortexRdflibStore

    ex = "http://ex.org/"
    lines = [f"<{ex}s0> <{ex}p> <{ex}o0> .\n"]
    lines += [f"<{ex}s1> <{ex}p> <{ex}o{i}> .\n" for i in range(1, 301)]
    lines += [f"<{ex}s2> <{ex}q> <{ex}o0> .\n"]
    lines += [f"<{ex}s3> <{ex}r> <{ex}s3> .\n", f"<{ex}s3> <{ex}r> <{ex}o0> .\n"]
    store = VortexRdflibStore(store_file(tmp_path, lines, "fanout"))
    term_dict = file_codes(store).term_dict
    codes = {
        name: term_dict.encode(f"<{ex}{name}>") for name in ("s0", "s1", "s2", "s3", "r", "o0")
    }
    return store, codes


def _python_calls_in(module, call):
    """``call()``'s result and the functions of ``module`` it ran, one entry
    per call or generator resumption (``sys.setprofile``)."""
    names = []

    def profile(frame, event, arg):
        if event == "call" and frame.f_code.co_filename == module.__file__:
            names.append(frame.f_code.co_name)

    sys.setprofile(profile)
    try:
        result = call()
    finally:
        sys.setprofile(None)
    return result, names


def test_a_probe_join_with_nothing_to_check_runs_no_python_per_returned_row(tmp_path):
    """A probe join whose pattern repeats no variable, tests no keep column
    and has no row predicate extends a row by its probe's answer as a
    whole: it runs the same Python for a probe that returns 300 rows as
    for one that returns one (vortex-rdf/vortex-rdflib#29)."""
    from vortex_rdflib.pushdown import probes
    from vortex_rdflib.pushdown.matching import Pattern

    store, codes = _fanout_store(tmp_path)
    o = Variable("o")
    pat = Pattern((None, "<http://ex.org/p>", None, None), {V: [0], o: [2]})
    (_, one), calls_one = _python_calls_in(
        probes, lambda: probes._probe_join(store, (V,), [(codes["s0"],)], pat)
    )
    (_, many), calls_many = _python_calls_in(
        probes, lambda: probes._probe_join(store, (V,), [(codes["s1"],)], pat)
    )
    assert one == [(codes["s0"], codes["o0"])] and len(many) == 300
    assert {row[0] for row in many} == {codes["s1"]} and len({row[1] for row in many}) == 300
    assert len(calls_many) == len(calls_one), (calls_one, calls_many[: len(calls_one) + 8])


def test_a_left_probe_join_pads_only_the_rows_their_probes_leave_unextended(tmp_path):
    """With ``keep_unmatched``, a row its probe extends is not padded too,
    and a row whose probe returns nothing is kept padded, in order."""
    from vortex_rdflib.pushdown import probes
    from vortex_rdflib.pushdown.matching import Pattern

    store, codes = _fanout_store(tmp_path)
    o = Variable("o")
    pat = Pattern((None, "<http://ex.org/p>", None, None), {V: [0], o: [2]})
    schema, rows = probes._probe_join(
        store, (V,), [(codes["s2"],), (codes["s0"],), (codes["s2"],)], pat, keep_unmatched=True
    )
    assert schema == (V, o)
    assert rows == [(codes["s2"], None), (codes["s0"], codes["o0"]), (codes["s2"], None)]


def test_a_probe_join_past_its_row_budget_raises_with_the_probes_it_sent(tmp_path):
    """A probe whose rows take the join past ``max_rows`` ends it with
    :class:`RowsOverBudget`, which counts the probes sent; under the budget
    the join answers every row."""
    from vortex_rdflib.pushdown import probes
    from vortex_rdflib.pushdown.matching import Pattern

    store, codes = _fanout_store(tmp_path)
    o = Variable("o")
    pat = Pattern((None, "<http://ex.org/p>", None, None), {V: [0], o: [2]})
    rows = [(codes["s0"],), (codes["s1"],), (codes["s0"],)]
    with pytest.raises(probes.RowsOverBudget) as raised:
        probes._probe_join(store, (V,), rows, pat, max_rows=100)
    assert raised.value.calls >= 2
    _, joined = probes._probe_join(store, (V,), rows, pat, max_rows=302)
    assert len(joined) == 302


def test_a_probe_join_keeps_only_the_rows_that_repeat_a_variable(tmp_path):
    """A variable at two free positions (``?x ?v ?x``) keeps the probe's
    rows whose two codes are equal: ``s3 <r> s3``, not ``s3 <r> o0``."""
    from vortex_rdflib.pushdown import probes
    from vortex_rdflib.pushdown.matching import Pattern

    store, codes = _fanout_store(tmp_path)
    x = Variable("x")
    pat = Pattern((None, None, None, None), {V: [1], x: [0, 2]})
    schema, rows = probes._probe_join(store, (V,), [(codes["r"],)], pat)
    assert schema == (V, x) and rows == [(codes["r"], codes["s3"])]


def test_distinct_chunks_closes_its_source():
    """Closing a match's distinct chunks after the first closes the chunks
    they read, which ends the native scan and emits a traced query's chunk
    event."""
    from vortex_rdf import U64Column

    from vortex_rdflib import union

    def column(*codes):
        return U64Column(list(codes))

    source = _Answers(
        [
            (column(1, 1), column(2, 2), column(3, 3)),
            (column(4), column(5), column(6)),
        ]
    )
    chunks = union.distinct_chunks(source)
    assert len(next(chunks)[0]) == 1
    chunks.close()
    assert source.closed
