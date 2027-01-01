"""The incremental join planner of a BGP of several patterns
(:func:`_join_incremental_bgp`): its patterns counted, seeded with the
smallest, extended one connected pattern at a time by probes, a keep-scan
or a hash join within the pair budget, a last step over it streamed
(:mod:`.streaming`), and the patterns no step fits left to rdflib.
"""

from collections.abc import Callable, Sequence
from dataclasses import dataclass

from rdflib.term import Variable

from .. import boundary, filters, trace
from ..settings import SETTINGS
from ..terms import LITERAL
from . import matching, probes, relation, streaming
from .matching import Pattern
from .pushed import NOTHING, Pushed
from .relation import OverBudget, Relation
from .tracing import (
    _BgpStats,
    _JoinStep,
    _trace_join_step,
    _trace_over_budget,
    _trace_plan_complete,
)


def _count_patterns(store, patterns, counts: dict) -> int:
    """Set the patterns' ``estimate`` — their planning counts (see
    :func:`_count_pattern`) — counting the quad patterns ``counts`` does not
    hold yet, in static rank order, and stop at the first zero, which
    empties the block: the patterns left uncounted keep no ``estimate``.

    Once a pattern counts at most ``SETTINGS.probe_fanout`` rows, every pattern not
    yet counted that shares a variable with it is left uncounted: joined
    after it, it is probed unless it is small,
    which a count capped at the decision's threshold settles at its join
    step (:func:`_join_incremental_bgp`).

    The patterns are counted one at a time, except the scans: enough of them
    (``SETTINGS.scan_batch_min``, ``SETTINGS.memory_scan_batch_min``) are counted last, in
    one ``count_quads_many`` batch that runs them concurrently, one GIL
    release for all — after the point counts (``OpenFile.point_lookup``: those
    the native layer answers without a scan), any of which may still end the
    block first. A scan's count never takes its keep
    (:func:`matching._counts_keep`), so the batch's counts are the scans'
    estimates. With ``SETTINGS.count_order`` off every count is a static
    estimate (:func:`matching._count_pattern`), and none is batched. Returns
    the counts made."""
    before = len(counts)
    ordered = sorted(patterns, key=matching._pattern_static_rank)
    in_memory = store._opened().in_memory
    minimum = SETTINGS.memory_scan_batch_min if in_memory else SETTINGS.scan_batch_min
    scans: list = []
    if SETTINGS.count_order and len(patterns) >= minimum:
        scans = [
            pat
            for pat in ordered
            if not pat.unsatisfiable
            and pat.n3 not in counts
            and not store._opened().point_lookup(pat.n3)
        ]
        if len({pat.n3 for pat in scans}) < minimum:
            scans = []
    batched = {id(pat) for pat in scans}
    small: set = set()  # the variables of the patterns counted at most SETTINGS.probe_fanout rows
    for pat in ordered:
        if id(pat) in batched:
            continue
        if small.intersection(pat.varpos):
            continue
        pat.estimate = matching._count_pattern(store, pat, counts)
        if pat.estimate == 0:
            return len(counts) - before
        if pat.estimate <= SETTINGS.probe_fanout:
            small.update(pat.varpos)
    rest = [pat for pat in scans if not small.intersection(pat.varpos)]
    if len({pat.n3 for pat in rest}) >= minimum:
        keys = list(dict.fromkeys(pat.n3 for pat in rest))
        counts.update(zip(keys, boundary.native(store).count_quads_many(keys), strict=True))
        for pat in rest:
            pat.estimate = counts[pat.n3]
    else:
        for pat in rest:
            pat.estimate = matching._count_pattern(store, pat, counts)
            if pat.estimate == 0:
                return len(counts) - before
    return len(counts) - before


