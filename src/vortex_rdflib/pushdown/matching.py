"""One triple pattern (:class:`Pattern`): resolved against the context into
a quad pattern, narrowed by the keeps its FILTER conjuncts are, counted
and matched natively, restricted by the conjuncts that are not keeps, and
read as a relation.
"""

import math
from array import array
from collections.abc import Generator, Iterable
from contextlib import closing
from dataclasses import dataclass, field, replace

from rdflib.term import BNode, URIRef, Variable
from vortex_rdf import U64Column

from .. import boundary, filters, keeps, trace, union
from ..code_columns import equal_rows
from ..nodes import term_class
from ..settings import SETTINGS
from . import relation
from .relation import Relation

#: vortex-rdf's names for a quad's four positions.
_COLUMNS = ("s", "p", "o", "g")

#: How many rows of a pattern that repeats a variable are read and compared
#: for the cost of joining one row of another: 3 ns against 25 where the
#: comparison is native.
REPEATED_ROWS_PER_ROW = 8 if hasattr(U64Column, "equal_rows") else 1


@dataclass(slots=True, eq=False)
class Pattern:
    """One triple pattern of a block, resolved against the context
    (:func:`_pattern_terms`), and what planning and matching learn about it.

    Its resolution is fixed when it is made. ``n3`` is the quad pattern the
    native layer matches: each bound position's dictionary code where the
    store reads term codes — the form vortex-rdf answers without parsing a
    term — else its N-Triples spelling, ``None`` where it is open; the
    fourth is the graph. ``varpos`` maps each variable-like term to the
    position(s) it takes, ``positions`` lists those positions in order, and
    ``repeats`` says some variable takes two (``?x :p ?x``, whose match holds
    only the rows where they agree, :func:`variable_chunks`). ``index`` is
    its place in the BGP, ``None`` outside one. ``distinct`` says it is
    matched in the union over every graph of a store where some triple is in
    several, so its match is made a set of triples
    (:func:`union.distinct_rows`).
    ``unsatisfiable`` says no quad can match (a literal in subject or
    predicate position, a term the dictionary lacks or the parser rejects, a
    keep left empty); one found so at resolution keeps ``n3`` spelled.

    ``nkeep`` narrows its native match per position
    (:mod:`vortex_rdflib.keeps`); ``deferred`` maps variables to the conjuncts
    still to be evaluated over the codes the pattern brings. Both mappings
    are replaced when they change, never mutated (:func:`_set_native_keep`),
    so a keep taken before stays whole and a copy (:meth:`copy`) shares them
    safely.

    Planning sets ``estimate`` (:meth:`set_count`): its count, ``None`` while
    uncounted, a lower bound when it stopped at ``estimate_limit``
    (``estimate_capped``), an upper bound for a pattern that repeats a
    variable, whose every quad is counted. A match sets ``cols`` — the raw
    code columns, ``None`` at a position nothing reads; ``None`` while unread
    — and ``nrows`` (:meth:`set_match`).

    Identity is the pattern's: two patterns that read alike are still two.
    """

    n3: tuple
    varpos: dict
    unsatisfiable: bool = False
    index: int | None = None
    distinct: bool = False
    nkeep: dict = field(default_factory=dict)
    deferred: dict = field(default_factory=dict)
    estimate: int | None = None
    estimate_limit: int | None = None
    cols: tuple | None = None
    nrows: int = 0
    repeats: bool = field(init=False)
    positions: tuple = field(init=False)

    def __post_init__(self) -> None:
        self.n3 = tuple(self.n3)
        # Each position holds one term, so a variable repeats exactly when
        # the variables hold more positions than there are variables.
        positions = [idx for pos in self.varpos.values() for idx in pos]
        self.repeats = len(positions) > len(self.varpos)
        self.positions = tuple(sorted(positions))

    @property
    def fanout(self) -> int:
        """How many of the pattern's rows cost as much to read as one probe:
        ``SETTINGS.probe_fanout``, and ``REPEATED_ROWS_PER_ROW`` times as many
        of a pattern that repeats a variable."""
        return SETTINGS.probe_fanout * (REPEATED_ROWS_PER_ROW if self.repeats else 1)

    @property
    def size(self) -> float:
        """What reading the pattern whole costs, in rows of a pattern that
        repeats no variable: its count, a ``REPEATED_ROWS_PER_ROW``-th of it
        where it repeats one, and no end of them while it is uncounted."""
        if self.estimate is None:
            return math.inf
        return self.estimate / REPEATED_ROWS_PER_ROW if self.repeats else self.estimate

    @property
    def estimate_capped(self) -> bool:
        """Whether the count stopped at its limit, and is a lower bound."""
        limit = self.estimate_limit
        return limit is not None and self.estimate is not None and self.estimate >= limit

    def set_count(self, estimate: int, limit: int | None = None) -> None:
        """Hold a planning count, with the limit it was made under."""
        self.estimate, self.estimate_limit = estimate, limit

    def set_match(self, cols: tuple, nrows: int) -> None:
        """Hold a match: its columns and row count."""
        self.cols, self.nrows = cols, nrows

    def copy(self) -> "Pattern":
        """A copy for a join step to work on. The mappings a step changes
        (``nkeep``, ``deferred``) are replaced when they change, never
        mutated, so the copy may share them."""
        return replace(self)

    def clear_match(self) -> None:
        """Let go of the match: the pattern is unread again."""
        self.cols, self.nrows = None, 0


