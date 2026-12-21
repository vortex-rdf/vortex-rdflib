"""A group join the block solver declines — a side that is a sub-SELECT, a
``UNION``, a ``BIND`` or another node rdflib evaluates — joined over the
solutions of its sides (:func:`_eval_join`), by a hash join that keeps
duplicates (vortex-rdflib#44).

rdflib joins such a node one of two ways; ``algebra.analyse`` makes a Join
lazy where no Join, Slice or Distinct is below it. A lazy join solves its
right side once per left row, with the row bound: the hook leaves that to
rdflib, unless the right side is a sub-SELECT, which SPARQL solves once on
its own (:mod:`.subselect`), so that the join is the one below. Otherwise
rdflib solves each side once and checks every left row against every right
row (``evalutils._join``), with the right side in a ``set()``: a nested
loop, and the specification's duplicates dropped. The hook solves each side
once too, through ``evalPart``, so the parts it answers are still pushed
down, keeps the right side as a list, and hash-joins the left rows into it
(:func:`_join_solutions`). A right side made of one-pattern BGPs alone,
through UNIONs, is matched only for the keys the left rows bind, where they
are fewer than its rows per pattern (:func:`_narrowed_join`).
"""

from collections.abc import Iterator
from itertools import islice
from operator import itemgetter

from rdflib.plugins.sparql.algebra import Join, ToMultiSet, Values
from rdflib.plugins.sparql.evaluate import evalPart
from rdflib.term import Literal, URIRef, Variable

from .. import trace
from ..cancel import check_cancelled
from ..nodes import field, term_class
from . import algebra, blocks, matching, solutions, subselect

#: Left rows joined between two checks of the query's cancel token.
_CANCEL_EVERY = 1024


def _eval_join(ctx, store, part):
    """A ``Join``: a block where the solver takes both sides, else — where
    rdflib would solve each side once, or the right side is a sub-SELECT —
    the hash join of the sides' solutions, the right side's solved first and
    held, the left side's streamed; a right side of patterns alone is
    narrowed to the left side's keys first (:func:`_narrowed_join`). A lazy
    join of any other right side stays rdflib's."""
    try:
        return blocks._eval_block_node(ctx, store, part)
    except NotImplementedError:
        pass
    p1, p2 = field(part, "p1"), field(part, "p2")
    lazy = bool(field(part, "lazy"))
    if not subselect.is_subselect(p2):
        if lazy:
            raise NotImplementedError
        leaves = _pattern_leaves(p2)
        if leaves is not None:
            return _narrowed_join(ctx, store, p1, p2, leaves)
    return _hash_join(ctx, p1, p2, lazy)


def _hash_join(ctx, p1, p2, lazy: bool, left: Iterator | None = None) -> Iterator:
    """The right side's solutions, solved and held, joined with the left
    side's (``left``, where its first rows were read already), streamed."""
    started = trace.stopwatch()
    right = list(evalPart(ctx, p2))
    trace.event(
        "join_over_solutions",
        lazy=lazy,
        left_node=p1.name,
        right_node=p2.name,
        right_rows=len(right),
        elapsed_ns=started(),
    )
    if not right:
        _close(left)
        return iter(())
    return _join_solutions(ctx, evalPart(ctx, p1) if left is None else left, right, left_wins=lazy)


def _pattern_leaves(node) -> list | None:
    """The one-pattern BGPs a right side is made of, through UNIONs, in the
    order rdflib solves them; ``None`` for any other side, and for a pattern
    holding a blank node (a variable of its own BGP alone) or a path."""
    name = getattr(node, "name", None)
    if name == "Union":
        first, second = _pattern_leaves(field(node, "p1")), _pattern_leaves(field(node, "p2"))
        return None if first is None or second is None else first + second
    if name != "BGP":
        return None
    triples = field(node, "triples")
    if len(triples) != 1:
        return None
    s, p, o = triples[0]
    if term_class(p) not in (URIRef, Variable):
        return None
    if any(term_class(term) not in (URIRef, Literal, Variable) for term in (s, o)):
        return None
    return [node]


