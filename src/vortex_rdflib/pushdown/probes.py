"""Probing a pattern per row of a relation: the native calls a probe join
makes — one at a time, or in concurrent batches when that pays — and the
join they make (:func:`_probe_join`), the rows it would make, counted
(:func:`_probe_counts`), and the existence probes of
``FILTER (NOT) EXISTS``.
"""

from collections.abc import Generator, Iterable, Iterator, Sequence
from itertools import islice

from vortex_rdf import U64Column

from .. import boundary, filters, keeps, trace, union
from ..settings import SETTINGS
from . import matching
from .matching import Pattern

try:
    from resource import RUSAGE_SELF, getrusage
except ImportError:  # Windows

    def _disk_reads() -> int:
        """How often this process has waited for the disk so far: unknown,
        so never."""
        return 0
else:

    def _disk_reads() -> int:
        """How often this process has waited for the disk so far to reach a
        page of memory (its major page faults). vortex-rdf maps a store file
        into memory, so a lookup whose rows are not in the page cache adds
        to it."""
        return getrusage(RUSAGE_SELF).ru_majflt


def _probe_exists(store, schema, rows, pat: Pattern) -> list:
    """Whether the pattern, with each row's codes substituted, matches at
    least one quad — counts capped at one row (``count_quads_many``, in
    batches), no row materialized."""
    bound = [(schema.index(v), pos) for v, pos in pat.varpos.items() if v in schema]
    free_positions = {idx for v, pos in pat.varpos.items() if v not in schema for idx in pos}
    keep = {p: spec for p, spec in pat.nkeep.items() if p in free_positions}
    narrowing = matching._narrowing(keep, limit=1)
    patterns = _substituted_patterns(rows, pat, bound)
    out = []
    for start in range(0, len(rows), SETTINGS.probe_batch):
        batch = patterns[start : start + SETTINGS.probe_batch]
        probes = [(n3, narrowing) for n3 in batch if n3 is not None]
        answers = iter(_run_probes(store, probes, count=True))
        out.extend(n3 is not None and next(answers) > 0 for n3 in batch)
    return out


def _probe_counts(store, schema, rows, pat: Pattern) -> list | None:
    """Per row, how many rows :func:`_probe_join` would extend it into,
    counted natively and none made: each probe an uncapped count
    (``count_quads``, ``count_quads_many`` in batches) that the pattern's
    code ranges narrow as they narrow its match, and a probe with no free
    position counted up to one row, as the join keeps its row once.

    ``None`` where only the rows tell: a free variable at two positions, a
    keep column on a free position (tested on the rows a probe returns), a
    deferred restriction of a free variable, and a ``distinct`` pattern,
    whose count would count a triple once per graph that holds it. A
    variable the relation binds was restricted where it was bound."""
    free = {v: pos for v, pos in pat.varpos.items() if v not in schema}
    if any(len(pos) > 1 for pos in free.values()) or any(v in free for v in pat.deferred):
        return None
    if free and pat.distinct:
        return None
    needed = {idx for pos in free.values() for idx in pos}
    keep = {}
    for position, spec in pat.nkeep.items():
        if position in needed:
            if isinstance(spec, U64Column):
                return None
            keep[position] = spec
    pat.deferred = {}
    bound = [(schema.index(v), pos) for v, pos in pat.varpos.items() if v in schema]
    narrowing = matching._narrowing(keep, limit=None if free else 1)
    patterns = _substituted_patterns(rows, pat, bound)
    weights = []
    for start in range(0, len(rows), SETTINGS.probe_batch):
        batch = patterns[start : start + SETTINGS.probe_batch]
        probes = [(n3, narrowing) for n3 in batch if n3 is not None]
        answers = iter(_run_probes(store, probes, count=True))
        weights.extend(0 if n3 is None else next(answers) for n3 in batch)
    return weights


def _substituted_patterns(rows, pat: Pattern, bound) -> list:
    """Per row, the pattern's quad with the row's codes substituted at the
    ``bound`` positions, which the native layer takes as codes — or ``None``
    when the row binds a constant the dictionary lacks (a negative code,
    :func:`~vortex_rdflib.pushdown.blocks._constant_codes`), which no quad
    holds. A code no quad holds at its position (a literal's as a subject)
    matches nothing natively."""
    patterns = []
    for row in rows:
        n3 = list(pat.n3)
        for row_idx, positions in bound:
            code = row[row_idx]
            if code < 0:
                n3 = None
                break
            for idx in positions:
                n3[idx] = code
        patterns.append(n3)
    return patterns


