"""A sub-SELECT — a ``ToMultiSet`` over a query rather than a VALUES table —
solved once per query on its own, and joined on the variables it projects
(:func:`_eval_multiset`).

SPARQL evaluates a sub-SELECT bottom-up, as a multiset the group around it
joins (§18.2.1): a variable it does not project is private to it, and no
outer binding reaches one. rdflib solves the right side of a lazy join, of
an ``OPTIONAL`` and an ``EXISTS`` body once per row, with that row's bindings
in the context, so a sub-SELECT there sees all of them, its private
variables' included: in ``?o :price ?p { SELECT (AVG(?p) AS ?avg) WHERE { ?x
:price ?p } }``, each row's average covers the row's own price alone
(vortex-rdflib#45). A ``LIMIT`` or an aggregate in it is applied per row
too. The hook solves the sub-SELECT once per query and active graph, in a
context that keeps only the query's ``initBindings`` (:func:`_alone`), and
answers each evaluation with the solutions compatible with the context's
bindings of the variables it projects: the rows a join with the context's
row keeps. The first evaluation reads the solutions as rdflib makes them, so
a sub-SELECT evaluated once is streamed, and they are kept only once read to
their end (:meth:`_Solved.streamed`); a later evaluation reads them kept
(:meth:`_Solved.compatible`), or solves the sub-SELECT whole when the first
was left before its end. A sub-SELECT alike to the letter to one solved in
the same graph takes that one's kept solutions, unless it may make new
values (:meth:`_Solved.share`, vortex-rdflib#104).

A sub-SELECT whose query is an aggregate's solutions renamed is solved at
once into the codes its aggregate answers with, and kept as codes
(:func:`_coded`): an evaluation reads them decoded, once, when it reads its
first solution (vortex-rdflib#83). Its ``HAVING`` is decided over those
codes, as a FILTER over them is (vortex-rdflib#93).

A sub-SELECT beside a group, or alone under an aggregate, is a leaf of the
block (``algebra.SubSelect``): the block solver evaluates its ``ToMultiSet``
node through ``evalPart``, which reaches :func:`_eval_multiset`, and joins
the solutions as a VALUES table, or the codes kept as they are
(``blocks._solve_subselect``).
"""

from collections.abc import Iterator

from rdflib.namespace import XSD
from rdflib.plugins.sparql.evaluate import evalPart
from rdflib.plugins.sparql.parserutils import CompValue
from rdflib.plugins.sparql.sparql import Bindings
from rdflib.term import Identifier, Literal

from .. import filters, query_scope, trace
from ..nodes import field
from ..settings import SETTINGS
from . import aggregate, algebra, blocks, renames, solutions
from .relation import Relation


def _eval_multiset(ctx, store, part):
    """A ``ToMultiSet`` node: a VALUES table as a block, a sub-SELECT as its
    solutions in this query and the context's active graph that are
    compatible with the context's bindings of the variables it projects. A
    shape other than rdflib's translation of a sub-SELECT is rdflib's.

    rdflib makes each named graph active in turn for a ``GRAPH ?g`` it
    evaluates, so the solutions are told by the graph the store reads for
    it (``VortexRdflibStore._graph_n3``, which leaves a graph name the file
    cannot hold to rdflib), and kept in the query's scope
    (``QueryScope.subselects``) for the rest of the query."""
    inner = field(part, "p")
    if getattr(inner, "name", None) == "values":
        return blocks._eval_block_node(ctx, store, part)
    projected = algebra._projected(inner)
    if projected is None:
        raise NotImplementedError
    scope = query_scope.current()
    assert scope is not None, "the hook answers a node inside a query scope"
    key = (id(part), store._graph_n3(ctx.graph))
    solved = scope.subselects.get(key)
    if not (isinstance(solved, _Solved) and solved.part is part):
        solved = scope.subselects[key] = _Solved(part, inner)
        # rdflib's contexts of one query evaluation share its blank nodes.
        query = (id(ctx.bnodes), key[1])
        if not solved.share(scope.twins, query, ctx.bnodes) and not solved.code(ctx, store):
            return solved.streamed(ctx, projected)
    elif solved.rows is None and solved.coded is None:
        solved.solve(ctx)
    return solved.compatible(ctx, store, projected)