def _pattern_static_rank(pat: Pattern) -> tuple:
    """A pattern's likely selectivity from its shape alone — more bound
    positions first, then repeated variables, then query order. It breaks
    ties between equal counts; the counts themselves decide the plan."""
    n3 = pat.n3
    repeated = sum(len(pos) - 1 for pos in pat.varpos.values())
    return (-sum(value is not None for value in n3), -repeated, pat.index or 0)


def _pattern_key(pat: Pattern) -> tuple:
    """What a pattern's native match is memoized by: the resolved quad
    pattern, the positions its variables repeat and its native keep (two
    triples resolving to the same quad share a match only when they repeat
    alike and are narrowed alike; the patterns of one block share one scope,
    so a distinct match only ever meets another). A code column stands in
    the key itself, compared by identity: the key holds it, so no later
    column can take its place while the memo keeps the entry."""
    nkeep = pat.nkeep
    if not nkeep and not pat.repeats:
        return pat.n3
    narrowing = tuple(sorted((position, keeps.key(keep)) for position, keep in nkeep.items()))
    repeated = tuple(tuple(positions) for positions in pat.varpos.values() if len(positions) > 1)
    return (*pat.n3, repeated, narrowing)


def _count_pattern(store, pat: Pattern, counts: dict, limit: int | None = None) -> int:
    """A planning count: the number of quads a resolved pattern selects,
    from ``count_quads`` — the row selection's size, a fraction of a match's
    cost, and no columns — memoized in ``counts`` across the patterns of one
    block. Zero for an unsatisfiable pattern. A ``distinct`` pattern's quads
    bound its triples. With ``limit`` the count stops there: an answer that
    reaches it is a lower bound, which is never memoized as the count. An
    answer is :func:`_exact_count`'s.

    A pattern's native keep narrows the count where :func:`_counts_keep`
    says, memoized under the pattern and its keep (:func:`_pattern_key`).
    Elsewhere the quad pattern is counted alone.

    With ``SETTINGS.count_order`` off (``VORTEX_RDF_COUNT_ORDER=0``) nothing
    is counted: the answer is the pattern's static estimate.
    """
    if pat.unsatisfiable:
        return 0
    if not SETTINGS.count_order:
        return _static_estimate(pat)
    kept = bool(pat.nkeep) and _counts_keep(store, pat)
    key = _pattern_key(pat) if kept else pat.n3
    n = counts.get(key)
    if n is None:
        keep = pat.nkeep if kept else None
        n = boundary.native(store).count_quads(*pat.n3, **_narrowing(keep, limit))
        if limit is None or n < limit:
            counts[key] = n
    return n


