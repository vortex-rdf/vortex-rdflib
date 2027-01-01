"""An aggregate over a cross product whose folded values come from one side
(:mod:`.products`): each row of the other side folds the rows it keeps into
its groups, and the pairs are never made (:func:`_product_fold`).
"""

from collections import Counter
from collections.abc import Iterator
from dataclasses import dataclass
from itertools import compress
from typing import Any

from .. import trace
from ..filters import values
from . import aliasing, folding, grouping, products
from .answers import Answer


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
    nullable = solved.key.nullable | solved.value.nullable
    cases = grouping._count_cases(ctx, col, nullable, counts)
    key_vars = [v for v in group_vars if col[v] < width]
    key_vars += [v for v in group_vars if col[v] >= width]
    key_cols = [col[v] for v in key_vars if col[v] < width]
    value_cols = [col[v] - width for v in key_vars if col[v] >= width]
    # The codes a group key, a distinct count or a DISTINCT fold of a
    # variable compares as terms.
    compared = [col[var] for var in cases.terms.values()]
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
    keys: list = []  # each group's key codes
    tallies: list = []  # and its counts
    folded_rows = 0
    slices: list = []
    for g, (value_key, rows) in enumerate(value_groups or [((), None)]):
        kept = _Kept(solved, matches, None if value_groups is None else g, rows)
        groups: list = []
        at: list = []
        for key, members in key_groups:
            members = [m for m in members if kept.count(m)]
            if not members:
                continue
            pairs = _Pairs(members, kept, sum([kept.count(m) for m in members]))
            folded_rows += pairs.rows
            groups.append(pairs)
            at.append(len(keys))
            keys.append(key + value_key)
            tallies.append(_product_counts(cases, col, pairs, key_rows, width, aliases))
        if groups:
            slices.append((kept, groups, at))
    size = len(keys)
    folded = {fold.res: [None] * size for fold in folds}
    if slices:
        values_of = [col[fold.var] - width for fold in folds]
        _fold_kept(ctx, store, folds, values_of, value_rows, slices, aliases, folded)
    trace.event(
        "product_fold_complete",
        key_rows=len(key_rows),
        value_rows=len(value_rows),
        matched_pairs=solved.pairs,
        groups=size,
        folded_rows=folded_rows,
        elapsed_ns=started(),
    )
    if not size:
        return grouping._no_groups(counts, samples, folds, implicit_group)
    return Answer(
        size,
        {res: [tally[res] for tally in tallies] for res, _, _ in counts},
        folded,
        dict(zip(key_vars, map(list, zip(*keys, strict=True)), strict=True)),
        samples,
    )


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


def _product_counts(
    cases: grouping._Counts, col: dict, pairs: "_Pairs", key_rows, width: int, aliases
) -> dict:
    """A product group's COUNTs (:func:`grouping._count_cases`) by ``res``,
    over the variables' positions ``col``, the key side's ``width`` first:
    COUNT(*) its rows; COUNT(?v) of a key-side variable the rows of the key
    rows that bind it, of a value-side one the rows that bind it;
    COUNT(DISTINCT ?v) the terms among them, equal terms once."""
    kept, members = pairs.kept, pairs.members
    answer: dict = {**dict.fromkeys(cases.rows, pairs.rows), **cases.constants}
    for res, var in cases.bound.items():
        i = col[var]
        if i >= width:
            answer[res] = sum([kept.bound(i - width, m) for m in members])
        else:
            answer[res] = sum([kept.count(m) for m in members if key_rows[m][i] is not None])
    for res, var in cases.terms.items():
        i = col[var]
        if i >= width:
            answer[res] = kept.classes(i - width, aliases).count(kept, members)
        else:
            codes = {key_rows[m][i] for m in members} - {None}
            answer[res] = len({aliases.get(c, c) for c in codes})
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
    codes of equal terms, or equal results (:func:`folding._distinct_keys`) — each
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


def _fold_kept(ctx, store, folds, columns, value_rows, slices: list, aliases, folded: dict) -> None:
    """Each group's folded aggregates over a product (:func:`_fold_product`),
    into ``folded``, ``res`` to a term a group — the groups of each value
    group, ``(kept, groups, at)`` of ``slices``, ``at`` the groups' numbers —
    as :func:`folding._fold_terms` folds a group's codes: a fold's argument
    is evaluated once per distinct code of its value column (``columns``, by
    fold). A SUM or AVG over a group whose values are numbers of one type
    adds up each key row's kept numbers (:func:`_sum_kept`); a DISTINCT one
    sums each class of equal values the group keeps once."""
    for fold, j in zip(folds, columns, strict=True):
        table, results = folding._arguments(ctx, store, fold, {row[j] for row in value_rows})
        name, answer = fold.agg.name, folded[fold.res]
        # MIN, MAX and SAMPLE answer a code, whose term is decoded below.
        picked: list = []
        for kept, groups, at in slices:
            column = kept.column(j)
            if name in folding._SUMS and fold.distinct:
                classes = _Classes(folding._distinct_keys(column, fold, aliases, results))
                for i, group in zip(at, groups, strict=True):
                    entries = [table[column[p]] for p in classes.firsts(kept, group.members)]
                    answer[i] = folding._sum(entries, name == "Aggregate_Avg")
            elif name in folding._SUMS:
                terms = _sum_kept(fold, [table[code] for code in column], kept, groups)
                for i, term in zip(at, terms, strict=True):
                    answer[i] = term
            else:
                for i, group in zip(at, groups, strict=True):
                    seq = kept.gather(column, group.members)
                    if name == "Aggregate_Sample":
                        code = next((code for code in seq if code is not None), folding._NONE)
                        picked.append((i, code, None))
                    else:
                        picked.append((i, folding._extremum(seq, table, fold), seq))
        for i, term in folding._answer_picked(ctx, store, fold, picked, results).items():
            answer[i] = term


def _sum_kept(fold: folding._Fold, entries: list, kept: _Kept, groups: list) -> list:
    """The SUM or AVG ``fold`` in each group of a product's value group, over
    the value rows' ``entries`` (as :func:`folding._arguments` reads them): a
    group whose values are all numbers of one type by
    :func:`_uniform_totals`, any other as :func:`folding._sum` sums a group's
    values."""
    average = fold.agg.name == "Aggregate_Avg"
    rank = next((entry[0] for entry in entries if type(entry) is tuple), None)
    other = [i for i, entry in enumerate(entries) if type(entry) is not tuple or entry[0] != rank]
    uniform = [rank is not None and kept.avoids(other, group.members) for group in groups]
    totals: Iterator[tuple] = iter(())
    if rank is not None:
        totals = iter(_uniform_totals(rank, entries, kept, list(compress(groups, uniform))))
    terms: list = []
    for group, alike in zip(groups, uniform, strict=True):
        if alike:
            total = next(totals)
            if average:
                total = values.numeric_average(total, group.rows)
            terms.append(values.number_term(total))
        else:
            terms.append(folding._sum(kept.gather(entries, group.members), average))
    return terms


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
