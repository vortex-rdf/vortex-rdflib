"""Aggregates over a block (:func:`_eval_aggregate`). ``COUNT`` is counted
over the code columns, a column at a time by the native kernels where the
body is columnar, or over the weights of a body whose last join was counted
rather than made, with only the group keys decoded. ``SUM``, ``AVG``,
``MIN``, ``MAX`` and ``SAMPLE`` are folded over each group's codes, their
argument evaluated once per distinct code (:class:`_Fold`).
"""

from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, ClassVar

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
from . import algebra, aliasing, blocks, head, matching, relation
from .relation import Relation


def _eval_aggregate(ctx, store, part):
    """``AggregateJoin`` over a ``Group`` of a block, for COUNT, SUM, AVG,
    MIN, MAX and SAMPLE aggregates.

    Counts are taken over the code columns; only the group keys are decoded.
    Groups whose decoded keys are equal terms are merged, as rdflib groups by
    decoded term. ``Aggregate_Sample`` of a GROUP BY variable is the key
    itself (that is how rdflib carries the group variable into the row). The
    other SUM, AVG, MIN, MAX and SAMPLE aggregates are folded over each
    group's codes (:class:`_Fold`), where their argument allows; every other
    aggregate is rdflib's. Where no COUNT is DISTINCT and nothing is folded,
    the block is solved knowing that only its group keys and the variables
    its COUNTs name are read (``_Frame.counted``): a last join that binds
    none of them may weigh its rows rather than make them.
    """
    group = nodes.field(part, "p")
    if getattr(group, "name", None) != "Group":
        raise NotImplementedError
    block = algebra.block(nodes.field(group, "p"))
    block, scope = algebra._peel_graph(ctx, block, algebra._active_scope(ctx, store))
    keys = nodes.field(group, "expr")
    group_vars = None if keys is None else list(keys)
    if group_vars is not None and not all(nodes.term_class(v) is Variable for v in group_vars):
        raise NotImplementedError
    counts, samples, folds = [], [], []
    for agg in nodes.field(part, "A"):
        target, res = nodes.field(agg, "vars"), nodes.field(agg, "res")
        if agg.name == "Aggregate_Count":
            if target != "*" and not nodes.var_like(target):
                raise NotImplementedError
            counts.append((res, target, bool(nodes.field(agg, "distinct"))))
        elif agg.name == "Aggregate_Sample" and group_vars is not None and target in group_vars:
            samples.append((res, target))
        elif agg.name in _FOLDED:
            folds.append(_fold(ctx, agg))
        else:
            raise NotImplementedError

    # One pattern — under a FILTER the native match decides entirely, or
    # none — no grouping, and every count the rows' count: the row
    # selection's size.
    single = group_vars is None and not folds
    pat = head._single_pattern(ctx, store, block, scope) if single else None
    if pat is not None and not pat.repeats:
        cases = _count_cases(ctx, {v: i for i, v in enumerate(pat.varpos)}, counts)
        if cases.of_rows:
            n = Literal(matching._exact_count(store, pat))
            return iter([FrozenBindings(ctx, {res: n for res, _, _ in counts})])

    counted = None
    if not folds and not any(distinct for _, _, distinct in counts):
        counted = frozenset(group_vars or ()) | {t for _, t, _ in counts if t != "*"}
    rel = blocks._solve_block(ctx, store, block, blocks._Frame(scope, counted=counted))
    return _aggregate_rows(ctx, store, rel, group_vars or [], counts, samples, folds, keys is None)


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
    value = compiler.compile_value(arg, (variables[0],), {})
    if value is None:
        raise NotImplementedError
    return _Fold(agg, variables[0], value)


@dataclass(frozen=True, slots=True)
class _RowCount:
    """``COUNT(*)``, or ``COUNT(?v)`` of a variable the context binds, in
    every row: a group's rows."""

    res: Any
    #: Whether the COUNT of one pattern's match — every column bound — is
    #: the match's row count.
    of_rows: ClassVar[bool] = True


@dataclass(frozen=True, slots=True)
class _Constant:
    """A COUNT a group's rows leave as it is: ``COUNT(DISTINCT ?v)`` of a
    variable the context binds — one term, ``value`` 1 — or a COUNT of a
    variable bound nowhere — ``value`` 0."""

    res: Any
    value: int
    of_rows: ClassVar[bool] = False