def _narrowed_join(ctx, store, p1, p2, leaves: list) -> Iterator:
    """A join whose right side is the one-pattern BGPs ``leaves`` (through
    UNIONs): each pattern matched only for the keys the left rows bind its
    variables to, then hash-joined (:func:`_join_solutions`).

    The patterns are counted first, in the active graph. The left side is
    read up to as many rows as the right side has per pattern: past that,
    narrowing could cost more than the whole right side, which is solved
    and hash-joined as any other (:func:`_hash_join`), the rows read
    included. Otherwise each pattern is joined, by the block solver, with a
    VALUES table of the distinct keys (:func:`_left_keys`), and probed for
    them where it is far larger (:func:`_leaf_rows`); a pattern no key
    narrows is solved whole. The rows the patterns give are those of the
    right side the left rows can join, duplicates kept, in the UNION's
    order. An empty right side reads no left row."""
    started = trace.stopwatch()
    scope = algebra._active_scope(ctx, store)
    counts: dict = {}
    try:
        total = sum(_leaf_count(ctx, store, leaf, scope, counts) for leaf in leaves)
    except NotImplementedError:
        return _hash_join(ctx, p1, p2, False)
    cap = total // len(leaves)
    # rdflib returns some solutions as a list (a UNION's): read it once.
    left = iter(evalPart(ctx, p1)) if total else iter(())
    buffered = list(islice(left, cap + 1))

    def narrowing(narrowed: bool, keys: int = 0, right_rows: int | None = None) -> None:
        trace.event(
            "join_right_narrowed",
            narrowed=narrowed,
            leaves=len(leaves),
            keys=keys,
            left_rows=len(buffered),
            right_rows=right_rows,
            right_total=total,
            elapsed_ns=started(),
        )

    if len(buffered) > cap:
        narrowing(False)
        return _hash_join(ctx, p1, p2, False, _chained(buffered, left))
    if not buffered:
        narrowing(True, right_rows=0)
        return iter(())
    right: list = []
    keys = 0
    for leaf in leaves:
        table = _left_keys(ctx, leaf, buffered)
        keys += 0 if table is None else len(table)
        right.extend(_leaf_rows(ctx, store, leaf, table))
    narrowing(True, keys, len(right))
    if not right:
        return iter(())
    return _join_solutions(ctx, iter(buffered), right, left_wins=False)


def _leaf_count(ctx, store, leaf, scope, counts: dict) -> int:
    """The quads a one-pattern BGP selects in ``scope``, the context's
    bindings substituted (a planning count, :func:`matching._count_pattern`)."""
    (triple,) = field(leaf, "triples")
    return matching._count_pattern(store, matching.resolve(ctx, store, triple, scope), counts)


def _left_keys(ctx, leaf, rows: list) -> list[dict] | None:
    """The distinct keys of the left ``rows`` that narrow a one-pattern
    BGP, as VALUES rows: their terms of the pattern's variables that every
    row binds to an IRI and the context leaves unbound. ``None`` where there
    is no such variable. A literal or a blank node does not narrow: the store
    may hold it under another spelling of the same term, and an unbound key
    is compatible with every row."""
    (triple,) = field(leaf, "triples")
    on = [
        term for term in dict.fromkeys(triple) if term_class(term) is Variable and ctx[term] is None
    ]
    for row in rows:
        bindings = _bindings(row)
        on = [var for var in on if term_class(bindings.get(var)) is URIRef]
        if not on:
            return None
    distinct = dict.fromkeys(tuple([_bindings(row)[var] for var in on]) for row in rows)
    return [dict(zip(on, key, strict=True)) for key in distinct]


def _leaf_rows(ctx, store, leaf, table: list[dict] | None) -> Iterator:
    """A one-pattern BGP's solutions, joined with the VALUES rows ``table``
    by the block solver where there is one and the solver takes it, else
    its solutions whole.

    The join is lazy, as ``algebra.analyse`` makes one with no Join, Slice
    or Distinct below it, so the solver joins the pattern as a lazy join's
    one-pattern side (:func:`blocks._plan_side`): probed for each key where
    it is over ``SETTINGS.probe_fanout`` times as large as the table,
    keep-scanned where a probe would scan, else matched whole. A join that
    is not lazy matches it whole, however few the keys."""
    if table is not None:
        join = Join(ToMultiSet(Values(table)), leaf)
        join["lazy"] = True
        try:
            return blocks._eval_block_node(ctx, store, join)
        except NotImplementedError:
            pass
    return evalPart(ctx, leaf)


def _chained(first: list, rest: Iterator) -> Iterator:
    """The rows ``first``, then those of ``rest``, which is closed with it."""
    try:
        yield from first
        yield from rest
    finally:
        _close(rest)


def _close(rows) -> None:
    close = getattr(rows, "close", None)
    if close is not None:
        close()


