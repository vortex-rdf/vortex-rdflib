"""``SUM``, ``AVG``, ``MIN``, ``MAX`` and ``SAMPLE`` folded over each
group's codes, their argument evaluated once per distinct code
(:class:`_Fold`).
"""

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from rdflib.plugins.sparql.aggregates import Aggregator
from rdflib.plugins.sparql.evalutils import _eval
from rdflib.plugins.sparql.parserutils import CompValue
from rdflib.plugins.sparql.sparql import FrozenBindings
from rdflib.term import Identifier, Literal, URIRef, Variable
from vortex_rdf import U64Column

from .. import filters, nodes
from ..filters import compiler, exprs, values
from ..settings import SETTINGS
from ..terms import TermView, view_of
from . import aliasing
from .partition import Partition

#: The aggregates folded over a group's values (:class:`_Fold`).
_FOLDED = frozenset(
    {"Aggregate_Sum", "Aggregate_Avg", "Aggregate_Min", "Aggregate_Max", "Aggregate_Sample"}
)


@dataclass(frozen=True, slots=True)
class _Fold:
    """``SUM``, ``AVG``, ``MIN``, ``MAX`` or ``SAMPLE`` — ``agg``, its
    algebra node — of a variable, ``var``, or of an expression of that
    variable alone the fast route compiles (``value``,
    :func:`~vortex_rdflib.filters.compiler.compile_value`), folded over each
    group's codes of ``var`` as SPARQL 1.1 defines the set function
    (§18.5.1), rdflib's evaluator deciding a value the fast route leaves
    ``UNKNOWN``.

    A row's value is its term, an error where the variable is unbound (the
    expression's value, which may be a term, for an expression). ``SUM`` is
    op:numeric-add over the values (:func:`~vortex_rdflib.filters.values.numeric_sum`),
    an error when one is an error or not a number; ``AVG`` that sum divided
    by the count of values that are not errors, ``0`` when there are none;
    ``MIN`` and ``MAX`` the least and greatest number, the first in row
    order of equal ones, where every value is a number other than NaN, and
    otherwise rdflib's own fold of the group's rows (its ``Minimum`` and
    ``Maximum``), which orders terms SPARQL leaves unordered; ``SAMPLE`` the
    first bound value. DISTINCT drops the values equal terms repeat. An
    error leaves the aggregate unbound."""

    agg: Any
    var: Variable
    value: Callable | None = None
    #: The expression's :func:`~vortex_rdflib.filters.exprs.value_key`: the
    #: query's values of it by code (``QueryTerms.values``) are shared with
    #: every FILTER operand of the same expression.
    key: tuple | None = None
    #: The expression's value at a term's spelling, without its view, where
    #: :func:`~vortex_rdflib.filters.compiler.spelled_value` reads it, else
    #: ``None``.
    spelled: values.SpelledCast | None = None

    @property
    def res(self) -> Variable:
        return nodes.field(self.agg, "res")

    @property
    def distinct(self) -> bool:
        return bool(nodes.field(self.agg, "distinct"))


def _fold(ctx, agg) -> _Fold:
    """``agg`` as the :class:`_Fold` that answers it, or
    ``NotImplementedError`` where rdflib folds it: an argument the context
    binds, a ``SAMPLE`` of an expression, an expression of no variable or of
    several, one the fast route does not compile (or switched off), and one
    that draws anew on each call or holds an ``EXISTS``."""
    arg = nodes.field(agg, "vars")
    if nodes.var_like(arg):
        if ctx[arg] is not None:
            raise NotImplementedError
        return _Fold(agg, arg)
    if agg.name == "Aggregate_Sample" or not SETTINGS.fast_filters:
        raise NotImplementedError
    if not isinstance(arg, CompValue) or exprs.is_impure(arg) or exprs.has_exists(arg):
        raise NotImplementedError
    variables = exprs.expr_vars(arg)
    if len(variables) != 1 or ctx[variables[0]] is not None:
        raise NotImplementedError
    var = variables[0]
    value = compiler.compile_value(arg, (var,), {})
    if value is None:
        raise NotImplementedError
    return _Fold(agg, var, value, exprs.value_key(arg, var), compiler.spelled_value(arg, var))


#: The folds whose value over no value is ``"0"^^xsd:integer`` (§18.5.1).
_SUMS = frozenset({"Aggregate_Sum", "Aggregate_Avg"})


_ZERO = Literal(0)


class _Marker:
    """A fold's marker: a value that is a term but not a number
    (:data:`_NOT_NUMBER`), or no value (:data:`_NONE`)."""

    __slots__ = ("name",)

    def __init__(self, name: str):
        self.name = name

    def __repr__(self) -> str:
        return self.name


_NOT_NUMBER = _Marker("NOT_NUMBER")


_NONE = _Marker("NONE")