@dataclass(frozen=True, slots=True)
class _ColumnCount:
    """``COUNT(?v)`` — its bound values — or ``COUNT(DISTINCT ?v)`` — its
    distinct terms — of a variable the block binds, column ``col``. A
    group's tally is the count, or the set of codes seen."""

    res: Any
    col: int
    distinct: bool

    @property
    def of_rows(self) -> bool:
        """``COUNT(?v)`` of one pattern's match, every column bound, is its
        row count."""
        return not self.distinct

    @property
    def new_tally(self) -> type:
        """What makes a group's empty tally: ``set``, or ``int`` (0)."""
        return set if self.distinct else int

    def merge(self, tally, other):
        """The tally of two groups made one."""
        return tally | other if self.distinct else tally + other

    def add_codes(self, codes: set, tallies) -> None:
        """Add to ``codes`` the codes ``tallies`` — one per group — count
        as terms, which aliases may merge."""
        if self.distinct:
            codes.update(*tallies)

    def count(self, tally, aliases: dict) -> int:
        """The COUNT of a group's ``tally``, equal terms (``aliases``) once."""
        if not self.distinct:
            return tally
        if aliases:
            return len({aliases.get(c, c) for c in tally})
        return len(tally)


@dataclass(frozen=True, slots=True)
class _DistinctRows:
    """``COUNT(DISTINCT *)``: a group's distinct rows, its tally the set of
    them."""

    res: Any
    of_rows: ClassVar[bool] = False
    #: What makes a group's empty tally.
    new_tally: ClassVar[type] = set

    def merge(self, tally, other):
        """The tally of two groups made one."""
        return tally | other

    def add_codes(self, codes: set, tallies) -> None:
        """Add to ``codes`` the codes ``tallies`` — one per group — count
        as terms, which aliases may merge."""
        codes.update({c for tally in tallies for row in tally for c in row if c is not None})

    def count(self, tally, aliases: dict) -> int:
        """The COUNT of a group's ``tally``, rows of equal terms
        (``aliases``) once."""
        if aliases:
            return len({tuple(aliases.get(c, c) for c in row) for row in tally})
        return len(tally)


@dataclass(slots=True)
class _Counts:
    """An aggregate's COUNTs, each as the case that answers it
    (:func:`_count_cases`): those a group's row count answers
    (``row_counts``), the ``constants``, and those ``tallied`` over a
    group's rows — with the row loop's index lists of the tallied ones: the
    positions of the ``COUNT(DISTINCT *)``s (``row_sets``) and ``(position,
    column, distinct)`` of each column's (``column_tallies``)."""

    row_counts: list = field(default_factory=list)
    constants: list = field(default_factory=list)
    tallied: list = field(default_factory=list)
    row_sets: list = field(default_factory=list)
    column_tallies: list = field(default_factory=list)

    @property
    def of_rows(self) -> bool:
        """Whether every COUNT of one pattern's match is its row count."""
        return all(case.of_rows for case in self.row_counts + self.constants + self.tallied)


def _count_cases(ctx, col: dict, counts) -> _Counts:
    """Each ``(res, target, distinct)`` COUNT as the case that answers it,
    over a body whose columns ``col`` maps by variable."""
    cases = _Counts()
    for res, target, distinct in counts:
        if target == "*":
            if distinct:
                cases.row_sets.append(len(cases.tallied))
                cases.tallied.append(_DistinctRows(res))
            else:
                cases.row_counts.append(_RowCount(res))
        elif target in col:
            cases.column_tallies.append((len(cases.tallied), col[target], distinct))
            cases.tallied.append(_ColumnCount(res, col[target], distinct))
        elif ctx[target] is None:
            cases.constants.append(_Constant(res, 0))
        elif distinct:
            cases.constants.append(_Constant(res, 1))
        else:
            cases.row_counts.append(_RowCount(res))
    return cases


@dataclass(slots=True)
class _Group:
    """One group's rows, a tally per tallied COUNT (a :class:`_ColumnCount`
    or :class:`_DistinctRows`) — a count of bound values, or the set of
    codes (rows, for ``COUNT(DISTINCT *)``) seen — and the codes, in row
    order, of each column a :class:`_Fold` reads (``None`` unbound)."""

    rows: int
    tallies: list
    folded: list = field(default_factory=list)