def _batches(store, probes, count: bool) -> bool:
    """Whether :func:`_run_probes` sends a join's ``(n3, narrowing)``
    probes — of one shape (:func:`_probe_shape`), so all or none of them
    scan — through one batch call from the first on. Probes that scan, and
    point lookups that read their rows by reference
    (:func:`_reads_by_reference`), do from ``SETTINGS.scan_batch_min`` of
    them on a file-backed store and ``SETTINGS.memory_scan_batch_min`` in
    memory. Other point lookups start one by one, however many there are
    (:func:`_until_the_disk`)."""
    if SETTINGS.batch_every_probe:
        return True
    opened = store._opened()
    first, _ = probes[0]
    if opened.point_lookup(first) and not _reads_by_reference(opened, first, count):
        return False
    return len(probes) >= (
        SETTINGS.memory_scan_batch_min if opened.in_memory else SETTINGS.scan_batch_min
    )


def _reads_by_reference(opened, n3, count: bool) -> bool:
    """Whether the point lookup ``n3`` reads its rows from the base at
    their ids, through a ``secondary-by-reference`` run
    (``OpenFile.reads_by_reference``). A match does, to return them. So
    does a count that binds both predicate and object: it walks the run of
    one, checking the other row by row. Uncapped, as a COUNT's last join
    sends it (:func:`_probe_counts`), it checks every row. Capped at one
    row, as ``FILTER EXISTS`` sends it (:func:`_probe_exists`), it stops at
    the first row that passes, a read from the base that a batch overlaps
    with the others' while the file is not in the page cache. A count binding
    one of them alone takes its run's length, reading rows only to test a
    keep."""
    if not opened.reads_by_reference(n3):
        return False
    if not count:
        return True
    return n3[1] is not None and n3[2] is not None


class _Answers:
    """A batch of probes' answers, in order (``source``, an iterator the
    join pulls), and how many of the probes have reached the native layer
    (``sent``): a batch call's, all at once; counts asked one by one, a run
    of them at a time; plain matches, one per pull. The answers count
    themselves as they are made, so a pull costs no more than the
    iterator's own."""

    __slots__ = ("source", "sent")

    def __init__(self) -> None:
        self.source: Iterator = iter(())
        self.sent = 0

    def __iter__(self) -> Iterator:
        return self.source

    def close(self) -> None:
        """Release what the native layer still holds: a batch call's probes
        still in flight."""
        close = getattr(self.source, "close", None)
        if close is not None:
            close()


def _run_probes(store, probes, count: bool) -> _Answers:
    """Native answers to ``(n3, narrowing)`` probes (see :func:`_narrowing`),
    in order, made as they are pulled: counts, or code columns.

    A join's probes go through one batch call where :func:`_batches` says
    (:func:`_in_a_batch`), and through plain calls otherwise: in memory all
    of them (:func:`_one_by_one`), on a file-backed store until one waits
    for the disk (:func:`_until_the_disk`). The native boundary is taken
    once (:mod:`vortex_rdflib.boundary`), so the query's cancel token is read
    once, and checked before every call and every answer pulled.
    """
    answers = _Answers()
    if probes:
        native = boundary.native(store)
        if _batches(store, probes, count):
            source = _in_a_batch(store, native, probes, count, answers)
        elif store._opened().in_memory:
            source = _one_by_one(native, probes, count, answers)
        else:
            source = _until_the_disk(store, native, probes, count, answers)
        answers.source = iter(source)
    return answers


def _until_the_disk(store, native, probes, count: bool, answers: _Answers) -> Iterator:
    """The answers of point lookups on a file-backed store. While the file is
    in the page cache, a loop of them takes less time than a batch at any
    count, so they start one by one; once one had to wait for the disk
    (:func:`_disk_reads`), the rest go in one batch call, which overlaps
    their reads. That is looked at after the first ``SETTINGS.first_lookups``,
    then after twice as many more, and so on: a dozen times for thousands."""
    start, run = 0, SETTINGS.first_lookups
    while start + run < len(probes):
        waits = _disk_reads()
        yield from _one_by_one(native, probes[start : start + run], count, answers)
        start, run = start + run, 2 * run
        if _disk_reads() > waits:
            yield from _in_a_batch(store, native, probes[start:], count, answers)
            return
    yield from _one_by_one(native, probes[start:], count, answers)


def _one_by_one(native, probes, count: bool, answers: _Answers) -> Iterable:
    """The answers of plain calls, one per probe: counts all made at once,
    code columns each as it is pulled."""
    if not count:
        return _plain_matches(native, probes, answers)
    answers.sent += len(probes)
    return [native.count_quads(*n3, **narrowing) for n3, narrowing in probes]


def _plain_matches(native, probes, answers: _Answers) -> Iterator:
    """The code columns of each probe, one ``match_codes`` call per pull,
    each counted on ``answers`` as it is sent."""
    for n3, narrowing in probes:
        answers.sent += 1
        yield native.match_codes(*n3, **narrowing)


