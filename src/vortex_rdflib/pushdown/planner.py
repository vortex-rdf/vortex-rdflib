"""The incremental join planner of a BGP of several patterns
(:func:`_join_incremental_bgp`): its patterns counted, seeded with the
smallest, extended one connected pattern at a time by probes, a keep-scan
or a hash join within the pair budget, or by a group of patterns joined with
each other where none fits alone, a last step over the budget streamed
(:mod:`.streaming`), and the patterns no step fits left to rdflib.
"""

from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass, field
from typing import Any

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
    step (:func:`_count_for_step`).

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
        count = matching._count_pattern(store, pat, counts)
        pat.set_count(count)
        if count == 0:
            return len(counts) - before
        if count <= SETTINGS.probe_fanout:
            small.update(pat.varpos)
    rest = [pat for pat in scans if not small.intersection(pat.varpos)]
    if len({pat.n3 for pat in rest}) >= minimum:
        keys = list(dict.fromkeys(pat.n3 for pat in rest))
        counts.update(zip(keys, boundary.native(store).count_quads_many(keys), strict=True))
        for pat in rest:
            pat.set_count(counts[pat.n3])
    else:
        for pat in rest:
            pat.set_count(matching._count_pattern(store, pat, counts))
            if pat.estimate == 0:
                return len(counts) - before
    return len(counts) - before


@dataclass(slots=True)
class _Plan:
    """What the steps of a plan share (:func:`_solve`).

    ``counts`` holds the planning counts made and ``memo`` the patterns
    matched whole, so neither is made twice; ``stats`` is the BGP's.
    ``tuples`` are the tuple conjuncts still pending, ``views`` the parsed
    terms shared with the FILTER that pushed them, and ``applied`` those a
    step has settled: every row passes them (``Relation.applied``).
    ``counted`` names the variables an aggregate reads, where it only counts
    the rows (:func:`_probe_count_step`). ``streams`` says the last step may
    stream (tier 1): the relation of a group is held, to be joined. ``order``
    lists the patterns joined so far, by index, and ``steps`` counts the
    steps made, the seed's match the first."""

    store: Any
    stats: _BgpStats
    counts: dict[tuple, int] = field(default_factory=dict)
    memo: dict[tuple, tuple] = field(default_factory=dict)
    tuples: tuple = ()
    views: dict | None = None
    counted: frozenset | None = None
    streams: bool = True
    applied: set[filters.Conjunct] = field(default_factory=set)
    order: list[int | None] = field(default_factory=list)
    steps: int = 0


def _join_incremental_bgp(
    store,
    patterns,
    stats: _BgpStats,
    pushed: Pushed = NOTHING,
    finishable=False,
    triples=(),
    counted=None,
) -> Relation:
    """A BGP of several patterns: seeded with the smallest and extended a
    step at a time, no step over ``SETTINGS.pair_budget`` (:func:`_solve`).

    The patterns no step fits are rdflib's to finish per row of the relation
    so far — the relation's ``rest``, their ``triples``
    (:func:`_finish_with_rdflib`) — where its ``evalBGP`` evaluates them as
    the block would: the relation goes straight to the emitter
    (``finishable``, which the caller grants only in the active graph) and
    no FILTER conjunct was pushed into the patterns, which it would not
    apply. Otherwise the block goes back to rdflib
    (``NotImplementedError``).

    Under an aggregate that reads only the variables ``counted`` names, a
    last step that would probe a pattern binding none of them first tries
    to count its probes instead (:func:`_probe_count_step`): the relation
    returned then weighs its rows (``Relation.weights``).
    """
    plan = _Plan(store, stats, tuples=pushed.tuples, views=pushed.views, counted=counted)
    rel, left = _solve(plan, patterns)
    if left:
        if not finishable or pushed.per_var or pushed.tuples:
            raise NotImplementedError
        rel.rest = tuple(triples[patterns.index(pat)] for pat in left)
    rest = [pat.index for pat in left]
    _trace_plan_complete(len(patterns), plan.order + rest, stats, rest)
    if plan.applied:
        rel.applied = frozenset(plan.applied)
    return rel


