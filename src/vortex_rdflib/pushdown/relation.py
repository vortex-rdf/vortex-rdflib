"""Code-space relations (:class:`Relation`): their bodies — columns, rows or
streamed pieces — read as rows, and the join kernels over them.
"""

from array import array
from collections.abc import Callable, Generator, Iterator, Sequence
from dataclasses import dataclass, replace
from itertools import compress, islice
from operator import itemgetter, not_

from vortex_rdf import JoinTooLarge, U64Column

from .. import boundary
from ..cancel import check_cancelled
from ..code_columns import code_column, equal_rows
from ..settings import SETTINGS


def _relation_rows(rel: "Relation") -> int | None:
    """The relation's row count where it is known without reading the
    rows: ``None`` for a columnar body still to be filtered, for a streamed
    one, and for one rdflib still finishes (``rest``). A weighted body
    counts its weights."""
    if rel.rest:
        return None
    if rel.weights is not None:
        return sum(rel.weights)
    if rel.rows is not None:
        return len(rel.rows)
    if rel.cols is not None and not rel.preds:
        return rel.nrows
    return None


@dataclass(slots=True)
class Relation:
    """A code-space relation.

    ``schema`` names the variable-like terms. The body is exactly one of
    ``u64`` columns (``cols``, one per schema entry: zero-copy views over
    native ``U64Column`` buffers — a single matched pattern's, or a hash
    join's gathered columns), materialized ``rows`` of ``int`` codes, or
    ``pieces``: an iterator of column tuples in schema order, a join step
    gathered a piece at a time as it is pulled (:func:`_streamed_step`),
    consumed once. ``None`` in a row is an unbound variable and
    ``nullable`` lists the variables that may hold it; a negative code
    stands for a term outside the dictionary, which the query's term state
    holds (``QueryTerms.foreign``); ``preds`` are row
    predicates still to be applied while a columnar or streamed body streams
    (``nrows`` counts a columnar body's rows before them).

    ``rest`` holds the triple patterns of a BGP that rdflib's ``evalBGP``
    still has to join into each row (tier 3, :func:`_finish_with_rdflib`):
    the body is then the rows to finish, not the block's solutions, and the
    schema lacks the variables only those patterns bind. Such a relation
    goes to :func:`_yield_solutions` alone.

    ``applied`` holds the FILTER conjuncts every row passes: the
    tuple conjuncts a BGP turned into restrictions of its patterns
    (:func:`_specialize_tuple_conjuncts`), reported up through the joins,
    so the FILTER that pushed them evaluates them no more.

    ``weights``, where set, weighs a row body: row ``i`` stands for
    ``weights[i]`` rows of the block, which bind the schema's variables as
    it does and others the schema leaves out, since nothing reads them. A
    join whose last pattern binds only such variables makes one, under an
    aggregate that only counts its rows (``_Frame.counted``): it counts
    that pattern per row instead of matching it. Only the aggregate reads
    it (:func:`grouping._aggregate_rows`); every other reader of a body
    refuses it.
    """

    schema: tuple
    cols: tuple | None  # a u64 memoryview per entry (slice, tolist, iterate)
    rows: list[tuple] | None
    nrows: int
    nullable: frozenset = frozenset()
    preds: tuple[Callable[[tuple], bool], ...] = ()
    pieces: Iterator[tuple] | None = None
    rest: tuple = ()
    applied: frozenset = frozenset()
    weights: list[int] | None = None

    @classmethod
    def from_rows(cls, schema, rows):
        return cls(schema, None, rows, len(rows))

    @classmethod
    def from_cols(cls, schema, cols):
        """A columnar relation: ``cols``, one non-empty tuple of columns."""
        return cls(schema, cols, None, len(cols[0]))

    def with_rows(self, rows: list) -> "Relation":
        """The relation over ``rows`` instead of its body: the same schema,
        nullable variables, ``rest`` and applied conjuncts."""
        assert self.weights is None, "a weighted body is the aggregate's alone"
        return Relation(
            self.schema,
            None,
            rows,
            len(rows),
            self.nullable,
            rest=self.rest,
            applied=self.applied,
        )

    def row_list(self) -> list[tuple]:
        """A columnar or row body's rows, a columnar one zipped in one pass:
        the body as held, so the relation has no row predicate still to apply
        and no pattern rdflib still finishes (:func:`_rows_of` reads those)."""
        assert not self.preds and not self.rest, "the body is not the relation's rows"
        assert self.weights is None, "a weighted body is the aggregate's alone"
        if self.cols is not None:
            return _cols_to_rows(self.cols)
        assert self.rows is not None, "a streamed body has no rows to list"
        return self.rows

    def native_column(self, index: int) -> U64Column:
        """Column ``index`` of a columnar or row body as a native column: the
        one behind a columnar body's view, or one built from the rows. The
        body as held, as :meth:`row_list` reads it."""
        assert not self.preds and not self.rest, "the body is not the relation's rows"
        assert self.weights is None, "a weighted body is the aggregate's alone"
        if self.cols is not None:
            return _native_column(self.cols[index])
        assert self.rows is not None, "a streamed body has no columns"
        return U64Column([row[index] for row in self.rows])


