"""A cross product under an aggregate, read as its two sides
(vortex-rdflib#65, #74): the value side, which binds every variable the
aggregate folds, and the key side, which share no variable. Each side may
bind group keys, or neither. The aggregate folds the value rows each key
row keeps into its groups (``product_folds._fold_product``), and the pairs are
never made.

A ``FILTER`` over the product is answered as the block solver answers it
on the made product (``blocks._solve_filter``), each conjunct solved once.
A row is kept where every conjunct is true, so a conjunct is tested where
its variables are bound:

- one that is no (NOT) EXISTS and names one side's variables alone, by that
  side's FILTER, which the block solver pushes into its scans as it would
  the made product's (vortex-rdflib#73): it has the same value in every pair
  that side's row is in. One that names neither side's goes with the key
  side: it has the same value in every pair;

- one that names variables of both sides, into the pairs of keys its
  body's solutions bind — the codes of the variables it shares with each
  side (:class:`Solved`), a body FILTER equating a variable of the body
  with a side's read as that variable shared where it answers alike
  (``blocks._shared_equalities``). A key row skips (keeps) the value rows
  whose keys its keys are paired with. A body of one pattern is read for
  one side's codes alone (:func:`_solve_body`). At most one such conjunct;
- a (NOT) EXISTS that names one side's variables alone, as that side's
  semi- or anti-join (``blocks._apply_exists``), before the fold.

Any other shape is the block solver's, which makes the product: among
them a conjunct that names both sides' variables, which is decided per
pair, and one that holds an EXISTS under another operator, which rdflib's
evaluator decides seeing the whole row.
"""

from dataclasses import dataclass

from .. import filters
from ..filters import ExistsConjunct
from ..nodes import var_like
from . import algebra, blocks, relation
from .algebra import Block


@dataclass(frozen=True, slots=True)
class Product:
    """A cross product under an aggregate: its ``key`` side, its ``value``
    side, which binds every variable the aggregate folds, each binding some
    of the group keys or none and each under a FILTER of the FILTER's other
    conjuncts over it, the frames the block solver would solve them under,
    and the
    (NOT) EXISTS conjuncts over it: at most one ``spanning`` both sides, the
    others over one side alone (``key_exists``, ``value_exists``)."""

    key: Block
    value: Block
    key_frame: blocks._Frame
    value_frame: blocks._Frame
    spanning: ExistsConjunct | None
    key_exists: tuple
    value_exists: tuple


@dataclass(frozen=True, slots=True)
class Solved:
    """A :class:`Product` solved: each side's relation and rows, filtered by
    the EXISTS conjuncts over it alone, and the spanning conjunct's pairs.

    ``matched`` maps the key part of a key row — its codes at
    ``key_positions``, of the variables the body shares with the key side —
    to the set of value parts (at ``value_positions``) the body's solutions
    pair it with; ``None`` without a spanning conjunct. ``negate`` says a
    key row skips those value rows (NOT EXISTS) rather than keeps them
    alone (EXISTS); ``pairs`` is how many pairs there are."""

    key: relation.Relation
    value: relation.Relation
    key_rows: list
    value_rows: list
    matched: dict | None = None
    key_positions: tuple = ()
    value_positions: tuple = ()
    negate: bool = False
    pairs: int = 0


def plan(ctx, store, node: Block, scope, group_vars, fold_vars, count_vars) -> Product | None:
    """``node`` as a :class:`Product` whose value side binds every one of
    ``fold_vars``, and one side each of ``group_vars`` and ``count_vars``;
    ``None`` for any other block. Nothing is matched: the shape alone
    decides."""
    inner = node.inner if isinstance(node, algebra.Filter) else node
    sides = _sides(inner, scope, group_vars, fold_vars)
    if sides is None:
        return None
    exists: list = []
    others: list = []
    if isinstance(node, algebra.Filter):
        found = _filter_parts(ctx, node, scope)
        if found is None:
            return None
        exists, others = found
    key, value, key_frame, value_frame = sides
    if any(ctx[var] is not None for var in (*key.vars, *value.vars)):
        return None
    key_vars = frozenset(algebra._block_vars(ctx, key, scope))
    value_vars = frozenset(algebra._block_vars(ctx, value, scope))
    if not all(var in value_vars for var in fold_vars):
        return None
    if not all(var in key_vars or var in value_vars for var in (*group_vars, *count_vars)):
        return None
    on_key: list = []
    on_value: list = []
    for conjunct in others:
        names = frozenset(conjunct.vars)
        if names & key_vars and names & value_vars:
            return None
        (on_value if names & value_vars else on_key).append(conjunct.expr)
    if isinstance(node, algebra.Filter):
        key = _filtered(key, on_key, node.kept)
        value = _filtered(value, on_value, node.kept)
    spanning, key_exists, value_exists = None, [], []
    for conjunct in exists:
        names = frozenset(conjunct.conjunct.vars)
        if names & key_vars and names & value_vars:
            if spanning is not None:
                return None
            spanning = conjunct
        elif names & value_vars:
            value_exists.append(conjunct)
        else:
            key_exists.append(conjunct)
    return Product(
        key, value, key_frame, value_frame, spanning, tuple(key_exists), tuple(value_exists)
    )