def _reads_every_row(fold: _Fold) -> bool:
    """Whether ``fold`` tells rows that hold the same code apart: a SUM or an
    AVG that is not DISTINCT adds each up, where the others read a group's
    codes once, in the order they are first seen."""
    return fold.agg.name in _SUMS and not fold.distinct


def _folded(ctx, store, fold: _Fold, groups: Partition, column: U64Column) -> list:
    """The aggregate ``fold`` (:class:`_Fold`) of each of ``groups``, over
    the codes its rows hold in ``column``: a term a group, ``None`` where it
    is unbound. The fold's argument is evaluated once per distinct code
    (:func:`_arguments`); the codes are decoded in batches, the terms
    rdflib's folds and the answers need last."""
    if fold.distinct:
        groups, [column] = aliasing._distinct_terms(store, groups, [column])
    seqs = groups.gather(column, range(groups.size))
    table, results = _arguments(ctx, store, fold, {code for seq in seqs for code in seq})
    answer: list = [None] * groups.size
    name = fold.agg.name
    # MIN, MAX and SAMPLE answer a code, whose term is decoded below.
    picked: list = []
    for i, seq in enumerate(seqs):
        if name in _SUMS:
            if fold.distinct:
                seq = _distinct(seq, fold, {}, results)
            answer[i] = _sum([table[code] for code in seq], name == "Aggregate_Avg")
        elif name == "Aggregate_Sample":
            code = next((code for code in seq if code is not None), _NONE)
            picked.append((i, code, None))
        else:
            picked.append((i, _extremum(seq, table, fold), seq))
    _answer_picked(ctx, store, fold, picked, results, answer)
    return answer


def _arguments(ctx, store, fold: _Fold, codes: set) -> tuple[dict, dict]:
    """The value of ``fold``'s argument at each code of ``codes`` (``None``
    unbound) as the fold reads it — the number it is (``numeric_operand``),
    :data:`_NOT_NUMBER` for another term, ``ERROR`` — and, for an
    expression, what it evaluates to where that is not an error: a term view
    of the fast route's, or rdflib's term where the fast route leaves the
    value ``UNKNOWN``. The fast route's values of an expression are the
    query's (``QueryTerms.values``): each code is computed once, for the
    fold and for every FILTER operand of the same expression, the codes
    decoded in one batch — their spellings where the expression is a cast
    of the variable's string, which they answer without a term view
    (``filters.operand_values``). A SUM or an AVG that is not DISTINCT reads
    numbers alone: where the expression casts the variable's string to a
    float or a double, the number at each code whose string is a plain
    numeral is read in one batch (``filters.operand_numbers``,
    vortex-rdflib#110), and ``results`` lacks those codes."""
    table: dict = {None: values.ERROR}
    results: dict = {}
    if fold.value is None:
        for code, view in _views(store, [c for c in codes if c is not None]).items():
            table[code] = _number(view)
        return table, results
    terms = store._terms()
    computed = terms.values.setdefault(fold.key, {})
    if fold.agg.name in _SUMS and not fold.distinct:
        numbers = terms.numbers.setdefault(fold.key, {})
        filters.operand_numbers(store, fold, codes, numbers, computed)
        for code in codes:
            number = numbers.get(code)
            if number is not None:
                table[code] = number
        codes = {code for code in codes if code not in table or code is None}
    filters.operand_values(store, fold, codes, computed, {})
    unknown = []
    for code in codes:
        value = computed[code]
        if value is values.UNKNOWN:
            unknown.append(code)
        elif value is not values.ERROR:
            results[code] = value
    if unknown:
        terms = _terms(store, [c for c in unknown if c is not None])
        expr = nodes.field(fold.agg, "vars")
        for code in unknown:
            bound = {} if code is None else {fold.var: terms[code]}
            value = _eval(expr, FrozenBindings(ctx, bound))
            if isinstance(value, Identifier) and not isinstance(value, Variable):
                results[code] = value
    for code in codes:
        result = results.get(code)
        if result is None:
            table[code] = values.ERROR
        else:
            table[code] = _number(result if isinstance(result, TermView) else view_of(result))
    return table, results


def _number(view) -> Any:
    """A term view as a fold reads it: the number it is, else
    :data:`_NOT_NUMBER`."""
    operand = values.numeric_operand(view)
    return _NOT_NUMBER if operand is None else operand


def _views(store, codes: list) -> dict:
    """The term view of each code of ``codes``, decoded in one batch; a
    computed number's negative code has its view already
    (``ForeignTerms.views``)."""
    views: dict = {}
    filters.decode_views(store, [c for c in codes if c >= 0], views)
    foreign = store._terms().foreign
    kept = foreign.views
    views.update((c, kept.get(c) or view_of(foreign[c])) for c in codes if c < 0)
    return views