def _rows_of(rel: Relation) -> list:
    """The relation's rows, materialized. A streamed body is drained into
    rows, its ``preds`` applied, and the relation keeps them as its body, so
    a second call returns the same list."""
    assert not rel.rest, "rdflib finishes this relation's rows: only the emitter reads them"
    assert rel.weights is None, "a weighted body is the aggregate's alone"
    if rel.rows is not None:
        return rel.rows
    rows = list(_code_rows(rel))
    if rel.pieces is not None:
        rel.rows, rel.nrows, rel.preds, rel.pieces = rows, len(rows), (), None
    return rows


def _unbound_in(schema, rows, variables) -> frozenset:
    """Those of ``variables``, columns of ``schema``, that some row leaves
    unbound (``None``)."""
    found = []
    for var in variables:
        i = schema.index(var)
        if any(row[i] is None for row in rows):
            found.append(var)
    return frozenset(found)


def _shared_key_ok(left: Relation, right: Relation, shared) -> None:
    # MINUS on a key that may be unbound needs SPARQL's compatibility
    # (unbound matches anything) and its disjointness test; the anti-join
    # on the keys' codes gives neither.
    if any(v in left.nullable or v in right.nullable for v in shared):
        raise NotImplementedError


def _left_join_rows(schema_a, rows_a, schema_b, rows_b, preds, *, nullable_left=False) -> list:
    """Hash left join: each left row extended by every compatible right row
    that passes ``preds`` (over the combined row), or padded with None. The
    right rows, any iterable, are read once.

    With ``nullable_left`` a left row may leave a shared variable unbound
    (a VALUES table's UNDEF), which every right row is compatible with on
    it (SPARQL 1.1 §18.3): such a row joins each right row that agrees on
    its bound shared variables, and takes the right row's values for the
    unbound ones. The left rows are indexed then and the right rows
    streamed past them (:func:`_compatible_left_join`), so the right side is
    never held. The right rows bind every shared variable."""
    shared = [v for v in schema_b if v in schema_a]
    keep_b = [i for i, v in enumerate(schema_b) if v not in schema_a]
    ia = [schema_a.index(v) for v in shared]
    ib = [schema_b.index(v) for v in shared]
    pad = (None,) * len(keep_b)
    if nullable_left:
        return _compatible_left_join(rows_a, rows_b, ia, ib, keep_b, preds, pad)
    table: dict = {}
    for rb in rows_b:
        table.setdefault(tuple(rb[i] for i in ib), []).append(tuple(rb[i] for i in keep_b))
    out = []
    for ra in rows_a:
        matched = False
        for tail in table.get(tuple(ra[i] for i in ia), ()):
            row = ra + tail
            if all(pred(row) for pred in preds):
                out.append(row)
                matched = True
        if not matched:
            out.append(ra + pad)
    return out