def _join_incremental_bgp(
    store,
    patterns,
    stats: _BgpStats,
    pushed: Pushed = NOTHING,
    finishable=False,
    triples=(),
    counted=None,
) -> Relation:
    """Seed with the smallest pattern, then extend one connected pattern at
    a time.

    The patterns are counted before anything is matched, in static rank
    order up to the first zero — the scans together, in one concurrent
    native batch, when there are enough of them (:func:`_count_patterns`) —
    so a counted pattern that selects nothing ends the block before any
    match. A pattern sharing a variable with one of at most ``SETTINGS.probe_fanout``
    rows is left uncounted until its step, where it is counted only up to
    ``running * SETTINGS.probe_fanout + 1`` rows: a count that reaches the cap is
    large, and probes. The smallest counted pattern is matched and is the
    seed. Each further step takes the smallest pattern sharing a variable
    with the relation so far (the smallest of all for a cross product; an
    uncounted pattern ranks last), or ahead of it one whose variables the
    relation all binds (:func:`_next_pattern`). When the relation is more than
    ``SETTINGS.probe_fanout`` times smaller than the pattern's count
    (:attr:`Pattern.fanout`), the step joins the pattern per row of the
    relation: it re-probes it natively per row (``_probe_join``) where each
    probe is a point lookup (``OpenFile.point_lookup``), and where each would
    scan the store it matches the pattern once, narrowed to the codes the
    relation binds its shared variables to (a keep-scan, :func:`_keep_scan`).
    Any other pattern is matched once. A matched pattern is hash-joined —
    columnar while the shapes allow, as rows otherwise.
    A pattern's native keep narrows it on whichever path it takes; its
    deferred per-variable restrictions apply to the variables the relation
    does not bind yet: a variable already bound was restricted by the
    pattern that bound it, and the join keeps its rows to those codes.
    Before a step, a tuple conjunct the relation binds all but one variable
    of may become a restriction of the pattern binding that one
    (:func:`_specialize_tuple_conjuncts`); where it narrows what the step
    reads, the pattern is counted again and the step planned at those rows.

    A step over ``SETTINGS.pair_budget`` — a step whose pairs, counted once its
    two sides' product passes the budget, are more than the budget, a
    keep-scan whose match passes the budget, or a probe step whose rows pass
    a quarter of it — is traced as ``bgp_over_budget`` and is not built. A
    probe step over its tally is planned again, as a keep-scan. When a step
    over the budget is the last and shares a variable, it streams instead
    (:func:`_streamed_step`): the relation
    returned is its pieces, gathered as they are pulled. Such a step whose
    pattern counts more rows than the budget and than the relation, or
    whose keep-scan came back over the budget, streams without reading the
    pattern whole: it reads it in chunks narrowed by its native keep
    (:func:`_read_in_chunks`), which a pattern that needs its whole columns
    cannot be (:func:`_chunkable`). A step works on a copy of its pattern
    and keeps it only once it completes, so any other step over the budget
    puts the pattern back as it was planned — its match, if it was read
    whole, left in the memo — and the next step takes the first other
    pattern sharing a variable with the relation that provably fits
    (:func:`_fits`), which records the patterns it was reordered around;
    those are tried again after it. Once none fits, the patterns left are
    rdflib's to finish per row of the relation so far — the relation's
    ``rest``, their ``triples`` (:func:`_finish_with_rdflib`) — where its
    ``evalBGP`` evaluates them as the block would: the relation goes
    straight to the emitter (``finishable``, which the caller grants only in
    the active graph) and no FILTER conjunct was pushed into the patterns,
    which it would not apply. Otherwise the block goes back to rdflib
    (``NotImplementedError``).

    Under an aggregate that reads only the variables ``counted`` names, a
    last step that would probe a pattern binding none of them first tries
    to count its probes instead (:func:`_probe_count_step`): the relation
    returned then weighs its rows (``Relation.weights``).
    """
    counts: dict[tuple, int] = {}
    memo: dict[tuple, tuple] = {}
    tuples, views = pushed.tuples, pushed.views
    # The ids of the tuple conjuncts a completed step specialized: every row
    # the BGP yields passes them (``Relation.applied``).
    applied: set[filters.Conjunct] = set()

    clock = trace.stopwatch()
    if any(pat.unsatisfiable for pat in patterns):
        # A literal bound into subject or predicate position, or a keep that
        # admits no code (IRIs the dictionary lacks, an empty ``IN`` list, a
        # range no term lies in): the block is empty whatever the other
        # patterns count.
        for pat in patterns:
            pat.estimate = 0
    else:
        stats.estimate_calls += _count_patterns(store, patterns, counts)
    stats.native_ns += clock()
    # A pattern left uncounted (next to a small one, or past a zero count)
    # ranks last.
    remaining = sorted(patterns, key=lambda pat: (pat.size, matching._pattern_static_rank(pat)))
    # An empty block still names every variable of the patterns.
    if not remaining or remaining[0].estimate == 0:
        schema: tuple = ()
        for pat in patterns:
            schema += tuple(v for v in pat.varpos if v not in schema)
        _trace_plan_complete(len(patterns), [], None, stats, [])
        return Relation.from_rows(schema, [])

    seed = remaining.pop(0)
    calls, native_ns = matching._match_resolved_pattern(store, seed, memo)
    stats.initial_calls += calls
    stats.native_ns += native_ns
    # The relation so far: a columnar or row body, then — after a streamed
    # last step — its pieces.
    rel = matching.restricted(store, seed, (), stats)
    order = [seed.index]
    trace.event(
        "bgp_seed_complete",
        original_pattern_index=order[0],
        cardinality_source="matched",
        estimated_rows=seed.estimate,
        matched_rows=seed.nrows,
        native_call_count=calls,
        native_match_ns=native_ns,
    )
    rel, tuples = _after_step(store, rel, tuples, remaining, views)

    execution_index = 1
    # The patterns put back over the budget against the relation as it
    # stands: until a step completes, the next one takes another that fits.
    put_back: list[Pattern] = []
    while remaining and rel.nrows:
        running = rel.nrows
        # One of the patterns sharing a variable with the relation — after a
        # step over the budget, of the others that provably fit. With none
        # sharing one, the first that an equality conjunct links to the
        # relation (:func:`_equality_link`), else the first: a cross product.
        # A pattern leaves ``remaining`` only once its step completes.
        linked = [
            pat
            for pat in remaining
            if pat not in put_back
            and any(v in rel.schema for v in pat.varpos)
            and (not put_back or _fits(rel, pat, memo))
        ]
        link = None
        if linked:
            pat = _next_pattern(store, rel, linked, counts, stats)
        elif put_back:
            break
        else:
            pat, link = _equality_link(store, rel, remaining, tuples)
        # What the step joins the pattern to: the relation, which, over an
        # equality link, binds the pattern's variable to the codes it binds
        # the other to.
        left = rel if link is None else relation._with_copy(rel, link.bound, link.var)
        shared = [v for v in pat.varpos if v in left.schema]
        elapsed = trace.stopwatch()
        _count_for_step(store, pat, running, counts, stats)
        # The step works on a copy and keeps it only once it completes: a
        # step over the budget leaves the pattern as it was planned — unread,
        # its keep and deferred restrictions its own — for a later step.
        work = pat.copy()
        specialized = _specialize_tuple_conjuncts(store, work, left, tuples) if tuples else ()
        if work.nkeep is not pat.nkeep and (
            work.unsatisfiable or matching._counts_keep(store, work)
        ):
            # A band narrowed what the step reads: planned at those rows.
            count_at_step(store, work, running, counts, stats)
        step = _JoinStep(execution_index, work, running, len(shared))
        if link is not None:
            step.equated = [str(link.bound), str(link.var)]
        joined = None
        for tier in _tiers(store, left, work, shared, len(remaining) == 1, counted):
            joined = tier(store, left, work, memo, step, stats)
            if joined is not None:
                break
        if joined is None:
            # Over the budget every way it joins: left where it was planned,
            # as it was — its match left in the memo, and the tuple
            # conjuncts the step specialized onto its copy still pending.
            put_back.append(pat)
            continue
        remaining.remove(pat)
        rel = joined
        # The step completed: the tuple conjuncts it specialized, and the
        # equality it joined on, are applied.
        done = list(specialized)
        if link is not None:
            done.append(link.conjunct)
        if done:
            applied.update(done)
            tuples = tuple(c for c in tuples if c not in applied)
        _trace_join_step(step, rel, put_back, elapsed())
        put_back.clear()
        order.append(pat.index)
        if rel.pieces is not None:
            break
        rel, tuples = _after_step(store, rel, tuples, remaining, views)
        execution_index += 1

    if put_back:
        # No pattern left fits. rdflib's evalBGP finishes them per row as the
        # block would only where the rows go straight to the emitter and no
        # FILTER conjunct was pushed into the patterns: it would not apply it.
        if not finishable or pushed.per_var or pushed.tuples:
            raise NotImplementedError
        rel.rest = tuple(triples[pat.index] for pat in remaining)
    elif remaining:
        # The relation ran empty before these patterns were joined: the
        # schema names their variables, which no column carries.
        schema = rel.schema
        for pat in remaining:
            schema += tuple(v for v in pat.varpos if v not in schema)
        rel = Relation.from_rows(schema, [])
    rest = [pat.index for pat in remaining] if put_back else []
    _trace_plan_complete(len(patterns), order + [pat.index for pat in remaining], seed, stats, rest)
    if applied:
        rel.applied = frozenset(applied)
    return rel


