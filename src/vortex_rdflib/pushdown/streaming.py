"""Tier 1 of the pair budget: the last join step of a BGP, when it shares a
variable, streamed instead of built whole (:func:`_streamed_step`) — the
smaller side grouped, the other fed through the groups a slice or chunk at
a time, the pairs gathered a piece at a time as the rows are read.
"""

import time
from collections.abc import Iterator, Sequence

from vortex_rdf import CodeGroups, U64Column

from .. import trace
from ..cancel import check_cancelled
from ..code_columns import equal_rows
from ..settings import SETTINGS
from . import matching, relation
from .matching import Pattern
from .relation import Relation


def _gather_pieces(
    groups: CodeGroups,
    fed: Iterator[tuple[U64Column, ...]],
    key: int,
    grouped: Sequence[U64Column],
    order: Sequence[int],
    agree: Sequence[tuple[int, int]],
) -> Iterator[tuple[memoryview, ...]]:
    """The pieces of a streamed join step, each gathered when it is pulled.

    Each column tuple ``fed`` yields is joined on its column ``key`` with the
    grouped rows (``groups``, over the key column of ``grouped``). While a
    part counts more than ``SETTINGS.pair_budget`` pairs and holds more than one
    row it is split in halves; a single row is gathered whatever its count,
    its pairs at most the grouped rows, which are held already. A part that
    counts no pair is skipped. A part is gathered by ``CodeGroups.gather``:
    per pair, in nested-loop order, its other columns at the fed row, then
    ``grouped`` at the grouped row. Of these, each pair of columns ``agree``
    names holds one shared variable, from the two sides: only the rows where
    they agree make the piece, and none at all no piece. ``order`` permutes
    the columns into the step's schema. Each part checks the query's cancel
    token before it is counted (:func:`check_cancelled`), so a cancel stops
    the pieces at the next one. The feed is closed when the pieces end, fail
    or are closed, and ``bgp_stream_complete`` is traced then: the pieces
    gathered, their rows, and the time spent here (pulling the feed,
    counting, gathering), not in the consumer."""
    traced = trace.active() is not None
    pieces = output_rows = elapsed_ns = 0
    resumed = time.perf_counter_ns() if traced else 0
    try:
        for part in fed:
            parts = [part]
            while parts:
                check_cancelled()
                part = parts.pop()
                column = part[key]
                length = len(column)
                pairs = groups.count(column)
                if pairs > SETTINGS.pair_budget and length > 1:
                    half = length // 2
                    parts.append(tuple(col.slice(half, length) for col in part))
                    parts.append(tuple(col.slice(0, half) for col in part))
                    continue
                if not pairs:
                    continue
                gathered = groups.gather(
                    column, [col for i, col in enumerate(part) if i != key], grouped
                )
                for a, b in agree:
                    agreeing = equal_rows(gathered[a], gathered[b])
                    gathered = [col.take(agreeing) for col in gathered]
                rows = len(gathered[0])
                if not rows:
                    continue
                piece = tuple(memoryview(gathered[i]).cast("Q") for i in order)
                pieces += 1
                output_rows += rows
                if traced:
                    elapsed_ns += time.perf_counter_ns() - resumed
                    resumed = 0
                yield piece
                # Dropped before the next gather: one piece is held at a time.
                del gathered, piece
                if traced:
                    resumed = time.perf_counter_ns()
            # Dropped before the next pull, so the feed's previous chunk is
            # not held while the next one is read.
            del part, column
    finally:
        if resumed:
            elapsed_ns += time.perf_counter_ns() - resumed
        close = getattr(fed, "close", None)
        if close is not None:
            close()
        trace.event(
            "bgp_stream_complete", pieces=pieces, output_rows=output_rows, elapsed_ns=elapsed_ns
        )


