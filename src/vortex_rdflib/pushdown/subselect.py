"""A sub-SELECT — a ``ToMultiSet`` over a query rather than a VALUES table —
solved once per query on its own, and joined on the variables it projects
(:func:`_eval_multiset`).

SPARQL evaluates a sub-SELECT bottom-up, as a multiset the group around it
joins (§18.2.1): a variable it does not project is private to it, and no
outer binding reaches one. rdflib solves the right side of a lazy join, of
an ``OPTIONAL`` and an ``EXISTS`` body once per row, with that row's bindings
in the context, so a sub-SELECT there sees all of them, its private
variables' included: in ``?o :price ?p { SELECT (AVG(?p) AS ?avg) WHERE { ?x
:price ?p } }``, each row's average covers the row's own price alone
(vortex-rdflib#45). A ``LIMIT`` or an aggregate in it is applied per row
too. The hook solves the sub-SELECT once per query and active graph, in a
context that keeps only the query's ``initBindings`` (:func:`_solved`), and
answers each evaluation with the solutions compatible with the context's
bindings of the variables it projects: the rows a join with the context's
row keeps (:meth:`_Solved.compatible`).
"""

from collections.abc import Iterator

from rdflib.plugins.sparql.evaluate import evalPart
from rdflib.plugins.sparql.sparql import Bindings
from rdflib.term import Variable

from .. import query_scope, trace
from ..nodes import field, term_class
from . import blocks, solutions


def is_subselect(node) -> bool:
    """Whether an algebra node is a sub-SELECT: a ``ToMultiSet`` over
    anything but a VALUES table."""
    return (
        getattr(node, "name", None) == "ToMultiSet"
        and getattr(field(node, "p"), "name", None) != "values"
    )


def _eval_multiset(ctx, store, part):
    """A ``ToMultiSet`` node: a VALUES table as a block, a sub-SELECT as its
    solutions in the query (:func:`_solved`) compatible with the context's
    bindings of the variables it projects. A shape other than rdflib's
    translation of a sub-SELECT is rdflib's."""
    inner = field(part, "p")
    if getattr(inner, "name", None) == "values":
        return blocks._eval_block_node(ctx, store, part)
    projected = _projected(inner)
    if projected is None:
        raise NotImplementedError
    return _solved(ctx, store, part, inner).compatible(ctx, projected)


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


def _solved(ctx, store, part, inner) -> "_Solved":
    """The sub-SELECT's solutions in this query and the context's active
    graph (rdflib makes each named graph active in turn for a ``GRAPH ?g``
    it evaluates), told by the graph the store reads for it
    (``VortexRdflibStore._graph_n3``, which leaves a graph name the file
    cannot hold to rdflib): solved on its first evaluation, in a clone of
    the context that keeps its active graph, prologue and blank nodes but no
    binding beyond the query's ``initBindings``, and kept in the query's
    scope (``QueryScope.subselects``) for the rest of the query."""
    scope = query_scope.current()
    assert scope is not None, "the hook answers a node inside a query scope"
    key = (id(part), store._graph_n3(ctx.graph))
    solved = scope.subselects.get(key)
    if isinstance(solved, _Solved) and solved.part is part:
        return solved
    started = trace.stopwatch()
    alone = ctx.clone()
    # An empty Bindings is falsy, so clone() would keep the context's own.
    alone.bindings = Bindings(d=ctx.initBindings or ())
    rows = [_bound(row) for row in evalPart(alone, inner)]
    solved = scope.subselects[key] = _Solved(part, rows)
    trace.event("subselect_solved", rows=len(rows), elapsed_ns=started())
    return solved


def _bound(row) -> dict:
    """A solution's bindings, without the variables rdflib carries as
    ``None``: a ``GROUP BY`` key the pattern never binds is one."""
    items = row._d.items() if hasattr(row, "_d") else row.items()
    return {var: term for var, term in items if term is not None}


class _Solved:
    """A sub-SELECT's solutions in one query and active graph, each the
    bindings it makes, in rdflib's order; and, per set of projected
    variables a context binds, an index of the solutions on their terms
    (:meth:`_index`)."""

    __slots__ = ("part", "rows", "_indexes")

    def __init__(self, part, rows: list) -> None:
        self.part = part
        self.rows = rows
        self._indexes: dict[tuple, tuple] = {}

    def compatible(self, ctx, projected: tuple) -> Iterator:
        """The solutions compatible with the context's bindings of the
        ``projected`` variables (§18.5: none binds one to another term), in
        order, as solutions of the context's — each with a context of its
        own under a graph rdflib pushed (``solutions._pushed_graph``)."""
        names, terms = [], []
        for var in projected:
            term = ctx[var]
            if term is not None:
                names.append(var)
                terms.append(term)
        rows = self.rows
        if names:
            rows = [rows[i] for i in self._matching(tuple(names), tuple(terms))]
        own_context = solutions._pushed_graph(ctx)
        return (
            solutions._solution(ctx.push() if own_context else ctx, bindings) for bindings in rows
        )

    def _matching(self, names: tuple, terms: tuple) -> list:
        """The positions of the solutions that bind each of ``names`` to its
        term in ``terms`` or leave it unbound, in order."""
        index = self._indexes.get(names)
        if index is None:
            index = self._indexes[names] = self._index(names)
        table, partial = index
        hits = table.get(terms, [])
        if not partial:
            return hits
        found = [
            i
            for i in partial
            if all(
                self.rows[i].get(var, term) == term for var, term in zip(names, terms, strict=True)
            )
        ]
        return sorted(hits + found) if found else hits

    def _index(self, names: tuple) -> tuple[dict, list]:
        """The solutions that bind every one of ``names``, by their terms of
        them, and the positions of those that leave one unbound, checked
        one by one."""
        table: dict[tuple, list] = {}
        partial: list = []
        for i, row in enumerate(self.rows):
            if all(var in row for var in names):
                key = tuple([row[var] for var in names])
                found = table.get(key)
                if found is None:
                    table[key] = [i]
                else:
                    found.append(i)
            else:
                partial.append(i)
        return table, partial