def _aggregate_rows(ctx, store, rel: Relation, group_vars, counts, samples, folds, implicit_group):
    schema = rel.schema
    col = {v: i for i, v in enumerate(schema)}
    # A group key part is a column; a context-bound variable does not split
    # groups and an unbound one contributes a None key part (as rdflib's).
    key_cols = [col[v] for v in group_vars if v in col]
    cases = _count_cases(ctx, col, counts)
    tallied = cases.tallied
    new_tallies = [case.new_tally for case in tallied]
    # The columns the folds read, each once; a folded variable the block
    # does not bind is unbound in every row.
    fold_vars = list(dict.fromkeys(fold.var for fold in folds if fold.var in col))
    fold_cols = [col[v] for v in fold_vars]

    def new_group(rows=0):
        return _Group(rows, [new_tally() for new_tally in new_tallies], [[] for _ in fold_cols])

    groups: dict[tuple, _Group] = {}
    if rel.weights is not None:
        assert not folds, "a fold reads the rows"
        groups = _weighted_groups(rel, key_cols, cases, new_group)
    elif rel.cols is not None and not rel.preds and len(key_cols) <= 1 and not folds:
        groups = _columnar_groups(rel, key_cols, cases, new_group)
    else:
        row_sets, column_tallies = cases.row_sets, cases.column_tallies
        for row in relation._code_rows(rel):
            key = tuple(row[i] for i in key_cols)
            group = groups.get(key)
            if group is None:
                group = groups[key] = new_group()
            group.rows += 1
            tallies = group.tallies
            for k in row_sets:
                tallies[k].add(row)
            for k, i, distinct in column_tallies:
                code = row[i]
                if code is not None:
                    if distinct:
                        tallies[k].add(code)
                    else:
                        tallies[k] += 1
            if fold_cols:
                for codes, i in zip(group.folded, fold_cols, strict=True):
                    codes.append(row[i])

    if not groups:
        if implicit_group:
            row = {res: Literal(0) for res, _, _ in counts}
            row |= {fold.res: _ZERO for fold in folds if fold.agg.name in _SUMS}
            return iter([FrozenBindings(ctx, row)])
        return iter([FrozenBindings(ctx)])

    # Merge groups whose decoded keys are equal terms; distinct counts and
    # DISTINCT folds likewise count equal terms once (see `_alias_codes`).
    codes = {c for key in groups for c in key if c is not None}
    for k, case in enumerate(tallied):
        case.add_codes(codes, [group.tallies[k] for group in groups.values()])
    distinct_vars = {fold.var for fold in folds if fold.distinct and fold.value is None}
    for j, var in enumerate(fold_vars):
        if var in distinct_vars:
            codes.update(c for group in groups.values() for c in group.folded[j])
    codes.discard(None)
    foreign = store._terms().foreign
    aliases: dict = {}
    aliasing._alias_codes(store, codes, aliases)

    merged: dict[tuple, tuple[tuple, _Group]] = {}
    for key, group in groups.items():
        tkey = tuple(aliases.get(c, c) for c in key)
        first = merged.get(tkey)
        if first is None:
            merged[tkey] = (key, group)
            continue
        base = first[1]
        base.rows += group.rows
        base.tallies = [
            case.merge(tally, other)
            for case, tally, other in zip(tallied, base.tallies, group.tallies, strict=True)
        ]
        # The rows of groups merged here fold in the order their keys were
        # first seen, each group's in row order: a group's order is the
        # implementation's (§18.5).
        base.folded = [a + b for a, b in zip(base.folded, group.folded, strict=True)]

    key_index = {v: i for i, v in enumerate(v for v in group_vars if v in col)}
    cached = store._prime_decode_cache(
        [c for key, _ in merged.values() for c in key if c is not None and c >= 0]
    )

    constants = {case.res: Literal(case.value) for case in cases.constants}
    row_counts = [case.res for case in cases.row_counts]
    folded = _fold_groups(
        ctx, store, folds, fold_vars, [group for _, group in merged.values()], aliases
    )

    def solutions():
        for (key, group), fold_row in zip(merged.values(), folded, strict=True):
            row: dict = dict(constants)
            row.update(fold_row)
            if row_counts:
                n = Literal(group.rows)
                for res in row_counts:
                    row[res] = n
            for case, tally in zip(tallied, group.tallies, strict=True):
                row[case.res] = Literal(case.count(tally, aliases))
            for res, var in samples:
                if var in key_index:
                    code = key[key_index[var]]
                    row[res] = (
                        None if code is None else (cached[code] if code >= 0 else foreign[code])
                    )
                else:
                    row[res] = ctx[var]
            yield FrozenBindings(ctx, row)

    return solutions()


