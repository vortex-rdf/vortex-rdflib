"""Aggregates over a block (:func:`_eval_aggregate`): ``COUNT``, ``SUM``,
``AVG``, ``MIN``, ``MAX`` and ``SAMPLE``, answered per group of a
``GROUP BY``. The block is solved and its rows grouped and counted on codes
(:mod:`.grouping`), and the other aggregates folded over each group's codes
(:mod:`.folding`). Over a cross product whose folded values come from one
side, each row of the other side folds the rows it keeps into its groups,
and the pairs are never made (:mod:`.product_folds`).
"""

from collections import defaultdict
from collections.abc import Iterator

from rdflib.plugins.sparql.aggregates import Aggregator
from rdflib.plugins.sparql.evaluate import evalPart
from rdflib.plugins.sparql.evalutils import _eval
from rdflib.plugins.sparql.sparql import FrozenBindings
from rdflib.term import Variable

from .. import nodes, trace
from . import algebra, blocks, folding, grouping, head, matching, product_folds
from .answers import Answer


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
    return answer.solutions(ctx, store)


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


def _answer(ctx, store, part) -> Answer:
    """The answer of an ``AggregateJoin`` over a ``Group`` of a block
    (:class:`.answers.Answer`).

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
        # A pattern binds its variables in every row.
        if grouping._count_cases(ctx, pat.varpos, frozenset(), counts).of_rows:
            n = matching._exact_count(store, pat)
            return Answer(1, {res: [n] for res, _, _ in counts})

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
    for res, first in copies:
        answer.folded[res] = answer.folded[first]
    return answer