def _counts_keep(store, pat: Pattern) -> bool:
    """Whether :func:`_count_pattern` narrows a pattern's count by its
    native keep: where the native layer settles the keep without testing the
    pattern's rows one by one — a bound subject's rows, or a run of the
    ``secondary-by-copy`` index that no subject range narrows (a subject
    range tests the run's every row, vortex-rdf/vortex-rdf#326). Elsewhere
    the keep is tested on each row that a scan, or a run read by reference,
    reaches: BSBM BI Q7's ``FILTER NOT EXISTS`` counts a country keep 47
    times an instance, which a copy run counts in 15 µs, a run read by
    reference in 50 µs and a scan in 1–1.6 ms only up to the planner's
    small/large split, a lower bound that changed no plan."""
    opened = store._opened()
    if pat.n3[0] is None and 0 in pat.nkeep and not isinstance(pat.nkeep[0], U64Column):
        return False
    return opened.point_lookup(pat.n3) and not opened.reads_by_reference(pat.n3)


def _exact_count(store, pat: Pattern) -> int:
    """The rows a resolved pattern's match holds, as an answer: its quads
    narrowed by its native keep (``count_quads``, no columns), or a
    ``distinct`` pattern's match made a set (:func:`_match_resolved_pattern`,
    which leaves the pattern holding it). Zero for an unsatisfiable
    pattern."""
    if pat.unsatisfiable:
        return 0
    if pat.distinct:
        _match_resolved_pattern(store, pat)
        return pat.nrows
    return boundary.native(store).count_quads(*pat.n3, **_narrowing(pat.nkeep))


def _static_estimate(pat: Pattern) -> int:
    """``VORTEX_RDF_COUNT_ORDER=0``: a planning estimate from the pattern's bound positions alone,
    in place of a native count — fewer rows for more bound positions, and never few enough that a
    connected step matches rather than probes (rdflib's nested loop)."""
    return 1 << (62 - 8 * sum(value is not None for value in pat.n3))


def _narrowing(keep=None, limit=None) -> dict:
    """The keyword narrowing of a native count or match: a non-empty keep,
    a limit — only what is set."""
    narrowing: dict = {}
    if keep:
        narrowing["keep"] = keep
    if limit is not None:
        narrowing["limit"] = limit
    return narrowing


def _match_resolved_pattern(store, pat: Pattern, memo=None, limit=None) -> tuple[int, int]:
    """One native match for a resolved pattern, narrowed by its native keep:
    sets its match (:meth:`Pattern.set_match`). Returns the
    native calls made (0 when ``memo`` — keyed by :func:`_pattern_key` —
    already held the columns, or the pattern is unsatisfiable) and the time
    they took when tracing. ``limit`` takes only the first rows of the
    match, in the order an unlimited match returns them (see
    :func:`_limit_reaches_match`); a limited match neither reads nor fills
    the memo. A ``distinct`` pattern's match is made a set of triples, unless
    the limit cut it: a cut match keeps its rows, so its caller can tell it
    was cut by its ``limit`` rows (:func:`_keep_scan` drops one). Of a
    pattern that repeats a variable, match and limit are the rows where the
    variable's positions agree (:func:`_match_repeated`).

    Only the columns are shared through the memo, as read-only views;
    ``varpos`` stays per pattern, since two triples matching the same rows
    still bind different variables.
    """
    then = trace.stopwatch()
    if pat.unsatisfiable:
        pat.set_match((), 0)
        return 0, 0
    key = _pattern_key(pat)
    cols = memo.get(key) if memo is not None and limit is None else None
    calls = 0
    if cols is None:
        cols = (_match_repeated if pat.repeats else _match_whole)(store, pat, limit)
        if memo is not None and limit is None:
            memo[key] = cols
        calls = 1
    pat.set_match(cols, len(cols[pat.positions[0] if pat.repeats else 0]))
    return calls, then()


