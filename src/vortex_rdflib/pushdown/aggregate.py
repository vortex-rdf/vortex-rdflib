"""Aggregates over a block (:func:`_eval_aggregate`). ``COUNT`` is counted
over the code columns, a column at a time by the native kernels where the
body is columnar, or over the weights of a body whose last join was counted
rather than made, with only the group keys decoded. ``SUM``, ``AVG``,
``MIN``, ``MAX`` and ``SAMPLE`` are folded over each group's codes, their
argument evaluated once per distinct code (:class:`_Fold`). Over a cross
product whose folded values come from one side, each row of the other side
folds the rows it keeps into its groups, and the pairs are never made
(:func:`_product_fold`).
"""

from collections import Counter, defaultdict
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass, field, replace
from itertools import compress
from typing import Any, ClassVar

from rdflib.plugins.sparql.aggregates import Aggregator
from rdflib.plugins.sparql.evaluate import evalPart
from rdflib.plugins.sparql.evalutils import _eval
from rdflib.plugins.sparql.parserutils import CompValue
from rdflib.plugins.sparql.sparql import FrozenBindings
from rdflib.term import Identifier, Literal, URIRef, Variable
from vortex_rdf import U64Column

from .. import filters, nodes, trace
from ..filters import compiler, exprs, values
from ..settings import SETTINGS
from ..terms import LITERAL, TermView, view_of
from . import algebra, aliasing, blocks, head, matching, products, relation
from .relation import Relation


def _eval_aggregate(ctx, store, part):
    """``AggregateJoin`` over a ``Group`` of a block, for COUNT, SUM, AVG,
    MIN, MAX and SAMPLE aggregates: its answer (:func:`_answer`) as rdflib's
    solutions. Where the hook has none, rdflib's aggregates fold the groups of
    a ``GROUP BY`` (:func:`_grouped`); without one, the node is rdflib's."""
    try:
        answer = _answer(ctx, store, part)
    except NotImplementedError:
        group = nodes.field(part, "p")
        if nodes.field(group, "expr") is None:
            raise
        trace.event("groups_over_rdflib_rows", algebra_node=nodes.field(group, "p").name)
        return _grouped(ctx, group, nodes.field(part, "A"))
    return _solutions_of(ctx, store, answer)


def _grouped(ctx, group, aggregates) -> Iterator[FrozenBindings]:
    """The solution of each group of a ``GROUP BY``: ``aggregates``, folded by
    rdflib's ``Aggregator`` over the solutions rdflib gives the ``Group``
    node. rdflib's ``evalAggregateJoin`` does the same, but adds a solution
    that binds nothing where there are no rows, and so no group (§18.5.1,
    vortex-rdflib#122)."""
    keys = nodes.field(group, "expr")
    groups: dict[tuple, Aggregator] = defaultdict(lambda: Aggregator(aggregates))
    for row in evalPart(ctx, group):
        groups[tuple([_eval(key, row, False) for key in keys])].update(row)
    for folded in groups.values():
        yield FrozenBindings(ctx, folded.get_bindings())


def _solutions_of(ctx, store, answer, picks: Sequence[int] | None = None):
    """rdflib's solutions of an aggregate's ``answer`` (:func:`_answer`): of
    every group, or of those at ``picks``, in order, whose SUMs' and AVGs'
    literals alone are made (:func:`_solutions`), as for the groups a
    ``HAVING`` keeps (vortex-rdflib#117)."""
    if isinstance(answer, _Groups):
        if picks is not None:
            merged, folded = answer.merged, answer.folded
            answer = replace(
                answer, merged=[merged[i] for i in picks], folded=[folded[i] for i in picks]
            )
        return _solutions(ctx, store, answer)
    rows = answer if picks is None else [answer[i] for i in picks]
    return iter([FrozenBindings(ctx, row) for row in rows])


