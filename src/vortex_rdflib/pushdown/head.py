"""The head above a block — ``Project``, ``Distinct``, ``OrderBy`` and
``Slice``, and the computed numbers a sort reads or makes — applied to its
code-space relation (:func:`_eval_head`), and ``ASK`` over a block
(:func:`_eval_ask`): one pattern counted, or one row pulled.
"""

import heapq
from collections.abc import Iterator
from dataclasses import dataclass, replace
from itertools import islice
from operator import itemgetter

from rdflib.plugins.sparql.evalutils import _val
from rdflib.term import Variable

from .. import boundary, filters, trace
from ..filters import values
from ..nodes import field, term_class
from ..settings import SETTINGS
from ..terms import BLANK, IRI, TermView, view_of
from . import algebra, aliasing, blocks, computed, matching, relation, solutions
from .algebra import Block
from .matching import Pattern
from .relation import Relation


@dataclass(frozen=True, slots=True)
class _Column:
    """A computed ``Extend`` of the head: ``var`` bound to ``number``'s
    value, read as rdflib's ``forget`` leaves a solution with ``kept``, the
    ``Extend``'s ``_vars``."""

    var: Variable
    number: computed.Computed
    kept: frozenset


@dataclass(slots=True)
class _Head:
    block: Block
    pv: tuple | None
    start: int
    stop: int | None
    distinct: bool
    #: (key, descending) per ORDER BY condition: a variable, or a computed
    #: number (:class:`computed.Computed`).
    order: list
    #: The computed ``Extend`` nodes between the sort and the block,
    #: innermost first.
    columns: tuple = ()

    @property
    def computes(self) -> bool:
        """Whether the head evaluates a computed number."""
        return bool(self.columns) or any(computed_key(key) for key, _ in self.order)


def computed_key(key) -> bool:
    """Whether an ORDER BY key is a computed number, not a variable."""
    return isinstance(key, computed.Computed)


def _plan_head(part) -> _Head:
    """Recognize a ``Slice? -> Distinct? -> Project -> OrderBy? -> block``
    head (or a bare ``OrderBy -> block``), eagerly. An ORDER BY key is a
    variable or a computed number (:func:`computed.plan`), and below an
    ORDER BY, ``Extend`` nodes of computed numbers may stand above the block
    (:class:`_Column`), each binding a variable the block and the ``Extend``
    nodes below it do not (rdflib's ``merge`` would rebind it, which SPARQL
    forbids).

    Anything else is rdflib's: its evaluator runs the node and re-enters the
    hook for the nodes below — an ``Extend`` without a sort above it its
    chain (:mod:`.renames`), which streams rdflib's solutions.
    """
    node, start, stop, distinct, order = part, 0, None, False, []
    if node.name == "Slice":
        start = int(field(node, "start") or 0)
        # The key is absent without LIMIT; the field is then None.
        length = field(node, "length")
        stop = None if length is None else start + int(length)
        node = field(node, "p")
    if node.name == "Distinct":
        distinct = True
        node = field(node, "p")
    pv = None
    if node.name == "Project":
        pv = field(node, "PV")
        pv = (pv,) if term_class(pv) is Variable else tuple(pv)
        node = field(node, "p")
    elif distinct or start or stop is not None:
        raise NotImplementedError
    columns: list[_Column] = []
    if node.name == "OrderBy":
        for condition in field(node, "expr"):
            key = field(condition, "expr")
            if term_class(key) is not Variable:
                key = computed.plan(key)
                if key is None:
                    raise NotImplementedError
            order.append((key, field(condition, "order") == "DESC"))
        node = field(node, "p")
        while node.name == "Extend":
            number = computed.plan(field(node, "expr"))
            if number is None:
                raise NotImplementedError
            kept = frozenset(field(node, "_vars") or ())
            columns.append(_Column(field(node, "var"), number, kept))
            node = field(node, "p")
        columns.reverse()
    if pv is None and not order:
        raise NotImplementedError
    # A head that sorts or deduplicates reads every row of its block
    # (``_eval_head`` does not stream it), so a sub-SELECT alone, or a
    # UNION, is a block whose codes it sorts or deduplicates, as an
    # aggregate folds them.
    block = algebra.block(node, every_row=bool(order) or distinct)
    bound = set(block.vars)
    for column in columns:
        if column.var in bound:
            raise NotImplementedError
        bound.add(column.var)
    return _Head(block, pv, start, stop, distinct, order, tuple(columns))