#: The functions that make a new value at each call (§17.4).
_FRESH = frozenset({"Builtin_RAND", "Builtin_BNODE", "Builtin_UUID", "Builtin_STRUUID"})


class _Unshared(Exception):
    """An algebra node whose solutions no other sub-SELECT takes."""


def _shape(node) -> tuple | None:
    """The algebra ``node`` as a value two nodes share only when they are
    alike to the letter (vortex-rdflib#104), or ``None`` where it may make a
    new value at each evaluation — it calls a function of :data:`_FRESH`, or
    a function other than an XML Schema cast, which an application may have
    registered as anything — or holds a value this does not know. rdflib's
    own comparison would not do: a ``CompValue`` compares as a dict, without
    its name (``UCASE(?x)`` equals ``LCASE(?x)``), and a literal compares
    its language tag without its case, which ``LANG`` keeps."""
    try:
        return _shaped(node)
    except _Unshared:
        return None


def _alike(part, other) -> bool:
    """Whether the algebra of two sub-SELECTs is alike to the letter and
    makes no new value at each evaluation (:func:`_shape`)."""
    shape = _shape(part)
    return shape is not None and shape == _shape(other)


def _shaped(node):
    if isinstance(node, CompValue):
        if node.name in _FRESH or (node.name == "Function" and not node.iri.startswith(XSD)):
            raise _Unshared
        return (node.name, tuple((key, _shaped(value)) for key, value in node.items()))
    if isinstance(node, Literal):
        return (Literal, str(node), node.language, node.datatype)
    if isinstance(node, Identifier):
        return (type(node), str(node))
    if isinstance(node, list | tuple):
        return (type(node), tuple(_shaped(value) for value in node))
    if isinstance(node, set | frozenset):
        return (frozenset, frozenset(_shaped(value) for value in node))
    if isinstance(node, dict):
        return (dict, frozenset((_shaped(key), _shaped(value)) for key, value in node.items()))
    if node is None or type(node) in (str, int, bool, float):
        return (type(node), node)
    raise _Unshared


def _alone(ctx):
    """The context a sub-SELECT is solved in: a clone of ``ctx`` that keeps
    its active graph, prologue and blank nodes, and no binding beyond the
    query's ``initBindings``."""
    alone = ctx.clone()
    # An empty Bindings is falsy, so clone() would keep the context's own.
    alone.bindings = Bindings(d=ctx.initBindings or ())
    return alone


def _bindings_of(ctx, projected: tuple) -> list[tuple]:
    """The context's bindings of the ``projected`` variables, as ``(variable,
    term)`` pairs."""
    pairs = []
    for var in projected:
        term = ctx[var]
        if term is not None:
            pairs.append((var, term))
    return pairs


def _bound(row) -> dict:
    """A solution's bindings, without the variables rdflib carries as
    ``None``: a ``GROUP BY`` key the pattern never binds is one."""
    items = row._d.items() if hasattr(row, "_d") else row.items()
    return {var: term for var, term in items if term is not None}