def _answer(ctx, store, part) -> "_Groups | list[dict]":
    """The answer of an ``AggregateJoin`` over a ``Group`` of a block: its
    groups (:class:`_Groups`), or the rows of terms of an answer that reads
    no group — the count of one pattern's match, or the group of no rows —
    each ``res`` to its term.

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
    is folded per row of one side (:func:`_product_fold`). A folded
    aggregate equal to one before it — the same function, DISTINCT or not,
    of the same variable or of an expression with the same
    :func:`~vortex_rdflib.filters.exprs.value_key` — is folded once, and
    binds that one's term (vortex-rdflib#117): rdflib names an aggregate
    written in both the ``SELECT`` and the ``HAVING`` twice.
    """
    group = nodes.field(part, "p")
    if getattr(group, "name", None) != "Group":
        raise NotImplementedError
    # Every row is read, so a UNION is a block too (``algebra.Union``), and
    # so is a sub-SELECT alone (``algebra.SubSelect``).
    block = algebra.block(nodes.field(group, "p"), every_row=True)
    block, scope = algebra._peel_graph(ctx, block, algebra._active_scope(ctx, store))
    keys = nodes.field(group, "expr")
    group_vars = None if keys is None else list(keys)
    if group_vars is not None and not all(nodes.term_class(v) is Variable for v in group_vars):
        raise NotImplementedError
    counts, samples, folds = [], [], []
    # Each folded aggregate equal to one before it, as ``(res, its res)``.
    copies: list[tuple[Variable, Variable]] = []
    firsts: dict[tuple, Variable] = {}
    for agg in nodes.field(part, "A"):
        target, res = nodes.field(agg, "vars"), nodes.field(agg, "res")
        if agg.name == "Aggregate_Count":
            if target != "*" and not nodes.var_like(target):
                raise NotImplementedError
            counts.append((res, target, bool(nodes.field(agg, "distinct"))))
        elif agg.name == "Aggregate_Sample" and group_vars is not None and target in group_vars:
            samples.append((res, target))
        elif agg.name in _FOLDED:
            fold = _fold(ctx, agg)
            same = (agg.name, fold.distinct, fold.var, fold.key)
            first = firsts.get(same)
            if first is None:
                firsts[same] = fold.res
                folds.append(fold)
            else:
                copies.append((fold.res, first))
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
            return [{res: n for res, _, _ in counts}]

    answer = _product_fold(
        ctx, store, block, scope, group_vars or [], counts, samples, folds, keys is None
    )
    if answer is None:
        counted = None
        if not folds and not any(distinct for _, _, distinct in counts):
            counted = frozenset(group_vars or ()) | {t for _, t, _ in counts if t != "*"}
        rel = blocks._solve_block(ctx, store, block, blocks._Frame(scope, counted=counted))
        answer = _aggregate_rows(
            ctx, store, rel, group_vars or [], counts, samples, folds, keys is None
        )
    return _copied(answer, copies)


def _copied(answer, copies: list):
    """``answer`` (:func:`_answer`) with each aggregate of ``copies`` —
    ``(res, the res of an equal aggregate)`` — bound where its equal one is,
    to its term."""
    if copies:
        for row in answer.folded if isinstance(answer, _Groups) else answer:
            for res, first in copies:
                if first in row:
                    row[res] = row[first]
    return answer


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
        return _no_groups(counts, folds, implicit_group)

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
    return _Groups(merged, folded, cases, samples, key_vars, aliases)


def _no_groups(counts, folds, implicit_group: bool) -> list[dict]:
    """The aggregate over no rows: without a GROUP BY, the one group of no
    rows — each COUNT, SUM and AVG ``0`` — and with one no group, as
    :func:`_grouped` has it."""
    if not implicit_group:
        return []
    row = {res: Literal(0) for res, _, _ in counts}
    row |= {fold.res: _ZERO for fold in folds if fold.agg.name in _SUMS}
    return [row]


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