def _filter_parts(ctx, node: algebra.Filter, scope) -> tuple | None:
    """A FILTER's (NOT) EXISTS conjuncts, which the block solver joins as
    semi- or anti-joins once it has made the product
    (``blocks._solve_filter``, whose checks these are), and its other
    conjuncts; ``None`` where the block solver would not take the FILTER
    (an impure conjunct such as ``RAND()``, which draws anew for each pair,
    is one: see ``filters.analyze_expr``), and where a conjunct holds an
    EXISTS under another operator."""
    if scope.var is not None:
        return None
    try:
        plan = filters.analyze_filter(
            node.expr, node.kept, algebra._group_vars(ctx, node.inner), ctx
        )
        blocks._reject_forgotten_exists(ctx, [e.conjunct for e in plan.exists], plan.allowed)
    except NotImplementedError:
        return None
    others = plan.conjuncts
    if any(filters.exprs.has_exists(conjunct.expr) for conjunct in others):
        return None
    return list(plan.exists), others


def _filtered(side: Block, exprs: list, kept: frozenset | None) -> Block:
    """``side`` under a FILTER of each of ``exprs``, which sees the context
    variables ``kept`` as the product's FILTER does."""
    for expr in reversed(exprs):
        side = algebra.Filter(side.vars, side.bound_vars, side.nullable, expr, kept, side)
    return side


def _sides(node: Block, scope, group_vars, fold_vars) -> tuple | None:
    """The key and the value side of a product, and the frames the block
    solver would solve them under: a group join's two sides, or the parts of
    a BGP whose patterns fall in two sets that share no variable — the
    patterns that reach a folded variable through shared variables, and the
    others; ``None`` where the block is no product. The value side binds the
    first folded variable; where nothing is folded, the key side binds the
    first group key, else it is the left side (the first pattern's part)."""
    if isinstance(node, algebra.Join):
        left, right = node.left, node.right
        left_vars = frozenset(algebra._scoped_vars(left, scope))
        if left_vars & frozenset(algebra._scoped_vars(right, scope)):
            return None
        # As ``blocks._solve_join`` solves them: a lazy join's right side
        # under the left side's variables, which rdflib binds row by row.
        frame = blocks._Frame(scope)
        left_frame = frame.side()
        right_frame = frame.side(env=left_vars) if node.lazy else frame.side()
        if fold_vars:
            left_keyed = fold_vars[0] not in left_vars
        else:
            left_keyed = not group_vars or group_vars[0] in left_vars
        if left_keyed:
            return left, right, left_frame, right_frame
        return right, left, right_frame, left_frame
    if isinstance(node, algebra.Bgp) and node.triples:
        triples = node.triples
        if fold_vars:
            valued = _reached(triples, frozenset(fold_vars))
            keyed = {triple for triple in triples if triple not in valued}
        elif group_vars:
            keyed = _reached(triples, frozenset(group_vars[:1]))
        else:
            keyed = _reached(triples, frozenset(t for t in triples[0] if var_like(t)))
        if not keyed or len(keyed) == len(triples):
            return None
        key = _bgp([t for t in node.triples if t in keyed])
        value = _bgp([t for t in node.triples if t not in keyed])
        frame = blocks._Frame(scope)
        return key, value, frame, frame
    return None


def _reached(triples, start: frozenset) -> set:
    """The patterns of ``triples`` that reach the variables ``start``
    through shared variables."""
    reached: set = set()
    names = set(start)
    grew = True
    while grew:
        grew = False
        for triple in triples:
            if triple not in reached and any(var_like(t) and t in names for t in triple):
                reached.add(triple)
                names.update(t for t in triple if var_like(t))
                grew = True
    return reached


def _bgp(triples: list) -> algebra.Bgp:
    """The BGP of ``triples``, as :func:`algebra.block` reads one."""
    found = tuple(dict.fromkeys([t for triple in triples for t in triple if var_like(t)]))
    return algebra.Bgp(found, found, frozenset(), tuple(triples))