def _in_a_batch(store, native, probes, count: bool, answers: _Answers) -> Iterable:
    """The answers of a batch call over ``probes``, every probe parsed
    before any runs and a file-backed store overlapping their reads:
    ``count_quads_many``, made at once, or ``match_codes_many``, which the
    first pull makes (:func:`_batch_answers`). Point lookups run under the
    binding's default ``lookahead`` (``None``), probes that scan under
    ``SETTINGS.scan_lookahead``, their counts ``SETTINGS.scan_batch`` to a
    call."""
    first, _ = probes[0]
    scans = not store._opened().point_lookup(first)
    lookahead = SETTINGS.scan_lookahead if scans else None
    asked = [_batch_probe(*probe) for probe in probes]
    if not count:
        return _batch_answers(native, asked, lookahead, answers)
    answers.sent += len(asked)
    size = SETTINGS.scan_batch if scans else len(asked)
    counts: list[int] = []
    for start in range(0, len(asked), size):
        counts += native.count_quads_many(asked[start : start + size], lookahead=lookahead)
    return counts


def _batch_probe(n3, narrowing):
    """A probe as the batch calls take it: its quad pattern, or a dict of the
    pattern and its narrowing."""
    if narrowing:
        return {"s": n3[0], "p": n3[1], "o": n3[2], "g": n3[3], **narrowing}
    return tuple(n3)


class RowsOverBudget(Exception):
    """A probe join whose rows passed its ``max_rows`` (:func:`_probe_join`):
    ``calls`` are the probes it sent."""

    def __init__(self, calls: int):
        super().__init__(calls)
        self.calls = calls


#: What :func:`_checked_batch` reads past a batch's last answer when the
#: batch has no more.
_NO_ANSWER = object()


def _checked_batch(answers, total: int) -> Generator:
    """The answers of one ``match_codes_many`` call given ``total`` probes,
    each as it is pulled — all but the last through a C-level ``islice``. A
    batch that answers fewer probes raises ``ValueError`` at the first probe
    left without an answer, and one that answers more, with its last probe.
    The batch's iterator is closed however its answers end, which aborts the
    probes still in flight."""
    try:
        yield from islice(answers, total - 1)
        last = next(answers, _NO_ANSWER)
        if last is _NO_ANSWER:
            raise ValueError(f"match_codes_many answered fewer than its {total} probes")
        if next(answers, _NO_ANSWER) is not _NO_ANSWER:
            raise ValueError(f"match_codes_many answered more than its {total} probes")
        yield last
    finally:
        close = getattr(answers, "close", None)
        if close is not None:
            close()


def _batch_answers(native, asked, lookahead: int | None, answers: _Answers) -> Iterator:
    """The code columns of every probe, in order, from one
    ``match_codes_many`` call the first pull makes — every probe counted on
    ``answers`` as sent — checked (:func:`_checked_batch`): each waited for
    as it is pulled, while the probes run as far ahead as ``lookahead`` lets
    them."""
    batch = native.match_codes_many(asked, lookahead=lookahead)
    answers.sent += len(asked)
    yield from _checked_batch(batch, len(asked))


def _probe_shape(pat: Pattern, shared: Sequence) -> list:
    """``pat``'s quad pattern as each probe of a row binds it: a placeholder
    at every position a ``shared`` variable takes, where the row's code goes.
    It tells ``OpenFile.point_lookup`` whether the probes would scan."""
    shape = list(pat.n3)
    for var in shared:
        for position in pat.varpos[var]:
            shape[position] = ""
    return shape