def _compatible_left_join(rows_a: list, rows_b, ia, ib, keep_b, preds, pad) -> list:
    """:func:`_left_join_rows` where a left row may leave a shared variable
    unbound. The left rows are indexed by their shared values, a row with an
    unbound one kept apart: it is compatible with every right row that
    agrees on the rest. Each right row, read once, joins the left rows it is
    compatible with. Then each left row comes with its matches, in right-row
    order, or padded."""
    keyed: dict[tuple, list[int]] = {}
    unbound: list[tuple[int, tuple]] = []
    for n, ra in enumerate(rows_a):
        key = tuple(ra[i] for i in ia)
        if None in key:
            unbound.append((n, key))
        else:
            keyed.setdefault(key, []).append(n)
    matches: dict[int, list] = {}
    for rb in rows_b:
        tail = tuple(rb[j] for j in keep_b)
        for n in keyed.get(tuple(rb[j] for j in ib), ()) if keyed else ():
            row = rows_a[n] + tail
            if all(pred(row) for pred in preds):
                matches.setdefault(n, []).append(row)
        for n, key in unbound:
            if all(value is None or rb[j] == value for value, j in zip(key, ib, strict=True)):
                merged = list(rows_a[n])
                for i, j in zip(ia, ib, strict=True):
                    if merged[i] is None:
                        merged[i] = rb[j]
                row = tuple(merged) + tail
                if all(pred(row) for pred in preds):
                    matches.setdefault(n, []).append(row)
    out = []
    for n, ra in enumerate(rows_a):
        found = matches.get(n)
        if found:
            out.extend(found)
        else:
            out.append(ra + pad)
    return out


def _compatible_join(schema_a, rows_a, schema_b, rows_b) -> tuple[tuple, list]:
    """The join of two code-space relations whose rows may leave a shared
    variable unbound (``None``), as SPARQL joins compatible solutions
    (§18.5): a left row joins each right row that agrees with it on the
    shared variables both bind, and the joined row takes the right row's
    code for each the left row leaves unbound. The joined schema and rows,
    in nested-loop order — each left row's matches in right-row order — as
    :func:`_join` gives them, which joins them where no row leaves a shared
    variable unbound.

    The right rows are grouped by the shared variables they bind, and a
    group is indexed, on first use, on those of them a left row binds too:
    a left row looks its key up once per group, and one that binds none of
    them joins the whole group."""
    shared = [v for v in schema_b if v in schema_a]
    if not _unbound_in(schema_a, rows_a, shared) and not _unbound_in(schema_b, rows_b, shared):
        return _join(schema_a, rows_a, schema_b, rows_b)
    ia = [schema_a.index(v) for v in shared]
    ib = [schema_b.index(v) for v in shared]
    keep_b = [i for i, v in enumerate(schema_b) if v not in schema_a]
    schema = schema_a + tuple(schema_b[i] for i in keep_b)
    tails = [tuple([rb[i] for i in keep_b]) for rb in rows_b]
    groups: dict[tuple, list[int]] = {}
    for n, rb in enumerate(rows_b):
        groups.setdefault(tuple([s for s, j in enumerate(ib) if rb[j] is not None]), []).append(n)
    tables: dict[tuple, dict] = {}

    def table(bound: tuple, key: tuple) -> dict:
        found = tables.get((bound, key))
        if found is None:
            found = tables[(bound, key)] = {}
            for n in groups[bound]:
                rb = rows_b[n]
                found.setdefault(tuple([rb[ib[s]] for s in key]), []).append(n)
        return found

    plans: dict[tuple, list] = {}
    out: list = []
    append = out.append
    for ra in rows_a:
        bound_a = tuple([s for s, i in enumerate(ia) if ra[i] is not None])
        plan = plans.get(bound_a)
        if plan is None:
            # Per group: its index on the shared variables both rows bind,
            # where the left row reads its key, and the codes it takes from
            # the right row, for those only the right row binds.
            plan = plans[bound_a] = [
                (
                    table(bound, tuple([s for s in bound if s in bound_a])),
                    [ia[s] for s in bound if s in bound_a],
                    [(ia[s], ib[s]) for s in bound if s not in bound_a],
                )
                for bound in groups
            ]
        if len(plan) == 1:
            index, at, fill = plan[0]
            matched = index.get(tuple([ra[i] for i in at]), ())
            if not fill:
                out.extend([ra + tails[n] for n in matched])
                continue
            hits = [(n, fill) for n in matched]
        else:
            hits = sorted(
                [
                    (n, fill)
                    for index, at, fill in plan
                    for n in index.get(tuple([ra[i] for i in at]), ())
                ],
                key=itemgetter(0),
            )
        for n, fill in hits:
            if fill:
                merged = list(ra)
                rb = rows_b[n]
                for i, j in fill:
                    merged[i] = rb[j]
                append(tuple(merged) + tails[n])
            else:
                append(ra + tails[n])
    return schema, out