def _solve(plan: _Plan, patterns: list[Pattern]) -> tuple[Relation, list[Pattern]]:
    """The patterns joined with each other, and those left out because no
    step fits them in ``SETTINGS.pair_budget``.

    The patterns are counted before anything is matched, in static rank
    order up to the first zero — the scans together, in one concurrent
    native batch, when there are enough of them (:func:`_count_patterns`) —
    so a counted pattern that selects nothing ends the plan before any
    match. A pattern sharing a variable with one of at most ``SETTINGS.probe_fanout``
    rows is left uncounted until its step, where it is counted only up to
    ``running * SETTINGS.probe_fanout + 1`` rows: a count that reaches the cap is
    large, and probes. The smallest counted pattern is the seed, and each
    step (:func:`_step`) joins more of them to the relation so far, until all
    are joined, the relation runs empty or no step fits.
    """
    clock = trace.stopwatch()
    if any(pat.unsatisfiable for pat in patterns):
        # A literal bound into subject or predicate position, or a keep that
        # admits no code (IRIs the dictionary lacks, an empty ``IN`` list, a
        # range no term lies in): the block is empty whatever the other
        # patterns count.
        for pat in patterns:
            pat.set_count(0)
    else:
        plan.stats.estimate_calls += _count_patterns(plan.store, patterns, plan.counts)
    plan.stats.native_ns += clock()
    # A pattern left uncounted (next to a small one, or past a zero count)
    # ranks last.
    left = sorted(patterns, key=lambda pat: (pat.size, matching._pattern_static_rank(pat)))
    if left[0].estimate == 0:
        return _no_rows((), patterns), []
    rel = _after_step(plan, _seed(plan, left.pop(0)), left)
    while left and rel.nrows:
        step = _step(plan, rel, left)
        if step is None:
            return rel, left
        rel, joined = step
        left = [pat for pat in left if pat not in joined]
        if rel.pieces is None:
            rel = _after_step(plan, rel, left)
    if left:
        # The relation ran empty before these patterns were joined.
        plan.order += [pat.index for pat in left]
        rel = _no_rows(rel.schema, left)
    return rel, []


def _no_rows(schema: tuple, patterns) -> Relation:
    """An empty relation: it still names every variable, those of ``schema``
    and those of the patterns, which no column carries."""
    for pat in patterns:
        schema += tuple(v for v in pat.varpos if v not in schema)
    return Relation.from_rows(schema, [])


def _seed(plan: _Plan, pat: Pattern) -> Relation:
    """The relation a plan starts from: the match of ``pat``, restricted. It
    works on a copy, as a step does (:func:`_join_pattern`)."""
    seed = pat.copy()
    calls, native_ns = matching._match_resolved_pattern(plan.store, seed, plan.memo)
    plan.stats.initial_calls += calls
    plan.stats.native_ns += native_ns
    rel = matching.restricted(plan.store, seed, (), plan.stats)
    trace.event(
        "bgp_seed_complete",
        execution_index=plan.steps,
        original_pattern_index=seed.index,
        cardinality_source="matched",
        estimated_rows=seed.estimate,
        matched_rows=seed.nrows,
        native_call_count=calls,
        native_match_ns=native_ns,
    )
    plan.order.append(seed.index)
    plan.steps += 1
    return rel


def _step(plan: _Plan, rel: Relation, left: list[Pattern]) -> tuple[Relation, list[Pattern]] | None:
    """The next step of a plan: the relation joined with one of the patterns
    ``left``, or with a group of them, and the patterns joined; ``None``
    where nothing fits in ``SETTINGS.pair_budget``.

    A pattern whose step is over the budget (:func:`_join_pattern`) is put
    back and the next one is tried (:func:`_candidates`): once that one has
    dropped rows, the first may fit. Where no pattern fits alone, patterns
    it shares other variables with may still drop most of its rows: each
    group of them (:func:`_groups`) is joined on its own first
    (:func:`_join_group`). The step that completes records the patterns it
    was reordered around."""
    put_back: list[Pattern] = []
    for pat, link in _candidates(plan, rel, left):
        streams = plan.streams and len(left) == 1
        joined = _join_pattern(plan, rel, pat, link, put_back, streams)
        if joined is not None:
            return joined, [pat]
        put_back.append(pat)
    for group in _groups(rel, left, put_back):
        streams = plan.streams and len(left) == len(group)
        joined = _join_group(plan, rel, group, put_back, streams)
        if joined is not None:
            return joined, group
    return None


def _candidates(
    plan: _Plan, rel: Relation, left: list[Pattern]
) -> Iterator[tuple[Pattern, "_EqualityLink | None"]]:
    """The patterns a step tries to join to the relation, in order: of those
    sharing a variable with it the smallest, or ahead of it one whose
    variables the relation all binds (:func:`_next_pattern`), an uncounted
    pattern last. With none sharing one, the first that an equality conjunct
    links to the relation, with that link (:func:`_equality_link`), else the
    first: a cross product."""
    linked = [pat for pat in left if any(v in rel.schema for v in pat.varpos)]
    if not linked:
        yield _equality_link(plan.store, rel, left, plan.tuples)
    while linked:
        pat = _next_pattern(plan, rel, linked)
        linked.remove(pat)
        yield pat, None