@dataclass(frozen=True, slots=True)
class _EqualityLink:
    """A pending tuple conjunct ``?a = ?b`` that a step joins on: the
    relation binds ``bound`` (``?a``), the step's pattern ``var``
    (``?b``)."""

    conjunct: filters.Conjunct
    bound: Variable
    var: Variable


def _equality_link(store, rel: Relation, remaining, tuples) -> tuple[Pattern, _EqualityLink | None]:
    """The pattern a step joins when none shares a variable with the
    relation, and the link it joins on: the first of ``remaining`` that a
    pending conjunct ``?a = ?b`` links to the relation — the relation
    binding ``?a``, the pattern ``?b`` — where equal codes are its answer;
    else the first, and no link: a cross product.

    The step joins the pattern on ``?b`` as if the relation bound it to the
    codes it binds ``?a`` to (:func:`relation._with_copy`), so every row it
    makes has ``?a`` and ``?b`` the same term. ``=`` is the identity of two
    terms unless both are literals, which it compares by value: ``"1"``
    equals ``"01"^^xsd:integer`` and ``"1.0"^^xsd:decimal``, and a NaN
    equals nothing, itself included. So no pair may be two literals: the
    relation binds ``?a`` to none (:func:`_binds_literal`), or ``?b`` takes
    a subject or predicate position in the pattern, where no literal
    stands. And the pattern may hold no restriction of ``?b`` alone, a keep
    at its positions or a deferred conjunct: a step leaves a bound
    variable's restrictions to where it was bound, so joined on codes it
    would read the relation's ``?a`` codes as ``?b``'s, restricted as
    ``?a``'s were."""
    equalities = [(c, pair) for c in tuples if (pair := filters.equated_variables(c)) is not None]
    binds_literal: dict = {}
    for pat in remaining:
        for conjunct, pair in equalities:
            for bound, var in (pair, pair[::-1]):
                if bound not in rel.schema or var not in pat.varpos:
                    continue
                positions = pat.varpos[var]
                if var in pat.deferred or any(p in pat.nkeep for p in positions):
                    continue
                # A subject (0) or a predicate (1) is never a literal.
                if not any(p in (0, 1) for p in positions):
                    if bound not in binds_literal:
                        binds_literal[bound] = _binds_literal(store, rel, bound)
                    if binds_literal[bound]:
                        continue
                return pat, _EqualityLink(conjunct, bound, var)
    return remaining[0], None