@dataclass(frozen=True, slots=True)
class _Groups:
    """An aggregate's groups, answered: each of ``merged`` — ``(key, group)``,
    the key's codes of ``key_vars`` in order — with its folded aggregates
    (``folded``, one dict per group, ``res`` to its term, an unbound one left
    out; a SUM's or an AVG's term the number's term view, whose literal
    :func:`_solutions` makes, vortex-rdflib#111), the counts its ``cases``
    take of it, and the ``samples`` — ``(res,
    var)`` — of its keys; ``aliases`` the codes of equal terms. A product's
    groups (:class:`_Pairs`) come with every count but the constant ones
    among their folded aggregates. :func:`_solutions` makes rdflib's
    solutions of them, :meth:`codes` the codes they bind."""

    merged: list
    folded: list
    cases: _Counts
    samples: list
    key_vars: list
    aliases: dict

    def codes(self, ctx, store, results) -> dict:
        """Per variable of ``results``, an aggregate's ``res``, the code it
        binds in each group, in order, ``None`` unbound: the code its term
        has once encoded again, as a sub-SELECT's solutions were encoded
        (:class:`_TermCodes`). A SAMPLE of a key binds the key's code, as
        decoding and encoding it again leaves it (:func:`_encoded_again`),
        and one of a variable the block does not bind the context's term.
        Only the aggregates of ``results`` are coded: a ``HAVING`` reads
        some (vortex-rdflib#117)."""
        merged, cases, aliases = self.merged, self.cases, self.aliases
        wanted = set(results)
        coded = _TermCodes(store)
        columns: dict = {}
        for case in cases.constants:
            if case.res in wanted:
                columns[case.res] = coded.numbers([case.value]) * len(merged)
        row_counts = [case.res for case in cases.row_counts if case.res in wanted]
        if row_counts:
            column = coded.numbers([group.rows for _, group in merged])
            for res in row_counts:
                columns[res] = column
        for k, case in enumerate(cases.tallied):
            if case.res not in wanted:
                continue
            tallies = [group.tallies[k] for _, group in merged]
            columns[case.res] = coded.numbers([case.count(tally, aliases) for tally in tallies])
        key_index = {v: i for i, v in enumerate(self.key_vars)}
        keys = [key for key, _ in merged]
        samples = [(res, var) for res, var in self.samples if res in wanted]
        sampled = {key_index[var] for _, var in samples if var in key_index}
        moved = _encoded_again(store, {key[i] for key in keys for i in sampled})
        for res, var in samples:
            if var not in key_index:
                columns[res] = coded.terms([ctx[var]] * len(merged))
                continue
            i = key_index[var]
            columns[res] = [moved.get(key[i], key[i]) for key in keys]
        for res in results:
            if res not in columns:
                columns[res] = coded.terms([answer.get(res) for answer in self.folded])
        return columns


class _TermCodes:
    """The codes of an aggregate's terms, each term's looked up once
    (``blocks._constant_codes``): a term the dictionary does not hold gets a
    negative code, and one rdflib would not carry as the dictionary's term
    refuses (``NotImplementedError``). A computed number, a SUM's or an
    AVG's term view, is looked up by its literal's spelling without the
    literal being made (``blocks._number_codes``, vortex-rdflib#111)."""

    __slots__ = ("_store", "_codes", "_numbers")

    def __init__(self, store) -> None:
        self._store = store
        self._codes: dict = {}
        self._numbers: dict[int, int] = {}

    def terms(self, terms: list) -> list:
        """The code of each of ``terms``, ``None`` for ``None``."""
        codes = self._codes
        missing = [t for t in dict.fromkeys(terms) if t is not None and t not in codes]
        if missing:
            numbers = [t for t in missing if isinstance(t, TermView)]
            others = [t for t in missing if not isinstance(t, TermView)]
            store = self._store
            codes.update(zip(numbers, blocks._number_codes(store, numbers), strict=True))
            codes.update(zip(others, blocks._constant_codes(store, others), strict=True))
        return [None if t is None else codes[t] for t in terms]

    def numbers(self, counts: list[int]) -> list:
        """The code of each of ``counts``, as an ``xsd:integer``."""
        numbers = self._numbers
        missing = [n for n in dict.fromkeys(counts) if n not in numbers]
        if missing:
            found = blocks._constant_codes(self._store, [Literal(n) for n in missing])
            numbers.update(zip(missing, found, strict=True))
        return [numbers[n] for n in counts]


def _encoded_again(store, codes: set) -> dict:
    """The code each of ``codes`` that a decode and an encode may move has
    once its term is encoded again (``blocks._constant_codes``): a
    literal's, whose lexical form rdflib normalizes as it decodes it
    (``"01"^^xsd:integer`` reads as ``"1"``), and a negative one's, whose
    term the dictionary may hold. An IRI's and a blank node's are their
    own: the dictionary holds each spelling once, as the term spells it."""
    low, high = store._opened().codes.kind_ranges.range(LITERAL)
    moved = [c for c in codes if c is not None and (c < 0 or low <= c < high)]
    if not moved:
        return {}
    cached = store._prime_decode_cache([c for c in moved if c >= 0])
    foreign = store._terms().foreign
    terms = [cached[c] if c >= 0 else foreign[c] for c in moved]
    return dict(zip(moved, blocks._constant_codes(store, terms), strict=True))


