"""A ``Filter`` node (:func:`_eval_filter`): the block solver's, a query's
``HAVING`` over an aggregate the hook answers, decided over the codes of the
groups' results (:func:`_having`), or, where neither takes the node, the
pushdown's FILTER over rdflib's solutions of the node's pattern — a block
the solver hands back, a sub-SELECT's rows, a join it declines
(:func:`filtered`).

Each conjunct but a (NOT) EXISTS is tested row by row
(:func:`filters.bindings_filter`), on the bindings rdflib's ``evalFilter``
gives the expression (:func:`filters.solution_bindings`). rdflib decides an
EXISTS once per row, the row's bindings substituted into the body. Here the
rows are read in batches, from ``SETTINGS.chunk_start`` rows growing four
times up to ``SETTINGS.chunk_max`` — a consumer that stops early
(``LIMIT``) reads no further than the batch its last row is in — or, from a
sub-SELECT whose own ``LIMIT`` is below ``SETTINGS.chunk_max``, in one. A
batch is decided at once (vortex-rdflib#50): its rows grouped by the
variables they bind beyond the context's, each group's values looked up as
rdflib's patterns would match them (:func:`blocks._constant_codes`), and its
distinct tuples semi- or anti-joined with the body as an EXISTS in a block
is (:func:`blocks._apply_exists`). The body is solved under the context's
bindings, as rdflib's is under the row's, which hold those the EXISTS names.
Where one batch holds every row, a body of several patterns is solved for
those rows alone; where more may follow, a body solved apart from the rows
is solved once for every batch.

A row whose bindings the body would see otherwise keeps rdflib's per-row
evaluation: one left with no binding (rdflib's EXISTS then reads the whole
context), one carrying an unbound value as ``None``, one made in another
graph, and one whose binding of a context variable the EXISTS names is not
the context's — a binding the FILTER forgets — the ``initBindings`` aside,
which rdflib binds in every body. So do a group whose values the dictionary
lookup refuses, and its rows on a conjunct the analysis
(:func:`filters.analyze_filter`) or the semi-join hands back.
"""

from collections.abc import Callable, Iterator
from itertools import islice

from rdflib.plugins.sparql.evaluate import evalPart

from .. import filters, trace
from ..cancel import check_cancelled
from ..nodes import field
from ..settings import SETTINGS
from . import aggregate, algebra, blocks, relation, renames, subselect
from .relation import Relation


def _eval_filter(ctx, store, part):
    """A ``Filter`` node: the pushdown's block, a query's ``HAVING`` decided
    over codes (:func:`_having`), or — when the block goes back to rdflib (a
    join step over the pair budget, a shape the pushdown does not take) —
    rdflib's solutions of the node's pattern, kept by the pushdown's own
    FILTER (:func:`filtered`), so the answer does not depend on which route
    solved the pattern."""
    try:
        return blocks._eval_block_node(ctx, store, part)
    except NotImplementedError:
        pass
    kept = _having(ctx, store, part)
    return filtered(ctx, store, part) if kept is None else kept