def _match_whole(store, pat: Pattern, limit: int | None) -> tuple:
    """:func:`_match_resolved_pattern`'s columns from one ``match_codes``."""
    native = boundary.native(store)
    if pat.nkeep or limit is not None:
        cols = native.match_codes(*pat.n3, **_narrowing(pat.nkeep, limit))
    else:
        cols = native.match_codes(*pat.n3)
    if cols is None:
        raise NotImplementedError
    cut = limit is not None and len(cols[0]) >= limit
    return union.distinct_rows(cols) if pat.distinct and not cut else cols


def _match_repeated(store, pat: Pattern, limit: int | None) -> tuple:
    """:func:`_match_resolved_pattern`'s columns of a pattern that repeats a
    variable: the rows of its chunks (:func:`variable_chunks`), usually few
    of those its predicate has, gathered up to ``limit``. Every position a
    variable takes holds the variable's column; a constant's holds
    ``None``."""
    gathered = [array("Q") for _ in pat.varpos]
    with closing(variable_chunks(store, pat)) as chunks:
        for chunk in chunks:
            for codes, col in zip(gathered, chunk, strict=True):
                codes.frombytes(memoryview(col))
            if limit is not None and len(gathered[0]) >= limit:
                break
    cols: list = [None] * len(_COLUMNS)
    for positions, codes in zip(pat.varpos.values(), gathered, strict=True):
        column = U64Column(memoryview(codes)[:limit])
        for position in positions:
            cols[position] = column
    return tuple(cols)


def variable_chunks(store, pat: Pattern) -> Generator[tuple[U64Column, ...], None, None]:
    """A resolved pattern's match, narrowed by its native keep, in chunks of
    at most ``SETTINGS.piece_rows`` rows: one column a variable, in the order
    of ``varpos``. The read is opened here, so a store that cannot serve it
    raises ``NotImplementedError`` while the query is planned.

    Of a pattern that repeats a variable, a chunk keeps the rows that hold
    one code at every position the variable takes (:func:`_agreeing`). A
    ``distinct`` pattern's chunks are made a set of triples: every column is
    a variable's, and the rows of one triple, which come together, differ
    only in the graph, which no variable is."""
    positions = [position for taken in pat.varpos.values() for position in taken]
    chunks = boundary.native(store).match_code_chunks(
        *pat.n3,
        columns=[_COLUMNS[position] for position in positions],
        batch_rows=SETTINGS.piece_rows,
        **_narrowing(pat.nkeep),
    )
    if chunks is None:
        raise NotImplementedError
    agreeing = _agreeing(chunks, pat.varpos)
    return union.distinct_chunks(agreeing, range(len(pat.varpos))) if pat.distinct else agreeing


def _agreeing(chunks: Iterable[tuple], varpos: dict) -> Generator[tuple, None, None]:
    """The rows of each chunk that hold one code at every position of each
    variable — all of them where no variable repeats — as one column a
    variable: vortex-rdf compares the columns, so no row that differs becomes
    a Python object. A chunk has a column for every position of ``varpos``,
    variable by variable. The chunks are closed however these end: exhausted,
    failed or closed."""
    firsts: list[int] = []
    pairs: list[tuple[int, int]] = []
    for positions in varpos.values():
        first = len(firsts) + len(pairs)
        firsts.append(first)
        pairs += [(first, first + later) for later in range(1, len(positions))]
    try:
        for cols in chunks:
            for first, later in pairs:
                rows = equal_rows(cols[first], cols[later])
                cols = tuple(col.take(rows) for col in cols)
            yield tuple(cols[first] for first in firsts)
    finally:
        close = getattr(chunks, "close", None)
        if close is not None:
            close()


def _limit_reaches_match(pat: Pattern) -> bool:
    """Whether a single pattern's rows are its native match's rows one for
    one, in the match's own order — so a LIMIT may stop the match itself.

    Nothing may be left to drop in Python: a deferred conjunct. The native
    layer windows a match, a kept one too, in the order the whole match comes
    in, which is the order rdflib sees through ``triples()``: a secondary
    index's own order for a pattern a by-copy index serves, else base order.
    A ``distinct`` pattern's rows are its match's made a set, so a limit on
    the match would cut short the rows it keeps. A pattern that repeats a
    variable is no native match: its chunks are read until the rows they
    keep, each triple once, reach the limit (:func:`_match_repeated`).
    """
    return not pat.deferred and (pat.repeats or not pat.distinct)