def _answer_codes(ctx, store, part) -> tuple[int, dict]:
    """The answer of an ``AggregateJoin`` (:func:`_answer`) as codes: how
    many solutions it has and, per variable an aggregate of it binds, the
    code it binds in each, in order, ``None`` unbound — the code its term
    has once encoded again (:meth:`_Groups.codes`). ``NotImplementedError``
    where rdflib answers the aggregate, or would carry a term other than
    the one its code decodes to."""
    answer = _answer(ctx, store, part)
    results = [nodes.field(agg, "res") for agg in nodes.field(part, "A")]
    return _result_codes(ctx, store, answer, results)


def _result_codes(ctx, store, answer, results) -> tuple[int, dict]:
    """How many solutions an aggregate's ``answer`` (:func:`_answer`) has
    and, per variable of ``results``, the code it binds in each, in order,
    ``None`` unbound (:meth:`_Groups.codes`). ``NotImplementedError`` where
    a term's code would not be the one rdflib carries (:class:`_TermCodes`)."""
    if isinstance(answer, _Groups):
        return len(answer.merged), answer.codes(ctx, store, results)
    coded = _TermCodes(store)
    return len(answer), {res: coded.terms([row.get(res) for row in answer]) for res in results}


def _solutions(ctx, store, groups: _Groups):
    """A solution per group of ``groups``, binding its counts, its folded
    aggregates and the SAMPLEs of its keys. Each computed number among the
    folded terms becomes the literal rdflib makes of it, in place and before
    rdflib reads a solution: in one pass over the groups, the literals cost
    less than made one per solution, between rdflib's steps over it. Equal
    numbers share one literal, as an aggregate folded once for two names
    binds (vortex-rdflib#117)."""
    merged, folded, cases = groups.merged, groups.folded, groups.cases
    literals: dict[TermView, Literal] = {}
    for fold_row in folded:
        for res, term in fold_row.items():
            if isinstance(term, TermView):
                literal = literals.get(term)
                if literal is None:
                    literal = literals[term] = _number_literal(term)
                fold_row[res] = literal
    samples, key_vars, aliases = groups.samples, groups.key_vars, groups.aliases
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
            if tallied:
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


def _product_fold(ctx, store, block, scope, group_vars, counts, samples, folds, implicit_group):
    """The aggregate over a cross product whose value side binds what the
    folds read (:mod:`.products`), each side some of the group keys or none:
    each key row folds the value rows it keeps into its groups, and the
    pairs are never made (:func:`_fold_product`). ``None`` where the block
    is no such product, the fold would not answer as the made product does,
    or a ``COUNT(DISTINCT *)`` counts distinct pairs: the block solver makes
    the product."""
    if any(target == "*" and distinct for _, target, distinct in counts):
        return None
    count_vars = [target for _, target, _ in counts if target != "*"]
    fold_vars = list(dict.fromkeys(fold.var for fold in folds))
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
    if any(v not in key_schema and v not in value_schema for v in group_vars) or any(
        v not in value_schema for v in fold_vars
    ):
        return None
    return _fold_product(
        ctx, store, solved, group_vars, counts, samples, folds, started, implicit_group
    )