def _binds_literal(store, rel: Relation, var) -> bool:
    """Whether the relation binds ``var`` to a literal in some row: one of
    its distinct codes in the literals' code range
    (:class:`~vortex_rdflib.terms.KindRanges`)."""
    low, high = store._opened().codes.kind_ranges.range(LITERAL)
    if low == high:
        return False
    index = rel.schema.index(var)
    if rel.cols is not None:
        codes = relation._distinct_codes(rel.cols[index])
    else:
        assert rel.rows is not None, "a step joins to a held body"
        codes = {row[index] for row in rel.rows}
    return any(low <= code < high for code in codes)


def _specialize_tuple_conjuncts(store, pat: Pattern, rel: Relation, tuples) -> list:
    """Turn the tuple conjuncts the relation all but decides into
    per-variable conjuncts of ``pat``.

    A pending conjunct whose variables the relation binds — all but one,
    which ``pat`` binds — is a test of that one variable once each of the
    others holds a single value in every row: a band
    ``?v < ?ref + N && ?v > ?ref - N`` once an anchor pattern has bound
    ``?ref``. With those values substituted (rdflib's own evaluator computes
    the constant side, ``?ref + N``), a shape vortex-rdf decides
    (:func:`filters.specialize`) restricts ``pat`` as any conjunct of its
    variable does (:func:`matching.restrict`): a band narrows its match or
    its probes. Every row the BGP then yields passes the
    conjunct, which the step marks applied once it completes: neither the
    mid-join prune nor the FILTER above evaluates it again. ``pat`` is the
    step's copy, so a step that goes back over the budget leaves the
    pattern without them.

    Returns the conjuncts it specialized.
    """
    specialized: list = []
    proxies: dict = {}  # a variable of `pat` -> its conjuncts
    single: dict = {}
    for conjunct in tuples:
        free = [v for v in conjunct.vars if v not in rel.schema]
        if len(free) != 1 or free[0] not in pat.varpos:
            continue
        var = free[0]
        consts = dict(conjunct.consts)
        for other in conjunct.vars:
            if other == var:
                continue
            if other not in single:
                single[other] = _single_code(rel, rel.schema.index(other))
            if single[other] is None:
                break
            consts[other] = store._decode_term(single[other])
        else:
            proxy = filters.specialize(conjunct, var, consts)
            if proxy is None:
                continue
            proxies.setdefault(var, []).append(proxy)
            specialized.append(conjunct)
            if trace.active() is not None:
                trace.event(
                    "bgp_tuple_specialized",
                    original_pattern_index=pat.index,
                    variable=str(var),
                    native_predicate=None if proxy.decision is None else proxy.decision.kind,
                )
    if proxies:
        matching.restrict(store, pat, proxies)
    return specialized