def _filter_relation(rel: Relation, preds) -> Relation:
    """Apply row predicates: streamed over a columnar or streamed body,
    eagerly over rows. The patterns rdflib still finishes the rows with
    (``rest``) stay with them."""
    if rel.rows is None:
        return replace(rel, preds=rel.preds + tuple(preds))
    rows = [row for row in rel.rows if all(pred(row) for pred in preds)]
    return rel.with_rows(rows)


def _with_copy(rel: Relation, var, copy) -> Relation:
    """The relation with one more variable, ``copy``, bound in every row to
    the code ``var`` is: a columnar body shares ``var``'s column, a row body
    repeats the code in each row. The body as held, as
    :meth:`Relation.row_list` reads it."""
    assert not rel.preds and not rel.rest, "the body is not the relation's rows"
    assert rel.weights is None, "a weighted body is the aggregate's alone"
    index = rel.schema.index(var)
    schema = (*rel.schema, copy)
    nullable = rel.nullable | {copy} if var in rel.nullable else rel.nullable
    if rel.cols is not None:
        return replace(rel, schema=schema, cols=(*rel.cols, rel.cols[index]), nullable=nullable)
    assert rel.rows is not None, "a streamed body has no rows to copy"
    rows = [(*row, row[index]) for row in rel.rows]
    return replace(rel, schema=schema, rows=rows, nullable=nullable)


class OverBudget(Exception):
    """A hash join over the pair budget (``SETTINGS.pair_budget``), refused
    before any pair is built: ``pairs`` is its pair count — counted by
    ``join_indices`` capped at the budget for a columnar join
    (:func:`_join_columns`), by ``join_count`` for a join of rows
    (:func:`_hash_join`)."""

    def __init__(self, pairs: int):
        super().__init__(pairs)
        self.pairs = pairs


def _native_column(col) -> U64Column:
    """A relation column as the native column behind it: a view over a
    ``U64Column`` is that column, anything else (an ``array('Q')``) is
    copied into one."""
    if isinstance(col, U64Column):
        return col
    owner = getattr(col, "obj", None)
    if isinstance(owner, U64Column) and len(owner) == len(col):
        return owner
    return U64Column(col)


def _distinct_codes(col) -> list:
    """A column's distinct codes in first-seen order, by the native kernel."""
    return memoryview(_native_column(col).distinct()).cast("Q").tolist()


def _cols_to_rows(cols) -> list:
    """Columnar body to row tuples, in one zip."""
    return list(zip(*(col.tolist() for col in cols), strict=True))


def _hash_kind(left: "Relation", right: "Relation") -> str:
    """How :func:`_hash_join` joins two relations: ``"hash_columns"`` —
    columns out (:func:`_join_columns`) — when both bodies are columnar and
    share a variable, ``"hash_rows"`` (:func:`_join`) otherwise. A step turns
    a row side into columns first where it can (:func:`_columnar_sides`)."""
    if left.cols is None or right.cols is None:
        return "hash_rows"
    return "hash_columns" if any(v in left.schema for v in right.schema) else "hash_rows"


def _columnar_sides(left: "Relation", right: "Relation") -> tuple["Relation", "Relation"]:
    """The two sides of a hash join, with each row side turned into native
    columns (:func:`_as_columns`) when the join can then run columnar: the
    sides share a variable and every row side converts. Otherwise the two
    sides as given, for the row join.

    A probe step leaves rows. Joined as columns, the next step pairs them
    natively (``join_indices`` and ``take``, GIL released) where the row join
    builds a Python tuple per pair, and its relation stays columnar for the
    steps after it."""
    if left.cols is not None and right.cols is not None:
        return left, right
    if not any(v in left.schema for v in right.schema):
        return left, right
    as_left = left if left.cols is not None else _as_columns(left)
    if as_left is None:
        return left, right
    as_right = right if right.cols is not None else _as_columns(right)
    if as_right is None:
        return left, right
    return as_left, as_right


