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
``forget`` may drop, ends the chain.

A computed value (:mod:`.computed`) is a step of the chain too: its
expression is evaluated on the value layer over the solution as the step
before it leaves it, each variable read where rdflib's ``forget`` keeps
it and from ``initBindings`` otherwise, and its value is bound, or the
solution left as it is where it errs. An expression that is rdflib's to
evaluate ends the chain: rdflib evaluates that ``Extend`` and offers the
hook the node below it again.
"""

from collections.abc import Iterator
from dataclasses import dataclass

from rdflib.plugins.sparql.evaluate import evalPart
from rdflib.plugins.sparql.evalutils import _eval
from rdflib.plugins.sparql.parserutils import CompValue
from rdflib.plugins.sparql.sparql import FrozenBindings, SPARQLError
from rdflib.term import Variable

from .. import trace
from ..filters.errors import ERROR
from ..nodes import field, term_class
from ..terms import term_of, view_of
from . import computed
from .solutions import _Solution, _solution

#: The most results a computed step keeps for the variables' terms it has
#: seen: what a solution repeats is evaluated once, and the memory a chain
#: holds stays bounded however many solutions it extends.
_MEMO_LIMIT = 4096


@dataclass(frozen=True, slots=True)
class _Step:
    """A computed value (``number``) as a step of a chain, binding
    ``target``. ``visible`` says, per variable of its expression, whether
    rdflib's ``forget`` keeps a solution's binding of it: the variable is in
    the ``Extend``'s ``_vars`` (``kept``), in the query's ``initBindings``,
    or not bound by the context the chain is evaluated in."""

    target: Variable
    number: computed.Computed
    visible: tuple
    kept: frozenset


def _eval_renames(ctx, store, part):
    """An ``Extend`` that starts a chain of renames and computed values
    (:func:`_chain`): the solutions of the node below the chain, which
    rdflib's ``evalPart`` offers the hook again, each extended once
    (:func:`_renamed`). Any other ``Extend`` is rdflib's."""
    steps, below = _chain(ctx, part)
    if not steps:
        raise NotImplementedError
    return _renamed(ctx, evalPart(ctx, below), steps)


def _chain(ctx, part: CompValue) -> tuple[tuple, CompValue]:
    """The steps of the ``Extend`` nodes from ``part`` down, innermost
    first, the order rdflib applies them, and the node below the last: a
    rename as a ``(target, source)`` pair, a computed value as a
    :class:`_Step`. The chain ends at an ``Extend`` that is neither: its
    expression is a variable outside its ``_vars``, or another expression
    :func:`computed.plan` refuses."""
    steps: list = []
    node = part
    init = ctx.initBindings or {}
    while getattr(node, "name", None) == "Extend":
        expr, kept = field(node, "expr"), frozenset(field(node, "_vars") or ())
        if term_class(expr) is Variable:
            if expr not in kept:
                break
            steps.append((field(node, "var"), expr))
        else:
            number = computed.plan(ctx, expr, binds=True)
            if number is None:
                break
            visible = tuple(v in kept or v in init or ctx[v] is None for v in number.variables)
            steps.append(_Step(field(node, "var"), number, visible, kept))
        node = field(node, "p")
    steps.reverse()
    return tuple(steps), node


def _renamed(ctx, solutions: Iterator, steps: tuple) -> Iterator[_Solution]:
    """``solutions``, each copied once with ``steps`` applied in order, as
    rdflib's ``evalExtend`` applies each. A rename's target takes the
    source's binding in the solution (where an earlier step made it, too),
    else its value in the context's ``initBindings``, where
    ``FrozenBindings`` looks a variable up next; a source bound in neither,
    or bound to an error, leaves the solution as it is. A computed value's
    target takes the value (:func:`_computed`). The copy keeps the
    solution's context, as ``merge`` does. The trace reports the chain once
    the solutions end (``renames_complete``); ``solutions`` is closed when
    these end, fail or are closed."""
    elapsed = trace.stopwatch()
    rows = 0
    memos = [None if isinstance(step, _Step) and step.number.each else {} for step in steps]
    try:
        for solution in solutions:
            bindings = dict(solution._d)
            for step, memo in zip(steps, memos, strict=True):
                if isinstance(step, _Step):
                    value = _computed(ctx, step, solution.ctx, bindings, memo)
                    if value is not None:
                        bindings[step.target] = value
                    continue
                target, source = step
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
        trace.event(
            "renames_complete",
            renames=sum(not isinstance(step, _Step) for step in steps),
            computed=sum(isinstance(step, _Step) for step in steps),
            rows=rows,
            elapsed_ns=elapsed(),
        )
        close = getattr(solutions, "close", None)
        if close is not None:
            close()


def _computed(ctx, step: _Step, solution_ctx, bindings: dict, memo: dict | None):
    """The term ``step``'s computed value binds over ``bindings``, a
    solution as the steps before it leave it, or ``None`` where it errs: each
    variable is read from the solution where rdflib's ``forget`` keeps it,
    else from ``initBindings``. The value is computed once per distinct tuple
    of those terms (``memo``, cleared when full), or for each solution
    without a ``memo``."""
    init = solution_ctx.initBindings or {}
    terms = tuple(
        bindings[var] if visible and var in bindings else init.get(var)
        for var, visible in zip(step.number.variables, step.visible, strict=True)
    )
    if memo is None:
        return _value(ctx, step, solution_ctx, bindings, terms)
    if terms not in memo:
        if len(memo) >= _MEMO_LIMIT:
            memo.clear()
        memo[terms] = _value(ctx, step, solution_ctx, bindings, terms)
    return memo[terms]


def _value(ctx, step: _Step, solution_ctx, bindings: dict, terms: tuple):
    """The value of ``step`` where its variables are bound to ``terms``, on
    the value layer; where one is no RDF term (an error, or what an
    application's function answered), by rdflib's ``_eval`` over the solution
    as ``evalExtend`` makes it."""
    try:
        views = tuple(None if term is None else view_of(term) for term in terms)
    except TypeError:
        frozen = FrozenBindings(solution_ctx, bindings).forget(ctx, _except=step.kept)
        value = _eval(step.number.expr, frozen)
        return None if isinstance(value, SPARQLError) else value
    found = step.number.value(views)
    return None if found is ERROR else term_of(found)
