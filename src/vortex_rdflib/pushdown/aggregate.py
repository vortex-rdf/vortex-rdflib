"""Aggregates over a block (:func:`_eval_aggregate`): ``COUNT``, ``SUM``,
``AVG``, ``MIN``, ``MAX`` and ``SAMPLE``, answered per group of a
``GROUP BY``. The block is solved and its rows grouped and counted on codes
(:mod:`.grouping`), and the other aggregates folded over each group's codes
(:mod:`.folding`). Over a cross product whose folded values come from one
side, each row of the other side folds the rows it keeps into its groups,
and the pairs are never made (:mod:`.product_folds`).
"""

from collections import defaultdict
from collections.abc import Iterator, Sequence
from dataclasses import replace

from rdflib.plugins.sparql.aggregates import Aggregator
from rdflib.plugins.sparql.evaluate import evalPart
from rdflib.plugins.sparql.evalutils import _eval
from rdflib.plugins.sparql.sparql import FrozenBindings
from rdflib.term import Literal, Variable

from .. import nodes, trace
from . import algebra, blocks, folding, grouping, head, matching, product_folds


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
    literals alone are made (:func:`grouping._solutions`), as for the groups a
    ``HAVING`` keeps (vortex-rdflib#117)."""
    if isinstance(answer, grouping._Groups):
        if picks is not None:
            merged, folded = answer.merged, answer.folded
            answer = replace(
                answer, merged=[merged[i] for i in picks], folded=[folded[i] for i in picks]
            )
        return grouping._solutions(ctx, store, answer)
    rows = answer if picks is None else [answer[i] for i in picks]
    return iter([FrozenBindings(ctx, row) for row in rows])


def _answer(ctx, store, part) -> "grouping._Groups | list[dict]":
    """The answer of an ``AggregateJoin`` over a ``Group`` of a block: its
    groups (:class:`grouping._Groups`), or the rows of terms of an answer that reads
    no group — the count of one pattern's match, or the group of no rows —
    each ``res`` to its term.

    Counts are taken over the code columns; only the group keys are decoded.
    Groups whose decoded keys are equal terms are merged, as rdflib groups by
    decoded term. ``Aggregate_Sample`` of a GROUP BY variable is the key
    itself (that is how rdflib carries the group variable into the row). The
    other SUM, AVG, MIN, MAX and SAMPLE aggregates are folded over each
    group's codes (:class:`folding._Fold`), where their argument allows; every other
    aggregate is rdflib's. Where no COUNT is DISTINCT and nothing is folded,
    the block is solved knowing that only its group keys and the variables
    its COUNTs name are read (``_Frame.counted``): a last join that binds
    none of them may weigh its rows rather than make them. A cross product
    is folded per row of one side (:func:`product_folds._product_fold`). A folded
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
        elif agg.name in folding._FOLDED:
            fold = folding._fold(ctx, agg)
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
        cases = grouping._count_cases(ctx, {v: i for i, v in enumerate(pat.varpos)}, counts)
        if cases.of_rows:
            n = Literal(matching._exact_count(store, pat))
            return [{res: n for res, _, _ in counts}]

    answer = product_folds._product_fold(
        ctx, store, block, scope, group_vars or [], counts, samples, folds, keys is None
    )
    if answer is None:
        counted = None
        if not folds and not any(distinct for _, _, distinct in counts):
            counted = frozenset(group_vars or ()) | {t for _, t, _ in counts if t != "*"}
        rel = blocks._solve_block(ctx, store, block, blocks._Frame(scope, counted=counted))
        answer = grouping._aggregate_rows(
            ctx, store, rel, group_vars or [], counts, samples, folds, keys is None
        )
    return _copied(answer, copies)


def _copied(answer, copies: list):
    """``answer`` (:func:`_answer`) with each aggregate of ``copies`` —
    ``(res, the res of an equal aggregate)`` — bound where its equal one is,
    to its term."""
    if copies:
        for row in answer.folded if isinstance(answer, grouping._Groups) else answer:
            for res, first in copies:
                if first in row:
                    row[res] = row[first]
    return answer


def _answer_codes(ctx, store, part) -> tuple[int, dict]:
    """The answer of an ``AggregateJoin`` (:func:`_answer`) as codes: how
    many solutions it has and, per variable an aggregate of it binds, the
    code it binds in each, in order, ``None`` unbound — the code its term
    has once encoded again (:meth:`grouping._Groups.codes`). ``NotImplementedError``
    where rdflib answers the aggregate, or would carry a term other than
    the one its code decodes to."""
    answer = _answer(ctx, store, part)
    results = [nodes.field(agg, "res") for agg in nodes.field(part, "A")]
    return _result_codes(ctx, store, answer, results)


def _result_codes(ctx, store, answer, results) -> tuple[int, dict]:
    """How many solutions an aggregate's ``answer`` (:func:`_answer`) has
    and, per variable of ``results``, the code it binds in each, in order,
    ``None`` unbound (:meth:`grouping._Groups.codes`). ``NotImplementedError`` where
    a term's code would not be the one rdflib carries (:class:`grouping._TermCodes`)."""
    if isinstance(answer, grouping._Groups):
        return len(answer.merged), answer.codes(ctx, store, results)
    coded = grouping._TermCodes(store)
    return len(answer), {res: coded.terms([row.get(res) for row in answer]) for res in results}
