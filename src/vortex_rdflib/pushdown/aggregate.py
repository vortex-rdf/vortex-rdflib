"""Aggregates over a block (:func:`_eval_aggregate`). ``COUNT`` is counted
over the code columns, a column at a time by the native kernels where the
body is columnar, or over the weights of a body whose last join was counted
rather than made, with only the group keys decoded. ``SUM``, ``AVG``,
``MIN``, ``MAX`` and ``SAMPLE`` are folded over each group's codes, their
argument evaluated once per distinct code (:class:`_Fold`). Over a cross
product whose group keys come from one side and whose folded values from
the other, each row of the key side folds the other side into its group,
and the pairs are never made (:func:`_product_fold`).
"""

from collections.abc import Callable
from dataclasses import dataclass, field
from itertools import compress
from typing import Any, ClassVar

from rdflib.plugins.sparql.aggregates import Aggregator
from rdflib.plugins.sparql.evalutils import _eval
from rdflib.plugins.sparql.parserutils import CompValue
from rdflib.plugins.sparql.sparql import FrozenBindings
from rdflib.term import Identifier, Literal, URIRef, Variable
from vortex_rdf import U64Column

from .. import filters, nodes, trace
from ..filters import compiler, exprs, values
from ..settings import SETTINGS
from ..terms import TermView, view_of
from . import algebra, aliasing, blocks, head, matching, products, relation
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
    none of them may weigh its rows rather than make them. A cross product
    is folded per row of the side that holds the group keys
    (:func:`_product_fold`).
    """
    group = nodes.field(part, "p")
    if getattr(group, "name", None) != "Group":
        raise NotImplementedError
    # Every row is read, so a UNION is a block too (``algebra.Union``).
    block = algebra.block(nodes.field(group, "p"), unions=True)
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

    any_distinct = any(d for _, _, d in counts) or any(fold.distinct for fold in folds)
    if group_vars and not any_distinct:
        answer = _product_fold(ctx, store, block, scope, group_vars, counts, samples, folds)
        if answer is not None:
            return answer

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
    #: The expression's :func:`~vortex_rdflib.filters.exprs.value_key`: the
    #: query's values of it by code (``QueryTerms.values``) are shared with
    #: every FILTER operand of the same expression.
    key: tuple | None = None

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
    return _Fold(agg, variables[0], value, exprs.value_key(arg, variables[0]))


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
    order, of each column a :class:`_Fold` reads (``None`` unbound). A
    group of a cross product (:func:`_fold_product`) holds its key rows
    instead, by index (``members``)."""

    rows: int
    tallies: list
    folded: list = field(default_factory=list)
    members: list = field(default_factory=list)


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
        return _no_groups(ctx, counts, folds, implicit_group)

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
    folded = _fold_groups(ctx, store, folds, fold_vars, [group for _, group in merged], aliases)
    key_vars = [v for v in group_vars if v in col]
    return _solutions(ctx, store, merged, folded, cases, samples, key_vars, aliases)


def _no_groups(ctx, counts, folds, implicit_group: bool):
    """The aggregate over no rows: without a GROUP BY, the one group of no
    rows — each COUNT, SUM and AVG ``0`` — and otherwise rdflib's row of no
    bindings."""
    if implicit_group:
        row = {res: Literal(0) for res, _, _ in counts}
        row |= {fold.res: _ZERO for fold in folds if fold.agg.name in _SUMS}
        return iter([FrozenBindings(ctx, row)])
    return iter([FrozenBindings(ctx)])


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
        base.members += group.members
    return list(merged.values()), aliases


def _solutions(ctx, store, merged: list, folded: list, cases: _Counts, samples, key_vars, aliases):
    """A solution per group of ``merged`` — ``(key, group)``, the key's codes
    of ``key_vars`` in order — binding its counts, its folded aggregates
    (``folded``, one dict per group) and the SAMPLEs of its keys."""
    foreign = store._terms().foreign
    key_index = {v: i for i, v in enumerate(key_vars)}
    cached = store._prime_decode_cache(
        [c for key, _ in merged for c in key if c is not None and c >= 0]
    )
    tallied = cases.tallied
    constants = {case.res: Literal(case.value) for case in cases.constants}
    row_counts = [case.res for case in cases.row_counts]

    def solutions():
        for (key, group), fold_row in zip(merged, folded, strict=True):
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