def _pattern_terms(ctx, store, s, p, o, scope, index: int | None = None) -> Pattern:
    """Resolve one triple pattern against the context, without matching:
    the :class:`Pattern` of its positions as dictionary codes (:func:`_coded`;
    N-Triples strings while the store reads no codes; ``None`` where
    variable), the position(s) each variable-like term occupies, and
    whether it can match at all.

    ``n3`` is a *quad* pattern: its fourth position comes from ``scope`` —
    the graph the context has made active, the graph a ``GRAPH <iri>`` names,
    or the wildcard when a ``GRAPH ?g`` binds the graph instead. In that last
    case the graph variable takes position 3 in ``varpos``, so it is an
    ordinary variable of the relation, bound from the match's fourth column.
    """
    for term in (s, p, o):
        # RDF-star quoted triples (or anything else exotic) in a pattern
        # position: not supported here, use the default evaluator.
        if term_class(term) is None:
            raise NotImplementedError
    rs, rp, ro = ctx[s], ctx[p], ctx[o]
    to_n3 = store._node_to_n3
    n3 = (to_n3(rs), to_n3(rp), to_n3(ro), scope.n3)

    # rdflib joins can propagate a literal into subject or predicate
    # position; that pattern is unsatisfiable, not an error. So is one that
    # names a term no quad holds (the graph's name included): one the
    # dictionary lacks, or vortex-rdf's parser refuses.
    unsatisfiable = (rs is not None and term_class(rs) not in (URIRef, BNode)) or (
        rp is not None and term_class(rp) is not URIRef
    )
    if not unsatisfiable:
        if store._opened().codes is None:
            unsatisfiable = boundary.any_refused(store, n3)
        else:
            coded = _coded(store, n3)
            unsatisfiable = coded is None
            if coded is not None:
                n3 = coded

    varpos: dict = {}
    for idx, (term, value) in enumerate(zip((s, p, o), (rs, rp, ro), strict=True)):
        if value is None:
            varpos.setdefault(term, []).append(idx)

    if scope.var is not None:
        varpos.setdefault(scope.var, []).append(3)

    distinct = scope.n3 is None and scope.var is None and store._union_has_repeats()
    pat = Pattern(n3, varpos, unsatisfiable, index=index, distinct=distinct)
    if scope.var is not None:
        _exclude_default_graph(store, pat)
    return pat


def _coded(store, n3: tuple) -> tuple | None:
    """``n3`` with each bound position's dictionary code in place of its
    spelling, or ``None`` when one names a term no quad holds: the
    dictionary lacks it, or vortex-rdf's parser refuses it
    (:func:`boundary.code_of`). The query looks each spelling up once
    (``QueryTerms.encode``)."""
    known = store._terms().encode
    coded = []
    for spelling in n3:
        if spelling is None:
            coded.append(None)
            continue
        if spelling not in known:
            known[spelling] = boundary.code_of(store, spelling)
        code = known[spelling]
        if code is None:
            return None
        coded.append(code)
    return tuple(coded)


def resolve(ctx, store, triple, scope, var_preds=None, index: int | None = None) -> Pattern:
    """``triple`` resolved (:func:`_pattern_terms`), with the conjuncts of
    ``var_preds`` over its variables (:func:`restrict`)."""
    pat = _pattern_terms(ctx, store, *triple, scope=scope, index=index)
    if var_preds:
        restrict(store, pat, var_preds)
    return pat


