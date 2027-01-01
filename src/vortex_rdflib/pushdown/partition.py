"""The groups an aggregate's rows fall in, as native columns
(:class:`Partition`): made, counted and gathered by vortex-rdf's kernels, no
row read in Python (vortex-rdflib#69).
"""

from array import array
from collections.abc import Iterable, Sequence
from dataclasses import dataclass

from vortex_rdf import U64Column, fold_by_group

from ..code_columns import bound_rows, column_codes
from ..settings import SETTINGS


@dataclass(slots=True)
class Partition:
    """``rows`` rows in ``size`` groups, numbered from 0. ``ids`` holds each
    row's group, ``None`` where every row is in group 0, and ``weights``, where
    set, how many rows of the body each row stands for."""

    rows: int
    size: int
    ids: U64Column | None = None
    weights: U64Column | None = None

    @classmethod
    def of(
        cls, rows: int, keys: Sequence[U64Column], weights: U64Column | None = None
    ) -> tuple["Partition", U64Column]:
        """The groups of ``rows`` rows, one or more, that hold the same codes
        in the columns ``keys``, numbered as first seen, and the first row of
        each: one group of every row without ``keys``."""
        if not keys:
            return cls(rows, 1, None, weights), U64Column([0])
        ids, firsts = keys[0].group_ids(*keys[1:])
        return cls(rows, len(firsts), ids, weights), firsts

    def row_groups(self) -> U64Column:
        """Each row's group."""
        return U64Column(bytes(8 * self.rows)) if self.ids is None else self.ids

    def counts(self, column: U64Column | None = None) -> list[int]:
        """The rows of each group; those that bind ``column``, where given."""
        bound = None if column is None else bound_rows(column)
        if self.ids is None and bound is None and self.weights is None:
            return [self.rows]
        ids = self.row_groups()
        counted = ids if self.weights is None else self.weights
        found = fold_by_group(memoryview(counted).cast("q"), ids, self.size, validity=bound)
        counts = found.counts if self.weights is None else found.sums
        assert counts is not None, "integers have sums"
        return memoryview(counts).cast("q").tolist()

    def distinct(self, columns: Sequence[U64Column]) -> tuple["Partition", U64Column]:
        """Of the rows of a group that hold the same codes in ``columns``,
        the first alone: those rows, in the same groups, and which they are.
        Their weights are gone."""
        split = [*columns] if self.ids is None else [self.ids, *columns]
        rows, firsts = Partition.of(self.rows, split)
        ids = None if self.ids is None else self.ids.take(firsts)
        return Partition(rows.size, self.size, ids), firsts

    def gather(self, column: U64Column, groups: Sequence[int]) -> list[list]:
        """The codes of ``column`` in each of ``groups``, in row order,
        ``None`` unbound."""
        if self.ids is None:
            return [column_codes(column) for _ in groups]
        [gathered] = self.ids.groups().gather(U64Column(groups), [], [column])
        codes, sizes = column_codes(gathered), Partition(self.rows, self.size, self.ids).counts()
        held, start = [], 0
        for group in groups:
            end = start + sizes[group]
            held.append(codes[start:end])
            start = end
        return held


def joined(columns: Sequence[U64Column]) -> U64Column:
    """The rows of ``columns``, one after another, as one column."""
    return columns[0] if len(columns) == 1 else U64Column(b"".join(columns))


def weighed(
    batches: Iterable[tuple[int, list[U64Column]]],
) -> tuple[int, list[U64Column], U64Column | None]:
    """The distinct rows of ``batches``, each a number of rows and their
    columns, in the order they are first seen: how many, their columns, and
    how many rows each stands for (``Partition.weights``). Each batch is
    weighed as it comes, and the distinct rows so far again once they have
    doubled, so a stream holds about as many rows as it has distinct ones."""
    held: list[tuple[int, list[U64Column], U64Column]] = []
    rows, bound = 0, SETTINGS.chunk_max
    for size, columns in batches:
        held.append(_weighed(size, columns, None))
        rows += held[-1][0]
        if len(held) > 1 and rows > bound:
            held = [_weighed(*_together(held))]
            rows = held[0][0]
            bound = max(2 * rows, SETTINGS.chunk_max)
    if not held:
        return 0, [], None
    return held[0] if len(held) == 1 else _weighed(*_together(held))


def _together(held: list[tuple]) -> tuple:
    """Weighed rows, one batch after another, as one batch."""
    sizes, columns, weights = zip(*held, strict=True)
    return sum(sizes), [joined(column) for column in zip(*columns, strict=True)], joined(weights)


def _weighed(
    rows: int, columns: list[U64Column], weights: U64Column | None
) -> tuple[int, list[U64Column], U64Column]:
    """The distinct rows among ``rows`` rows, and the weight of each."""
    groups, firsts = Partition.of(rows, columns, weights)
    counts = U64Column(array("q", groups.counts()))
    return groups.size, [column.take(firsts) for column in columns], counts