def _single_code(rel: Relation, index: int) -> int | None:
    """The one code a non-empty relation holds in column ``index`` in every
    row, or ``None`` when it holds several."""
    distinct = rel.native_column(index).distinct()
    return memoryview(distinct).cast("Q")[0] if len(distinct) == 1 else None


def _after_step(store, rel: Relation, tuples, remaining, views) -> tuple[Relation, tuple]:
    """What follows the seed and every completed step: the ablation's term
    round trip (``VORTEX_RDF_DECODE_EACH_STEP``,
    :func:`relation._decode_each_step`), then the mid-join prune
    (:func:`_prune_early`). Returns the relation and the tuple conjuncts
    still pending."""
    if SETTINGS.decode_each_step:
        rel = relation._decode_each_step(store, rel)
    return _prune_early(store, rel, tuples, remaining, views)


def _prune_early(store, rel: Relation, pending, remaining, views) -> tuple[Relation, tuple]:
    """Prune a BGP's running relation with the pending tuple conjuncts its
    schema covers, when that pays. Evaluating a conjunct costs more per row
    than a join step spends on the row, so pruning pays only by letting a
    remaining pattern be probed instead of matched whole — the planner's own
    test, `survivors * SETTINGS.probe_fanout < estimate`. The rows stream, evaluation
    stops once too many survive for that, and the conjunct is left to the
    FILTER above the BGP, which streams it over a columnar body, so a LIMIT
    stops it early.

    ``views`` is the parsed-term cache it shares with that FILTER. Returns
    ``(rel, pending)``: the relation, pruned or as it was, and the conjuncts
    not yet evaluated.
    """
    ready, waiting = [], []
    for conjunct in pending:
        (ready if all(v in rel.schema for v in conjunct.vars) else waiting).append(conjunct)
    if not ready:
        return rel, pending
    probeable = max(
        (
            pat.estimate
            for pat in remaining
            if pat.estimate is not None and any(v in rel.schema for v in pat.varpos)
        ),
        default=0,
    )
    if SETTINGS.probe_fanout >= probeable:  # not even one survivor would be probed
        return rel, pending
    started = trace.stopwatch()
    predicates = tuple(
        filters.tuple_fast_reject_predicate(
            store, conjunct, [rel.schema.index(variable) for variable in conjunct.vars], views
        )
        for conjunct in ready
    )
    input_rows = rel.nrows
    kept = []
    evaluated = 0
    deferred = False
    for row in relation._body_rows(rel):
        evaluated += 1
        if all(predicate(row) for predicate in predicates):
            kept.append(row)
            if len(kept) * SETTINGS.probe_fanout >= probeable:
                deferred = True
                break
    trace.event(
        "bgp_prune_complete",
        conjunct_count=len(ready),
        probe_estimate=probeable,
        input_rows=input_rows,
        evaluated_rows=evaluated,
        output_rows=input_rows if deferred else len(kept),
        pruned=not deferred,
        elapsed_ns=started(),
    )
    if deferred:
        return rel, tuple(waiting)
    return Relation.from_rows(rel.schema, kept), tuple(waiting)