def _coded(ctx, store, inner) -> Relation | None:
    """The solutions of a sub-SELECT's query, ``inner``, as a relation of
    codes over the variables it projects, where they are an aggregate's
    solutions renamed and filtered by its ``HAVING``: rdflib's ``Project``
    over chains of renames (:func:`renames._chain`) and the ``Filter`` of the
    ``HAVING`` between them (:func:`_layers`), over an ``AggregateJoin`` the
    hook answers (``aggregate._answer``). A rename's target binds its
    source's codes; one whose source no aggregate binds, and a projected
    variable nothing binds, is unbound. The ``HAVING`` keeps the solutions
    the FILTER route over codes holds for (:func:`_having`). ``None`` for any
    other query, as for one whose renames bind a variable twice or an
    aggregate's, or read or bind a variable the query's ``initBindings``
    bind, whose ``HAVING`` the route leaves to rdflib (:func:`_having_plan`),
    and for one whose aggregate, renames or ``HAVING`` the switches leave to
    rdflib (``SETTINGS.enabled_ops``): rdflib's evaluation answers those."""
    if getattr(inner, "name", None) != "Project":
        return None
    layers, below = _layers(ctx, field(inner, "p"))
    if getattr(below, "name", None) != "AggregateJoin":
        return None
    enabled = SETTINGS.enabled_ops
    if "AggregateJoin" not in enabled:
        return None
    init = ctx.initBindings or {}
    results = {field(agg, "res") for agg in field(below, "A")}
    targets: set = set()
    plans: list = []
    for layer in layers:
        if isinstance(layer, renames._Step):
            return None  # a computed number
        if not isinstance(layer, tuple):
            # The variables bound below the HAVING are the row's.
            plan = _having_plan(ctx, layer, results | targets)
            if plan is None:
                return None
            plans.append(plan)
            continue
        target, source = layer
        if "Extend" not in enabled:
            return None
        if target in init or source in init or target in results or target in targets:
            return None
        targets.add(target)
    try:
        answer = aggregate._answer(ctx, store, below)
        size, columns = answer.size, answer.codes(ctx, store, results)
    except NotImplementedError:
        return None
    having = iter(plans)
    for layer in layers:
        if isinstance(layer, tuple):
            target, source = layer
            if source in columns:
                columns[target] = columns[source]
        else:
            size, columns = _having(store, next(having), size, columns)
    projected = algebra._projected(inner)
    assert projected is not None, "a Project projects variables"
    unbound = [None] * size
    picked = [columns.get(var, unbound) for var in projected]
    rows = list(zip(*picked, strict=True)) if picked else [()] * size
    nullable = frozenset(
        var for var, column in zip(projected, picked, strict=True) if None in column
    )
    return Relation(projected, None, rows, size, nullable)


def _layers(ctx, part: CompValue) -> tuple[list, CompValue]:
    """The renames and ``HAVING`` between a sub-SELECT's ``Project`` and its
    aggregate, from ``part`` down, innermost first, the order rdflib applies
    them, and the node below them: the steps of a chain of renames
    (:func:`renames._chain`), and where a ``Filter`` ends it, that node and
    the chain below it. rdflib puts a query's ``HAVING`` between the renames
    of its ``GROUP BY`` keys, which it reads, and those of its projected
    aggregates, which it does not."""
    layers: list = []
    while True:
        steps, part = renames._chain(ctx, part)
        layers.extend(reversed(steps))
        if getattr(part, "name", None) != "Filter":
            break
        layers.append(part)
        part = field(part, "p")
    layers.reverse()
    return layers, part


def _having_plan(ctx, node, bound: set) -> filters.FilterPlan | None:
    """The FILTER route's plan for a ``HAVING``, the ``Filter`` ``node`` over
    solutions binding the variables ``bound`` (the aggregate's results and
    the renames below it), or ``None`` where it is rdflib's: under a switch
    that leaves FILTER to rdflib, or holding what the route leaves to it —
    an ``EXISTS``, an impure expression (``filters.analyze_filter``). The
    expression sees the variables of its context the node keeps, as rdflib's
    ``evalFilter`` has them (``algebra._filter_kept``): a ``HAVING`` keeps
    every one, which in the sub-SELECT's own context are the query's
    ``initBindings`` (:func:`_alone`)."""
    if "Filter" not in SETTINGS.enabled_ops:
        return None
    try:
        plan = filters.analyze_filter(field(node, "expr"), algebra._filter_kept(node), bound, ctx)
    except NotImplementedError:
        return None
    return None if plan.exists else plan


def _having(store, plan: filters.FilterPlan, size: int, columns: dict) -> tuple[int, dict]:
    """The solutions a ``HAVING`` keeps, of the ``size`` in ``columns`` (per
    variable bound, its code in each solution, ``None`` unbound), as
    :func:`_having_picks` decides them."""
    picks = _having_picks(store, plan, size, columns)
    if picks is None:
        return size, columns
    return len(picks), {var: [column[i] for i in picks] for var, column in columns.items()}