def _join_solutions(ctx, left: Iterator, right: list, *, left_wins: bool) -> Iterator:
    """The join of the ``left`` solutions with the ``right`` ones (SPARQL
    1.1 §18.5): each left row, in order, merged with each right row it is
    compatible with, in order, duplicates kept on both sides.

    Two rows are compatible where they bind no shared variable to different
    terms (rdflib's term equality, as its ``compatible()``). rdflib carries
    some unbound variables as ``None`` — a ``GROUP BY`` key the pattern
    never binds — which is compatible with any term and never replaces one
    in the merged row. Where both rows bind a variable, the merged row takes
    the right row's term, as rdflib's ``_join`` does, or with ``left_wins``
    the left row's, as its lazy join does; the two are equal, though not
    always the same object (a language tag's case). Each merged row is a
    solution of the left row's context.

    The right rows are grouped by the variables they hold an entry for, and
    each group is hash-indexed, on first use, on the variables a left row
    shares with it (:func:`_table`); a row with ``None`` for one of those is
    checked against each left row one by one."""
    started = trace.stopwatch()
    groups: dict[frozenset, list] = {}
    for position, row in enumerate(right):
        bindings = _bindings(row)
        groups.setdefault(frozenset(bindings), []).append((position, bindings))
    shapes = list(groups.items())
    plans: dict[tuple, list] = {}
    tables: dict[tuple, tuple] = {}
    joined = made = 0
    try:
        for row in left:
            joined += 1
            if not joined % _CANCEL_EVERY:
                check_cancelled()
            bindings = _bindings(row)
            shape = tuple(bindings)
            plan = plans.get(shape)
            if plan is None:
                plan = plans[shape] = _plan(frozenset(bindings), shapes, tables)
            context = getattr(row, "ctx", ctx)
            for _, other, exact in _matches(bindings, plan):
                made += 1
                yield solutions._solution(context, _merge(bindings, other, exact, left_wins))
    finally:
        _close(left)
        trace.event(
            "join_over_solutions_complete",
            left_rows=joined,
            right_rows=len(right),
            right_shapes=len(shapes),
            rows=made,
            elapsed_ns=started(),
        )


def _bindings(row) -> dict:
    """A solution's bindings, as the dict rdflib's ``FrozenDict`` keeps."""
    bindings = getattr(row, "_d", None)
    return dict(row) if bindings is None else bindings


def _plan(held: frozenset, shapes: list, tables: dict) -> list:
    """How a left row holding entries for ``held`` meets each group of right
    rows: the variables it shares with the group, in a fixed order, the
    group's table on them (:func:`_table`, kept in ``tables``), and the
    group's rows."""
    plan = []
    for i, (keys, entries) in enumerate(shapes):
        on = tuple(sorted(held & keys, key=str))
        table = tables.get((i, on))
        if table is None and on:
            table = tables[i, on] = _table(entries, on)
        plan.append((on, table, entries))
    return plan


def _table(entries: list, on: tuple) -> tuple[dict, list]:
    """A group's rows by their terms of the variables ``on`` — one term, or
    a tuple of them — and the rows with ``None`` for one of them."""
    table: dict = {}
    partial: list = []
    single = len(on) == 1
    (var,) = on if single else (None,)
    for entry in entries:
        bindings = entry[1]
        key = bindings[var] if single else tuple([bindings[v] for v in on])
        if key is None if single else any(term is None for term in key):
            partial.append(entry)
            continue
        found = table.get(key)
        if found is None:
            table[key] = [entry]
        else:
            found.append(entry)
    return table, partial


def _matches(bindings: dict, plan: list) -> list:
    """The right rows a left row is compatible with, in their order, each as
    ``(position, bindings, exact)``: ``exact`` where neither row has
    ``None`` for a variable they share, so the merge is a plain update."""
    if len(plan) == 1:
        return _group_matches(bindings, *plan[0])
    found = []
    for step in plan:
        found += _group_matches(bindings, *step)
    found.sort(key=itemgetter(0))
    return found


def _group_matches(bindings: dict, on: tuple, table, entries: list) -> list:
    """The rows of one group a left row is compatible with, in order (see
    :func:`_matches`)."""
    if not on:
        return [(position, other, True) for position, other in entries]
    key = bindings[on[0]] if len(on) == 1 else tuple([bindings[v] for v in on])
    if key is None if len(on) == 1 else any(term is None for term in key):
        # The left row leaves a shared variable unbound: every row is
        # compatible on it, so each is checked on the others.
        return [
            (position, other, False)
            for position, other in entries
            if _compatible(bindings, other, on)
        ]
    rows, partial = table
    hits = rows.get(key)
    found = [(position, other, True) for position, other in hits] if hits else []
    if partial:
        found += [
            (position, other, False)
            for position, other in partial
            if _compatible(bindings, other, on)
        ]
        found.sort(key=itemgetter(0))
    return found


def _compatible(first: dict, second: dict, on: tuple) -> bool:
    """Whether two rows bind none of the variables ``on`` to different
    terms, ``None`` being unbound."""
    for var in on:
        a, b = first[var], second[var]
        if a is not None and b is not None and a != b:
            return False
    return True


def _merge(left: dict, right: dict, exact: bool, left_wins: bool) -> dict:
    """Two compatible rows merged: where both bind a variable, the right
    row's term, or the left row's with ``left_wins``; a ``None`` never
    replaces a term, and is left out where neither row binds the variable
    unless the rows are ``exact`` (see :func:`_matches`)."""
    first, second = (right, left) if left_wins else (left, right)
    if exact:
        merged = dict(first)
        merged.update(second)
        return merged
    merged = {var: term for var, term in first.items() if term is not None}
    for var, term in second.items():
        if term is not None:
            merged[var] = term
    return merged