def _as_columns(rel: "Relation") -> "Relation | None":
    """A row body as native columns, one ``U64Column`` per schema entry, the
    relation otherwise as it was. ``None`` where columns cannot hold it: an
    empty or weighted body, row predicates or patterns rdflib still finishes,
    a variable that may be unbound (``None``), and a code outside the
    dictionary (negative), which ``U64Column`` refuses."""
    rows = rel.rows
    if not rows or rel.nullable or rel.preds or rel.rest or rel.weights is not None:
        return None
    try:
        cols = tuple(memoryview(U64Column(col)).cast("Q") for col in zip(*rows, strict=True))
    except (OverflowError, TypeError):
        return None
    return replace(rel, cols=cols, rows=None)


def _hash_join(left: "Relation", right: "Relation") -> tuple["Relation", int | None]:
    """The hash join of two relations — columnar or row bodies — on their
    shared variables, within ``SETTINGS.pair_budget``, the way
    :func:`_hash_kind` names: the joined relation and its pair count,
    ``None`` while the two sides' product is within the budget and the pairs
    go uncounted. Past it a join of rows counts the pairs of its first
    shared variable's codes (with several shared variables an upper bound of
    the rows it makes), or the product when none is shared, before it builds
    any. A join over the budget raises :class:`OverBudget` with its
    pairs. One with an empty side is empty, and reads neither."""
    if not left.nrows or not right.nrows:
        new = tuple(v for v in right.schema if v not in left.schema)
        return Relation.from_rows(left.schema + new, []), None
    if _hash_kind(left, right) == "hash_columns":
        schema, cols, pairs = _join_columns(left.schema, left.cols, right.schema, right.cols)
        return Relation.from_cols(schema, cols), pairs
    rows_a, rows_b = left.row_list(), right.row_list()
    pairs = None
    product = len(rows_a) * len(rows_b)
    if product > SETTINGS.pair_budget:
        shared = [v for v in right.schema if v in left.schema]
        pairs = product
        if shared:
            ia, ib = left.schema.index(shared[0]), right.schema.index(shared[0])
            keys_a = U64Column([row[ia] for row in rows_a])
            pairs = keys_a.join_count(U64Column([row[ib] for row in rows_b]))
        if pairs > SETTINGS.pair_budget:
            raise OverBudget(pairs)
    return Relation.from_rows(*_join(left.schema, rows_a, right.schema, rows_b)), pairs


def _join_columns(schema_a, cols_a, schema_b, cols_b):
    """Hash join of two columnar relations on the variables they share, one
    or more, columns out — the rows exist only when a consumer materializes
    them: the joined schema, its columns and the step's pair count, ``None``
    while it is uncounted (:func:`_matching_rows`). ``take`` gathers every
    output column by the matching rows' indices, natively, GIL released."""
    left = dict(zip(schema_a, map(_native_column, cols_a), strict=True))
    right = dict(zip(schema_b, map(_native_column, cols_b), strict=True))
    a_idx, b_idx, pairs = _matching_rows(left, right)
    new = [v for v in schema_b if v not in left]
    out = [col.take(a_idx) for col in left.values()]
    out += [right[v].take(b_idx) for v in new]
    return (*schema_a, *new), tuple(memoryview(col).cast("Q") for col in out), pairs


def _matching_rows(left: dict, right: dict) -> tuple[U64Column, U64Column, int | None]:
    """The rows of two sides, each a native column a variable, that agree on
    every variable the sides share: two native columns of row indices in
    nested-loop order (the left rows in order, each with its right matches in
    theirs), and the join's pair count.

    Native kernels, GIL released: ``join_indices`` pairs the rows on one
    variable, the one that makes the fewest pairs (:func:`_join_variables`),
    and ``equal_rows`` keeps the pairs whose other variables agree. Within
    the product bound the pairs are built uncounted, and the count is
    ``None``. Past it, ``join_indices`` has ``SETTINGS.pair_budget`` as its
    cap, so it counts the pairs before it builds any: a join over the budget
    is refused (``JoinTooLarge``) and raises :class:`OverBudget` with that
    count, and one within it is built, its pair count the pairs it made.
    """
    key, *others = _join_variables(left, right)
    pairs = None
    if len(left[key]) * len(right[key]) <= SETTINGS.pair_budget:
        a_idx, b_idx = left[key].join_indices(right[key])
    else:
        try:
            a_idx, b_idx = left[key].join_indices(right[key], max_pairs=SETTINGS.pair_budget)
        except JoinTooLarge as refused:
            raise OverBudget(refused.pairs) from None
        pairs = len(a_idx)
    for var in others:
        agreeing = equal_rows(left[var].take(a_idx), right[var].take(b_idx))
        a_idx, b_idx = a_idx.take(agreeing), b_idx.take(agreeing)
    return a_idx, b_idx, pairs


