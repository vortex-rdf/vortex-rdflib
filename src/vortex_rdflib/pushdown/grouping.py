"""The groups of an aggregate's rows, and its answer over them
(:func:`_aggregate_rows`). The rows are grouped and counted by vortex-rdf's
kernels, a column of codes at a time (:mod:`.partition`), whatever body the
block has, and only the group keys are decoded.
"""

from collections.abc import Sequence
from dataclasses import dataclass, field

from rdflib.term import Variable
from vortex_rdf import U64Column

from ..code_columns import code_column, column_codes
from . import folding, partition, relation
from .answers import Answer
from .partition import Partition
from .relation import Relation


@dataclass(slots=True)
class _Counts:
    """An aggregate's COUNTs, each ``res`` by what answers it in a group
    (:func:`_count_cases`)."""

    #: The group's rows: ``COUNT(*)``, and ``COUNT(?v)`` of a variable that
    #: every row, or the context, binds.
    rows: list[Variable] = field(default_factory=list)
    #: Its rows that bind the variable: ``COUNT(?v)`` of one a row may leave
    #: unbound.
    bound: dict[Variable, Variable] = field(default_factory=dict)
    #: The variable's distinct terms: ``COUNT(DISTINCT ?v)``.
    terms: dict[Variable, Variable] = field(default_factory=dict)
    #: Its distinct rows: ``COUNT(DISTINCT *)``.
    solutions: list[Variable] = field(default_factory=list)
    #: One number, whatever the rows: ``COUNT(DISTINCT ?v)`` of a variable
    #: the context binds, 1, or a COUNT of one bound nowhere, 0.
    constants: dict[Variable, int] = field(default_factory=dict)

    @property
    def of_rows(self) -> bool:
        """Whether the number of rows answers every COUNT."""
        return not (self.bound or self.terms or self.solutions or self.constants)


def _count_cases(ctx, schema, nullable, counts) -> _Counts:
    """Each ``(res, target, distinct)`` COUNT as what answers it, over a
    body that binds the variables of ``schema``, those of ``nullable`` not
    in every row."""
    cases = _Counts()
    for res, target, distinct in counts:
        if target == "*":
            (cases.solutions if distinct else cases.rows).append(res)
        elif target in schema:
            if distinct:
                cases.terms[res] = target
            elif target in nullable:
                cases.bound[res] = target
            else:
                cases.rows.append(res)
        elif ctx[target] is None:
            cases.constants[res] = 0
        elif distinct:
            cases.constants[res] = 1
        else:
            cases.rows.append(res)
    return cases


def _aggregate_rows(
    ctx, store, rel: Relation, group_vars, counts, samples, folds, implicit_group
) -> Answer:
    """The aggregate over the rows of ``rel``, solved as it reads them.

    A group is the rows whose keys are equal codes, so equal terms, numbered
    as first seen; a key that is no column, as the context binds it or
    nothing does, splits no group. Each COUNT is taken over the groups as
    :class:`_Counts` has it, a distinct one over the distinct terms, and the
    other aggregates fold each group's codes (:mod:`.folding`)."""
    schema = rel.schema
    cases = _count_cases(ctx, schema, rel.nullable, counts)
    keys = [var for var in group_vars if var in schema]
    folded = [fold.var for fold in folds if fold.var in schema]
    read = [*keys, *cases.bound.values(), *cases.terms.values(), *folded]
    read = list(dict.fromkeys(schema if cases.solutions else read))
    every = any(folding._reads_every_row(fold) for fold in folds)
    rows, held, weights = _rows_read(rel, read, every)
    if not rows:
        return _no_groups(counts, samples, folds, implicit_group)
    columns = dict(zip(read, held, strict=True))
    groups, firsts = Partition.of(rows, [columns[var] for var in keys], weights)
    codes = {var: column_codes(columns[var].take(firsts)) for var in keys}
    answer = Answer(groups.size, keys=codes, samples=samples)
    if cases.rows:
        answer.counts.update(dict.fromkeys(cases.rows, groups.counts()))
    for res, var in cases.bound.items():
        answer.counts[res] = groups.counts(columns[var])
    for res, var in cases.terms.items():
        distinct, firsts = groups.distinct([columns[var]])
        answer.counts[res] = distinct.counts(columns[var].take(firsts))
    if cases.solutions:
        distinct, _ = groups.distinct([columns[var] for var in schema])
        answer.counts.update(dict.fromkeys(cases.solutions, distinct.counts()))
    for res, number in cases.constants.items():
        answer.counts[res] = [number] * groups.size
    for fold in folds:
        # A variable the block does not bind is unbound in every row.
        column = columns.get(fold.var)
        if column is None:
            column = code_column([None] * rows)
        answer.folded[fold.res] = folding._folded(ctx, store, fold, groups, column)
    return answer


def _rows_read(
    rel: Relation, variables: Sequence[Variable], every: bool
) -> tuple[int, list[U64Column], U64Column | None]:
    """The rows of ``rel`` as columns of ``variables``
    (:func:`.partition.held_rows`): how many, the columns, and how many rows
    of the block each stands for."""
    batches = relation._column_batches(rel, [rel.schema.index(var) for var in variables])
    rows, columns, weights = partition.held_rows(batches, every=every)
    return rows, columns, weights if rel.weights is None else U64Column(rel.weights)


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