def _join_pattern(
    plan: _Plan, rel: Relation, pat: Pattern, link: "_EqualityLink | None", put_back, streams: bool
) -> Relation | None:
    """A step that joins one pattern to the relation; ``None`` where every
    way passes ``SETTINGS.pair_budget``.

    When the relation is more than ``SETTINGS.probe_fanout`` times smaller
    than the pattern's count (:attr:`Pattern.fanout`), the step joins the
    pattern per row of the relation: it re-probes it natively per row
    (``_probe_join``) where each probe is a point lookup
    (``OpenFile.point_lookup``), and where each would scan the store it
    matches the pattern once, narrowed to the codes the relation binds its
    shared variables to (a keep-scan, :func:`_keep_scan`). Any other pattern
    is matched once. A matched pattern is hash-joined — columnar while the
    shapes allow, as rows otherwise. A pattern's native keep narrows it on
    whichever path it takes; its deferred per-variable restrictions apply to
    the variables the relation does not bind yet: a variable already bound
    was restricted by the pattern that bound it, and the join keeps its rows
    to those codes. Before the join, a tuple conjunct the relation binds all
    but one variable of may become a restriction of the pattern binding that
    one (:func:`_specialize_tuple_conjuncts`); where it narrows what the step
    reads, the pattern is counted again and the step planned at those rows.

    A way is over the budget — its pairs, counted once the product of its
    two sides passes the budget, are more than the budget, a keep-scan's
    match passes it, or a probe step's rows pass a quarter of it — is traced
    as ``bgp_over_budget`` and is not built. A probe step over its tally is
    planned again, as a keep-scan. The BGP's last step (``streams``), where it
    shares a variable, streams instead (:func:`_streamed_step`): the relation
    returned is its pieces, gathered as they are pulled. Such a step whose pattern
    counts more rows than the budget and than the relation, or whose
    keep-scan came back over the budget, streams without reading the pattern
    whole: it reads it in chunks narrowed by its native keep
    (:func:`_read_in_chunks`), which a pattern that needs its whole columns
    cannot be (:func:`_chunkable`).

    The step works on a copy of its pattern, so one over the budget leaves
    the pattern as it was planned — unread, its keep and deferred
    restrictions its own, the tuple conjuncts specialized onto the copy
    still pending — for a later step; its match, if it was read whole, stays
    in the memo."""
    store, stats, running = plan.store, plan.stats, rel.nrows
    # What the step joins the pattern to: the relation, which, over an
    # equality link, binds the pattern's variable to the codes it binds the
    # other to.
    left = rel if link is None else relation._with_copy(rel, link.bound, link.var)
    shared = [v for v in pat.varpos if v in left.schema]
    elapsed = trace.stopwatch()
    _count_for_step(plan, pat, running)
    work = pat.copy()
    done = _specialize_tuple_conjuncts(store, work, left, plan.tuples) if plan.tuples else []
    if work.nkeep is not pat.nkeep and (work.unsatisfiable or matching._counts_keep(store, work)):
        # A band narrowed what the step reads: planned at those rows.
        count_at_step(store, work, running, plan.counts, stats)
    step = _JoinStep(plan.steps, work, running, len(shared))
    if link is not None:
        step.equated = [str(link.bound), str(link.var)]
        done.append(link.conjunct)
    for tier in _tiers(store, left, work, shared, streams, plan.counted):
        joined = tier(store, left, work, plan.memo, step, stats)
        if joined is not None:
            break
    else:
        return None
    if done:
        # Every row the step made passes these.
        plan.applied.update(done)
        plan.tuples = tuple(c for c in plan.tuples if c not in plan.applied)
    plan.order.append(pat.index)
    plan.steps += 1
    _trace_join_step(step, joined, put_back, elapsed())
    return joined


def _groups(rel: Relation, left: list[Pattern], put_back: list[Pattern]) -> Iterator[list[Pattern]]:
    """The groups of several patterns that could join each other before the
    relation: each of those ``put_back`` with every pattern of ``left`` it is
    linked to, directly or through others, by variables the relation does not
    bind. Patterns only the relation links would make their product."""
    left = list(left)
    for pat in put_back:
        if pat not in left:
            continue
        group, linked = [], [pat]
        while linked:
            group += linked
            left = [other for other in left if other not in linked]
            new = {v for member in linked for v in member.varpos if v not in rel.schema}
            linked = [other for other in left if not new.isdisjoint(other.varpos)]
        if len(group) > 1:
            yield group


