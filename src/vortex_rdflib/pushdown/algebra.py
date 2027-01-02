"""What a block of the algebra is, read without matching anything: the
typed block the solver takes (:func:`block`, which refuses any other), the
variables it mentions, binds and may leave unbound, and the graph scope its
patterns are matched in (:class:`_GraphScope`).
"""

from dataclasses import dataclass
from typing import Any, ClassVar

from rdflib.term import BNode, URIRef, Variable

from ..nodes import field, term_class, var_like
from ..terms import canonical_spelling, parseable_iri


@dataclass(frozen=True, slots=True)
class _GraphScope:
    """How the block below sees the graph column of a match.

    ``n3`` is the graph the patterns are restricted to — ``None`` is the
    wildcard over every graph, ``""`` the default graph, a name its own graph.
    ``var`` is the variable a ``GRAPH ?g`` binds *from* the column instead, in
    which case ``n3`` is the wildcard and the default graph's rows are dropped
    (a ``GRAPH`` clause ranges over the named graphs only).
    """

    n3: str | None = None
    var: Variable | None = None


def _active_scope(ctx, store) -> _GraphScope:
    """The scope of a block that is not under a ``GRAPH`` node of its own: the
    graph the context has made active (the union default graph, a dataset's
    default graph, or the graph rdflib pushed for a ``GRAPH`` it evaluated
    itself)."""
    return _GraphScope(store._graph_n3(getattr(ctx, "graph", None)))


def _graph_scope(ctx, node: "Graph") -> _GraphScope:
    """The scope a ``GRAPH`` block establishes, mirroring rdflib's ``evalGraph``:
    a bound term names one graph, an unbound variable ranges over the named
    graphs. A term that cannot name a graph is left to rdflib rather than
    guessed at: one other than an IRI or a blank node, and an IRI vortex-rdf's
    parser rejects (:func:`~vortex_rdflib.terms.parseable_iri`), which the
    store answers with nothing."""
    term = node.term
    value = ctx[term]
    if value is None:
        return _GraphScope(None, term)
    kind = term_class(value)
    if kind is not BNode and not (kind is URIRef and parseable_iri(str(value))):
        raise NotImplementedError
    return _GraphScope(canonical_spelling(value), None)


def _peel_graph(ctx, node: "Block", scope) -> tuple:
    """Look through ``GRAPH`` blocks that name one graph, so the
    single-pattern fast paths below still apply to a block inside a named
    graph."""
    while isinstance(node, Graph):
        inner = _graph_scope(ctx, node)
        if inner.var is not None:
            break
        node, scope = node.inner, inner
    return node, scope


@dataclass(frozen=True, slots=True, eq=False)
class Block:
    """A block — a subtree of the algebra the solver takes into one
    code-space relation — converted from its algebra node by :func:`block`,
    the one statement of what a block may hold.

    ``name`` is rdflib's name for the algebra node (a sub-SELECT's, its
    parser's: see :class:`SubSelect`). ``vars`` are the
    variable-like terms the block mentions, in first-seen order (static: what rdflib's ``_vars`` is
    made of); ``bound_vars`` those its solutions can bind (a MINUS's right
    side removes rows, it binds nothing); ``nullable`` those it may leave
    unbound — those an OPTIONAL's right side introduces, every one its left
    side does not bind, and a VALUES table's UNDEF.

    A ``GRAPH ?g``'s variable is nullable only where an OPTIONAL's right side
    names it and its left side does not bind it, or a VALUES table leaves it
    UNDEF; the solver leaves both to rdflib (see ``blocks._solve_left_join``,
    ``blocks._solve_minus`` and :func:`relation._shared_key_ok`). Otherwise
    the graph column is bound in every row below the ``GRAPH``, and when both
    sides of an OPTIONAL are under the same one, the join on it keeps them in
    the same graph.
    """

    name: ClassVar[str]
    vars: tuple
    bound_vars: tuple
    nullable: frozenset

    @property
    def single(self) -> tuple | None:
        """The one triple pattern the block is, if it is a BGP of one."""
        return None

    def carries_graph(self, var) -> bool:
        """Whether the rows of the block under ``GRAPH var`` carry its graph
        column: a pattern of the block is matched in that scope, so the
        column names the graph each row was solved in.

        A part without the column (an empty group, a VALUES table, a
        ``GRAPH`` of another graph) is the same in every named graph. A join
        with a part that has it repeats it per graph, as rdflib does; an
        OPTIONAL or a MINUS whose right side alone has it cannot, and raises
        ``NotImplementedError``."""
        return False