def _eval_head(ctx, store, part):
    started = trace.stopwatch()
    head = _plan_head(part)
    init = ctx.initBindings or {}
    if any(ctx[column.var] is not None or column.var in init for column in head.columns):
        raise NotImplementedError  # rdflib's merge would rebind the context's variable
    _trace_head_planned(part, head)
    # Without an ORDER BY or a DISTINCT between them, a LIMIT bounds the
    # block's rows themselves; a block that is one native match takes it.
    # The relation then goes straight to the emitter (``stream``).
    stream = not head.order and not head.distinct
    limit = head.stop if stream else None
    frame = blocks._Frame(algebra._active_scope(ctx, store), limit=limit, stream=stream)
    rel = blocks._solve_block(ctx, store, head.block, frame)
    _trace_block_solved(store, rel, started())
    over = computed.OverRows(ctx, store) if head.computes else None
    early = _sorted_columns(head)
    rel = _extend(over, rel, [column for column in head.columns if column.var in early])
    start, stop = head.start, head.stop
    if head.order:
        # DISTINCT narrows the rows after the sort, so only a plain LIMIT
        # can stop the sort at the top k.
        bound = None if head.distinct else head.stop
        rows = _order_rows(ctx, store, rel, head.order, bound, over, head.columns)
        rel = rel.with_rows(rows)
    emitted = _emitted_columns(head, early)
    late = [column for column in head.columns if column.var in emitted]
    if late:
        # Only the rows the window keeps are extended: the sort did not read
        # these columns, and the rows it leaves out are never read.
        rel = _extend(over, rel.with_rows(relation._rows_of(rel)[start:stop]), late)
        start, stop = 0, None
    if head.distinct:
        return _eval_distinct(ctx, store, rel, head)
    return solutions._yield_solutions(ctx, store, rel, head.pv, start, stop)


def _sorted_columns(head: _Head) -> frozenset:
    """The variables of the computed columns made before the sort: under
    DISTINCT, which compares them after it, every one; otherwise those the
    sort reads — the columns its keys read, the ones those read, and so on.
    A key that is a column's variable is ranked as its column's number,
    which reads the columns that number reads, but not itself."""
    if head.distinct:
        return frozenset(column.var for column in head.columns)
    by_var = {column.var: column for column in head.columns}
    read: list = []
    for key, _ in head.order:
        if computed_key(key):
            read.extend(key.variables)
        elif key in by_var:
            read.extend(by_var[key].number.variables)
    return _closure(by_var, read)


def _emitted_columns(head: _Head, early: frozenset) -> frozenset:
    """The variables of the computed columns made after the sort, for the
    rows the window keeps: those the solutions carry (every one without a
    projection), and the columns those read, that are not made already."""
    by_var = {column.var: column for column in head.columns}
    wanted = list(by_var) if head.pv is None else [var for var in head.pv if var in by_var]
    return _closure(by_var, wanted) - early


def _closure(by_var: dict, read: list) -> frozenset:
    """The computed columns of ``by_var`` among the variables ``read``, and
    those their numbers read, transitively."""
    found: set = set()
    while read:
        var = read.pop()
        if var in by_var and var not in found:
            found.add(var)
            read.extend(by_var[var].number.variables)
    return frozenset(found)


def _extend(over: computed.OverRows | None, rel: Relation, columns: list) -> Relation:
    """``rel`` with a column per computed ``Extend`` of ``columns``, in
    order, a row body: each row's value of the column's number
    (:meth:`computed.OverRows.results`) as the code a column holds, unbound
    where it errs. The trace reports them as ``computed_columns_complete``."""
    if not columns:
        return rel
    assert over is not None, "a head with a computed column evaluates it (_Head.computes)"
    elapsed = trace.stopwatch()
    rows = relation._rows_of(rel)
    schema, nullable = rel.schema, set(rel.nullable)
    keys = 0
    for column in columns:
        key, results = over.results(column.number, schema, rows, column.kept)
        codes = over.codes(results)
        rows = [(*row, codes[key(row)]) for row in rows]
        schema = (*schema, column.var)
        if None in codes.values():
            nullable.add(column.var)
        keys += len(results)
    trace.event(
        "computed_columns_complete",
        columns=len(columns),
        rows=len(rows),
        distinct_keys=keys,
        elapsed_ns=elapsed(),
    )
    return replace(rel.with_rows(rows), schema=schema, nullable=frozenset(nullable))