def _probe_join(
    store,
    schema,
    rows,
    pat: Pattern,
    keep_unmatched=False,
    row_preds=(),
    max_rows: int | None = None,
):
    """Join the relation against a pattern by re-matching it per binding.

    The adaptive half of the join strategy: when the running relation is far
    smaller than the pattern's match (``SETTINGS.probe_fanout``), materializing
    thousands of pattern rows to hash-join against a handful is the wrong
    trade. Substituting each relation row's codes into the pattern and
    re-matching natively keeps the work proportional to the small side. The
    probes go to the native layer in batches (``match_codes_many``, or
    ``count_quads_many`` for an existence probe, a pattern with no free
    position): one call each, a batch's probes running as far ahead as
    :func:`_in_a_batch` lets them. An existence probe keeps its row
    once when its triple is there: the quads are unique, and the union over
    every graph is a set, so its count stops at one row. The answer of a
    probe of a ``distinct`` pattern (the union over the graphs of a store
    where some triple is in several) is made a set of triples
    (:func:`union.distinct_rows`). The pattern's native keep narrows each probe on the
    positions it leaves free (a code range inside the native match, a code
    column over the rows it returns), as do ``row_preds`` over the extended
    row; with ``keep_unmatched`` a row without a continuation is kept, padded
    with None (a left join). Each batch's answers are pulled as the join
    reaches them and released when the batch ends, however it ends. Once a
    probe's rows take the join past ``max_rows``, it drops the rows it made
    and the batch it is pulling, which aborts the probes still in flight,
    and raises :class:`RowsOverBudget` with the probes it sent
    (:class:`_Answers`).

    A left join takes no deferred restriction: evaluated over the joined
    rows, it would drop the rows the join keeps padded.
    """
    assert not (keep_unmatched and pat.deferred), "a left join's padded rows meet no restriction"
    bound = [(schema.index(v), pos) for v, pos in pat.varpos.items() if v in schema]
    free = {v: pos for v, pos in pat.varpos.items() if v not in schema}
    eq_checks = [(pos[0], later) for pos in free.values() for later in pos[1:]]
    out_positions = [pos[0] for pos in free.values()]
    needed = sorted({idx for pos in free.values() for idx in pos})
    # A code range rides every probe; a code column is tested on the rows a
    # probe returns, since the native layer would re-read it per probe.
    probe_keep, tests = {}, []
    for position, spec in pat.nkeep.items():
        if position in needed:
            if isinstance(spec, U64Column):
                tests.append((position, keeps.holds(spec)))
            else:
                probe_keep[position] = spec
    narrowing = matching._narrowing(probe_keep, limit=None if free else 1)
    patterns = _substituted_patterns(rows, pat, bound)

    pad = (None,) * len(free)
    # With nothing to check per returned row (no repeated variable, keep
    # column test or row predicate), a probe's answer extends its row whole:
    # the rows' tails are zipped from the answer's columns.
    plain = not (eq_checks or tests or row_preds)
    out = []
    sent = 0  # the probes the batches before this one sent
    for start in range(0, len(rows), SETTINGS.probe_batch):
        batch = range(start, min(start + SETTINGS.probe_batch, len(rows)))
        probes = [(patterns[i], narrowing) for i in batch if patterns[i] is not None]
        answers = _run_probes(store, probes, count=not free)
        pull = answers.source.__next__
        try:
            for i in batch:
                row = rows[i]
                matched = False
                if patterns[i] is None:
                    pass
                elif not free:
                    # Existence probe: a count capped at one row, no columns;
                    # the row stands once.
                    if pull() and all(pred(row) for pred in row_preds):
                        out.append(row)
                        matched = True
                else:
                    cols = pull()
                    if cols is None:
                        raise NotImplementedError
                    if pat.distinct:
                        cols = union.distinct_rows(cols)
                    views = {idx: memoryview(cols[idx]).cast("Q").tolist() for idx in needed}
                    if plain:
                        tails = list(zip(*(views[idx] for idx in out_positions), strict=True))
                        out.extend([row + tail for tail in tails])
                        matched = bool(tails)
                    else:
                        for j in range(len(views[needed[0]])):
                            if all(views[a][j] == views[b][j] for a, b in eq_checks) and all(
                                test(views[p][j]) for p, test in tests
                            ):
                                extended = row + tuple(views[idx][j] for idx in out_positions)
                                if all(pred(extended) for pred in row_preds):
                                    out.append(extended)
                                    matched = True
                if keep_unmatched and not matched:
                    out.append(row + pad)
                if max_rows is not None and len(out) > max_rows:
                    out.clear()
                    raise RowsOverBudget(sent + answers.sent)
        finally:
            answers.close()
        sent += answers.sent
    combined_schema = schema + tuple(free.keys())
    # The deferred per-variable restrictions, over the codes the probes
    # actually reached rather than the pattern's whole column. A variable
    # the relation bound was restricted where it was bound.
    pending, pat.deferred = pat.deferred, {}
    if pending and out:
        restriction_input_rows = len(out)
        for var, conjuncts in pending.items():
            if var not in free:
                continue
            position = combined_schema.index(var)
            values = {row[position] for row in out}
            started = trace.stopwatch()
            allowed = filters.evaluate_column(store, conjuncts, values)
            elapsed_ns = started()
            out = [row for row in out if row[position] in allowed]
            trace.event(
                "bgp_restriction_complete",
                original_pattern_index=pat.index,
                variable=str(var),
                mode="probe",
                input_rows=restriction_input_rows,
                output_rows=len(out),
                **filters.restriction_counts(conjuncts),
                distinct_binding_count=len(values),
                allowed_binding_count=len(allowed),
                elapsed_ns=elapsed_ns,
            )
            restriction_input_rows = len(out)
    return combined_schema, out
