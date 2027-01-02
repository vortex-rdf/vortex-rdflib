"""ORDER BY over the code rows of a relation (:func:`order_rows`): the
distinct values of each key are ranked once, in the order of terms
(:mod:`vortex_rdflib.filters.ordering`), and the rows sorted by their ranks.
"""

import heapq
from operator import itemgetter

from .. import trace
from ..filters import ordering
from . import computed, relation
from .relation import Relation


def order_rows(
    store, rel: Relation, order, stop, over: computed.OverRows | None = None, columns=()
) -> list:
    """The relation's rows in ORDER BY order, the first ``stop`` of them
    where a LIMIT reads no more (``None`` for every one).

    Each condition of ``order`` is ``(key, descending)``. The distinct codes
    of a variable are ranked once (:func:`rank_codes`), and so is each value
    of a computed key (:class:`computed.Computed`), by the codes it reads; a
    variable a computed column of ``columns`` binds is ranked as its column's
    number, so the sort reads no literal made of it. An expression with no
    value is unbound, and sorts first. A row's key is the tuple of its ranks,
    negated for DESC, so one stable sort orders the rows by every condition.
    A variable the block does not bind ties every row."""
    started = trace.stopwatch()
    rows = relation._rows_of(rel)
    by_var = {column.var: column for column in columns}
    keys = []
    for key, descending in order:
        kept = None
        if not isinstance(key, computed.Computed) and key in by_var:
            key, kept = by_var[key].number, by_var[key].kept
        if isinstance(key, computed.Computed):
            assert over is not None, "a head with a computed key evaluates it (_Head.computes)"
            row_key, results = over.results(key, rel.schema, rows, kept)
            ranks = ordering.ranks(results)
        elif key in rel.schema:
            row_key = itemgetter(rel.schema.index(key))
            ranks = rank_codes(store, set(map(row_key, rows)))
        else:
            continue
        keys.append((row_key, ranks, -1 if descending else 1))
    if not keys:
        return rows

    def sort_key(row):
        return tuple(sign * ranks[get(row)] for get, ranks, sign in keys)

    if stop is not None and stop < len(rows):
        output = heapq.nsmallest(stop, rows, key=sort_key)
        algorithm = "bounded_heap_nsmallest"
    else:
        output = sorted(rows, key=sort_key)
        algorithm = "full_stable_sort"
    trace.event(
        "order_complete",
        algorithm=algorithm,
        input_rows=len(rows),
        output_rows=len(output),
        limit=stop,
        elapsed_ns=started(),
    )
    return output


def rank_codes(store, codes: set) -> dict:
    """The rank of each of ``codes`` by its term (:func:`.ordering.ranks`),
    ``None`` unbound. The dictionary's are decoded in one batch, in the order
    of their codes, which the terms of one kind and datatype nearly follow,
    so that sorting them costs little."""
    elapsed = trace.stopwatch()
    stored = sorted([code for code in codes if code is not None and code >= 0])
    spellings = store._opened().codes.spellings(stored)
    foreign = store._terms().foreign.views
    others = {code: foreign.get(code) for code in codes if code is None or code < 0}
    ranks = ordering.ranks(others, zip(stored, spellings, strict=True))
    trace.event(
        "rank_codes_complete",
        unique_codes=len(codes),
        decoded_codes=len(stored),
        elapsed_ns=elapsed(),
    )
    return ranks