def _having_picks(store, plan: filters.FilterPlan, size: int, columns: dict) -> list[int] | None:
    """The positions, in order, of the solutions a ``HAVING`` keeps, of the
    ``size`` in ``columns`` (per variable bound, its code in each solution,
    ``None`` unbound; a variable it lacks is unbound), or ``None`` for
    every one: those every conjunct of its ``plan`` holds for, decided as a
    FILTER over rows of codes is (``filters.filter_rows``). An aggregate's
    result the dictionary lacks is a code of the query's own, read as its
    term (``QueryTerms.foreign``)."""
    if not all(filters.evaluate_constant(conjunct) for conjunct in plan.constant):
        return []
    conjuncts = plan.row_conjuncts
    if not conjuncts or not size:
        return None
    unbound = [None] * size
    schema = tuple(dict.fromkeys(var for conjunct in conjuncts for var in conjunct.vars))
    # Each row ends in its solution's position, which the kept rows give back.
    rows = list(zip(*[columns.get(var, unbound) for var in schema], range(size), strict=True))
    positions = [[schema.index(var) for var in conjunct.vars] for conjunct in conjuncts]
    return [row[-1] for row in filters.filter_rows(store, rows, conjuncts, positions, {})]


def _terms_of(store, rel: Relation) -> list[dict]:
    """The rows of a relation of codes as the bindings they make: each
    variable to its decoded term, an unbound one left out."""
    rows, schema = rel.rows, rel.schema
    assert rows is not None, "a sub-SELECT's codes are rows"
    cached = store._prime_decode_cache([c for row in rows for c in row if c is not None and c >= 0])
    foreign = store._terms().foreign
    return [
        {
            var: cached[c] if c >= 0 else foreign[c]
            for var, c in zip(schema, row, strict=True)
            if c is not None
        }
        for row in rows
    ]


class _Solutions:
    """A sub-SELECT's solutions for one evaluation — an iterator — and
    ``codes``: where they are kept as codes and the evaluation's context
    binds none of the variables the sub-SELECT projects, the relation of
    those codes, which a block joins as they are
    (``blocks._solve_subselect``); ``None`` otherwise."""

    __slots__ = ("_found", "codes")

    def __init__(self, found: Iterator, codes: Relation | None) -> None:
        self._found = found
        self.codes = codes

    def __iter__(self):
        return self

    def __next__(self):
        return next(self._found)

    def close(self) -> None:
        close = getattr(self._found, "close", None)
        if close is not None:
            close()


