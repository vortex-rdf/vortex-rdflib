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