def _fits(rel: Relation, pat: Pattern, memo: dict) -> bool:
    """Whether joining ``pat`` into the relation — a columnar or row body —
    provably stays within ``SETTINGS.pair_budget``, from what is held
    already: no pattern is counted or matched here.

    It does when the relation's rows times the pattern's count fit, a count
    that did not stop at a cap: a capped count is a lower bound and proves
    nothing, while one that leaves out the pattern's keep bounds its match
    from above. It does too when the step would hash-join the pattern, its
    match is in ``memo``, and the pairs ``join_count`` counts between that
    match and the relation on their first shared variable fit: the step
    makes no more, its restrictions and any other shared variable only
    narrowing them. A pattern the step would probe qualifies only through
    the product, and one the step has yet to count not at all.
    """
    estimate = pat.estimate
    if estimate is None:
        return False
    running = rel.nrows
    if not pat.estimate_capped and running * estimate <= SETTINGS.pair_budget:
        return True
    if running * pat.fanout < estimate:
        return False
    match = memo.get(matching._pattern_key(pat))
    if match is None:
        return False
    var = next(v for v in pat.varpos if v in rel.schema)
    key = rel.native_column(rel.schema.index(var))
    return key.join_count(match[pat.varpos[var][0]]) <= SETTINGS.pair_budget


def _next_pattern(store, rel: Relation, linked, counts: dict, stats: _BgpStats) -> Pattern:
    """Which of the patterns ``linked`` to the relation by a variable, the
    smallest first, the next step joins: the smallest, or ahead of it the
    first whose variables the relation all binds, once reading that one costs
    no more than the smallest's step. Joined, it adds no variable and no row:
    it only drops rows, which no later step then carries. Left to its size it
    would wait behind patterns that make more rows for it to drop.

    A step reads its pattern (:func:`_rows_read`), and one that adds a
    variable gathers the relation's rows again."""
    running = rel.nrows
    first, *later = linked
    if all(v in rel.schema for v in first.varpos):
        return first
    later = [pat for pat in later if all(v in rel.schema for v in pat.varpos)]
    if later:
        cost = _rows_read(store, first, running, counts, stats) + running
        for pat in later:
            if _rows_read(store, pat, running, counts, stats) <= cost:
                return pat
    return first


def _rows_read(store, pat: Pattern, running: int, counts: dict, stats: _BgpStats) -> float:
    """What a step that joins ``pat`` to ``running`` rows reads, in rows: the
    pattern whole (:attr:`Pattern.size`), or a probe a row, each at the cost
    of ``SETTINGS.probe_fanout`` rows, whichever is less (:func:`step_rule`)."""
    _count_for_step(store, pat, running, counts, stats)
    return min(pat.size, running * SETTINGS.probe_fanout)


def _count_for_step(store, pat: Pattern, running: int, counts: dict, stats: _BgpStats) -> None:
    """Count ``pat`` as far as a step that joins it to ``running`` rows needs
    (:func:`count_at_step`), where its count does not say as much: the plan
    left it uncounted, next to a pattern of at most ``SETTINGS.probe_fanout``
    rows, or the count stopped short, made for fewer rows than these."""
    if pat.estimate is None or (pat.estimate_capped and pat.estimate <= running * pat.fanout):
        count_at_step(store, pat, running, counts, stats)


def count_at_step(
    store, pat: Pattern, running: int, counts: dict, stats: _BgpStats | None = None
) -> None:
    """Count ``pat`` at the step that joins it to a relation of ``running``
    rows — a pattern the plan left uncounted, a step's copy that a tuple
    conjunct narrowed, or a block's one-pattern side — only as far as the
    probe-or-match decision (:func:`step_rule`) needs: up to ``running *
    pat.fanout + 1``, an answer at that cap a lower bound
    (:attr:`Pattern.estimate_capped`, :func:`_fits`). The count is the
    pattern's, kept whether or not the step completes, and is booked on
    ``stats`` when given."""
    clock = trace.stopwatch()
    pat.estimate_limit = running * pat.fanout + 1
    pat.estimate = matching._count_pattern(store, pat, counts, limit=pat.estimate_limit)
    if stats is not None:
        stats.native_ns += clock()
        stats.estimate_calls += 1