def _streamed_step(
    store, rel: Relation, pat: Pattern, memo: dict
) -> tuple[tuple, Iterator[tuple[memoryview, ...]]]:
    """The join of a relation (a columnar or row body) with ``pat`` on the
    variables they share, as pieces gathered while they are pulled: tier 1,
    the last step of a BGP over ``SETTINGS.pair_budget`` or with a pattern too
    large to read whole (:func:`_read_in_chunks`).

    A pattern whose match is read — by this step, or into ``memo`` by
    another — is a held side, as the relation is (:func:`_streamed_join`). A
    pattern left unread is fed through the relation's groups in chunks
    (:func:`matching.variable_chunks`), opened here, so a store that cannot
    serve them raises ``NotImplementedError`` while the query is planned.
    Returns the step's schema — the relation's, then the pattern's new
    variables, as :func:`relation._join_columns` has it — and the pieces
    (:func:`_gather_pieces`)."""
    if pat.cols is None and matching._pattern_key(pat) in memo:
        matching._match_resolved_pattern(store, pat, memo)
    if pat.cols is not None:
        return _streamed_join(rel, matching._rel_from_pattern(pat))
    fed_schema = tuple(pat.varpos)
    keys = [v for v in fed_schema if v in rel.schema]
    schema = rel.schema + tuple(v for v in fed_schema if v not in rel.schema)
    fed = matching.variable_chunks(store, pat)
    return schema, _fed_through(_held_columns(rel), fed_schema, fed, keys, schema)


def _streamed_join(
    left: Relation, right: Relation
) -> tuple[tuple, Iterator[tuple[memoryview, ...]]]:
    """The join of two held relations (columnar or row bodies) on the
    variables they share, as its schema and the pieces gathered while they
    are pulled: the one with fewer rows is grouped (``U64Column.groups``) on
    the variable that makes the fewest pairs
    (:func:`relation._join_variables`), and the other is fed through the
    groups in slices (:func:`relation._slices`)."""
    a, b = _held_columns(left), _held_columns(right)
    keys = relation._join_variables(a, b)
    schema = left.schema + tuple(v for v in right.schema if v not in left.schema)
    grouped, fed = (b, a) if right.nrows < left.nrows else (a, b)
    slices = relation._slices(list(fed.values()), max(left.nrows, right.nrows))
    return schema, _fed_through(grouped, tuple(fed), slices, keys, schema)


def _held_columns(rel: Relation) -> dict:
    """A columnar or row body as a native column a variable."""
    return {var: rel.native_column(i) for i, var in enumerate(rel.schema)}


def _fed_through(
    grouped: dict, fed_schema: tuple, fed: Iterator, keys: list, schema: tuple
) -> Iterator[tuple[memoryview, ...]]:
    """The pieces (:func:`_gather_pieces`) of a join, in ``schema``: the
    columns ``fed`` yields, a variable of ``fed_schema`` each, paired with
    the ``grouped`` side on the first of the shared variables ``keys``, and
    kept where the others agree."""
    key, *others = keys
    gathered = [*(v for v in fed_schema if v != key), *grouped]
    grouped_from = len(fed_schema) - 1
    return _gather_pieces(
        grouped[key].groups(),
        fed,
        fed_schema.index(key),
        list(grouped.values()),
        [gathered.index(v) for v in schema],
        [(gathered.index(v), gathered.index(v, grouped_from)) for v in others],
    )


def _read_in_chunks(pat: Pattern, running: int) -> bool:
    """Whether a last hash step streams ``pat`` from chunks instead of
    matching it whole: its count is more than ``SETTINGS.pair_budget`` rows and
    more than the relation's ``running`` rows, and its chunks are enough to
    join it (:func:`_chunkable`)."""
    estimate = pat.estimate
    assert estimate is not None, "a step counts its pattern before it decides to stream it"
    return estimate > max(SETTINGS.pair_budget, running) and _chunkable(pat)


def _chunkable(pat: Pattern) -> bool:
    """Whether a step can join ``pat`` from chunks of its match: nothing needs
    its whole columns — no deferred restriction (:func:`_restrict_pattern`)."""
    return not pat.deferred