def _terms(store, codes: list) -> dict:
    """The rdflib term of each code of ``codes``, decoded in one batch."""
    cache = store._prime_decode_cache([c for c in codes if c >= 0])
    foreign = store._terms().foreign
    return {c: cache[c] if c >= 0 else foreign[c] for c in codes}


def _distinct(seq: list, fold: _Fold, aliases: dict, results: dict) -> list:
    """The codes of ``seq`` whose value no earlier code repeats, in row
    order (:func:`_distinct_keys`)."""
    first: dict = {}
    for code, key in zip(seq, _distinct_keys(seq, fold, aliases, results), strict=True):
        first.setdefault(key, code)
    return list(first.values())


def _distinct_keys(seq: list, fold: _Fold, aliases: dict, results: dict) -> list:
    """What DISTINCT compares of each code of ``seq`` as ``fold`` reads it:
    a variable's term, equal terms one (``aliases``) and every unbound value
    one; an expression's result, every error one."""
    if fold.value is None:
        return [aliases.get(code, code) for code in seq]
    keys = []
    for code in seq:
        result = results.get(code)
        if result is None:
            keys.append(values.ERROR)
            continue
        if not isinstance(result, TermView):
            result = view_of(result)
        keys.append((result.kind, result.lex, result.dt, result.lang))
    return keys


def _sum(entries: list, average: bool) -> TermView | Literal | None:
    """SUM, or AVG, of a group's values (:class:`_Fold`): the number's term
    view (``values.number_term``), whose literal is made only for a
    solution (vortex-rdflib#111), or ``None`` for an error."""
    terms = [entry for entry in entries if entry is not values.ERROR]
    if average and not terms:
        return _ZERO
    if len(terms) < len(entries) or any(type(entry) is not tuple for entry in terms):
        return None
    total = values.numeric_sum(terms)
    if average:
        total = values.numeric_average(total, len(terms))
    return values.number_term(total)


def _extremum(seq: list, table: dict, fold: _Fold):
    """The code of a group's least value for the MIN ``fold``, its greatest
    for MAX, the first in row order of equal ones, where every value is a
    number other than NaN: ``_NONE`` for no value, ``_NOT_NUMBER`` for
    values only rdflib's fold orders. Where an expression is an error on a
    row of the group, which rdflib's fold cannot order, the aggregate is an
    error, so unbound (``_NONE``), as Oxigraph has it (vortex-rdflib#100). A
    variable's unbound rows are left to rdflib's fold, which skips them."""
    maximum = fold.agg.name == "Aggregate_Max"
    expression = fold.value is not None
    best, best_value, numbers = _NONE, None, True
    for code in dict.fromkeys(seq):
        entry = table[code]
        if type(entry) is tuple and entry[1] == entry[1]:
            value = entry[1]
            if best is _NONE or (value > best_value if maximum else value < best_value):
                best, best_value = code, value
        elif not expression:
            return _NOT_NUMBER
        elif entry is values.ERROR:
            return _NONE
        else:
            numbers = False
    return best if numbers else _NOT_NUMBER


def _answer_picked(ctx, store, fold: _Fold, picked: list, results: dict, answer: list) -> None:
    """Answer the MIN, MAX or SAMPLE ``fold`` in each group of ``picked`` —
    ``(group, code, rows)``: the code of the value picked, ``_NONE`` for
    none, or ``_NOT_NUMBER`` for rdflib's fold over the group's ``rows`` —
    into ``answer``, a term a group: the variable's decoded term, or what the
    expression evaluated to."""
    codes: set = set()
    for _, code, rows in picked:
        if code is _NOT_NUMBER:
            codes.update(rows)
        elif code is not _NONE and fold.value is None:
            codes.add(code)
    codes.discard(None)
    terms = _terms(store, list(codes))
    bindings: dict = {}
    for i, code, rows in picked:
        if code is _NONE:
            continue
        if code is _NOT_NUMBER:
            answer[i] = _rdflib_fold(ctx, fold, rows, terms, bindings)
        elif fold.value is None:
            answer[i] = terms[code]
        else:
            result = results[code]
            answer[i] = _number_literal(result) if isinstance(result, TermView) else result


def _rdflib_fold(ctx, fold: _Fold, rows: list, terms: dict, bindings: dict):
    """rdflib's own fold of ``fold`` — its aggregator, fed a group's rows in
    row order — or ``None`` where it binds nothing. ``bindings`` keeps each
    code's row, built once."""
    aggregator = Aggregator([fold.agg])
    for code in rows:
        row = bindings.get(code)
        if row is None:
            row = bindings[code] = FrozenBindings(
                ctx, {} if code is None else {fold.var: terms[code]}
            )
        aggregator.update(row)
    return aggregator.get_bindings().get(fold.res)


def _number_literal(view) -> Literal:
    """A number's term view as the rdflib literal it is (which writes its
    lexical form as rdflib normalizes it)."""
    return Literal(view.lex, datatype=URIRef(view.dt))