def _trace_head_planned(part, head: _Head) -> None:
    """Trace the head as ``head_planned``: the node it enters at, its
    projection, sort keys, DISTINCT and window."""
    if trace.active() is None:
        return
    trace.event(
        "head_planned",
        entry_node=part.name,
        project_variable_count=0 if head.pv is None else len(head.pv),
        order_key_count=len(head.order),
        descending_key_count=sum(descending for _, descending in head.order),
        computed_key_count=sum(computed_key(key) for key, _ in head.order),
        computed_column_count=len(head.columns),
        distinct=head.distinct,
        offset=head.start,
        limit=None if head.stop is None else head.stop - head.start,
    )


def _trace_block_solved(store, rel: Relation, elapsed_ns: int) -> None:
    """Trace the head's block as ``block_solve_complete``: the relation it
    was solved into and the query's terms outside the dictionary."""
    if trace.active() is None:
        return
    trace.event(
        "block_solve_complete",
        rows=relation._relation_rows(rel),
        columns=len(rel.schema),
        nullable_columns=len(rel.nullable),
        foreign_terms=store._terms().foreign_count(),
        elapsed_ns=elapsed_ns,
    )


def _order_rows(
    ctx, store, rel: Relation, order, stop, over: computed.OverRows | None = None, columns=()
) -> list:
    """The relation's rows in ORDER BY order.

    Each sort variable's distinct codes are ranked once (``_rank_codes``),
    and each computed key's distinct values (:func:`_rank_results`) — a
    variable a computed column of ``columns`` binds is ranked as its
    column's number, so the sort reads no literal made of it; a row's key is
    the tuple of its ranks, negated for DESC, so one stable sort reproduces
    rdflib's chain of stable sorts, and a following LIMIT keeps only the top
    ``stop`` rows. A variable the block does not bind ties every row, as it
    does for rdflib.
    """
    started = trace.stopwatch()
    rows = relation._rows_of(rel)
    by_var = {column.var: column for column in columns}
    keys = []
    for key, descending in order:
        sign = -1 if descending else 1
        if computed_key(key) or key in by_var:
            number, kept = (
                (key, None) if computed_key(key) else (by_var[key].number, by_var[key].kept)
            )
            assert over is not None, "a head with a computed key evaluates it (_Head.computes)"
            row_key, results = over.results(number, rel.schema, rows, kept)
            keys.append((row_key, _rank_results(results), sign))
            continue
        if key not in rel.schema:
            continue
        index = rel.schema.index(key)
        ranks = _rank_codes(store, {row[index] for row in rows})
        keys.append((itemgetter(index), ranks, sign))
    if not keys:
        return rows

    def sort_key(row):
        return tuple(sign * ranks[get(row)] for get, ranks, sign in keys)

    if stop is not None and stop < len(rows):
        output = heapq.nsmallest(stop, rows, key=sort_key)
        algorithm = "bounded_heap_nsmallest"
    else:
        output = sorted(rows, key=sort_key)
        algorithm = "full_stable_sort"
    trace.event(
        "order_complete",
        algorithm=algorithm,
        input_rows=len(rows),
        output_rows=len(output),
        limit=stop,
        elapsed_ns=started(),
    )
    return output