def _join_variables(left: dict, right: dict) -> list:
    """The variables two sides share, each side a native column a variable,
    the one that makes the fewest pairs of rows first: a join pairs the rows
    on that one and tests the others on the pairs, and another could make
    pairs by the million for the tests to drop. ``join_count`` counts them,
    up to the first variable that makes no more pairs than the sides hold
    rows: building those costs about what counting another variable does."""
    shared = [v for v in right if v in left]
    if len(shared) == 1:
        return shared
    enough = min(len(left[shared[0]]) + len(right[shared[0]]), SETTINGS.pair_budget)
    counts: list[int] = []
    for var in shared:
        counts.append(left[var].join_count(right[var]))
        if counts[-1] <= enough:
            break
    best = shared[counts.index(min(counts))]
    return [best, *(v for v in shared if v != best)]


def _join_key_column(schema_a, rows_a, schema_b, cols_b, key_a: U64Column | None = None):
    """Hash join of rows with a columnar relation sharing exactly one
    variable, rows out: :func:`_join`'s schema and rows, in its order,
    with the pairs found natively. ``join_indices`` pairs the left rows'
    key codes (``key_a``, or a column built from the rows) with the
    side's key column in nested-loop order, and ``take`` gathers the
    side's other columns by those pairs. Only the joined rows are built,
    each a left row as it is, extended by the side's codes, so the left
    rows' other values may be unbound or outside the dictionary.

    ``None`` when the shape is not its case: several or no shared
    variables, or a left key no native column holds (unbound, or a term
    outside the dictionary, which no columnar side holds either). The row
    join handles those, and a join that makes more rows than both sides
    hold together, which ``join_indices`` refuses before it builds any
    pair (``max_pairs``): the row join makes a tuple of each side row's
    codes once, shared by every pair that takes it, where this kernel
    makes a Python int of each index and code of every pair. It wins
    while the side outweighs the joined rows.
    """
    shared = [v for v in schema_b if v in schema_a]
    if len(shared) != 1:
        return None
    ia = schema_a.index(shared[0])
    ib = schema_b.index(shared[0])
    if key_a is None:
        try:
            key_a = U64Column(array("Q", map(itemgetter(ia), rows_a)))
        except (OverflowError, TypeError):
            return None
    keep_b = [i for i, v in enumerate(schema_b) if v not in schema_a]
    schema = schema_a + tuple(schema_b[i] for i in keep_b)
    key_b = _native_column(cols_b[ib])
    rows = len(rows_a) + len(key_b)
    if len(rows_a) * len(key_b) <= rows:
        a_idx, b_idx = key_a.join_indices(key_b)
    else:
        try:
            a_idx, b_idx = key_a.join_indices(key_b, max_pairs=rows)
        except JoinTooLarge:
            return None
    picks = memoryview(a_idx).cast("Q").tolist()
    if not keep_b:
        return schema, [rows_a[a] for a in picks]
    tails = [memoryview(_native_column(cols_b[i]).take(b_idx)).cast("Q").tolist() for i in keep_b]
    if len(tails) == 1:
        return schema, [rows_a[a] + (code,) for a, code in zip(picks, tails[0], strict=True)]
    tail_rows = zip(*tails, strict=True)
    return schema, [rows_a[a] + tail for a, tail in zip(picks, tail_rows, strict=True)]


def _slices(cols: Sequence[U64Column], nrows: int) -> Iterator[tuple[U64Column, ...]]:
    """The columns in consecutive zero-copy slices (``U64Column.slice``) of
    at most ``SETTINGS.piece_rows`` rows."""
    for start in range(0, nrows, SETTINGS.piece_rows):
        stop = min(start + SETTINGS.piece_rows, nrows)
        yield tuple(col.slice(start, stop) for col in cols)