def _join_group(
    plan: _Plan, rel: Relation, group: list[Pattern], put_back, streams: bool
) -> Relation | None:
    """A step that joins the patterns of ``group`` with each other, by a plan
    of their own (:func:`_solve`), and the relation with what they make, on
    every variable the two share; ``None`` where one or the other passes
    ``SETTINGS.pair_budget``. The BGP's last step (``streams``), where it
    shares a variable, streams instead (:func:`streaming._streamed_join`).

    The group's plan shares the counts, the matches and the statistics. The
    tuple conjuncts stay with the BGP's: pending, for a later step or for
    the FILTER that pushed them."""
    own = _Plan(plan.store, plan.stats, plan.counts, plan.memo, streams=False, steps=plan.steps)
    right, left_out = _solve(own, group)
    if left_out:
        return None
    elapsed = trace.stopwatch()
    shared = sum(v in rel.schema for v in right.schema)
    step = _JoinStep(own.steps, group[0], rel.nrows, shared)
    step.group = own.order
    step.match_rows = step.restricted_rows = right.nrows
    sides = relation._columnar_sides(rel, right)
    step.strategy = relation._hash_kind(*sides)
    joined = _hash_join_step(*sides, step)
    if joined is None:
        if not streams or not shared:
            return None
        step.strategy, step.feed = "stream", "slices"
        schema, pieces = streaming._streamed_join(*sides)
        joined = Relation(schema, None, None, 0, pieces=pieces)
    plan.order += own.order
    plan.steps = own.steps + 1
    _trace_join_step(step, joined, [pat for pat in put_back if pat not in group], elapsed())
    return joined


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


def _after_step(plan: _Plan, rel: Relation, left: list[Pattern]) -> Relation:
    """What follows the seed and every completed step: the ablation's term
    round trip (``VORTEX_RDF_DECODE_EACH_STEP``,
    :func:`relation._decode_each_step`), then the mid-join prune
    (:func:`_prune_early`) by the tuple conjuncts still pending."""
    if SETTINGS.decode_each_step:
        rel = relation._decode_each_step(plan.store, rel)
    rel, plan.tuples = _prune_early(plan.store, rel, plan.tuples, left, plan.views)
    return rel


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


def _next_pattern(plan: _Plan, rel: Relation, linked: list[Pattern]) -> Pattern:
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
        cost = _rows_read(plan, first, running) + running
        for pat in later:
            if _rows_read(plan, pat, running) <= cost:
                return pat
    return first


def _rows_read(plan: _Plan, pat: Pattern, running: int) -> float:
    """What a step that joins ``pat`` to ``running`` rows reads, in rows: the
    pattern whole (:attr:`Pattern.size`), or a probe a row, each at the cost
    of ``SETTINGS.probe_fanout`` rows, whichever is less (:func:`step_rule`)."""
    _count_for_step(plan, pat, running)
    return min(pat.size, running * SETTINGS.probe_fanout)


def _count_for_step(plan: _Plan, pat: Pattern, running: int) -> None:
    """Count ``pat`` as far as a step that joins it to ``running`` rows needs
    (:func:`count_at_step`), where its count does not say as much: the plan
    left it uncounted, next to a pattern of at most ``SETTINGS.probe_fanout``
    rows, or the count stopped short, made for fewer rows than these."""
    if pat.estimate is None or (pat.estimate_capped and pat.estimate <= running * pat.fanout):
        count_at_step(plan.store, pat, running, plan.counts, plan.stats)


def count_at_step(
    store, pat: Pattern, running: int, counts: dict, stats: _BgpStats | None = None
) -> None:
    """Count ``pat`` at the step that joins it to a relation of ``running``
    rows — a pattern the plan left uncounted, a step's copy that a tuple
    conjunct narrowed, or a block's one-pattern side — only as far as the
    probe-or-match decision (:func:`step_rule`) needs: up to ``running *
    pat.fanout + 1``, an answer at that cap a lower bound
    (:attr:`Pattern.estimate_capped`). The count is the pattern's, kept
    whether or not the step completes, and is booked on ``stats`` when
    given."""
    clock = trace.stopwatch()
    limit = running * pat.fanout + 1
    pat.set_count(matching._count_pattern(store, pat, counts, limit=limit), limit)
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