def _fold_product(ctx, store, solved, group_vars, counts, samples, folds, started, implicit_group):
    """The aggregate over a solved product (:class:`products.Solved`), as the
    made product's rows would answer it.

    The value rows fall in value groups by the value side's group keys (one,
    of every value row, without such keys); a group is the key rows of one
    key-side key with the rows each keeps of one value group (:class:`_Kept`),
    keys of equal terms one. A key row that keeps none makes no row. A
    group's rows are its key rows' pairs with the value rows each keeps, in
    key row order, each key row's in value row order — the order the made
    product's rows fold in, a group's order being the implementation's
    (§18.5): COUNT(*) counts them, COUNT(?v) those that bind ``?v``, the
    folds fold the value rows' codes, and DISTINCT takes each term (result)
    once, equal terms one. Without GROUP BY (``implicit_group``) there is
    one group, of no rows where nothing pairs."""
    key_rows, value_rows = solved.key_rows, solved.value_rows
    width = len(solved.key.schema)
    col = {v: i for i, v in enumerate(solved.key.schema)}
    col.update((v, width + i) for i, v in enumerate(solved.value.schema))
    cases = _count_cases(ctx, col, counts)
    key_vars = [v for v in group_vars if col[v] < width]
    key_vars += [v for v in group_vars if col[v] >= width]
    key_cols = [col[v] for v in key_vars if col[v] < width]
    value_cols = [col[v] - width for v in key_vars if col[v] >= width]
    # The codes a group key, a distinct count or a DISTINCT fold of a
    # variable compares as terms.
    compared = [i for _, i, distinct in cases.column_tallies if distinct]
    compared += [col[fold.var] for fold in folds if fold.distinct and fold.value is None]
    aliases = _product_aliases(
        store,
        solved,
        key_cols + [i for i in compared if i < width],
        value_cols + [i - width for i in compared if i >= width],
    )
    key_groups = _by_terms(key_rows, key_cols, aliases)
    value_groups = _by_terms(value_rows, value_cols, aliases) if value_cols else None
    matches = _Matches(solved, None if value_groups is None else [r for _, r in value_groups])
    merged: list = []
    answers: list = []
    slices: list = []
    for g, (value_key, rows) in enumerate(value_groups or [((), None)]):
        kept = _Kept(solved, matches, None if value_groups is None else g, rows)
        groups: list = []
        found: list = []
        for key, members in key_groups:
            members = [m for m in members if kept.count(m)]
            if not members:
                continue
            pairs = _Pairs(members, kept, sum([kept.count(m) for m in members]))
            answer = _product_counts(cases, pairs, key_rows, width, aliases)
            merged.append((key + value_key, pairs))
            answers.append(answer)
            groups.append(pairs)
            found.append(answer)
        if groups:
            slices.append((kept, groups, found))
    if slices:
        values_of = [col[fold.var] - width for fold in folds]
        _fold_kept(ctx, store, folds, values_of, value_rows, slices, aliases)
    trace.event(
        "product_fold_complete",
        key_rows=len(key_rows),
        value_rows=len(value_rows),
        matched_pairs=solved.pairs,
        groups=len(merged),
        folded_rows=sum(pairs.rows for _, pairs in merged),
        elapsed_ns=started(),
    )
    if not merged:
        return _no_groups(counts, folds, implicit_group)
    constants = _Counts(constants=cases.constants)
    return _Groups(merged, answers, constants, samples, key_vars, aliases)


def _product_aliases(store, solved, key_cols: list, value_cols: list) -> dict:
    """The aliases (:func:`aliasing._alias_codes`) of the codes a product's
    groups compare as terms: those of the key rows at ``key_cols`` and of
    the value rows at ``value_cols``."""
    codes = {row[i] for row in solved.key_rows for i in key_cols}
    codes.update(row[i] for row in solved.value_rows for i in value_cols)
    codes.discard(None)
    aliases: dict = {}
    if codes:
        aliasing._alias_codes(store, codes, aliases)
    return aliases


def _by_terms(rows: list, cols: list, aliases: dict) -> list[tuple[tuple, list]]:
    """The indices of ``rows`` by their codes at ``cols``, codes of equal
    terms (``aliases``) one: each set of indices, in order, with the codes
    its first row holds."""
    groups: dict = {}
    for i, row in enumerate(rows):
        key = tuple([row[c] for c in cols])
        term = tuple([aliases.get(c, c) for c in key]) if aliases else key
        found = groups.get(term)
        if found is None:
            groups[term] = (key, [i])
        else:
            found[1].append(i)
    return list(groups.values())