def _join(schema_a, rows_a, schema_b, rows_b):
    """Hash join of two code-space relations on their shared variables.

    Keys come from :func:`~operator.itemgetter`: a bare ``int`` code for one
    shared variable (the common case — no per-row key tuple), a tuple for
    several.
    """
    shared = [v for v in schema_b if v in schema_a]
    keep_b = [i for i, v in enumerate(schema_b) if v not in schema_a]
    schema = schema_a + tuple(schema_b[i] for i in keep_b)

    if not shared:
        return schema, [ra + rb for ra in rows_a for rb in rows_b]

    key_a = itemgetter(*(schema_a.index(v) for v in shared))
    key_b = itemgetter(*(schema_b.index(v) for v in shared))
    # The build-side encoding of _join_columns, inlined once per tail shape.
    table: dict = {}
    if not keep_b:
        for rb in rows_b:
            key = key_b(rb)
            previous = table.get(key)
            if previous is None:
                table[key] = ()
            elif isinstance(previous, list):
                previous.append(())
            else:
                table[key] = [previous, ()]
    elif len(keep_b) == 1:
        tail_of = itemgetter(keep_b[0])
        for rb in rows_b:
            key = key_b(rb)
            tail = (tail_of(rb),)
            previous = table.get(key)
            if previous is None:
                table[key] = tail
            elif isinstance(previous, list):
                previous.append(tail)
            else:
                table[key] = [previous, tail]
    else:
        tail_of = itemgetter(*keep_b)
        for rb in rows_b:
            key = key_b(rb)
            tail = tail_of(rb)
            previous = table.get(key)
            if previous is None:
                table[key] = tail
            elif isinstance(previous, list):
                previous.append(tail)
            else:
                table[key] = [previous, tail]
    out: list = []
    extend = out.extend
    get = table.get
    for ra in rows_a:
        tails = get(key_a(ra))
        if tails is not None:
            if isinstance(tails, list):
                extend(ra + tail for tail in tails)
            else:
                out.append(ra + tails)
    return schema, out


def _key_set(rel: Relation, positions: Sequence[int]) -> set:
    """The distinct keys of the relation's rows at ``positions``
    (:func:`_row_keys`). A columnar body gives them from its columns, not a
    row at a time (vortex-rdflib#116): one column's distinct codes from the
    native kernel; several columns zipped a slice at a time
    (:func:`_column_rows`), the other columns left unread. Row predicates
    still to apply, and a row or streamed body, give them from the rows."""
    if positions and rel.cols is not None and not rel.preds:
        assert not rel.rest, "rdflib finishes this relation's rows: only the emitter reads them"
        assert rel.weights is None, "a weighted body is the aggregate's alone"
        if len(positions) == 1:
            return set(_distinct_codes(rel.cols[positions[0]]))
        return set(_column_rows([rel.cols[i] for i in positions], rel.nrows))
    return set(_row_keys(_code_rows(rel), positions))


def _row_keys(rows, positions: Sequence[int]) -> Iterator:
    """Each row's key, in order, as :func:`~operator.itemgetter` gives it:
    its code at the one position of ``positions``, a bare ``int`` that no
    tuple is made for; the tuple of its codes at several; ``()`` at none."""
    if not positions:
        return (() for _ in rows)
    return map(itemgetter(*positions), rows)


def _rows_keyed(rows: list, positions: Sequence[int], keys: set, negate: bool) -> list:
    """The rows whose key at ``positions`` (:func:`_row_keys`) is in
    ``keys`` — not in it under ``negate`` — in order."""
    found = map(keys.__contains__, _row_keys(rows, positions))
    return list(compress(rows, map(not_, found) if negate else found))


def _code_rows(rel: Relation) -> Iterator[tuple]:
    """The relation's rows as code tuples, lazily for a columnar or streamed
    body."""
    assert not rel.rest, "rdflib finishes this relation's rows: only the emitter reads them"
    return _body_rows(rel)