def solve(ctx, store, product: Product, scope) -> Solved | None:
    """Both sides of ``product`` solved, each filtered by the EXISTS
    conjuncts over it alone, and the spanning conjunct solved into the pairs
    of keys it matches; ``None`` where the fold would not answer as the
    made product does: a side rdflib still finishes (``Relation.rest``), and
    a spanning conjunct ``blocks._apply_exists`` would decide row by row —
    a body it cannot solve apart, or one that shares a variable a side or
    the body's solutions may leave unbound. ``NotImplementedError`` from a
    solver leaves the aggregate to the block solver too."""
    key = blocks._solve_block(ctx, store, product.key, product.key_frame)
    value = blocks._solve_block(ctx, store, product.value, product.value_frame)
    if key.rest or value.rest:
        return None
    for exists in product.key_exists:
        if any(v not in key.schema for v in exists.conjunct.vars):
            return None
        key = blocks._apply_exists(ctx, store, key, exists, scope)
    for exists in product.value_exists:
        if any(v not in value.schema for v in exists.conjunct.vars):
            return None
        value = blocks._apply_exists(ctx, store, value, exists, scope)
    key_rows, value_rows = relation._rows_of(key), relation._rows_of(value)
    spanning = product.spanning
    if spanning is None:
        return Solved(key, value, key_rows, value_rows)
    body = algebra.block(algebra._unwrap_empty_joins(spanning.body))
    sides = [(key, key_rows), (value, value_rows)]
    body, _ = blocks._shared_equalities(ctx, store, body, sides, scope)
    names = algebra._block_vars(ctx, body, scope)
    on_key = [v for v in names if v in key.schema]
    on_value = [v for v in names if v in value.schema]
    if any(v in key.nullable for v in on_key) or any(v in value.nullable for v in on_value):
        return None
    env = frozenset(key.schema) | frozenset(value.schema)
    sides = [(value, value_rows, on_value), (key, key_rows, on_key)]
    inner = _solve_body(ctx, store, body, scope, env, sides)
    if inner.rest or any(v not in inner.schema or v in inner.nullable for v in on_key + on_value):
        return None
    key_at = tuple(inner.schema.index(v) for v in on_key)
    value_at = tuple(inner.schema.index(v) for v in on_value)
    matched: dict = {}
    pairs = 0
    for row in relation._code_rows(inner):
        found = matched.setdefault(_part(row, key_at), set())
        size = len(found)
        found.add(_part(row, value_at))
        pairs += len(found) - size
    return Solved(
        key,
        value,
        key_rows,
        value_rows,
        matched,
        tuple(key.schema.index(v) for v in on_key),
        tuple(value.schema.index(v) for v in on_value),
        spanning.negate,
        pairs,
    )


def _solve_body(ctx, store, body: Block, scope, env: frozenset, sides: list) -> relation.Relation:
    """The spanning conjunct's ``body`` solved, ``env`` the sides' variables.

    The fold looks up the pairs of the sides' codes alone, so a body of one
    pattern is planned as a lazy join's one-pattern side is for its left
    rows (``blocks._plan_side``), and traced as one: those rows are the
    distinct codes a side binds the variables it shares with the body — of
    ``sides``, each a side's relation, rows and those variables, the side
    with the fewest, the first where alike. Probed or keep-scanned for them,
    it holds no pair of codes the side lacks (vortex-rdflib#84). Any other
    body is solved whole."""
    single = body.single
    if single is None or not any(names for _, _, names in sides):
        return blocks._solve_block(ctx, store, body, blocks._Frame(scope, env))
    lefts = [_distinct(rel, rows, names) for rel, rows, names in sides if names]
    left = min(lefts, key=lambda rel: rel.nrows)
    rows = relation._rows_of(left)
    pat, strategy = blocks._plan_side(ctx, store, single, scope, left, rows)
    side = blocks._join_side(store, pat, strategy, left, rows)
    blocks._trace_side_join("join_plan_complete", side, left, rows)
    if side.rows is not None:
        return relation.Relation.from_rows(side.schema, side.rows)
    assert side.right is not None, "a side not probed is matched"
    return side.right


def _distinct(rel: relation.Relation, rows: list, names: list) -> relation.Relation:
    """The distinct codes the rows of ``rel`` bind ``names`` to, in order."""
    at = [rel.schema.index(v) for v in names]
    found = dict.fromkeys([tuple([row[i] for i in at]) for row in rows])
    return relation.Relation.from_rows(tuple(names), list(found))


def _part(row: tuple, positions: tuple):
    """The codes of ``row`` at ``positions``: the code itself at one."""
    if len(positions) == 1:
        return row[positions[0]]
    return tuple([row[i] for i in positions])


def parts(rows: list, positions: tuple) -> list:
    """Each row's codes at ``positions`` (:func:`_part`)."""
    if len(positions) == 1:
        (i,) = positions
        return [row[i] for row in rows]
    return [tuple([row[i] for i in positions]) for row in rows]