def _rank_codes(store, codes) -> dict:
    """Ranks reproducing rdflib's ORDER BY comparison (``_val``): unbound
    first, then blank nodes, IRIs and literals.

    Blank nodes rank by code: the spelling ``_:label`` sorts as the label.
    IRIs rank by their spelling without the brackets, the string rdflib
    compares, read in one ``decode_many`` with no term built. Their codes
    are not in that order: the closing ``>`` of ``<iri>`` sorts an IRI after
    the IRIs it is a prefix of whenever the next character is below ``>``
    (``<…/a>`` after ``<…/a/b>``). Literals are decoded once per query, in
    one batch through the query's term cache, and ranked by rdflib's own
    comparator. Adjacent keys that compare equal share a rank, so the stable
    sort keeps their input order. With a query constant outside the
    dictionary among the codes, every code ranks as the literals do."""
    elapsed = trace.stopwatch()
    codes = set(codes)
    ranks = {None: -1}
    ranges = store._opened().codes.kind_ranges
    iri_lo, blank_lo = ranges.range(IRI)[0], ranges.range(BLANK)[0]
    blanks, iris, others = [], [], []
    by_kind = all(code is None or code >= 0 for code in codes)
    for code in codes:
        if code is None:
            continue
        if by_kind and code >= blank_lo:
            blanks.append(code)
        elif by_kind and code >= iri_lo:
            iris.append(code)
        else:
            others.append(code)
    rank = 0
    for code in sorted(blanks):
        ranks[code] = rank
        rank += 1
    if iris:
        # ``<iri>`` decodes to ``URIRef(iri)``, so the string rdflib compares
        # is the spelling without its brackets.
        spellings = store._opened().codes.spellings(iris)
        keyed = [(spelling[1:-1], code) for spelling, code in zip(spellings, iris, strict=True)]
        rank = _rank_keyed(ranks, keyed, rank)
    local = [code for code in others if code >= 0]
    traced = trace.active() is not None
    # For the trace: the literals the query's term cache holds already.
    hits = sum(code in store._terms().decode for code in local) if traced else 0
    if others:
        cached = store._prime_decode_cache(local)
        foreign = store._terms().foreign
        keyed = [(_val(cached[code] if code >= 0 else foreign[code]), code) for code in others]
        _rank_keyed(ranks, keyed, rank)
    if traced:
        trace.event(
            "rank_codes_complete",
            unique_codes=len(codes),
            null_codes=int(None in codes),
            blank_codes=len(blanks),
            iri_codes=len(iris),
            other_codes=len(others),
            foreign_codes=sum(code < 0 for code in others),
            decoded_codes=len(local),
            decode_cache_hits=hits,
            decode_cache_misses=len(local) - hits,
            elapsed_ns=elapsed(),
        )
    return ranks


def _rank_results(results: dict) -> dict:
    """Ranks of a computed ORDER BY key's results
    (:meth:`computed.OverRows.results`), in ORDER BY order: an error first,
    as SPARQL orders an expression with no value (rdflib's sort would fail
    on it); then numbers by value, equal values of any types sharing a rank,
    as rdflib's comparator ranks numeric literals, with no literal made.
    Where a result is no number, or NaN, which compares with nothing, every
    result is ranked by rdflib's comparator (``_val``), a number as the
    literal it is."""
    ranks: dict = {}
    numbers = []
    for key, found in results.items():
        if found is None:
            ranks[key] = -1
            continue
        operand = values.numeric_operand(found if isinstance(found, TermView) else view_of(found))
        if operand is None or operand[1] != operand[1]:
            break
        numbers.append((operand[1], key))
    else:
        _rank_keyed(ranks, numbers, 0)
        return ranks
    keyed = [
        (_val(computed.literal(found) if isinstance(found, TermView) else found), key)
        for key, found in results.items()
        if found is not None
    ]
    _rank_keyed(ranks, keyed, 0)
    return ranks


def _rank_keyed(ranks: dict, keyed: list, rank: int) -> int:
    """Rank the codes of ``keyed``, ``(key, code)`` pairs, in key order from
    ``rank`` on, adjacent keys that compare equal sharing a rank. Returns one
    more than the last rank given, or ``rank + 1`` for an empty ``keyed``: a
    gap, which leaves the order of the ranks unchanged."""
    keyed.sort(key=itemgetter(0))
    previous = None
    for key, code in keyed:
        if previous is not None and previous < key:
            rank += 1
        ranks[code] = rank
        previous = key
    return rank + 1


