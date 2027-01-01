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

    def first_bound(self, column: U64Column) -> list:
        """The code each group's first row that binds ``column`` holds there,
        ``None`` for a group without one."""
        bound = bound_rows(column)
        flags = memoryview(bytes(self.rows) if bound is None else bound).cast("?")
        # The first row of the greatest flag: a group binds it or has none.
        return column_codes(
            column.take(fold_by_group(flags, self.row_groups(), self.size).greatest)
        )

    def distinct(self, columns: Sequence[U64Column]) -> tuple["Partition", U64Column]:
        """Of the rows of a group that hold the same codes in ``columns``,
        the first alone: those rows, in the same groups, and which they are.
        Their weights are gone."""
        split = [*columns] if self.ids is None else [self.ids, *columns]
        rows, firsts = Partition.of(self.rows, split)
        ids = None if self.ids is None else self.ids.take(firsts)
        return Partition(rows.size, self.size, ids), firsts

    def merged(self, into: "Partition") -> "Partition":
        """The same rows, its groups made one where ``into``, a partition of
        the groups, has them in one group."""
        ids = None if self.ids is None else into.row_groups().take(self.ids)
        return Partition(self.rows, into.size, ids, self.weights)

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


def held_rows(
    batches: Iterable[tuple[int, list[U64Column]]], *, every: bool
) -> tuple[int, list[U64Column], U64Column | None]:
    """The rows of ``batches``, each a number of rows and their columns, as
    one batch: how many, their columns, and how many rows each stands for
    (``Partition.weights``), ``None`` where that is itself alone. With
    ``every`` each row is held; else the rows that hold the same codes are
    made one, in the place of the first, once they come to twice the
    distinct ones, so a long stream holds about as many rows as it has
    distinct ones."""
    held: list[tuple[int, list[U64Column], U64Column | None]] = []
    rows, bound = 0, SETTINGS.held_rows
    for size, columns in batches:
        held.append((size, columns, None))
        rows += size
        if rows > bound and len(held) > 1 and not every:
            held = [_distinct_weighed(*_together(held))]
            rows = held[0][0]
            bound = max(2 * rows, SETTINGS.held_rows)
    return _together(held) if held else (0, [], None)


def _together(held: list[tuple]) -> tuple[int, list[U64Column], U64Column | None]:
    """Batches of rows, one after another, as one."""
    if len(held) == 1:
        return held[0]
    sizes, columns, weights = zip(*held, strict=True)
    joined = [U64Column(b"".join(column)) for column in zip(*columns, strict=True)]
    if all(weight is None for weight in weights):
        return sum(sizes), joined, None
    ones = array("q", [1])
    each = [
        ones * size if weight is None else weight
        for size, weight in zip(sizes, weights, strict=True)
    ]
    return sum(sizes), joined, U64Column(b"".join(each))


def _distinct_weighed(
    rows: int, columns: list[U64Column], weights: U64Column | None
) -> tuple[int, list[U64Column], U64Column]:
    """The distinct rows among ``rows`` rows, and the weight of each."""
    groups, firsts = Partition.of(rows, columns, weights)
    counts = U64Column(array("q", groups.counts()))
    return groups.size, [column.take(firsts) for column in columns], counts