@dataclass(frozen=True, slots=True, eq=False)
class Bgp(Block):
    """A basic graph pattern: its ``triples``."""

    name: ClassVar[str] = "BGP"
    triples: tuple

    @property
    def single(self) -> tuple | None:
        return self.triples[0] if len(self.triples) == 1 else None

    def carries_graph(self, var) -> bool:
        return bool(self.triples)


@dataclass(frozen=True, slots=True, eq=False)
class Filter(Block):
    """A FILTER of ``expr`` over the ``inner`` block. ``kept`` are the context
    variables rdflib keeps for it when it forgets the others — the node's
    ``_vars``; the query's ``initBindings`` are kept too — or ``None``
    directly inside an EXISTS body, where it sees every binding."""

    name: ClassVar[str] = "Filter"
    expr: Any
    kept: frozenset | None
    inner: Block

    def carries_graph(self, var) -> bool:
        return self.inner.carries_graph(var)


@dataclass(frozen=True, slots=True, eq=False)
class Join(Block):
    """A group join of ``left`` and ``right``, ``lazy`` where rdflib solves
    the right side per left row."""

    name: ClassVar[str] = "Join"
    left: Block
    right: Block
    lazy: bool

    def carries_graph(self, var) -> bool:
        left, right = self.left.carries_graph(var), self.right.carries_graph(var)
        return left or right


@dataclass(frozen=True, slots=True, eq=False)
class LeftJoin(Block):
    """An OPTIONAL of ``right`` on ``left`` under the condition ``expr``."""

    name: ClassVar[str] = "LeftJoin"
    left: Block
    right: Block
    expr: Any

    def carries_graph(self, var) -> bool:
        return _left_carries_graph(self.left, self.right, var)


@dataclass(frozen=True, slots=True, eq=False)
class Minus(Block):
    """``left`` MINUS ``right``."""

    name: ClassVar[str] = "Minus"
    left: Block
    right: Block

    def carries_graph(self, var) -> bool:
        return _left_carries_graph(self.left, self.right, var)


@dataclass(frozen=True, slots=True, eq=False)
class Union(Block):
    """A UNION of ``left`` and ``right``: a block under an aggregate alone
    (:func:`block`'s ``every_row``), where every row is read. Its rows are each
    branch's, solved on its own, after those of the branch before, as
    rdflib's ``evalUnion`` gives them (``blocks._solve_union``). A variable
    some branch does not bind may be unbound."""

    name: ClassVar[str] = "Union"
    left: Block
    right: Block

    @property
    def branches(self) -> tuple:
        """The branches in order, through the UNIONs rdflib nests to the
        left: ``{A} UNION {B} UNION {C}`` is ``Union(Union(A, B), C)``."""
        found: list = []
        for side in (self.left, self.right):
            found.extend(side.branches if isinstance(side, Union) else (side,))
        return tuple(found)

    def carries_graph(self, var) -> bool:
        """Whether every branch carries the column. A branch without it is
        the same in every named graph and one with it is not, so a UNION of
        the two raises ``NotImplementedError``."""
        carried = {branch.carries_graph(var) for branch in self.branches}
        if len(carried) > 1:
            raise NotImplementedError
        return carried.pop()


@dataclass(frozen=True, slots=True, eq=False)
class Values(Block):
    """An inline VALUES table: its ``rows``, each a tuple of its terms in
    ``vars`` order, ``None`` for an UNDEF."""

    name: ClassVar[str] = "ToMultiSet"
    rows: tuple


@dataclass(frozen=True, slots=True, eq=False)
class SubSelect(Block):
    """A sub-SELECT beside a group — a side of a group join, an OPTIONAL or
    a MINUS — as the table of the solutions it projects, solved first and on
    its own (``blocks._solve_subselect``): SPARQL evaluates it bottom-up
    (§18.2.1), so no binding of the group reaches it. ``part`` is its
    ``ToMultiSet`` node. A VALUES table's node has that name too, so the
    leaf takes the one rdflib's parser gives the clause, and the trace tells
    the two apart. What its solutions bind is known only once it is solved:
    every variable it projects may be unbound."""

    name: ClassVar[str] = "SubSelect"
    part: Any

    def carries_graph(self, var) -> bool:
        """Never asked: the solutions are those of the graph the context
        has made active, which no graph column tells apart, and
        :func:`block` takes no ``GRAPH`` over a sub-SELECT."""
        raise NotImplementedError