def _product_counts(cases: _Counts, pairs: "_Pairs", key_rows, width: int, aliases) -> dict:
    """A product group's COUNTs (:func:`_count_cases`) but the constant
    ones, ``res`` to its term: COUNT(*) its rows; COUNT(?v) of a key-side
    variable the rows of the key rows that bind it, of a value-side one the
    rows that bind it; COUNT(DISTINCT ?v) the terms among them, equal terms
    once."""
    kept, members = pairs.kept, pairs.members
    answer: dict = {case.res: Literal(pairs.rows) for case in cases.row_counts}
    for case in cases.tallied:
        assert isinstance(case, _ColumnCount), "COUNT(DISTINCT *) makes the product"
        i = case.col
        if i >= width:
            if case.distinct:
                n = kept.classes(i - width, aliases).count(kept, members)
            else:
                n = sum([kept.bound(i - width, m) for m in members])
        elif case.distinct:
            codes = [key_rows[m][i] for m in members]
            n = len({aliases.get(c, c) for c in codes if c is not None})
        else:
            n = sum([kept.count(m) for m in members if key_rows[m][i] is not None])
        answer[case.res] = Literal(n)
    return answer


class _Matches:
    """The value rows the spanning conjunct of a solved product matches each
    key row with — those whose value parts its key part is paired with
    (:class:`products.Solved`) — as positions, in order, among the rows of
    each value group (``groups``: their indices; ``None`` for one group of
    every value row). Found once per key part, for every value group's
    :class:`_Kept`."""

    def __init__(self, solved, groups: list | None):
        self.matched = solved.matched
        self._rows: dict = {}
        self._split: dict = {}
        self._where: list | None = None
        if solved.matched is None:
            return
        self._key_parts = products.parts(solved.key_rows, solved.key_positions)
        rows_of: dict = {}
        for i, part in enumerate(products.parts(solved.value_rows, solved.value_positions)):
            rows_of.setdefault(part, []).append(i)
        self._rows_of = rows_of
        if groups is not None:
            where: list = [None] * len(solved.value_rows)
            for g, rows in enumerate(groups):
                for position, i in enumerate(rows):
                    where[i] = (g, position)
            self._where = where

    def part(self, member: int) -> Any:
        """The key part of the key row ``member``, ``None`` without a
        spanning conjunct: key rows of one part are matched with the same
        value rows."""
        return None if self.matched is None else self._key_parts[member]

    def rows(self, member: int, group: int | None) -> Any:
        """The positions among value group ``group``'s rows (``None``: all
        the value rows) of those matched with the key row ``member``."""
        part = self._key_parts[member]
        where = self._where
        if where is None:
            found = self._rows.get(part)
            if found is None:
                found = self._rows[part] = self._matched(part)
            return found
        split = self._split.get(part)
        if split is None:
            split = self._split[part] = {}
            for i in self._matched(part):
                g, position = where[i]
                split.setdefault(g, []).append(position)
        return split.get(group, ())

    def _matched(self, part) -> list:
        """The value rows, in order, the key part ``part`` is matched with."""
        assert self.matched is not None, "a spanning conjunct matches rows"
        rows_of = self._rows_of
        return sorted([i for p in self.matched.get(part, ()) for i in rows_of.get(p, ())])


@dataclass(slots=True)
class _Pairs:
    """A group of a product (:func:`_fold_product`): the key rows that keep
    rows of its value group, by index (``members``), the rows each keeps
    there (``kept``), and its rows: the pairs."""

    members: list
    kept: "_Kept"
    rows: int