def step_rule(store, running: int, pat: Pattern, shared: Sequence) -> str:
    """How a counted pattern joins a relation of ``running`` rows on its
    ``shared`` variables: per row of the relation when the relation is more
    than :attr:`Pattern.fanout` times smaller than the pattern's count —
    ``"probe"`` where each probe is a point lookup
    (:meth:`OpenFile.point_lookup`), else ``"keep_scan"``, one match narrowed
    to the relation's codes rather than a scan per row — and ``"hash"``, its
    match hash-joined, otherwise. A probe step stops at
    :func:`probe_budget` rows."""
    estimate = pat.estimate
    assert estimate is not None, "a step counts its pattern before it plans the join"
    if shared and running * pat.fanout < estimate:
        cheap = store._opened().point_lookup(probes._probe_shape(pat, shared))
        return "probe" if cheap else "keep_scan"
    return "hash"


def probe_budget() -> int:
    """The rows a probe step makes before it is planned again as a
    keep-scan: a quarter of ``SETTINGS.pair_budget``."""
    return SETTINGS.pair_budget // 4


def _tiers(
    store, rel: Relation, work: Pattern, shared: list, last: bool, counted=None
) -> tuple[Callable, ...]:
    """The strategies a join step tries, in order, until one joins within
    the budget: the step rule's (:func:`step_rule`), a probe step's
    followed by a keep-scan, and led, in the last step of a BGP whose rows
    are only counted (``counted``) where the pattern binds none of the
    variables read, by its probes counted (:func:`_probe_count_step`). The
    last step sharing a variable streams
    (tier 1, :func:`_stream_step`): from the start when its pattern is too
    large to read whole (:func:`streaming._read_in_chunks`), else once the
    others are over the budget."""
    streams = last and bool(shared)
    rule = step_rule(store, rel.nrows, work, shared)
    if rule == "probe":
        tiers: tuple[Callable, ...] = (_probe_step, _keep_scan_step)
        if last and counted is not None:
            if not any(v in counted for v in work.varpos if v not in rel.schema):
                tiers = (_probe_count_step, *tiers)
    elif rule == "keep_scan":
        tiers = (_keep_scan_step,)
    elif streams and streaming._read_in_chunks(work, rel.nrows):
        return (_stream_step,)
    else:
        tiers = (_hash_step,)
    return (*tiers, _stream_step) if streams else tiers


def _probe_step(store, rel: Relation, work: Pattern, memo, step, stats) -> Relation | None:
    """Join ``work`` per row of the relation by its probes
    (:func:`probes._probe_join`); ``None`` once their rows pass
    :func:`probe_budget`, with the probes sent counted."""
    step.strategy, step.probe_calls = "probe", step.running
    clock = trace.stopwatch()
    try:
        schema, rows = probes._probe_join(
            store, rel.schema, rel.row_list(), work, max_rows=probe_budget()
        )
    except probes.RowsOverBudget as over:
        # Only the probes sent before the tally passed count.
        schema, rows, step.probe_calls = (), None, over.calls
    step.probe_ns = clock()
    stats.probe_calls += step.probe_calls
    stats.native_ns += step.probe_ns
    if rows is None:
        _trace_over_budget(step, None)
        return None
    joined = Relation.from_rows(schema, rows)
    step.match_rows, step.restricted_rows = work.estimate, joined.nrows
    return joined


def _probe_count_step(store, rel: Relation, work: Pattern, memo, step, stats) -> Relation | None:
    """Weigh each row of the relation by the rows its probe would make
    (:func:`probes._probe_counts`), the rows that make none dropped: the
    relation's own rows, weighted (``Relation.weights``). ``None`` where
    only the rows tell, and the probe step follows."""
    clock = trace.stopwatch()
    rows = rel.row_list()
    weights = probes._probe_counts(store, rel.schema, rows, work)
    if weights is None:
        return None
    step.strategy, step.probe_calls = "probe_count", step.running
    step.probe_ns = clock()
    stats.probe_calls += step.probe_calls
    stats.native_ns += step.probe_ns
    kept = [i for i, weight in enumerate(weights) if weight]
    joined = Relation(
        rel.schema,
        None,
        [rows[i] for i in kept],
        len(kept),
        weights=[weights[i] for i in kept],
    )
    step.match_rows, step.restricted_rows = work.estimate, sum(weights)
    return joined


