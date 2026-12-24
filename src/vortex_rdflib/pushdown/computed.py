"""A computed number: an ``Extend``'s expression whose value is a number
(arithmetic, a cast to a number) and that the FILTER fast route compiles
(:func:`plan`), evaluated on the value layer (:mod:`vortex_rdflib.filters.values`)
instead of by rdflib's evaluator. It follows SPARQL 1.1 where rdflib does not
(``docs/pushdown.md``, "SPARQL semantics"): ``xsd:float(7) / 3`` is the float
``"2.3333333"``, not rdflib's decimal.

Over rdflib's solutions it is a step of a chain of ``Extend`` nodes
(:mod:`.renames`).
"""

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from rdflib.term import Literal, URIRef

from ..filters import compiler, exprs, values
from ..filters.values import ERROR, UNKNOWN
from ..nodes import field
from ..settings import SETTINGS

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
    that holds an ``EXISTS``."""
    if not SETTINGS.fast_filters or not _numeric(expr):
        return None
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


def term(value) -> Any:
    """What a computed number's ``value`` binds: the rdflib literal of a
    number, ``None`` for an error (the variable is left unbound), and
    ``UNKNOWN`` where rdflib's evaluator decides — the fast route left the
    value to it, or the value is no number."""
    if value is ERROR:
        return None
    if value is UNKNOWN or values.numeric_operand(value) is None:
        return UNKNOWN
    return literal(value)