def restrict(store, pat: Pattern, var_preds) -> None:
    """Give a resolved pattern the conjuncts of ``var_preds`` over its
    variables (:func:`filters.native.native_restriction`): what the order of
    vortex-rdf's codes decides — a kind test, an IRI equality, a comparison
    with a number or a date, a test of the datatype, the language or a prefix
    — narrows its native match, at every position the variable takes, and the
    conjuncts that leaves over join those deferred to the codes the pattern
    brings (``Pattern.deferred``; :func:`_restrict_pattern`,
    :func:`_probe_join`).

    A keep drops only rows no solution holds, so it may narrow a variable
    the relation will already bind when the pattern joins. One that admits no
    code makes the pattern unsatisfiable, and nothing is counted or matched
    for it."""
    for var, positions in pat.varpos.items():
        conjuncts = var_preds.get(var)
        if not conjuncts:
            continue
        standing = store._opened().codes.kind_ranges.standing_at(positions)
        keep, rest = filters.native.native_restriction(store, conjuncts, standing)
        if keep is not None:
            for position in positions:
                _set_native_keep(pat, position, keep)
        if rest:
            pat.deferred = {**pat.deferred, var: [*pat.deferred.get(var, ()), *rest]}
        pushed = [conjunct for conjunct in conjuncts if conjunct.keep is not None]
        if pushed and trace.active() is not None:
            trace.event(
                "bgp_native_restriction",
                original_pattern_index=pat.index,
                variable=str(var),
                pushed_predicate_count=len(pushed),
                residual_predicate_count=len(rest),
                keep=None if keep is None else trace.keep_summary({positions[0]: keep}),
            )
    if any(keeps.is_empty(keep) for keep in pat.nkeep.values()):
        pat.unsatisfiable = True


def _exclude_default_graph(store, pat: Pattern) -> None:
    """Drop the default graph's rows from a pattern a ``GRAPH ?g`` scopes,
    inside its native match.

    A ``GRAPH`` clause ranges over the *named* graphs, and there is no "any
    named graph" pattern — but the default graph's empty name sorts before
    every term, so its code is 0 and the named graphs are the code range
    above it: a keep on the graph column, which matches, probes and exact
    counts apply. A file with no default-graph rows has no such code and
    needs no restriction at all.
    """
    default = store._opened().codes.default_graph_code
    if default is None:
        return
    if default != 0:
        raise NotImplementedError  # not a dictionary in byte order
    _set_native_keep(pat, 3, (1, len(store._opened().codes.term_dict)))


def _set_native_keep(pat: Pattern, position: int, keep) -> None:
    """Narrow the pattern's native match at ``position`` by ``keep``, on top
    of any keep already there. The pattern gets a new keep mapping, so one
    taken before stays whole."""
    nkeep = dict(pat.nkeep)
    if position in nkeep:
        keep = keeps.intersect([nkeep[position], keep])
    nkeep[position] = keep
    pat.nkeep = nkeep


def _keep_only(pat: Pattern, var, codes) -> None:
    """Narrow the pattern's native match to ``codes``, ascending dictionary
    codes, at every position ``var`` takes (:func:`_set_native_keep`)."""
    keep = U64Column(codes)
    for position in pat.varpos[var]:
        _set_native_keep(pat, position, keep)


def narrow_to(pat: Pattern, rel: Relation) -> None:
    """Narrow ``pat``'s native match, at every position of a variable the
    relation binds, to the dictionary codes it binds that variable to —
    a keep-scan's narrowing, for a BGP step and a block's side alike. A
    columnar body's codes are the dictionary's, read natively; a row body
    may hold a query constant outside the dictionary (a negative code), which
    joins nothing and is left out, and a variable bound to no dictionary
    code makes the pattern unsatisfiable."""
    for var in pat.varpos:
        if var not in rel.schema:
            continue
        index = rel.schema.index(var)
        if rel.cols is not None:
            codes = sorted(relation._distinct_codes(rel.cols[index]))
        else:
            assert rel.rows is not None, "a keep-scan narrows to a held body"
            codes = sorted(code for code in {row[index] for row in rel.rows} if code >= 0)
        if not codes:
            pat.unsatisfiable = True
            return
        _keep_only(pat, var, codes)