def _having(ctx, store, part) -> Iterator | None:
    """A query's ``HAVING`` — the ``Filter`` ``part`` over the renames of
    its ``GROUP BY`` keys (:func:`renames._chain`) and an ``AggregateJoin``
    the hook answers (``aggregate._answer``) — decided over the codes of the
    results it reads, as a sub-SELECT's is (``subselect._having_picks``),
    and the solutions of the groups it keeps alone, renamed
    (:func:`renames._renamed`), whose SUMs' and AVGs' literals alone are
    made (vortex-rdflib#117). The query trace records a
    ``having_over_codes`` event.

    ``None`` where :func:`filtered` keeps rdflib's solutions instead: an
    aggregate, renames or ``HAVING`` the switches or the routes leave to
    rdflib (``subselect._having_plan``), as one holding an ``EXISTS`` or an
    impure expression; another node below the renames; a rename that reads
    or binds a variable the query's ``initBindings`` bind, or binds a
    variable twice; a context binding more than the ``initBindings``, which
    rdflib's ``HAVING`` does not read; and a result whose code would not be
    the term rdflib carries (:meth:`.answers.Answer.codes`)."""
    steps, below = renames._chain(ctx, field(part, "p"))
    if getattr(below, "name", None) != "AggregateJoin":
        return None
    enabled = SETTINGS.enabled_ops
    if "AggregateJoin" not in enabled or (steps and "Extend" not in enabled):
        return None
    init = ctx.initBindings or {}
    if any(var not in init for var, _ in ctx.bindings.items()):
        return None
    results = {field(agg, "res") for agg in field(below, "A")}
    # The result whose binding each variable bound below the HAVING takes.
    origin = {res: res for res in results}
    targets: set = set()
    for step in steps:
        if isinstance(step, renames._Step):
            return None  # rdflib computes no number below a HAVING
        target, source = step
        if target in init or source in init or target in results or target in targets:
            return None
        targets.add(target)
        if source in origin:
            origin[target] = origin[source]
    plan = subselect._having_plan(ctx, part, results | targets)
    if plan is None:
        return None
    read = {var for conjunct in plan.row_conjuncts for var in conjunct.vars}
    wanted = {origin[var] for var in read if var in origin}
    try:
        answer = aggregate._answer(ctx, store, below)
        started = trace.stopwatch()
        codes = answer.codes(ctx, store, wanted)
    except NotImplementedError:
        return None
    columns = {var: codes[origin[var]] for var in read if var in origin}
    picks = subselect._having_picks(store, plan, answer.size, columns)
    trace.event(
        "having_over_codes",
        groups=answer.size,
        kept=answer.size if picks is None else len(picks),
        results_read=len(wanted),
        elapsed_ns=started(),
    )
    solutions = (answer if picks is None else answer.picked(picks)).solutions(ctx, store)
    return renames._renamed(ctx, solutions, steps) if steps else solutions


def filtered(ctx, store, part) -> Iterator:
    """The solutions rdflib gives a ``Filter`` node's pattern that pass the
    node's expression, (NOT) EXISTS conjuncts decided in batches (see the
    module docstring). An expression the pushdown hands back whole raises
    ``NotImplementedError`` before any solution is read."""
    exists: list = []
    test = filters.bindings_filter(store, part, ctx, exists)
    bindings = filters.solution_bindings(part, ctx)
    inner = field(part, "p")
    trace.event("filter_over_rdflib_rows", algebra_node=inner.name)
    # rdflib returns some solutions as a list (a UNION's): read it once.
    rows = iter(evalPart(ctx, inner))
    if not exists:
        return (row for row in rows if test(bindings(row)))
    limit = algebra.subselect_limit(inner)
    one_batch = limit is not None and limit < SETTINGS.chunk_max
    size = SETTINGS.chunk_max if one_batch else SETTINGS.chunk_start
    return _Batches(ctx, store, part, exists).filtered(rows, test, bindings, size)