def _product_fold(ctx, store, block, scope, group_vars, counts, samples, folds):
    """The aggregate over a cross product whose key side binds the group keys
    and whose value side binds what the folds read (:mod:`.products`): each
    key row's group folds the value rows it keeps, and the pairs are never
    made (:func:`_fold_product`). ``None`` where the block is no such
    product, or the fold would not answer as the made product does: the
    block solver makes it."""
    count_vars = [target for _, target, _ in counts if target != "*"]
    fold_vars = [fold.var for fold in folds]
    product = products.plan(ctx, store, block, scope, group_vars, fold_vars, count_vars)
    if product is None:
        return None
    started = trace.stopwatch()
    try:
        solved = products.solve(ctx, store, product, scope)
    except NotImplementedError:
        return None
    if solved is None:
        return None
    key_schema, value_schema = solved.key.schema, solved.value.schema
    if any(v not in key_schema for v in group_vars) or any(
        v not in value_schema for v in fold_vars
    ):
        return None
    return _fold_product(ctx, store, solved, group_vars, counts, samples, folds, started)


def _fold_product(ctx, store, solved, group_vars, counts, samples, folds, started):
    """The aggregate over a solved product (:class:`products.Solved`), as the
    made product's rows would answer it: a key row that keeps no value row
    makes no row, and the rest are grouped by their keys, groups whose keys
    are equal terms made one. A group's rows are its key rows' pairs with the
    value rows each keeps, in key row order, each key row's in value row
    order — the order the made product's rows fold in, a group's order being
    the implementation's (§18.5): COUNT(*) counts them, COUNT(?v) those that
    bind ``?v``, and the folds fold the value rows' codes."""
    key_rows, width = solved.key_rows, len(solved.key.schema)
    col = {v: i for i, v in enumerate(solved.key.schema)}
    col.update((v, width + i) for i, v in enumerate(solved.value.schema))
    cases = _count_cases(ctx, col, counts)
    kept = _Kept(solved)
    key_cols = [col[v] for v in group_vars]
    groups: dict[tuple, _Group] = {}
    for index, row in enumerate(key_rows):
        if not kept.count(index):
            continue
        key = tuple([row[i] for i in key_cols])
        group = groups.get(key)
        if group is None:
            group = groups[key] = _Group(0, [case.new_tally() for case in cases.tallied])
        group.members.append(index)
    codes = {c for key in groups for c in key}
    merged, aliases = _merged_groups(store, groups, cases.tallied, codes)
    for _, group in merged:
        rows = [kept.count(m) for m in group.members]
        group.rows = sum(rows)
        for k, i, _ in cases.column_tallies:
            if i < width:
                members = zip(group.members, rows, strict=True)
                found = [n for m, n in members if key_rows[m][i] is not None]
                group.tallies[k] = sum(found)
            else:
                group.tallies[k] = sum([kept.bound(i - width, m) for m in group.members])
    values_of = [col[fold.var] - width for fold in folds]
    folded = _fold_kept(ctx, store, folds, values_of, kept, [group for _, group in merged])
    trace.event(
        "product_fold_complete",
        key_rows=len(key_rows),
        value_rows=kept.size,
        matched_pairs=solved.pairs,
        groups=len(merged),
        folded_rows=sum(group.rows for _, group in merged),
        elapsed_ns=started(),
    )
    if not merged:
        return _no_groups(ctx, counts, folds, False)
    return _solutions(ctx, store, merged, folded, cases, samples, group_vars, aliases)


class _Kept:
    """The value rows each key row of a solved product keeps
    (:class:`products.Solved`): every one, without a spanning EXISTS; else
    those the value parts its key part is matched with pick (EXISTS), or the
    others (NOT EXISTS). A key row is named by its index."""

    def __init__(self, solved):
        self.size = len(solved.value_rows)
        self.value_rows = solved.value_rows
        self.matched = solved.matched
        self.negate = solved.negate
        self._picked: dict = {}
        self._bound: dict = {}
        self._ones = b"\x01" * self.size
        if solved.matched is not None:
            self._key_parts = products.parts(solved.key_rows, solved.key_positions)
            rows_of: dict = {}
            for i, part in enumerate(products.parts(solved.value_rows, solved.value_positions)):
                rows_of.setdefault(part, []).append(i)
            self._rows_of = rows_of

    def picked(self, member: int) -> list | None:
        """The value rows, in order, the value parts matched with the key
        row's key part pick; ``None`` without a spanning EXISTS."""
        if self.matched is None:
            return None
        part = self._key_parts[member]
        found = self._picked.get(part)
        if found is None:
            rows_of = self._rows_of
            parts = self.matched.get(part, ())
            found = self._picked[part] = sorted([i for p in parts for i in rows_of.get(p, ())])
        return found

    def count(self, member: int) -> int:
        """How many value rows the key row keeps."""
        picked = self.picked(member)
        if picked is None:
            return self.size
        return self.size - len(picked) if self.negate else len(picked)

    def bound(self, column: int, member: int) -> int:
        """How many of the value rows the key row keeps bind ``column``."""
        found = self._bound.get(column)
        if found is None:
            flags = [row[column] is not None for row in self.value_rows]
            found = self._bound[column] = (flags, sum(flags))
        flags, total = found
        picked = self.picked(member)
        if picked is None:
            return total
        count = sum([flags[i] for i in picked])
        return total - count if self.negate else count

    def select(self, column: list, member: int) -> list:
        """The entries of ``column`` — one per value row — of the value rows
        the key row keeps, in order. Not to be changed: it may be
        ``column`` itself."""
        picked = self.picked(member)
        if picked is None or (self.negate and not picked):
            return column
        if not self.negate:
            return [column[i] for i in picked]
        mask = bytearray(self._ones)
        for i in picked:
            mask[i] = 0
        return list(compress(column, mask))

    def gather(self, column: list, members: list) -> list:
        """The entries of ``column`` of a group's rows: each key row's kept
        value rows, key row after key row (:meth:`select`)."""
        if len(members) == 1:
            return self.select(column, members[0])
        return [entry for member in members for entry in self.select(column, member)]

    def avoids(self, rows: list, members: list) -> bool:
        """Whether no key row of ``members`` keeps a value row of ``rows``."""
        if not rows:
            return True
        for member in members:
            picked = self.picked(member)
            if picked is None:
                return False
            hit = set(picked)
            if self.negate and not all(i in hit for i in rows):
                return False
            if not self.negate and any(i in hit for i in rows):
                return False
        return True


