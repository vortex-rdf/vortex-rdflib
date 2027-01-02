"""A computed value: the expression of an ``Extend`` (a BIND, a SELECT
expression) or an ORDER BY key, compiled as a FILTER's is (:func:`plan`) and
evaluated on the value layer (:mod:`vortex_rdflib.filters`), so that it has one
value whatever clause computes it. It follows SPARQL 1.1 where rdflib does not
(``docs/pushdown.md``, "SPARQL semantics"): ``xsd:float(7) / 3`` is the float
``"2.3333333"``, not rdflib's decimal.

Over rdflib's solutions it is a step of a chain of ``Extend`` nodes
(:mod:`.renames`); over a block's code rows, a column or an ORDER BY key of
the head (:class:`OverRows`, :mod:`.head`).
"""

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from .. import filters, query_scope
from ..filters import compiler, exprs
from ..filters.errors import ERROR
from ..settings import SETTINGS
from ..terms import TermView, view_of


@dataclass(frozen=True, slots=True)
class Computed:
    """An expression compiled into ``value``, a function of the term views
    of ``variables`` (``None`` for an unbound one) returning a term view or
    ``ERROR``. ``each`` says it is to be evaluated for each solution, and not
    once for the terms it reads."""

    expr: Any
    value: Callable[[tuple], Any]
    variables: tuple
    each: bool = False


def plan(ctx, expr, binds: bool = False) -> Computed | None:
    """``expr`` as a computed value, or ``None`` where it is rdflib's to
    evaluate (:func:`~vortex_rdflib.filters.compiler.compile_value`): one that
    holds an ``EXISTS`` or a call such as ``RAND()``, and every expression
    while the fast route is switched off (``VORTEX_RDF_FILTER_FAST=0``).

    An application's function is called once for the terms it is given, as in
    a FILTER, but where the value is bound in each solution (``binds``, for a
    BIND or a SELECT expression), as ``ex:newId()`` may be meant to differ
    (:attr:`Computed.each`).

    Each expression is planned once per query (``QueryScope.plans``):
    rdflib offers a pattern's ``Extend`` to the hook again for each row it
    evaluates the pattern for, as it does a ``FILTER EXISTS`` body."""
    if not SETTINGS.fast_filters:
        return None
    scope = query_scope.current()
    if scope is None:
        return _planned(ctx, expr, binds)
    entry = scope.plans.get(id(expr))
    if entry is None or entry[0] is not expr:
        entry = scope.plans[id(expr)] = (expr, _planned(ctx, expr, binds))
    return entry[1]


def _planned(ctx, expr, binds: bool) -> Computed | None:
    variables = tuple(exprs.expr_vars(expr))
    each = binds and compiler.calls_application(expr)
    value = compiler.compile_value(expr, variables, {}, ctx, each)
    return None if value is None else Computed(expr, value, variables, each)


# --- Over a block's code rows (the head) -----------------------------------


class OverRows:
    """Computed values over the code rows of a relation, for the head
    (:func:`.head._eval_head`): each evaluated once per distinct tuple of
    the codes it reads, on the value layer, every code parsed into a term
    view once for the head."""

    def __init__(self, ctx, store):
        self.ctx, self.store = ctx, store
        self.init = ctx.initBindings or {}
        self.views: dict = {}
        self.views_of = filters._code_views(store, self.views)

    def results(self, number: Computed, schema: tuple, rows, kept: frozenset | None):
        """``number`` over ``rows``, code rows of ``schema``: the function
        giving a row's key, the codes of the columns ``number`` reads, and
        the term view each distinct key of ``rows`` gives, ``None`` where it
        errs.

        A variable no column holds is read as rdflib reads it: the context's
        binding, which every solution carries, where rdflib's evaluator sees
        it — an ``Extend``'s ``forget`` keeps only those of its ``_vars``
        (``kept``) and of ``initBindings``; an ORDER BY key sees every one
        (``kept`` is ``None``) — else the query's ``initBindings``. A binding
        that is no RDF term leaves the head to rdflib
        (``NotImplementedError``)."""
        columns = tuple(v for v in number.variables if v in schema)
        positions = tuple(schema.index(v) for v in columns)
        outside = {v: self._outside(v, kept) for v in number.variables if v not in schema}
        try:
            fixed = {v: None if t is None else view_of(t) for v, t in outside.items()}
        except TypeError as error:
            raise NotImplementedError from error

        def key(row: tuple) -> tuple:
            return tuple(row[p] for p in positions)

        def result(codes: tuple) -> TermView | None:
            views = dict(zip(columns, self.views_of(codes), strict=True))
            value = number.value(
                tuple(views[v] if v in views else fixed[v] for v in number.variables)
            )
            return None if value is ERROR else value

        keys = {key(row) for row in rows}
        # The dictionary codes are parsed in one batch, not one call each.
        read = {code for codes in keys for code in codes if code is not None and code >= 0}
        filters.decode_views(self.store, list(read), self.views)
        return key, {codes: result(codes) for codes in keys}

    def _outside(self, var, kept: frozenset | None):
        """The term rdflib's evaluator reads for ``var``, a variable no
        column holds, or ``None`` (unbound)."""
        bound = self.ctx[var]
        if bound is not None and (kept is None or var in kept or var in self.init):
            return bound
        return self.init.get(var)

    def codes(self, results: dict) -> dict:
        """Each result of :meth:`results` as the code a column holds: the
        negative code standing for the value in the query
        (``ForeignTerms.code``), an error as ``None`` (unbound)."""
        code = self.store._terms().foreign.code
        return {key: None if view is None else code(view) for key, view in results.items()}