@dataclass(frozen=True, slots=True, eq=False)
class Graph(Block):
    """A GRAPH ``term`` over the ``inner`` block. The graph term binds in
    every row of the block below it, and comes last, as it does in a
    matched pattern's schema."""

    name: ClassVar[str] = "Graph"
    term: Any
    inner: Block

    def carries_graph(self, var) -> bool:
        return self.term == var and self.inner.carries_graph(var)


def _left_carries_graph(left: Block, right: Block, var) -> bool:
    """An OPTIONAL's or a MINUS's :meth:`Block.carries_graph`: its left
    side's, which a right side that alone carries it cannot be."""
    left_carries, right_carries = left.carries_graph(var), right.carries_graph(var)
    if right_carries and not left_carries:
        raise NotImplementedError
    return left_carries


def _merged(first: tuple, second) -> tuple:
    """``first``, then the terms of ``second`` it lacks, in order."""
    return first + tuple(dict.fromkeys([term for term in second if term not in first]))


def block(node, every_row: bool = False) -> Block:
    """``node`` as the block the solver takes; ``NotImplementedError`` for
    anything it does not — the capability check, made eagerly, before
    anything is matched. Where ``every_row`` says every row is read — under
    an aggregate — a UNION is a block (:class:`Union`), and so is a
    sub-SELECT alone, as the table of its solutions (:class:`SubSelect`). A
    join to an empty BGP, which yields one empty solution, is its other
    side's block."""
    name = getattr(node, "name", None)
    if name == "BGP":
        triples = tuple(field(node, "triples"))
        found = tuple(dict.fromkeys([t for triple in triples for t in triple if var_like(t)]))
        return Bgp(found, found, frozenset(), triples)
    if name == "Filter":
        inner = block(field(node, "p"), every_row)
        return Filter(
            inner.vars,
            inner.bound_vars,
            inner.nullable,
            field(node, "expr"),
            _filter_kept(node),
            inner,
        )
    if name == "Graph":
        inner = block(field(node, "p"), every_row)
        if _holds_subselect(inner):
            # rdflib's evalGraph makes the graph active, and the hook takes
            # the group below it, its sub-SELECT solved in that graph.
            raise NotImplementedError
        term = field(node, "term")
        own = (term,) if var_like(term) else ()
        return Graph(
            _merged(inner.vars, own),
            _merged(inner.bound_vars, own),
            inner.nullable,
            term,
            inner,
        )
    if name == "Union" and not every_row:
        raise NotImplementedError
    if every_row and is_subselect(node):
        return _side(node, every_row)
    if name == "Join" and (other := _unwrap_empty_joins(node)) is not node:
        # One empty solution joins every solution unchanged: the joins to an
        # empty BGP rdflib leaves around each group of an EXISTS body, which
        # its simplify never reaches (vortex-rdflib#120), are their other
        # side's block — that side's columns are not crossed with ``()``.
        return _side(other, every_row)
    if name in ("Join", "LeftJoin", "Minus", "Union"):
        left, right = _side(field(node, "p1"), every_row), _side(field(node, "p2"), every_row)
        mentioned = _merged(left.vars, right.vars)
        if name == "Minus":
            return Minus(mentioned, left.bound_vars, left.nullable, left, right)
        bound = _merged(left.bound_vars, right.bound_vars)
        nullable = left.nullable | right.nullable
        if name == "Union":
            # A variable one branch binds and the other does not is unbound
            # in the other's rows.
            partial = frozenset(left.bound_vars) ^ frozenset(right.bound_vars)
            return Union(mentioned, bound, nullable | partial, left, right)
        if name == "Join":
            return Join(mentioned, bound, nullable, left, right, bool(field(node, "lazy")))
        nullable |= frozenset(right.vars) - frozenset(left.bound_vars)
        return LeftJoin(mentioned, bound, nullable, left, right, field(node, "expr"))
    if name == "ToMultiSet" and getattr(values := field(node, "p"), "name", None) == "values":
        found, rows, nullable = _values_table(field(values, "res"))
        return Values(found, found, nullable, rows)
    raise NotImplementedError


def _side(node, every_row: bool = False) -> Block:
    """A side of a group join, an OPTIONAL or a MINUS, or a branch of a
    UNION: a block (:func:`block`, with ``every_row``), or a sub-SELECT as
    the table of its solutions (:class:`SubSelect`). A sub-SELECT alone is a
    block only where every row is read: read as rdflib solves it, it is
    streamed (``subselect._Solved.streamed``)."""
    if not is_subselect(node):
        return block(node, every_row)
    projected = _projected(field(node, "p"))
    if projected is None:
        raise NotImplementedError
    return SubSelect(projected, projected, frozenset(projected), node)


