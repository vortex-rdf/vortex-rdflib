"""A computed number: an ``Extend``'s expression whose value is a number
(arithmetic, a cast to a number) and that the FILTER fast route compiles
(:func:`plan`), evaluated on the value layer (:mod:`vortex_rdflib.filters.values`)
instead of by rdflib's evaluator. It follows SPARQL 1.1 where rdflib does not
(``docs/pushdown.md``, "SPARQL semantics"): ``xsd:float(7) / 3`` is the float
``"2.3333333"``, not rdflib's decimal.

Over rdflib's solutions it is a step of a chain of ``Extend`` nodes
(:mod:`.renames`); over a block's code rows, a column or an ORDER BY key of
the head (:class:`OverRows`, :mod:`.head`).
"""

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from rdflib.plugins.sparql.evalutils import _eval
from rdflib.plugins.sparql.sparql import FrozenBindings, SPARQLError
from rdflib.term import Literal, URIRef

from .. import filters, query_scope
from ..filters import compiler, exprs, numeric
from ..filters.errors import ERROR, UNKNOWN
from ..nodes import field
from ..settings import SETTINGS
from ..terms import TermView, view_of

_XSD = "http://www.w3.org/2001/XMLSchema#"

#: The casts whose value is a number.
_NUMBER_CASTS = frozenset(_XSD + name for name in ("integer", "decimal", "float", "double"))

#: The arithmetic nodes: an add-expr and a mul-expr.
_ARITHMETIC = frozenset({"AdditiveExpression", "MultiplicativeExpression"})


@dataclass(frozen=True, slots=True)
class Computed:
    """``expr``, compiled by the fast route into ``value``, a function of the
    term views of ``variables`` (``None`` for an unbound one) returning a
    term view, ``ERROR`` or ``UNKNOWN``."""

    expr: Any
    value: Callable[[tuple], Any]
    variables: tuple


def plan(expr) -> Computed | None:
    """``expr`` as a computed number, or ``None``: an expression whose value
    is not a number stays rdflib's, as does one outside the fast route (or
    with it switched off, ``VORTEX_RDF_FILTER_FAST=0``), one that draws anew
    on each call (``RAND()``), which the fast route would fold once, and one
    that holds an ``EXISTS``.

    Each expression is planned once per query (``QueryScope.plans``):
    rdflib offers a pattern's ``Extend`` to the hook again for each row it
    evaluates the pattern for, as it does a ``FILTER EXISTS`` body."""
    if not SETTINGS.fast_filters or not _numeric(expr):
        return None
    scope = query_scope.current()
    if scope is None:
        return _planned(expr)
    entry = scope.plans.get(id(expr))
    if entry is None or entry[0] is not expr:
        entry = scope.plans[id(expr)] = (expr, _planned(expr))
    return entry[1]


def _planned(expr) -> Computed | None:
    """:func:`plan`'s answer for a number-valued ``expr``."""
    if exprs.is_impure(expr) or exprs.has_exists(expr):
        return None
    variables = tuple(exprs.expr_vars(expr))
    value = compiler.compile_value(expr, variables, {})
    return None if value is None else Computed(expr, value, variables)


def _numeric(expr) -> bool:
    """Whether ``expr``'s value, where it has one, is a number: arithmetic or
    a cast to a number. rdflib wraps a bare operand in an add-expr or a
    mul-expr without operators, which is looked through."""
    while getattr(expr, "name", None) in _ARITHMETIC and field(expr, "other") is None:
        expr = field(expr, "expr")
    name = getattr(expr, "name", None)
    if name in _ARITHMETIC:
        return True
    return name == "Function" and str(field(expr, "iri")) in _NUMBER_CASTS


def literal(view) -> Literal:
    """A number's term view as the rdflib literal it is (which writes its
    lexical form as rdflib normalizes it)."""
    return Literal(view.lex, datatype=URIRef(view.dt))


def outcome(value) -> Any:
    """A computed number's ``value`` sorted out: the term view of a number,
    ``None`` for an error (the variable is left unbound), and ``UNKNOWN``
    where rdflib's evaluator decides — the fast route left the value to it,
    or the value is no number."""
    if value is ERROR:
        return None
    if value is UNKNOWN or numeric.numeric_operand(value) is None:
        return UNKNOWN
    return value


def term(value) -> Any:
    """What a computed number's ``value`` binds: as :func:`outcome` sorts it
    out, a number made the rdflib literal it is."""
    view = outcome(value)
    return view if view is None or view is UNKNOWN else literal(view)


# --- Over a block's code rows (the head) -----------------------------------


class OverRows:
    """Computed numbers over the code rows of a relation, for the head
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
        the result of each distinct key of ``rows`` — the term view of a
        number, the rdflib term rdflib's evaluator gives where the fast route
        leaves the value to it, or ``None`` where it errs.

        A variable no column holds is read as rdflib reads it: the context's
        binding, which every solution carries, where rdflib's evaluator sees
        it — an ``Extend``'s ``forget`` keeps only those of its ``_vars``
        (``kept``) and of ``initBindings``; an ORDER BY key sees every one
        (``kept`` is ``None``) — else the query's ``initBindings``."""
        columns = tuple(v for v in number.variables if v in schema)
        positions = tuple(schema.index(v) for v in columns)
        outside = {v: self._outside(v, kept) for v in number.variables if v not in schema}
        try:
            fixed = {v: None if t is None else view_of(t) for v, t in outside.items()}
        except TypeError:  # a binding no view holds: rdflib's evaluator decides
            fixed = None

        def key(row: tuple) -> tuple:
            return tuple(row[p] for p in positions)

        def result(codes: tuple):
            if fixed is not None:
                views = dict(zip(columns, self.views_of(codes), strict=True))
                env = tuple(views[v] if v in views else fixed[v] for v in number.variables)
                value = outcome(number.value(env))
                if value is not UNKNOWN:
                    return value
            bindings = {v: t for v, t in outside.items() if t is not None}
            for v, code in zip(columns, codes, strict=True):
                if code is not None:
                    bindings[v] = self.store._decode_term(code)
            value = _eval(number.expr, FrozenBindings(self.ctx, bindings))
            return None if isinstance(value, SPARQLError) else value

        keys = {key(row) for row in rows}
        if fixed is not None:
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
        """Each result of :meth:`results` as the code a column holds: a
        number's literal (made here, once per distinct key) or rdflib's term
        as the negative code standing for it in the query
        (``store._foreign_code``), an error as ``None`` (unbound)."""
        foreign = self.store._foreign_code
        return {
            key: None
            if found is None
            else foreign(literal(found) if isinstance(found, TermView) else found)
            for key, found in results.items()
        }