class _Batches:
    """The (NOT) EXISTS conjuncts of one FILTER over rdflib's solutions,
    decided a batch of rows at a time (:meth:`filtered`), with what the
    batches share: each conjunct's analysis per group of rows
    (:meth:`_plan`) and the keys of a body solved apart from the rows
    (``held``)."""

    def __init__(self, ctx, store, part, conjuncts: list) -> None:
        self.ctx, self.store, self.conjuncts = ctx, store, conjuncts
        isolated = not field(part, "no_isolated_scope")
        self.kept = (algebra._kept(part) or frozenset()) if isolated else None
        self.context = dict(ctx.bindings.items())
        init = ctx.initBindings or {}
        # The context bindings an EXISTS names that a row must carry for the
        # body to see them as the batch does; rdflib binds the initBindings
        # in every body.
        self.pinned = {
            var: self.context[var]
            for expr in conjuncts
            for var in filters.exprs.expr_vars(expr)
            if var in self.context and var not in init
        }
        self.graph = getattr(ctx, "graph", None)
        try:
            self.scope = algebra._active_scope(ctx, store)
        except NotImplementedError:
            self.scope = None  # no graph the file holds: every row per row
        self.plans: dict = {}
        self.held: list[dict] = [{} for _ in conjuncts]
        self.more = False  # whether rows may follow those read so far
        self.rows = self.per_row = self.batches = self.kept_rows = 0

    def filtered(self, rows: Iterator, test: Callable, bindings: Callable, size: int) -> Iterator:
        """The ``rows`` that pass ``test`` on their ``bindings`` and every
        EXISTS conjunct, in order, read and decided in batches, the first of
        up to ``size`` rows."""
        started = trace.stopwatch()
        try:
            while chunk := list(islice(rows, size)):
                self.more = self.more or len(chunk) == size
                candidates = [(row, bound) for row in chunk if test(bound := bindings(row))]
                decided = self._decide(candidates)
                for (row, _), passes in zip(candidates, decided, strict=True):
                    if passes:
                        self.kept_rows += 1
                        yield row
                size = min(size * 4, SETTINGS.chunk_max)
                check_cancelled()
        finally:
            close = getattr(rows, "close", None)
            if close is not None:
                close()
            trace.event(
                "exists_over_rdflib_rows",
                conjuncts=len(self.conjuncts),
                rows=self.rows,
                batched_rows=self.rows - self.per_row,
                per_row_rows=self.per_row,
                batches=self.batches,
                kept_rows=self.kept_rows,
                elapsed_ns=started(),
            )

    def _decide(self, candidates: list) -> list[bool]:
        """Whether each ``(row, bindings)`` passes every EXISTS conjunct."""
        context, pinned, ctx, graph = self.context, self.pinned, self.ctx, self.graph
        self.rows += len(candidates)
        passes = [True] * len(candidates)
        groups: dict[tuple, tuple[tuple, list]] = {}
        alone: list = []
        for i, (_, bound) in enumerate(candidates):
            values = _bindings(bound)
            made = getattr(bound, "ctx", None)
            if (
                not values
                or self.scope is None
                or (made is not ctx and getattr(made, "graph", None) is not graph)
                or any(term is None for term in values.values())
                or any(values.get(var) != term for var, term in pinned.items())
            ):
                alone.append(i)
                continue
            shape = tuple(values)
            group = groups.get(shape)
            if group is None:
                group = groups[shape] = (tuple(v for v in shape if v not in context), [])
            group[1].append((i, values))
        for schema, members in groups.values():
            self._decide_group(candidates, schema, members, passes, alone)
        for i in alone:
            self.per_row += 1
            bound = candidates[i][1]
            passes[i] = all(filters.rdflib_ebv(expr, bound) for expr in self.conjuncts)
        return passes

    def _decide_group(self, candidates, schema, members, passes, alone) -> None:
        """Decide the rows of one group, which bind ``schema`` beyond the
        context, in a batch: rows a conjunct cannot take in it are decided on
        it per row, and a group whose values cannot be looked up goes to
        ``alone``, decided per row whole."""
        tuples = [tuple([values[var] for var in schema]) for _, values in members]
        terms = list(dict.fromkeys(term for row in tuples for term in row))
        try:
            codes = dict(zip(terms, blocks._constant_codes(self.store, terms), strict=True))
        except NotImplementedError:
            alone.extend(i for i, _ in members)
            return
        code_rows = [tuple([codes[term] for term in row]) for row in tuples]
        rel = Relation.from_rows(schema, list(dict.fromkeys(code_rows)))
        undecided = []
        for k in range(len(self.conjuncts)):
            exists = self._plan(k, schema)
            try:
                if exists is None:
                    raise NotImplementedError
                held = self.held[k] if self.more else None
                rel = blocks._apply_exists(self.ctx, self.store, rel, exists, self.scope, held)
            except NotImplementedError:
                undecided.append(self.conjuncts[k])
        self.batches += 1
        alive = set(relation._rows_of(rel))
        for (i, _), code_row in zip(members, code_rows, strict=True):
            if code_row not in alive:
                passes[i] = False
            elif undecided:
                self.per_row += 1
                bound = candidates[i][1]
                passes[i] = all(filters.rdflib_ebv(expr, bound) for expr in undecided)

    def _plan(self, k: int, schema: tuple):
        """Conjunct ``k`` analysed over rows binding ``schema``
        (:func:`filters.analyze_filter`), as an ``ExistsConjunct``; ``None``
        where the analysis hands it back."""
        key = (k, schema)
        if key not in self.plans:
            try:
                plan = filters.analyze_filter(self.conjuncts[k], self.kept, schema, self.ctx)
            except NotImplementedError:
                self.plans[key] = None
            else:
                (self.plans[key],) = plan.exists
        return self.plans[key]


def _bindings(row) -> dict:
    """A solution's bindings, as the dict rdflib's ``FrozenDict`` keeps."""
    found = getattr(row, "_d", None)
    return dict(row) if found is None else found