def _weighted_groups(rel: Relation, key_cols, cases: _Counts, new_group) -> dict:
    """The groups of a weighted body (``Relation.weights``): each row adds
    its weight — the rows it stands for — to its group's rows, and to the
    count of each ``COUNT(?v)`` it binds. Nothing distinct is counted over
    such a body (``_Frame.counted``)."""
    assert rel.rows is not None and rel.weights is not None, "a weighted body is rows"
    assert not cases.row_sets, "COUNT(DISTINCT *) reads the rows"
    groups: dict = {}
    column_tallies = cases.column_tallies
    for row, weight in zip(rel.rows, rel.weights, strict=True):
        key = tuple(row[i] for i in key_cols)
        group = groups.get(key)
        if group is None:
            group = groups[key] = new_group()
        group.rows += weight
        tallies = group.tallies
        for k, i, distinct in column_tallies:
            assert not distinct, "COUNT(DISTINCT ?v) reads the rows"
            if row[i] is not None:
                tallies[k] += weight
    return groups


def _columnar_groups(rel: Relation, key_cols, cases: _Counts, new_group) -> dict:
    """The groups of a columnar body by at most one key column, counted a
    column at a time.

    A columnar body holds no unbound value, so a group's ``COUNT(?v)`` is
    its row count, which the key column's native ``value_counts`` gives. A
    ``COUNT(DISTINCT ?v)`` takes each group's distinct codes of ``?v`` — for
    a handful of groups natively, gathering a group's rows by its key
    (``join_indices``, ``take``, ``distinct``), otherwise from the distinct
    (key, value) pairs.
    """
    cols = rel.cols
    assert cols is not None  # the caller's columnar case
    groups: dict = {}
    key_col = None
    if key_cols:
        key_col = relation._native_column(cols[key_cols[0]])
        values, tallies = key_col.value_counts()
        for code, n in zip(
            memoryview(values).cast("Q").tolist(),
            memoryview(tallies).cast("Q").tolist(),
            strict=True,
        ):
            groups[(code,)] = new_group(n)
    elif rel.nrows:
        groups[()] = new_group(rel.nrows)
    if not groups:
        return groups
    for k in cases.row_sets:
        rows = set(zip(*(col.tolist() for col in cols), strict=True))
        for row in rows:
            groups[tuple(row[i] for i in key_cols)].tallies[k].add(row)
    members = keys = None
    for k, i, distinct in cases.column_tallies:
        if not distinct:
            for group in groups.values():
                group.tallies[k] = group.rows
            continue
        column = relation._native_column(cols[i])
        if key_col is None:
            groups[()].tallies[k] = set(relation._distinct_codes(column))
        elif len(groups) <= SETTINGS.native_groups_max:
            if members is None:
                members = {key: key_col.join_indices(U64Column([key[0]]))[0] for key in groups}
            for key, rows in members.items():
                groups[key].tallies[k] = set(relation._distinct_codes(column.take(rows)))
        else:
            if keys is None:
                keys = memoryview(key_col).cast("Q").tolist()
            for key, code in set(zip(keys, memoryview(column).cast("Q").tolist(), strict=True)):
                groups[(key,)].tallies[k].add(code)
    return groups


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


def _fold_groups(ctx, store, folds, fold_vars, groups, aliases) -> list[dict]:
    """Each group's folded aggregates (:class:`_Fold`), ``res`` to its term,
    an unbound one left out. A fold's argument is evaluated once per
    distinct code of its variable (:func:`_arguments`); the codes are
    decoded in batches, the terms rdflib's folds and the answers need last."""
    answers: list[dict] = [{} for _ in groups]
    column = {var: j for j, var in enumerate(fold_vars)}
    for fold in folds:
        j = column.get(fold.var)
        seqs = [group.folded[j] if j is not None else [None] * group.rows for group in groups]
        table, results = _arguments(ctx, store, fold, {c for seq in seqs for c in seq})
        name = fold.agg.name
        # MIN, MAX and SAMPLE answer a code, whose term is decoded below.
        picked: list = []
        for answer, seq in zip(answers, seqs, strict=True):
            if name in _SUMS:
                if fold.distinct:
                    seq = _distinct(seq, fold, aliases, results)
                term = _sum([table[code] for code in seq], name == "Aggregate_Avg")
                if term is not None:
                    answer[fold.res] = term
            elif name == "Aggregate_Sample":
                code = next((code for code in seq if code is not None), _NONE)
                picked.append((answer, code, None))
            else:
                code = _extremum(seq, table, name == "Aggregate_Max")
                picked.append((answer, code, seq))
        _answer_picked(ctx, store, fold, picked, results)
    return answers