def _fold_kept(ctx, store, folds, columns, kept: _Kept, groups: list) -> list[dict]:
    """Each group's folded aggregates over a product (:func:`_fold_product`),
    as :func:`_fold_groups` folds a group's codes: a fold's argument is
    evaluated once per distinct code of its value column (``columns``, by
    fold). A SUM or AVG over a group whose values are numbers of one type
    is summed a key row's kept values after another
    (:func:`~vortex_rdflib.filters.values.uniform_sum`), a group's count of
    values its rows."""
    answers: list[dict] = [{} for _ in groups]
    for fold, j in zip(folds, columns, strict=True):
        column = [row[j] for row in kept.value_rows]
        table, results = _arguments(ctx, store, fold, set(column))
        name = fold.agg.name
        if name in _SUMS:
            _sum_kept(fold, [table[code] for code in column], kept, groups, answers)
            continue
        # MIN, MAX and SAMPLE answer a code, whose term is decoded below.
        picked: list = []
        for answer, group in zip(answers, groups, strict=True):
            seq = kept.gather(column, group.members)
            if name == "Aggregate_Sample":
                code = next((code for code in seq if code is not None), _NONE)
                picked.append((answer, code, None))
            else:
                code = _extremum(seq, table, name == "Aggregate_Max")
                picked.append((answer, code, seq))
        _answer_picked(ctx, store, fold, picked, results)
    return answers


def _sum_kept(fold: _Fold, entries: list, kept: _Kept, groups: list, answers: list) -> None:
    """Answer the SUM or AVG ``fold`` in each group of a product, over the
    value rows' ``entries`` (as :func:`_arguments` reads them): summed a key
    row's kept numbers after another where they are all of one type, as
    :func:`_sum` sums a group's values otherwise."""
    average = fold.agg.name == "Aggregate_Avg"
    rank = next((entry[0] for entry in entries if type(entry) is tuple), None)
    other = [i for i, entry in enumerate(entries) if type(entry) is not tuple or entry[0] != rank]
    numbers = None
    for answer, group in zip(answers, groups, strict=True):
        members = group.members
        if rank is not None and kept.avoids(other, members):
            if numbers is None:
                numbers = [entry[1] if type(entry) is tuple else None for entry in entries]
            total = values.uniform_sum(rank, [kept.select(numbers, m) for m in members])
            if average:
                total = values.numeric_average(total, group.rows)
            term = _number_literal(values.number_term(total))
        else:
            term = _sum(kept.gather(entries, members), average)
        if term is not None:
            answer[fold.res] = term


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
    value ``UNKNOWN``. The fast route's values of an expression are the
    query's (``QueryTerms.values``): each code is computed once, for the
    fold and for every FILTER operand of the same expression."""
    table: dict = {None: values.ERROR}
    results: dict = {}
    if fold.value is None:
        for code, view in _views(store, [c for c in codes if c is not None]).items():
            table[code] = _number(view)
        return table, results
    computed = store._terms().values.setdefault(fold.key, {})
    missing = [code for code in codes if code not in computed]
    views = _views(store, [c for c in missing if c is not None])
    for code in missing:
        computed[code] = fold.value((None if code is None else views[code],))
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