def _holds_subselect(node: Block) -> bool:
    """Whether a sub-SELECT is a leaf of the block."""
    if isinstance(node, SubSelect):
        return True
    if isinstance(node, (Filter, Graph)):
        return _holds_subselect(node.inner)
    if isinstance(node, (Join, LeftJoin, Minus, Union)):
        return _holds_subselect(node.left) or _holds_subselect(node.right)
    return False


def is_subselect(node) -> bool:
    """Whether an algebra node is a sub-SELECT: a ``ToMultiSet`` over
    anything but a VALUES table."""
    return (
        getattr(node, "name", None) == "ToMultiSet"
        and getattr(field(node, "p"), "name", None) != "values"
    )


def subselect_limit(node) -> int | None:
    """The ``LIMIT`` of a sub-SELECT's query (:func:`is_subselect`), which
    rdflib translates to an outermost ``Slice``; ``None`` for a query without
    one, and for any other node."""
    if not is_subselect(node) or getattr(query := field(node, "p"), "name", None) != "Slice":
        return None
    length = field(query, "length")
    return None if length is None else int(length)


def _projected(node) -> tuple | None:
    """The variables a sub-SELECT projects: its ``Project``'s, which rdflib
    wraps in a ``Distinct`` or a ``Reduced`` and then a ``Slice``; ``None``
    for another shape."""
    if getattr(node, "name", None) == "Slice":
        node = field(node, "p")
    if getattr(node, "name", None) in ("Distinct", "Reduced"):
        node = field(node, "p")
    if getattr(node, "name", None) != "Project":
        return None
    pv = field(node, "PV")
    return (pv,) if term_class(pv) is Variable else tuple(pv)


def _kept(node) -> frozenset | None:
    """rdflib's ``_vars`` of an algebra node, ``None`` where it has none."""
    found = field(node, "_vars")
    return None if found is None else frozenset(found)


def _filter_kept(node) -> frozenset | None:
    """The variables of its context a ``Filter`` node's expression sees, as
    rdflib's ``evalFilter`` has them: those of its ``_vars``, or every one
    (``None``) where it shares its group's scope (``no_isolated_scope``), as
    a ``HAVING`` does."""
    if field(node, "no_isolated_scope"):
        return None
    return _kept(node) or frozenset()


def _values_table(rows) -> tuple[tuple, tuple, frozenset]:
    """A VALUES table as ``(variables, rows, nullable)``: its variables, in
    first-seen order; each row a tuple of its terms in that order
    (:func:`_cell`); and the variables some row leaves unbound."""
    found: dict = {}
    for row in rows:
        for var in row:
            if var not in found:
                found[var] = None
    variables = tuple(found)
    table = tuple([tuple([_cell(row.get(var)) for var in variables]) for row in rows])
    nullable = frozenset(
        [var for i, var in enumerate(variables) if any([row[i] is None for row in table])]
    )
    return variables, table, nullable


def _cell(value):
    """A VALUES row's term for a variable: ``None`` for ``UNDEF`` — rdflib's
    plain string, where a bound value is a term — or for no entry at all."""
    return None if value.__class__ is str and value == "UNDEF" else value


def _scoped_vars(node: Block, scope: _GraphScope) -> tuple:
    """A block's variable-like terms, plus the graph variable an enclosing
    ``GRAPH ?g`` binds in every row of it."""
    if scope.var is not None and scope.var not in node.vars:
        return (*node.vars, scope.var)
    return node.vars


def _block_vars(ctx, node: Block, scope: _GraphScope) -> list:
    """The variables a block binds: its variable-like terms the context has
    not bound, in first-seen order (static, no matching)."""
    return [term for term in _scoped_vars(node, scope) if ctx[term] is None]


def _group_vars(ctx, node: Block) -> list:
    """The variables a block's own solutions bind in rdflib's evaluation: its
    variable-like terms the context has not bound, none from a MINUS's right
    side, and an enclosing ``GRAPH ?g``'s variable only where the block binds
    it itself — rdflib's ``evalGraph`` joins the graph in after the group is
    solved."""
    return [var for var in node.bound_vars if ctx[var] is None]


def _unwrap_empty_joins(node):
    """rdflib never simplifies an EXISTS body, so a group translates to a
    Join with an empty BGP on one side; look through those."""
    while getattr(node, "name", None) == "Join":
        p1, p2 = field(node, "p1"), field(node, "p2")
        if getattr(p1, "name", None) == "BGP" and not field(p1, "triples"):
            node = p2
        elif getattr(p2, "name", None) == "BGP" and not field(p2, "triples"):
            node = p1
        else:
            break
    return node