class _Kept:
    """The value rows each key row of a solved product keeps among those of
    one value group (``rows``, their indices in order; ``None`` for all the
    value rows): every one, without a spanning EXISTS; else those the value
    parts its key part is matched with pick (EXISTS), or the others (NOT
    EXISTS) — group ``group`` of ``matches``. A key row is named by its
    index, a value row by its position among the value group's."""

    def __init__(self, solved, matches: _Matches, group: int | None, rows: list | None):
        self.value_rows = (
            solved.value_rows if rows is None else [solved.value_rows[i] for i in rows]
        )
        self.size = len(self.value_rows)
        self.matched = solved.matched
        self.negate = solved.negate
        self._matches = matches
        self._group = group
        self._bound: dict = {}
        self._columns: dict = {}
        self._classes: dict = {}
        self._ones = b"\x01" * self.size

    def part(self, member: int) -> Any:
        """What key rows that keep the same value rows share
        (:meth:`_Matches.part`)."""
        return self._matches.part(member)

    def picked(self, member: int) -> Any:
        """The value rows, in order, the value parts matched with the key
        row's key part pick; ``None`` without a spanning EXISTS."""
        if self.matched is None:
            return None
        return self._matches.rows(member, self._group)

    def count(self, member: int) -> int:
        """How many value rows the key row keeps."""
        picked = self.picked(member)
        if picked is None:
            return self.size
        return self.size - len(picked) if self.negate else len(picked)

    def column(self, column: int) -> list:
        """Each value row's code at ``column``, in order."""
        found = self._columns.get(column)
        if found is None:
            found = self._columns[column] = [row[column] for row in self.value_rows]
        return found

    def bound(self, column: int, member: int) -> int:
        """How many of the value rows the key row keeps bind ``column``."""
        found = self._bound.get(column)
        if found is None:
            flags = [code is not None for code in self.column(column)]
            found = self._bound[column] = (flags, sum(flags))
        flags, total = found
        picked = self.picked(member)
        if picked is None:
            return total
        count = sum([flags[i] for i in picked])
        return total - count if self.negate else count

    def classes(self, column: int, aliases: dict) -> "_Classes":
        """The classes of equal terms (``aliases``) among the codes of
        ``column``, each unbound value of the class ``None``."""
        found = self._classes.get(column)
        if found is None:
            keys = [aliases.get(code, code) for code in self.column(column)]
            found = self._classes[column] = _Classes(keys)
        return found

    def total(self, sums: values.ExactSums, member: int) -> tuple:
        """The part (:class:`~vortex_rdflib.filters.values.ExactSums`) of
        the numbers of the value rows the key row keeps: of them all, less
        those of the rows a NOT EXISTS skips, or those of the rows an EXISTS
        keeps."""
        picked = self.picked(member)
        if picked is None:
            return sums.every()
        return sums.without(picked) if self.negate else sums.only(picked)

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


class _Classes:
    """The classes of a value group's entries — ``keys`` names each row's:
    codes of equal terms, or equal results (:func:`_distinct_keys`) — each
    with its first row and its number of rows, in the order of their first
    rows."""

    __slots__ = ("first", "keys", "rows")

    def __init__(self, keys: list):
        self.keys = keys
        self.rows: dict = Counter(keys)
        first: dict = {}
        for position, key in enumerate(keys):
            first.setdefault(key, position)
        self.first = first

    def kept(self, kept: _Kept, members: list) -> tuple[bool, set]:
        """The classes the key rows of ``members`` keep a row of:
        ``(True, absent)``, every class but those of ``absent``, or
        ``(False, present)``, those of ``present``. Under a NOT EXISTS a
        class is absent where a key row skips each of its rows."""
        if kept.matched is None:
            return True, set()
        keys = self.keys
        if not kept.negate:
            present: set = set()
            for member in members:
                present.update([keys[p] for p in kept.picked(member)])
            return False, present
        rows = self.rows
        absent: set | None = None
        for member in members:
            skipped = Counter([keys[p] for p in kept.picked(member)])
            gone = {key for key, n in skipped.items() if n == rows[key]}
            absent = gone if absent is None else absent & gone
            if not absent:
                break
        return True, absent or set()

    def count(self, kept: _Kept, members: list) -> int:
        """How many classes, but the unbound values' (``None``), the key
        rows of ``members`` keep a row of."""
        every, found = self.kept(kept, members)
        if every:
            return len(self.rows) - len(found) - (None in self.rows and None not in found)
        return len(found) - (None in found)

    def firsts(self, kept: _Kept, members: list) -> list:
        """The first row of each class the key rows of ``members`` keep a
        row of, in order."""
        every, found = self.kept(kept, members)
        if every:
            return [p for key, p in self.first.items() if key not in found]
        return sorted([self.first[key] for key in found])


