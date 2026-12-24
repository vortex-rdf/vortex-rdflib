"""A chain of renames — ``Extend`` nodes whose expression is a variable —
applied to the solutions of the node below it in one step
(:func:`_eval_renames`).

rdflib writes one rename for each variable an aggregate query projects. Its
``AggregateJoin`` binds ``__agg_1__``, ``__agg_2__``…, and ``SELECT ?g
(COUNT(?s) AS ?n) … GROUP BY ?g`` reads ``Extend(Extend(AggregateJoin, ?g :=
__agg_2__), ?n := __agg_1__)``. Its ``evalExtend`` makes each step copy the
whole solution twice (``forget``, then ``merge``) through ``FrozenBindings``'
``Mapping`` methods, which type-check every key. The hook copies each
solution once, with every rename of the chain applied.

That is the solution rdflib's steps make wherever each rename's source is in
its ``Extend``'s ``_vars``, the variables its pattern may bind, as an
aggregate's always is. ``forget`` then keeps the source, so each step binds
the target to the source's binding where the solution has one (``None``
included, as rdflib carries a group key its rows leave unbound), to the
query's ``initBindings`` value where only those bind it, and leaves the
solution as it is otherwise. A source outside ``_vars``, such as
``BIND(?x AS ?y)`` over a pattern that does not bind ``?x``, which
``forget`` may drop, ends the chain, as does an expression other than a
variable: rdflib evaluates that ``Extend`` and offers the hook the node
below it again.
"""

from collections.abc import Iterator

from rdflib.plugins.sparql.evaluate import evalPart
from rdflib.plugins.sparql.parserutils import CompValue
from rdflib.plugins.sparql.sparql import SPARQLError
from rdflib.term import Variable

from .. import trace
from ..nodes import field, term_class
from .solutions import _Solution, _solution


def _eval_renames(ctx, store, part):
    """An ``Extend`` that starts a chain of renames (:func:`_chain`): the
    solutions of the node below the chain, which rdflib's ``evalPart``
    offers the hook again, each renamed once (:func:`_renamed`). Any other
    ``Extend`` is rdflib's."""
    renames, below = _chain(part)
    if not renames:
        raise NotImplementedError
    return _renamed(evalPart(ctx, below), renames)


def _chain(part: CompValue) -> tuple[tuple, CompValue]:
    """The renames of the ``Extend`` nodes from ``part`` down, as ``(target,
    source)`` pairs innermost first, the order rdflib applies them, and the
    node below the last: the chain ends at an ``Extend`` whose expression is
    not a variable of its ``_vars``."""
    renames = []
    node = part
    while getattr(node, "name", None) == "Extend":
        source = field(node, "expr")
        if term_class(source) is not Variable or source not in (field(node, "_vars") or ()):
            break
        renames.append((field(node, "var"), source))
        node = field(node, "p")
    renames.reverse()
    return tuple(renames), node


def _renamed(solutions: Iterator, renames: tuple) -> Iterator[_Solution]:
    """``solutions``, each copied once with ``renames`` applied in order, as
    rdflib's ``evalExtend`` applies each: the target takes the source's
    binding in the solution (where an earlier rename made it, too), else its
    value in the context's ``initBindings``, where ``FrozenBindings`` looks
    a variable up next; a source bound in neither, or bound to an error,
    leaves the solution as it is. The copy keeps the solution's context, as
    ``merge`` does. The trace reports the chain once the solutions end
    (``renames_complete``); ``solutions`` is closed when these end, fail or
    are closed."""
    elapsed = trace.stopwatch()
    rows = 0
    try:
        for solution in solutions:
            bindings = dict(solution._d)
            for target, source in renames:
                if source in bindings:
                    value = bindings[source]
                else:
                    init = solution.ctx.initBindings
                    if not init or source not in init:
                        continue
                    value = init[source]
                if not isinstance(value, SPARQLError):
                    bindings[target] = value
            rows += 1
            yield _solution(solution.ctx, bindings)
    finally:
        trace.event("renames_complete", renames=len(renames), rows=rows, elapsed_ns=elapsed())
        close = getattr(solutions, "close", None)
        if close is not None:
            close()