def _restrict_pattern(store, pat: Pattern, var_preds) -> None:
    """Evaluate per-variable conjuncts over the distinct codes of a matched
    pattern's columns (:func:`filters.evaluate_column`: vortex-rdf answers the
    ones with a native shape over exactly those codes) and compact the match
    to the rows that pass (:func:`_compact_pattern`), so it stays columnar and
    its real size is what a join sees."""
    if pat.nrows == 0:
        return
    traced = trace.active() is not None
    keep: dict = {}
    input_rows = pat.nrows
    records = []
    cols = pat.cols
    assert cols is not None, "a pattern is restricted once matched"
    for var, positions in pat.varpos.items():
        conjuncts = var_preds.get(var)
        if not conjuncts:
            continue
        elapsed = trace.stopwatch()
        values = set(relation._distinct_codes(cols[positions[0]]))
        distinct_binding_count = len(values)
        allowed = filters.evaluate_column(store, conjuncts, values)
        if len(allowed) < distinct_binding_count:
            keep[var] = allowed
        if traced:
            records.append(
                {
                    "variable": str(var),
                    "mode": "match",
                    **filters.restriction_counts(conjuncts),
                    "distinct_binding_count": distinct_binding_count,
                    "allowed_binding_count": len(allowed),
                    "elapsed_ns": elapsed(),
                }
            )
    if keep:
        _compact_pattern(pat, keep)
    for record in records:
        trace.event(
            "bgp_restriction_complete",
            original_pattern_index=pat.index,
            input_rows=input_rows,
            output_rows=pat.nrows,
            **record,
        )


def _compact_pattern(pat: Pattern, keep: dict[Variable, set[int]]) -> None:
    """Keep only the matched rows whose code at each variable of ``keep`` is
    in that variable's allowed set, with the native kernels: ``join_indices``
    pairs the variable's column with the allowed codes, an ascending column of
    unique codes, so a row appears at most once and the rows come in the
    nested-loop order of the join, which is row order; ``take`` then gathers
    every column a variable reads by those rows. A repeated variable is tested
    at its first position: its others hold the same column. The columns of
    constant positions are dropped (``None``): nothing reads them."""
    varpos = pat.varpos
    positions = pat.positions
    if not positions:
        return
    matched = pat.cols
    assert matched is not None, "a pattern is compacted once matched"
    columns = {idx: relation._native_column(matched[idx]) for idx in positions}
    for var, allowed in keep.items():
        if not allowed:
            columns = {idx: U64Column([]) for idx in positions}
            break
        rows, _ = columns[varpos[var][0]].join_indices(U64Column(sorted(allowed)))
        if len(rows) != len(columns[positions[0]]):
            columns = {idx: column.take(rows) for idx, column in columns.items()}
    pat.cols = tuple(columns.get(idx) for idx in range(4))
    pat.nrows = len(columns[positions[0]])


def restricted(store, pat: Pattern, bound, stats=None) -> Relation:
    """A matched pattern as the relation it joins with: its deferred
    per-variable restrictions applied over the variables not in ``bound`` —
    the relation it is about to join, which restricted its own — compacting
    it natively to the rows that pass (:func:`_restrict_pattern`), so its
    real size, not the match's, is what the join sees. Their time is booked
    on ``stats`` (``restriction_ns``) when given."""
    clock = trace.stopwatch()
    pending, pat.deferred = pat.deferred, {}
    if pending:
        pending = {v: conjuncts for v, conjuncts in pending.items() if v not in bound}
    if pending:
        _restrict_pattern(store, pat, pending)
    if stats is not None:
        stats.restriction_ns += clock()
    return _rel_from_pattern(pat)


def _rel_from_pattern(pat: Pattern) -> Relation:
    """A matched pattern as a relation — columnar, its zero-copy views the
    body; nothing is copied into Python objects until rows are consumed.

    An empty match still names its variables, so the operators above can pad
    or project by schema. A ground pattern has no bindings: one (empty) row
    per match, so a ground pattern that matches nothing still eliminates all
    solutions.
    """
    schema = tuple(pat.varpos)
    if pat.nrows == 0 or not schema:
        return Relation.from_rows(schema, [()] * pat.nrows)
    matched = pat.cols
    assert matched is not None, "a pattern becomes a relation once matched"
    cols = tuple(memoryview(matched[pos[0]]).cast("Q") for pos in pat.varpos.values())
    return Relation(schema, cols, None, pat.nrows)