class _Solved:
    """A sub-SELECT's solutions in one query and active graph, each the
    bindings it makes, in rdflib's order — ``None`` until an evaluation
    reads them to their end, or until one reads those kept as codes
    (``coded``, :func:`_coded`); and, per set of projected variables a
    context binds, an index of the solutions on their terms
    (:meth:`_index`)."""

    __slots__ = ("part", "inner", "rows", "coded", "_indexes")

    def __init__(self, part, inner) -> None:
        self.part = part
        self.inner = inner
        self.rows: list | None = None
        self.coded: Relation | None = None
        self._indexes: dict[tuple, tuple] = {}

    def share(self, twins: dict, query: tuple, bnodes) -> bool:
        """Take the solutions kept of a sub-SELECT alike to this one that
        was solved in the same ``query`` — one evaluation of a query, in one
        active graph — of the scope's ``twins`` (``QueryScope.twins``), and
        whether it did (vortex-rdflib#104). Each is solved on its own
        (:func:`_alone`), so both have the same solutions. A query that an
        application's function runs while another is evaluated is an
        evaluation of its own, over its own store and ``initBindings``, with
        a scope of its own (vortex-rdflib#108). The list keeps the
        evaluation's blank-node map (``bnodes``), whose id the key holds, so
        no other map gets the id while the list lives. rdflib's own
        comparison of their algebra, quick to tell most apart, picks those
        :func:`_shape` compares to the letter."""
        entry = twins.get(query)
        if entry is None or entry[0] is not bnodes:
            entry = twins[query] = (bnodes, [])
        solved = entry[1]
        for twin in solved:
            if (
                (twin.coded is not None or twin.rows is not None)
                and twin.part == self.part
                and _alike(twin.part, self.part)
            ):
                self.coded, self.rows = twin.coded, twin.rows
                rows = len(twin.rows) if twin.coded is None else twin.coded.nrows
                trace.event("subselect_shared", rows=rows)
                return True
        solved.append(self)
        return False

    def code(self, ctx, store) -> bool:
        """Solve the sub-SELECT into codes, in a context of its own, where
        its query is an aggregate's solutions renamed (:func:`_coded`), and
        keep them; whether it did."""
        started = trace.stopwatch()
        coded = _coded(_alone(ctx), store, self.inner)
        if coded is None:
            return False
        self.coded = coded
        trace.event("subselect_solved", rows=coded.nrows, elapsed_ns=started())
        return True

    def streamed(self, ctx, projected: tuple) -> Iterator:
        """The first evaluation: the solutions read as rdflib makes them in
        a context of their own (:func:`_alone`), those compatible with the
        context's bindings of the ``projected`` variables yielded, as
        :meth:`compatible` yields them, and all of them kept once read to
        their end. An evaluation left before its end (an outer ``LIMIT``, an
        ``EXISTS`` that found its row) keeps none, so a later one solves the
        sub-SELECT whole (:meth:`solve`)."""
        return self._streamed(
            ctx, _bindings_of(ctx, projected), solutions._pushed_graph(ctx), trace.stopwatch()
        )

    def _streamed(self, ctx, bound: list, own_context: bool, started) -> Iterator:
        rows = []
        for row in evalPart(_alone(ctx), self.inner):
            bindings = _bound(row)
            rows.append(bindings)
            if all(bindings.get(var, term) == term for var, term in bound):
                yield solutions._solution(ctx.push() if own_context else ctx, bindings)
        if self.rows is None:
            self._keep(rows, started)

    def solve(self, ctx) -> None:
        """Solve the sub-SELECT whole, in a context of its own, and keep its
        solutions."""
        started = trace.stopwatch()
        self._keep([_bound(row) for row in evalPart(_alone(ctx), self.inner)], started)

    def _keep(self, rows: list, started) -> None:
        self.rows = rows
        trace.event("subselect_solved", rows=len(rows), elapsed_ns=started())

    def compatible(self, ctx, store, projected: tuple) -> _Solutions:
        """The solutions kept that are compatible with the context's
        bindings of the ``projected`` variables (§18.5: none binds one to
        another term), in order, as solutions of the context's — each with a
        context of its own under a graph rdflib pushed
        (``solutions._pushed_graph``) — read once the first is: those kept
        as codes are decoded then (:func:`_terms_of`). A context that binds
        none of the variables is offered the codes too (``_Solutions.codes``)."""
        bound = _bindings_of(ctx, projected)
        return _Solutions(self._compatible(ctx, store, bound), None if bound else self.coded)

    def _compatible(self, ctx, store, bound: list) -> Iterator:
        rows = self.rows
        if rows is None:
            assert self.coded is not None, "the solutions are kept"
            rows = self.rows = _terms_of(store, self.coded)
        if bound:
            names, terms = zip(*bound, strict=True)
            rows = [rows[i] for i in self._matching(names, terms)]
        own_context = solutions._pushed_graph(ctx)
        for bindings in rows:
            yield solutions._solution(ctx.push() if own_context else ctx, bindings)

    def _matching(self, names: tuple, terms: tuple) -> list:
        """The positions of the solutions that bind each of ``names`` to its
        term in ``terms`` or leave it unbound, in order."""
        index = self._indexes.get(names)
        if index is None:
            index = self._indexes[names] = self._index(names)
        table, partial = index
        hits = table.get(terms, [])
        if not partial:
            return hits
        rows = self.rows
        assert rows is not None, "the solutions are kept"
        found = [
            i
            for i in partial
            if all(rows[i].get(var, term) == term for var, term in zip(names, terms, strict=True))
        ]
        return sorted(hits + found) if found else hits

    def _index(self, names: tuple) -> tuple[dict, list]:
        """The solutions that bind every one of ``names``, by their terms of
        them, and the positions of those that leave one unbound, checked
        one by one."""
        table: dict[tuple, list] = {}
        partial: list = []
        rows = self.rows
        assert rows is not None, "the solutions are kept"
        for i, row in enumerate(rows):
            if all(var in row for var in names):
                key = tuple([row[var] for var in names])
                found = table.get(key)
                if found is None:
                    table[key] = [i]
                else:
                    found.append(i)
            else:
                partial.append(i)
        return table, partial