def _arguments(ctx, store, fold: _Fold, codes: set) -> tuple[dict, dict]:
    """The value of ``fold``'s argument at each code of ``codes`` (``None``
    unbound) as the fold reads it — the number it is (``numeric_operand``),
    :data:`_NOT_NUMBER` for another term, ``ERROR`` — and, for an
    expression, what it evaluates to where that is not an error: a term view
    of the fast route's, or rdflib's term where the fast route leaves the
    value ``UNKNOWN``."""
    views = _views(store, [c for c in codes if c is not None])
    table: dict = {None: values.ERROR}
    results: dict = {}
    if fold.value is None:
        for code, view in views.items():
            table[code] = _number(view)
        return table, results
    unknown = []
    for code in codes:
        value = fold.value((None if code is None else views[code],))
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
    """The term view of each code of ``codes``, decoded in one batch."""
    views: dict = {}
    filters.decode_views(store, [c for c in codes if c >= 0], views)
    foreign = store._terms().foreign
    views.update((c, view_of(foreign[c])) for c in codes if c < 0)
    return views


def _terms(store, codes: list) -> dict:
    """The rdflib term of each code of ``codes``, decoded in one batch."""
    cache = store._prime_decode_cache([c for c in codes if c >= 0])
    foreign = store._terms().foreign
    return {c: cache[c] if c >= 0 else foreign[c] for c in codes}


def _distinct(seq: list, fold: _Fold, aliases: dict, results: dict) -> list:
    """The codes of ``seq`` whose value no earlier code repeats, in row
    order: a variable's equal terms once (``aliases``), an expression's
    equal results once, and every error as one."""
    first: dict = {}
    if fold.value is None:
        for code in seq:
            first.setdefault(aliases.get(code, code), code)
    else:
        for code in seq:
            result = results.get(code)
            if result is not None and not isinstance(result, TermView):
                result = view_of(result)
            key = (
                values.ERROR
                if result is None
                else (result.kind, result.lex, result.dt, result.lang)
            )
            first.setdefault(key, code)
    return list(first.values())


def _sum(entries: list, average: bool) -> Literal | None:
    """SUM, or AVG, of a group's values (:class:`_Fold`): ``None`` for an
    error."""
    terms = [entry for entry in entries if entry is not values.ERROR]
    if average and not terms:
        return _ZERO
    if len(terms) < len(entries) or any(type(entry) is not tuple for entry in terms):
        return None
    total = values.numeric_sum(terms)
    if average:
        total = values.numeric_average(total, len(terms))
    return _number_literal(values.number_term(total))


def _extremum(seq: list, table: dict, maximum: bool):
    """The code of a group's least (greatest) value, the first in row order
    of equal ones, where every value is a number other than NaN: ``_NONE``
    for no value, ``_NOT_NUMBER`` for values only rdflib's fold orders."""
    best, best_value = _NONE, None
    for code in dict.fromkeys(seq):
        entry = table[code]
        if type(entry) is not tuple or entry[1] != entry[1]:
            return _NOT_NUMBER
        value = entry[1]
        if best is _NONE or (value > best_value if maximum else value < best_value):
            best, best_value = code, value
    return best


def _answer_picked(ctx, store, fold: _Fold, picked: list, results: dict) -> None:
    """Answer the MIN, MAX or SAMPLE ``fold`` in each group of ``picked`` —
    ``(answer, code, rows)``: the code of the value picked, ``_NONE`` for
    none, or ``_NOT_NUMBER`` for rdflib's fold over the group's ``rows`` —
    with the variable's decoded term, or what the expression evaluated to."""
    codes: set = set()
    for _, code, rows in picked:
        if code is _NOT_NUMBER:
            codes.update(rows)
        elif code is not _NONE and fold.value is None:
            codes.add(code)
    codes.discard(None)
    terms = _terms(store, list(codes))
    bindings: dict = {}
    for answer, code, rows in picked:
        if code is _NONE:
            continue
        if code is _NOT_NUMBER:
            term = _rdflib_fold(ctx, fold, rows, terms, bindings)
        elif fold.value is None:
            term = terms[code]
        else:
            result = results[code]
            term = _number_literal(result) if isinstance(result, TermView) else result
        if term is not None:
            answer[fold.res] = term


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
