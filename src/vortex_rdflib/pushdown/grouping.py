"""The groups of an aggregate's rows, and its answer over them
(:func:`_aggregate_rows`): ``COUNT`` counted over the code columns, a column
at a time by the native kernels where the body is columnar, or over the
weights of a body whose last join was counted rather than made, with only
the group keys decoded.
"""

from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any, ClassVar

from vortex_rdf import U64Column

from ..settings import SETTINGS
from . import aliasing, folding, relation
from .answers import Answer
from .relation import Relation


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
    order, of each column a :class:`folding._Fold` reads (``None`` unbound)."""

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
    elif rel.cols is not None and not rel.preds and len(key_cols) <= 1:
        groups = _columnar_groups(rel, key_cols, fold_cols, cases, new_group)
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
        return _no_groups(counts, samples, folds, implicit_group)

    # Merge groups whose decoded keys are equal terms; distinct counts and
    # DISTINCT folds likewise count equal terms once (see `_alias_codes`).
    codes = {c for key in groups for c in key if c is not None}
    for k, case in enumerate(tallied):
        case.add_codes(codes, [group.tallies[k] for group in groups.values()])
    distinct_vars = {fold.var for fold in folds if fold.distinct and fold.value is None}
    for j, var in enumerate(fold_vars):
        if var in distinct_vars:
            codes.update(c for group in groups.values() for c in group.folded[j])
    merged, aliases = _merged_groups(store, groups, tallied, codes)
    found = [group for _, group in merged]
    answer = Answer(len(found), samples=samples)
    for case in cases.constants:
        answer.counts[case.res] = [case.value] * len(found)
    for case in cases.row_counts:
        answer.counts[case.res] = [group.rows for group in found]
    for k, case in enumerate(tallied):
        answer.counts[case.res] = [case.count(group.tallies[k], aliases) for group in found]
    for i, var in enumerate([v for v in group_vars if v in col]):
        answer.keys[var] = [key[i] for key, _ in merged]
    answer.folded = folding._fold_groups(ctx, store, folds, fold_vars, found, aliases)
    return answer


def _no_groups(counts, samples, folds, implicit_group: bool) -> Answer:
    """The aggregate over no rows: without a GROUP BY, the one group of no
    rows — each COUNT, SUM and AVG ``0`` — and with one no group, as
    :func:`aggregate._grouped` has it."""
    size = int(implicit_group)
    zeros = {fold.res: fold.agg.name in folding._SUMS for fold in folds}
    return Answer(
        size,
        {res: [0] * size for res, _, _ in counts},
        {res: [folding._ZERO if zero else None] * size for res, zero in zeros.items()},
        samples=samples,
    )


def _merged_groups(store, groups: dict, tallied: list, codes: set) -> tuple[list, dict]:
    """The groups, those whose decoded keys are equal terms made one, each
    as ``(key, group)`` with the key first seen; and the aliases of
    ``codes`` (:func:`aliasing._alias_codes`) that merged them."""
    codes.discard(None)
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
    return list(merged.values()), aliases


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


def _columnar_groups(rel: Relation, key_cols, fold_cols, cases: _Counts, new_group) -> dict:
    """The groups of a columnar body by at most one key column, counted a
    column at a time, and each group's codes of the ``fold_cols`` (the
    columns its folds read) gathered the same way.

    A columnar body holds no unbound value, so a group's ``COUNT(?v)`` is
    its row count, which the key column's native ``value_counts`` gives. A
    ``COUNT(DISTINCT ?v)`` takes each group's distinct codes of ``?v`` — for
    a handful of groups natively, gathering a group's rows by its key
    (``join_indices``, ``take``, ``distinct``), otherwise from the distinct
    (key, value) pairs. The folded columns' codes come grouped by the key's
    native ``groups().gather``: group by group, in the order ``value_counts``
    gives the keys (the order they are first seen in), each group's in row
    order, as a loop over the rows would collect them (vortex-rdflib#102).
    """
    cols = rel.cols
    assert cols is not None  # the caller's columnar case
    groups: dict = {}
    key_col = None
    folded: Sequence[U64Column] = [relation._native_column(cols[i]) for i in fold_cols]
    if key_cols:
        key_col = relation._native_column(cols[key_cols[0]])
        values, tallies = key_col.value_counts()
        for code, n in zip(
            memoryview(values).cast("Q").tolist(),
            memoryview(tallies).cast("Q").tolist(),
            strict=True,
        ):
            groups[(code,)] = new_group(n)
        if folded:
            folded = key_col.groups().gather(values, [], folded)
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
    if folded:
        codes = [memoryview(column).cast("Q").tolist() for column in folded]
        start = 0
        for group in groups.values():
            end = start + group.rows
            group.folded = [column[start:end] for column in codes]
            start = end
    return groups
