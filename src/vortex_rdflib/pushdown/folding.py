"""``SUM``, ``AVG``, ``MIN``, ``MAX`` and ``SAMPLE`` folded over each group's
codes (:class:`_Fold`): by vortex-rdf over the numbers its dictionary keeps
by code, and over the terms where it keeps none, the argument evaluated once
per distinct code. A group's value is a term view.
"""

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from rdflib.term import Variable
from vortex_rdf import GroupFold, U64Column

from .. import filters, nodes
from ..code_columns import column_codes
from ..filters import columns, compiler, exprs, numeric, ordering
from ..filters.errors import ERROR
from ..settings import SETTINGS
from ..terms import TermView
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
    (§18.5.1).

    A row's value is its term, an error where the variable is unbound (the
    expression's value, which may be a term, for an expression). ``SUM`` is
    op:numeric-add over the values (:func:`~vortex_rdflib.filters.numeric.numeric_sum`),
    an error when one is an error or not a number; ``AVG`` that sum divided
    by the count of values that are not errors, ``0`` when there are none;
    ``MIN`` and ``MAX`` the first and the last value in the order of terms,
    ORDER BY's (:mod:`vortex_rdflib.filters.ordering`), of equal ones the
    first in row order; ``SAMPLE`` the first bound value. DISTINCT drops the
    values equal terms repeat. An error leaves the aggregate unbound, but the
    unbound rows of a variable move no extremum (vortex-rdflib#100)."""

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
    spelled: Callable[[str], Any] | None = None
    #: How the dictionary's value columns hold the argument's number
    #: (:func:`~vortex_rdflib.filters.compiler.number_read`), ``None`` where
    #: they do not.
    read: columns.NumberRead | None = None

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
    several, and one that is rdflib's to evaluate
    (:func:`~vortex_rdflib.filters.compiler.compile_value`), as every one is
    while the fast route is switched off."""
    arg = nodes.field(agg, "vars")
    if nodes.var_like(arg):
        if ctx[arg] is not None:
            raise NotImplementedError
        return _Fold(agg, arg, read=columns.NumberRead())
    if agg.name == "Aggregate_Sample" or not SETTINGS.fast_filters:
        raise NotImplementedError
    variables = exprs.expr_vars(arg)
    if len(variables) != 1 or ctx[variables[0]] is not None:
        raise NotImplementedError
    var = variables[0]
    value = compiler.compile_value(arg, (var,), {}, ctx)
    if value is None:
        raise NotImplementedError
    return _Fold(
        agg,
        var,
        value,
        exprs.value_key(arg, var),
        compiler.spelled_value(arg, var),
        compiler.number_read(arg, var),
    )


#: The folds whose value over no value is ``"0"^^xsd:integer`` (§18.5.1).
_SUMS = frozenset({"Aggregate_Sum", "Aggregate_Avg"})


_ZERO = numeric.number_term((numeric.INTEGER_RANK, 0))


#: What a sum reads in a term that is no number.
_NOT_NUMBER = "not a number"


def _reads_every_row(fold: _Fold) -> bool:
    """Whether ``fold`` tells rows that hold the same code apart: a SUM or an
    AVG that is not DISTINCT adds each up, where the others read a group's
    codes once, in the order they are first seen."""
    return fold.agg.name in _SUMS and not fold.distinct


def _folded(store, fold: _Fold, groups: Partition, column: U64Column) -> list:
    """The aggregate ``fold`` (:class:`_Fold`) of each of ``groups``, over
    the codes its rows hold in ``column``: a term view a group, ``None`` where
    it is unbound. A group whose numbers the dictionary's value columns hold is
    folded by vortex-rdf (:func:`_fold_numbers`), any other over its terms
    (:func:`_fold_terms`)."""
    name = fold.agg.name
    if name == "Aggregate_Sample":
        return _views_at(store, groups.first_bound(column))
    if fold.distinct and name in _SUMS:  # a repeated value moves no extremum
        groups, firsts = groups.distinct([column])
        column = column.take(firsts)
    every = range(groups.size)
    answer = _fold_numbers(store, fold, groups, column)
    left = [group for group in every if group not in answer]
    if left:
        answer |= _fold_terms(store, fold, left, groups.gather(column, left))
    return [answer[group] for group in every]


def _fold_numbers(store, fold: _Fold, groups: Partition, column: U64Column) -> dict:
    """``fold`` of each group it can fold natively (``fold_by_group``,
    vortex-rdflib#69), by the group's number: those whose every row holds a
    number in the value column that holds the argument
    (:func:`~vortex_rdflib.filters.columns.column_numbers`), their sum one of
    64 bits. No term is decoded but the one a ``MIN`` or a ``MAX`` answers.

    Two folds read the terms whatever the column: a sum of decimals, written
    with as many digits as its operands are, which a column does not keep;
    and a sum of an expression's ``DISTINCT`` results, which the codes do not
    tell apart."""
    summed = fold.agg.name in _SUMS
    if fold.read is None or (summed and fold.distinct and fold.value is not None):
        return {}
    numbers = columns.column_numbers(store._opened().codes, fold.read, column)
    if numbers is None or (summed and numbers.rank == numeric.DECIMAL_RANK):
        return {}
    found = numbers.fold(groups.row_groups(), groups.size)
    if summed:
        return _native_sums(fold, numbers.rank, found)
    ends = found.greatest if fold.agg.name == "Aggregate_Max" else found.least
    nulls = _items(found.nulls)
    rows = {group: row for group, row in enumerate(_items(ends)) if not nulls[group]}
    if fold.value is None:
        terms = _views_at(store, column_codes(column.take(list(rows.values()))))
    else:
        terms = [numeric.number_term((numbers.rank, n)) for n in numbers.at(rows.values())]
    return dict(zip(rows, terms, strict=True))


def _native_sums(fold: _Fold, rank: int, found: GroupFold) -> dict:
    """The SUM or AVG ``fold`` of the numbers of the rank ``rank`` that
    vortex-rdf folded, by group: none for one with a row that holds no
    number, or whose integers add up past 64 bits."""
    average = fold.agg.name == "Aggregate_Avg"
    assert found.sums is not None, "numbers have sums"
    groups = zip(
        found.sums.to_list(),
        _items(found.counts),
        _items(found.nulls),
        found.overflowed,
        strict=True,
    )
    answer = {}
    for group, (number, count, nulls, wrapped) in enumerate(groups):
        if not nulls and not wrapped:
            total = (rank, number)
            answer[group] = numeric.number_term(
                numeric.numeric_average(total, count) if average else total
            )
    return answer


def _items(column: U64Column) -> memoryview:
    """The items of a native column."""
    return memoryview(column).cast("Q")


def _fold_terms(store, fold: _Fold, groups: list[int], seqs: list[list]) -> dict:
    """``fold`` of each of ``groups``, the codes of whose rows ``seqs`` holds,
    over their terms, by the group's number. The fold's argument is evaluated
    once per distinct code (:func:`_arguments`), the codes decoded in one
    batch."""
    table, results = _arguments(store, fold, {code for seq in seqs for code in seq})
    if fold.agg.name not in _SUMS:
        return dict(zip(groups, map(_chooser(fold, results), seqs), strict=True))
    if fold.distinct:
        seqs = [_distinct(seq, fold, results) for seq in seqs]
    average = fold.agg.name == "Aggregate_Avg"
    sums = [_sum([table[code] for code in seq], average) for seq in seqs]
    return dict(zip(groups, sums, strict=True))


def _views_at(store, codes: list) -> list:
    """The term view of each of ``codes``, ``None`` for ``None``, decoded in
    one batch."""
    views: dict = {}
    filters.decode_views(store, codes, views)
    return [views.get(code) for code in codes]


def _arguments(store, fold: _Fold, codes: set) -> tuple[dict, dict]:
    """The value of ``fold``'s argument at each code of ``codes`` (``None``
    unbound), as the fold reads it — the number it is (``numeric_operand``),
    :data:`_NOT_NUMBER` for another term, ``ERROR`` — and, where that is no
    error, its term view. The values of an expression are the query's
    (``QueryTerms.values``): each code is computed once, for the
    fold and for every FILTER operand of the same expression, the codes
    decoded in one batch — their spellings where the expression is a cast
    of the variable's string, which they answer without a term view
    (``filters.operand_values``). A SUM or an AVG that is not DISTINCT reads
    numbers alone: those an expression's value column of the dictionary holds
    are read there, no term decoded (``columns.numbers_by_code``), and the
    results lack their codes."""
    table: dict = {None: ERROR}
    if fold.value is None:
        results: dict = {}
        filters.decode_views(store, codes, results)
    else:
        if fold.agg.name in _SUMS and not fold.distinct and fold.read is not None:
            rank, numbers = columns.numbers_by_code(store._opened().codes, fold.read, codes)
            table.update((code, (rank, number)) for code, number in numbers.items())
            codes = codes - numbers.keys()
        computed = store._terms().values.setdefault(fold.key, {})
        filters.operand_values(store, fold, codes, computed, {})
        results = {code: computed[code] for code in codes if computed[code] is not ERROR}
        table.update(dict.fromkeys(codes, ERROR))
    table.update((code, _number(view)) for code, view in results.items())
    return table, results


def _number(view) -> Any:
    """A term view as a fold reads it: the number it is, else
    :data:`_NOT_NUMBER`."""
    operand = numeric.numeric_operand(view)
    return _NOT_NUMBER if operand is None else operand


def _distinct(seq: list, fold: _Fold, results: dict) -> list:
    """The codes of ``seq`` whose value no earlier code repeats, in row
    order (:func:`_distinct_keys`)."""
    first: dict = {}
    for code, key in zip(seq, _distinct_keys(seq, fold, results), strict=True):
        first.setdefault(key, code)
    return list(first.values())


def _distinct_keys(seq: list, fold: _Fold, results: dict) -> list:
    """What DISTINCT compares of each code of ``seq`` as ``fold`` reads it:
    a variable's code, which is its term's alone, every unbound value one; an
    expression's result, every error one."""
    return seq if fold.value is None else [results.get(code) for code in seq]


def _sum(entries: list, average: bool) -> TermView | None:
    """SUM, or AVG, of a group's values (:class:`_Fold`), or ``None`` for an
    error."""
    terms = [entry for entry in entries if entry is not ERROR]
    if average and not terms:
        return _ZERO
    if len(terms) < len(entries) or any(type(entry) is not tuple for entry in terms):
        return None
    total = numeric.numeric_sum(terms)
    if average:
        total = numeric.numeric_average(total, len(terms))
    return numeric.number_term(total)


def _chooser(fold: _Fold, results: dict) -> Callable[[list], TermView | None]:
    """The MIN, MAX or SAMPLE ``fold`` of a group, by the codes of its rows:
    one of the values ``results`` holds by code (:func:`_arguments`),
    ``None`` for none. Of a variable, a row that leaves it unbound has no
    value to choose; an expression that is an error on one row of a group is
    one on the group (vortex-rdflib#100)."""
    if fold.agg.name == "Aggregate_Sample":
        return lambda seq: next((results[code] for code in seq if code is not None), None)
    ranks = ordering.ranks(results)
    end = max if fold.agg.name == "Aggregate_Max" else min

    def extremum(seq: list) -> TermView | None:
        codes = dict.fromkeys(seq)
        valued = [code for code in codes if code in ranks]
        if not valued or (len(valued) < len(codes) and fold.value is not None):
            return None
        return results[end(valued, key=ranks.__getitem__)]

    return extremum