def _eval_distinct(ctx, store, rel: Relation, head: _Head):
    """DISTINCT over the projected variables, without decoding the
    duplicates: code-distinct tuples first, then a term-level pass over the
    survivors (rdflib compares decoded terms, and two spellings of a typed
    literal can be one term), then LIMIT/OFFSET."""
    pv = head.pv or ()
    keys = tuple(v for v in pv if v in rel.schema)
    idx = [rel.schema.index(v) for v in keys]
    rows = _term_distinct(store, _code_distinct(rel, idx))
    return solutions._yield_rows(ctx, store, keys, rows, pv, head.start, head.stop)


def _code_distinct(rel: Relation, idx: list) -> Iterator[tuple]:
    """The relation's rows projected to ``idx``, one per distinct code
    tuple, in first-seen order. At no column each row is the empty tuple, so
    the first is the only one."""
    if not idx:
        return (() for _ in islice(relation._code_rows(rel), 1))
    if rel.cols is not None and not rel.preds:
        if len(idx) == 1:
            # The native kernel keeps first-seen order, as dict.fromkeys did.
            return ((code,) for code in relation._distinct_codes(rel.cols[idx[0]]))
        columns = [rel.cols[i].tolist() for i in idx]
        return iter(dict.fromkeys(zip(*columns, strict=True)))

    def rows():
        seen: set = set()
        for row in relation._code_rows(rel):
            key = tuple(row[i] for i in idx)
            if key not in seen:
                seen.add(key)
                yield key

    return rows()


def _term_distinct(store, tuples: Iterator[tuple]) -> Iterator[tuple]:
    """Drop the code tuples whose decoded terms equal an earlier tuple's."""
    seen: set = set()
    aliases: dict = {}
    size = SETTINGS.chunk_start
    while True:
        chunk = list(islice(tuples, size))
        if not chunk:
            return
        aliasing._alias_codes(store, {c for row in chunk for c in row}, aliases)
        for row in chunk:
            key = tuple(aliases.get(c, c) for c in row) if aliases else row
            if key not in seen:
                seen.add(key)
                yield row
        size = min(size * 4, SETTINGS.chunk_max)


def _eval_ask(ctx, store, part):
    """``ASK`` over a block: whether it has a solution."""
    project = field(part, "p")
    if getattr(project, "name", None) != "Project":
        raise NotImplementedError
    node = algebra.block(field(project, "p"))
    return {"type_": "ASK", "askAnswer": _block_nonempty(ctx, store, node)}


def _block_nonempty(ctx, store, node: Block) -> bool:
    """Whether a block has a solution: one pattern's count capped at one
    row (:func:`_single_pattern`), or one row pulled from the solved block."""
    node, scope = algebra._peel_graph(ctx, node, algebra._active_scope(ctx, store))
    pat = _single_pattern(ctx, store, node, scope)
    if pat is not None:
        if pat.unsatisfiable:
            return False
        if not pat.repeats:
            # Existence needs no rows: a count capped at one, which stops a
            # file-backed scan at its first match.
            narrowing = matching._narrowing(pat.nkeep, limit=1)
            return boundary.native(store).count_quads(*pat.n3, **narrowing) > 0
    rel = blocks._solve_block(ctx, store, node, blocks._Frame(scope, limit=1))
    # One row is pulled, and the rows are closed after it: a streamed join
    # gathers one piece and releases its feed.
    rows = relation._code_rows(rel)
    try:
        return next(rows, None) is not None
    finally:
        close = getattr(rows, "close", None)
        if close is not None:
            close()


def _single_pattern(ctx, store, node: Block, scope) -> Pattern | None:
    """``node`` as one triple pattern the native layer answers whole: a
    ``BGP`` of one pattern, or a ``FILTER`` over one whose conjuncts all push
    into the native match as keeps. The resolved pattern, ready to count, or
    ``None``."""
    var_preds = None
    if isinstance(node, algebra.Filter):
        inner = node.inner
        if inner.single is None:
            return None
        plan = filters.analyze_filter(
            node.expr, node.kept, algebra._block_vars(ctx, inner, scope), ctx
        )
        if plan.constant or plan.tuples or plan.exists:
            return None
        var_preds, node = plan.per_var, inner
    triple = node.single
    if triple is None:
        return None
    pat = matching.resolve(ctx, store, triple, scope, var_preds)
    if pat.deferred:
        return None  # a conjunct the native match cannot decide
    return pat