def _keep_scan_step(store, rel: Relation, work: Pattern, memo, step, stats) -> Relation | None:
    """Join ``work`` by one match narrowed to the relation's codes
    (:func:`_keep_scan`), hash-joined; ``None`` when the match or the join
    passes the budget."""
    step.strategy = "keep_scan"
    calls, native_ns, fits = _keep_scan(store, work, rel)
    stats.initial_calls += calls
    stats.native_ns += native_ns
    if not fits:
        _trace_over_budget(step, None)
        return None
    step.match_rows = work.nrows
    right = matching.restricted(store, work, rel.schema, stats)
    step.restricted_rows = work.nrows
    return _hash_join_step(*relation._columnar_sides(rel, right), step)


def _hash_step(store, rel: Relation, work: Pattern, memo, step, stats) -> Relation | None:
    """Match ``work`` whole, through the memo, and hash-join it, columnar
    where a row side can become columns (:func:`relation._columnar_sides`);
    ``None`` when the join passes the budget."""
    calls, native_ns = matching._match_resolved_pattern(store, work, memo)
    stats.initial_calls += calls
    stats.native_ns += native_ns
    step.match_rows = work.nrows
    right = matching.restricted(store, work, rel.schema, stats)
    step.restricted_rows = work.nrows
    rel, right = relation._columnar_sides(rel, right)
    step.strategy = relation._hash_kind(rel, right)
    return _hash_join_step(rel, right, step)


def _stream_step(store, rel: Relation, work: Pattern, memo, step, stats) -> Relation | None:
    """Tier 1: the last step, sharing a variable, as pieces gathered while
    they are pulled (:func:`streaming._streamed_step`) — fed from chunks of
    the pattern narrowed by its native keep while it is unread, from slices
    once its match is held (read by an earlier strategy, or held by the
    memo). ``None`` for an unread pattern that needs its whole columns
    (:func:`streaming._chunkable`)."""
    if work.cols is None and not streaming._chunkable(work):
        return None
    first = step.strategy is None  # no other strategy of the step read it
    step.strategy = "stream"
    schema, pieces = streaming._streamed_step(store, rel, work, memo)
    if work.cols is None:
        step.feed = "chunks"
        stats.initial_calls += 1
    else:
        step.feed = "slices"
        if first:
            # The memo held the pattern's match: it was read whole.
            step.match_rows = step.restricted_rows = work.nrows
    return Relation(schema, None, None, 0, pieces=pieces)


def _hash_join_step(rel: Relation, right: Relation, step) -> Relation | None:
    """The hash join of a step (:func:`relation._hash_join`); ``None`` past
    the budget, its pairs traced."""
    try:
        joined, step.pair_count = relation._hash_join(rel, right)
    except OverBudget as over:
        step.pair_count = over.pairs
        _trace_over_budget(step, over.pairs)
        return None
    return joined


def _keep_scan(store, pat: Pattern, rel: Relation) -> tuple[int, int, bool]:
    """Match ``pat`` once, narrowed to the codes the relation — a columnar
    or row body — binds its shared variables to: a step whose probes would
    each scan the store scans it once, and joins the match as a hash step
    does.

    Each shared variable's distinct codes, ascending, become the native keep
    at every position it takes, on top of any keep already there
    (:func:`matching.narrow_to`): the match leaves out only rows that no row
    of the relation joins, and the join pairs the others, quad by quad, as
    the probes would have. The match goes through :func:`_match_resolved_pattern`
    without the memo: no other step narrows the pattern by these codes, and
    a memoized match would hold its columns until the plan ends. A
    pattern whose count may pass ``SETTINGS.pair_budget`` — one over it, or a
    count stopped at its cap, a lower bound — is matched only up to one row
    past the budget: a match that reaches it is over the budget and is
    dropped, the pattern left unread. Returns the native calls made, their
    time, as :func:`_match_resolved_pattern` does, and whether the match is
    within the budget."""
    matching.narrow_to(pat, rel)
    estimate = pat.estimate
    assert estimate is not None, "a step counts its pattern before it keep-scans it"
    if not pat.estimate_capped and estimate <= SETTINGS.pair_budget:
        return (*matching._match_resolved_pattern(store, pat), True)
    limit = SETTINGS.pair_budget + 1
    calls, native_ns = matching._match_resolved_pattern(store, pat, limit=limit)
    if pat.nrows == limit:
        pat.clear_match()
        return calls, native_ns, False
    return calls, native_ns, True
