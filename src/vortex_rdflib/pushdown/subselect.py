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
context that keeps only the query's ``initBindings`` (:func:`_alone`), and
answers each evaluation with the solutions compatible with the context's
bindings of the variables it projects: the rows a join with the context's
row keeps. The first evaluation reads the solutions as rdflib makes them, so
a sub-SELECT evaluated once is streamed, and they are kept only once read to
their end (:meth:`_Solved.streamed`); a later evaluation reads them kept
(:meth:`_Solved.compatible`), or solves the sub-SELECT whole when the first
was left before its end.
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
    solutions in this query and the context's active graph that are
    compatible with the context's bindings of the variables it projects. A
    shape other than rdflib's translation of a sub-SELECT is rdflib's.

    rdflib makes each named graph active in turn for a ``GRAPH ?g`` it
    evaluates, so the solutions are told by the graph the store reads for
    it (``VortexRdflibStore._graph_n3``, which leaves a graph name the file
    cannot hold to rdflib), and kept in the query's scope
    (``QueryScope.subselects``) for the rest of the query."""
    inner = field(part, "p")
    if getattr(inner, "name", None) == "values":
        return blocks._eval_block_node(ctx, store, part)
    projected = _projected(inner)
    if projected is None:
        raise NotImplementedError
    scope = query_scope.current()
    assert scope is not None, "the hook answers a node inside a query scope"
    key = (id(part), store._graph_n3(ctx.graph))
    solved = scope.subselects.get(key)
    if not (isinstance(solved, _Solved) and solved.part is part):
        solved = scope.subselects[key] = _Solved(part, inner)
        return solved.streamed(ctx, projected)
    if solved.rows is None:
        solved.solve(ctx)
    return solved.compatible(ctx, projected)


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


def _alone(ctx):
    """The context a sub-SELECT is solved in: a clone of ``ctx`` that keeps
    its active graph, prologue and blank nodes, and no binding beyond the
    query's ``initBindings``."""
    alone = ctx.clone()
    # An empty Bindings is falsy, so clone() would keep the context's own.
    alone.bindings = Bindings(d=ctx.initBindings or ())
    return alone


def _bindings_of(ctx, projected: tuple) -> list[tuple]:
    """The context's bindings of the ``projected`` variables, as ``(variable,
    term)`` pairs."""
    pairs = []
    for var in projected:
        term = ctx[var]
        if term is not None:
            pairs.append((var, term))
    return pairs


def _bound(row) -> dict:
    """A solution's bindings, without the variables rdflib carries as
    ``None``: a ``GROUP BY`` key the pattern never binds is one."""
    items = row._d.items() if hasattr(row, "_d") else row.items()
    return {var: term for var, term in items if term is not None}


class _Solved:
    """A sub-SELECT's solutions in one query and active graph, each the
    bindings it makes, in rdflib's order — ``None`` until an evaluation
    reads them to their end; and, per set of projected variables a context
    binds, an index of the solutions on their terms (:meth:`_index`)."""

    __slots__ = ("part", "inner", "rows", "_indexes")

    def __init__(self, part, inner) -> None:
        self.part = part
        self.inner = inner
        self.rows: list | None = None
        self._indexes: dict[tuple, tuple] = {}

    def streamed(self, ctx, projected: tuple) -> Iterator:
        """The first evaluation: the solutions read as rdflib makes them in
        a context of their own (:func:`_alone`), those compatible with the
        context's bindings of the ``projected`` variables yielded, as
        :meth:`compatible` yields them, and all of them kept once read to
        their end. An evaluation left before its end (an outer ``LIMIT``, an
        ``EXISTS`` that found its row) keeps none, so a later one solves the
        sub-SELECT whole (:meth:`solve`)."""
        return self._streamed(
            ctx, _bindings_of(ctx, projected), solutions._pushed_graph(ctx), trace.stopwatch()
        )

    def _streamed(self, ctx, bound: list, own_context: bool, started) -> Iterator:
        rows = []
        for row in evalPart(_alone(ctx), self.inner):
            bindings = _bound(row)
            rows.append(bindings)
            if all(bindings.get(var, term) == term for var, term in bound):
                yield solutions._solution(ctx.push() if own_context else ctx, bindings)
        if self.rows is None:
            self._keep(rows, started)

    def solve(self, ctx) -> None:
        """Solve the sub-SELECT whole, in a context of its own, and keep its
        solutions."""
        started = trace.stopwatch()
        self._keep([_bound(row) for row in evalPart(_alone(ctx), self.inner)], started)

    def _keep(self, rows: list, started) -> None:
        self.rows = rows
        trace.event("subselect_solved", rows=len(rows), elapsed_ns=started())

    def compatible(self, ctx, projected: tuple) -> Iterator:
        """The solutions kept that are compatible with the context's
        bindings of the ``projected`` variables (§18.5: none binds one to
        another term), in order, as solutions of the context's — each with a
        context of its own under a graph rdflib pushed
        (``solutions._pushed_graph``)."""
        rows = self.rows
        assert rows is not None, "the solutions are kept"
        bound = _bindings_of(ctx, projected)
        if bound:
            names, terms = zip(*bound, strict=True)
            rows = [rows[i] for i in self._matching(names, terms)]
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
        rows = self.rows
        assert rows is not None, "the solutions are kept"
        found = [
            i
            for i in partial
            if all(rows[i].get(var, term) == term for var, term in zip(names, terms, strict=True))
        ]
        return sorted(hits + found) if found else hits

    def _index(self, names: tuple) -> tuple[dict, list]:
        """The solutions that bind every one of ``names``, by their terms of
        them, and the positions of those that leave one unbound, checked
        one by one."""
        table: dict[tuple, list] = {}
        partial: list = []
        rows = self.rows
        assert rows is not None, "the solutions are kept"
        for i, row in enumerate(rows):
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