def _column_batches(
    rel: Relation, positions: Sequence[int]
) -> Generator[tuple[int, list[U64Column]]]:
    """The relation's rows (:func:`_code_rows`) as native columns
    (:mod:`..code_columns`), a batch after another: how many rows, and their
    codes at ``positions``. A columnar or a row body is one batch, a streamed
    one a batch a piece, each let go before the next is pulled. Row
    predicates still to apply read a body row by row, and the rows that pass
    come ``SETTINGS.chunk_max`` at a time. The query's cancel token is
    checked between two batches (:func:`check_cancelled`). A weighted body's
    rows come as it holds them, for the aggregate, which reads its
    weights."""
    assert not rel.rest, "rdflib finishes this relation's rows: only the emitter reads them"
    if rel.preds:
        rows = _body_rows(rel)
        while batch := list(islice(rows, SETTINGS.chunk_max)):
            yield len(batch), [code_column([row[i] for row in batch]) for i in positions]
    elif rel.pieces is not None:
        yield from _piece_batches(rel.pieces, positions)
    elif rel.cols is not None:
        yield rel.nrows, [_native_column(rel.cols[i]) for i in positions]
    else:
        assert rel.rows is not None, "a body is columns, rows or pieces"
        yield len(rel.rows), [code_column([row[i] for row in rel.rows]) for i in positions]


def _piece_batches(pieces, positions) -> Generator[tuple[int, list[U64Column]]]:
    """The batches of a streamed body, one a piece (:func:`_column_batches`).
    The pieces are closed when they end, fail or are closed, which releases
    what feeds them."""
    try:
        for piece in pieces:
            batch = len(piece[0]), [_native_column(piece[i]) for i in positions]
            del piece
            yield batch
            del batch
            check_cancelled()
    finally:
        close = getattr(pieces, "close", None)
        if close is not None:
            close()


def _body_rows(rel: Relation) -> Iterator[tuple]:
    """The code tuples of the relation's body, its ``preds`` applied: its
    rows, or the rows rdflib still finishes when it has a ``rest``."""
    assert rel.weights is None, "a weighted body is the aggregate's alone"
    if rel.rows is not None:
        rows = iter(rel.rows)
    elif rel.pieces is not None:
        rows = _piece_rows(rel.pieces)
    else:
        rows = _column_rows(rel.cols, rel.nrows)
    if rel.preds:
        preds = rel.preds
        rows = (row for row in rows if all(pred(row) for pred in preds))
    return rows


def _piece_rows(pieces) -> Iterator[tuple]:
    """The rows of a streamed body, each piece's through
    :func:`_column_rows`, a piece let go before the next is pulled. The
    pieces are closed when the rows end, fail or are closed, which releases
    what feeds them."""
    try:
        for piece in pieces:
            yield from _column_rows(piece, len(piece[0]))
            del piece
    finally:
        close = getattr(pieces, "close", None)
        if close is not None:
            close()


def _column_rows(cols, nrows) -> Iterator[tuple]:
    """Zip column views into row tuples a slice at a time, so a consumer that
    stops early never converts the whole match into Python objects. Each
    slice ends with a check of the query's cancel token
    (:func:`check_cancelled`), so a cancel stops a drain within one slice."""
    i, size = 0, SETTINGS.chunk_start
    while i < nrows:
        j = min(i + size, nrows)
        yield from zip(*(view[i:j].tolist() for view in cols), strict=True)
        i, size = j, min(size * 4, SETTINGS.chunk_max)
        check_cancelled()


def _decode_each_step(store, rel: Relation) -> Relation:
    """``VORTEX_RDF_DECODE_EACH_STEP=1``: the relation's codes decoded to their spellings and
    encoded again — the same codes (tests/test_ablation_switches.py checks it), after the term round
    trip a term-space evaluator pays at every step. Codes outside the dictionary (negative: query
    constants) pass through; a streamed relation (pieces) is left as it is."""
    term_dict = boundary.term_dict(store)

    def again(codes: list) -> list:
        mine = [c for c in codes if c >= 0]
        back = iter(term_dict.encode_many(term_dict.decode_many(U64Column(mine))) if mine else ())
        return [next(back) if c >= 0 else c for c in codes]

    if rel.cols is not None:
        out = []
        for col in rel.cols:
            view = col if isinstance(col, memoryview) else memoryview(col)
            codes = (view if view.format == "Q" else view.cast("Q")).tolist()
            out.append(memoryview(U64Column(again(codes))).cast("Q"))
        return replace(rel, cols=tuple(out))
    if rel.rows:
        width = len(rel.rows[0])
        columns = [again([row[i] for row in rel.rows]) for i in range(width)]
        return replace(rel, rows=list(zip(*columns, strict=True)) if width else rel.rows)
    return rel