def _fold_kept(ctx, store, folds, columns, value_rows, slices: list, aliases) -> None:
    """Each group's folded aggregates over a product (:func:`_fold_product`),
    into its answer — the groups of each value group, ``(kept, groups,
    answers)`` of ``slices`` — as :func:`_fold_groups` folds a group's codes:
    a fold's argument is evaluated once per distinct code of its value
    column (``columns``, by fold). A SUM or AVG over a group whose values
    are numbers of one type adds up each key row's kept numbers
    (:func:`_sum_kept`); a DISTINCT one sums each class of equal values the
    group keeps once."""
    for fold, j in zip(folds, columns, strict=True):
        table, results = _arguments(ctx, store, fold, {row[j] for row in value_rows})
        name = fold.agg.name
        # MIN, MAX and SAMPLE answer a code, whose term is decoded below.
        picked: list = []
        for kept, groups, answers in slices:
            column = kept.column(j)
            if name in _SUMS and fold.distinct:
                classes = _Classes(_distinct_keys(column, fold, aliases, results))
                for answer, group in zip(answers, groups, strict=True):
                    entries = [table[column[p]] for p in classes.firsts(kept, group.members)]
                    term = _sum(entries, name == "Aggregate_Avg")
                    if term is not None:
                        answer[fold.res] = term
            elif name in _SUMS:
                _sum_kept(fold, [table[code] for code in column], kept, groups, answers)
            else:
                for answer, group in zip(answers, groups, strict=True):
                    seq = kept.gather(column, group.members)
                    if name == "Aggregate_Sample":
                        code = next((code for code in seq if code is not None), _NONE)
                        picked.append((answer, code, None))
                    else:
                        code = _extremum(seq, table, fold)
                        picked.append((answer, code, seq))
        if picked:
            _answer_picked(ctx, store, fold, picked, results)


def _sum_kept(fold: _Fold, entries: list, kept: _Kept, groups: list, answers: list) -> None:
    """Answer the SUM or AVG ``fold`` in each group of a product's value
    group, over the value rows' ``entries`` (as :func:`_arguments` reads
    them): a group whose values are all numbers of one type by
    :func:`_uniform_totals`, any other as :func:`_sum` sums a group's
    values."""
    average = fold.agg.name == "Aggregate_Avg"
    rank = next((entry[0] for entry in entries if type(entry) is tuple), None)
    other = [i for i, entry in enumerate(entries) if type(entry) is not tuple or entry[0] != rank]
    uniform = [rank is not None and kept.avoids(other, group.members) for group in groups]
    totals: Iterator[tuple] = iter(())
    if rank is not None:
        totals = iter(_uniform_totals(rank, entries, kept, list(compress(groups, uniform))))
    for answer, group, alike in zip(answers, groups, uniform, strict=True):
        if alike:
            total = next(totals)
            if average:
                total = values.numeric_average(total, group.rows)
            term = values.number_term(total)
        else:
            term = _sum(kept.gather(entries, group.members), average)
        if term is not None:
            answer[fold.res] = term


def _uniform_totals(rank: int, entries: list, kept: _Kept, groups: list) -> list[tuple]:
    """The sum of each of ``groups``, whose values are all numbers of the
    rank ``rank``. Integers and decimals add up exactly, so their sum is the
    value group's total less the numbers of the rows a NOT EXISTS skips, or
    the numbers an EXISTS keeps (:class:`~vortex_rdflib.filters.values.ExactSums`).
    Floats and doubles are summed in order, a key row's kept numbers after
    another: the groups of one key row each in one native call, those whose
    key rows keep the same value rows once
    (:func:`~vortex_rdflib.filters.values.selected_sums`), and a group of
    several in Python, as its sum runs on from one key row to the next."""
    numbers = [entry[1] if type(entry) is tuple and entry[0] == rank else None for entry in entries]
    if values.sums_exactly(rank):
        sums = values.ExactSums(rank, numbers)
        return [sums.join([kept.total(sums, m) for m in group.members]) for group in groups]
    alone = {kept.part(g.members[0]): g.members[0] for g in groups if len(g.members) == 1}
    selections = [kept.picked(m) or () for m in alone.values()]
    all_but = kept.negate or kept.matched is None
    found = values.selected_sums(rank, numbers, selections, all_but)
    of_part = dict(zip(alone, found, strict=True))
    return [
        of_part[kept.part(group.members[0])]
        if len(group.members) == 1
        else values.uniform_sum(rank, [kept.select(numbers, m) for m in group.members])
        for group in groups
    ]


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
                code = _extremum(seq, table, fold)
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
