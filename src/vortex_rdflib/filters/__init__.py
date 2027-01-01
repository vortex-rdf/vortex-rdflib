"""FILTER expressions evaluated over term codes.

A ``Filter`` node's expression is split into its top-level conjuncts (rdflib
folds every FILTER of a group into one ``ConditionalAndExpression``; a row
passes iff every conjunct is true, so the split is exact). Each conjunct is
classified by the block variables it references: none (evaluated once), one
(a per-variable predicate applied to the pattern scan that binds it, before
any join), or several (applied on the joined rows). Either way a conjunct is
evaluated **per distinct value**, never per row, through two routes:

- **fast**: a whitelist of expression shapes compiled to a predicate over the
  parsed spelling (:class:`~vortex_rdflib.terms.TermView`). Every leaf
  answers as SPARQL 1.1 does (:mod:`.values`; ``docs/pushdown.md``, "SPARQL
  semantics"): ``True``, ``False``, ``ERROR`` (a type error, which a filter
  turns into false) or ``UNKNOWN`` — a comparison of values of an XML Schema
  type SPARQL 1.1 leaves to the implementation, deferred, alone, to
- **generic**: rdflib's own evaluator (``_ebv``) on a ``FrozenBindings`` with
  the value decoded to an rdflib term, at rdflib's per-evaluation cost, but
  paid once per distinct value. It answers as rdflib does, and takes every
  conjunct outside the whitelist.

``&&`` and ``||`` follow SPARQL's truth tables (§17.2): ``false && E`` and
``E && false`` are false, ``true || E`` and ``E || true`` are true, any other
error propagates, and an ``UNKNOWN`` operand leaves the answer ``UNKNOWN``
unless another settles it.

How each single-variable conjunct is decided is settled once, when it is
compiled (:func:`_compile_conjunct`), into typed fields, each ``None`` while
its switch is off: ``kinds``, the term kinds a test of the variable's kind
alone is true for, which decides every code without decoding it; ``keep``,
an IRI equality or kinds whose codes run together, which the pushdown turns
into a keep on the native match (:func:`.native.native_restriction`), so
the rows that fail never cross into Python — a probed pattern carries a
range into each probe and tests a code set on the rows the probe returns;
and ``codes``, a predicate vortex-rdf answers over the distinct codes a
query produced (:func:`.native.evaluate`, called from
:func:`evaluate_column`), never over the whole dictionary, the codes it
leaves undecided going down the two routes above. A variable's predicates
that read the same codes are one native call (:class:`.native.AllOf`).

The modules: :mod:`.exprs` walks expression trees, :mod:`.values` holds
SPARQL's value semantics over term views, :mod:`.compiler` compiles the fast
route, :mod:`.native` recognizes and decides the native shapes; this module
splits a FILTER into conjuncts and evaluates them.
"""

import operator
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from itertools import compress
from typing import Any

from rdflib.plugins.sparql.evalutils import _ebv as rdflib_ebv
from rdflib.plugins.sparql.parserutils import CompValue
from rdflib.plugins.sparql.sparql import FrozenBindings
from rdflib.term import Variable

from .. import nodes
from ..code_columns import code_column
from ..settings import SETTINGS
from ..terms import TermView, parse_spelling, view_of
from . import columns, compiler, exprs, native, values  # noqa: F401 - filters.values is public
from .native import FilterCodes, IriIn, IriNotIn, Kinds
from .values import ERROR, UNKNOWN


@dataclass(slots=True, eq=False)
class Conjunct:
    """A conjunct of a FILTER over the block variables ``vars`` (in order),
    every other variable it reads fixed to the term ``consts`` gives it, and
    how it is decided — each set by :func:`_compile_conjunct` alone, ``None``
    while its switch is off: ``fast``, the fast route
    (``SETTINGS.fast_filters``), and for a single variable its
    ``decision`` over the codes a query produced — the term kinds a test of
    its kind alone holds for (``code_predicates``), an IRI equality or
    inequality (``native_filters`` and ``code_predicates``) or a predicate
    ``filter_codes`` decides (``native_filters``) — and ``keep``, the one of
    those a native match takes too (``native_filters``). For several
    variables, ``derived`` are the operands of one variable the fast route
    compiled apart (:class:`.compiler.Derived`), whose values a predicate
    over codes reads once per code (:func:`_code_env`), and ``compared`` is
    the conjunct as one comparison of two of those operands or variables,
    which a FILTER over rows decides by value (:func:`filter_rows`). Two
    conjuncts are two, however alike: a relation names the ones it applied
    by identity."""

    expr: Any
    vars: tuple
    fast: Callable | None  # env -> True | False | UNKNOWN
    consts: dict = field(default_factory=dict)  # visible ctx-bound vars -> rdflib terms
    ctx: Any = None
    decision: Kinds | IriIn | IriNotIn | FilterCodes | None = None
    keep: Kinds | IriIn | None = None
    derived: tuple = ()
    compared: compiler.Compared | None = None

    def decide(self, views: tuple | None, key: Sequence, decode: Callable | None = None) -> bool:
        """Its answer for one assignment of its variables, ``key`` (their
        values in order, ``None`` unbound — terms, or codes ``decode`` turns
        into terms): its fast route over their term views ``views``
        (``None`` while that route is off), rdflib's evaluator where the
        route is off or leaves it undecided."""
        fast = self.fast
        r = UNKNOWN if views is None or fast is None else fast(views)
        if r is UNKNOWN:
            r = self.generic(
                {
                    var: value if decode is None else decode(value)
                    for var, value in zip(self.vars, key, strict=True)
                    if value is not None
                }
            )
        return r is True

    def generic(self, bound: dict) -> bool:
        """rdflib's own answer for one value assignment (``bound`` maps the
        conjunct's variables to decoded terms; unbound ones are absent)."""
        bindings = dict(self.consts)
        bindings.update(bound)
        return rdflib_ebv(self.expr, FrozenBindings(self.ctx, bindings))


@dataclass(slots=True)
class ExistsConjunct:
    conjunct: Conjunct
    negate: bool
    body: Any  # the translated algebra of the EXISTS group


@dataclass(slots=True)
class FilterPlan:
    constant: list  # conjuncts referencing no block variable
    per_var: dict  # block variable -> conjuncts referencing only it
    tuples: list  # conjuncts referencing several block variables
    exists: list  # ExistsConjunct: (NOT) EXISTS conjuncts, semi/anti-joins
    #: The context variables the expression sees (:func:`analyze_filter`),
    #: ``None`` for every one.
    allowed: frozenset | None = None

    @property
    def conjuncts(self) -> list:
        """Every conjunct but the EXISTS ones, the constant ones first."""
        return self.constant + self.row_conjuncts

    @property
    def row_conjuncts(self) -> list:
        """The conjuncts that read a row's variables: those over several,
        then those over one."""
        return self.tuples + [c for cs in self.per_var.values() for c in cs]


def analyze_filter(expr, kept: frozenset | None, block_vars, ctx) -> FilterPlan:
    """Split a FILTER's expression (or an OPTIONAL's condition) into
    conjuncts and route them.

    Visibility follows rdflib's ``evalFilter``: the expression sees the block's
    own variables and the context's bindings of the variables rdflib keeps —
    ``kept``, the node's ``_vars`` (none for a condition), and the query's
    ``initBindings`` — the rest forgotten; and every binding when ``kept``
    is ``None``, a filter directly inside an EXISTS body. The plan says which
    (``FilterPlan.allowed``)."""
    outer = dict(ctx.bindings.items())
    if kept is None:
        allowed, visible = None, outer
    else:
        allowed = kept | frozenset(ctx.initBindings or ())
        visible = {v: term for v, term in outer.items() if v in allowed}
    plan = analyze_expr(expr, block_vars, ctx, visible)
    plan.allowed = allowed
    return plan


#: A view of each term kind, ``""`` (no term) included, for a predicate
#: that reads its variable's kind alone.
_KIND_VIEWS = tuple(TermView(kind, "") for kind in (*native.KIND_ORDER, ""))


def _compile_conjunct(expr, variables: tuple, consts: dict, ctx) -> Conjunct:
    """``expr`` as a conjunct of ``variables``, every other variable it reads
    fixed to the term ``consts`` gives it, or unbound — the one place that
    decides, by the switches, how it is answered: its fast route compiled
    over those constants (none when the fast routes are off, a constant has
    no term view or the expression is outside the whitelist); for a single
    variable, the kinds it is true for when it reads the variable's kind
    alone (evaluated once per kind), and its native decision — a keep (an
    IRI equality, or kinds that run together), an IRI inequality, decided
    by codes but no keep, or a ``filter_codes`` predicate
    (:func:`.native.native_shape`)."""
    derived: list = []
    fast = (
        compiler.compile_fast(expr, variables, consts, derived) if SETTINGS.fast_filters else None
    )
    decision = keep = None
    if len(variables) == 1:
        if fast is not None and SETTINGS.code_predicates and compiler.is_kind_only(expr):
            decision = Kinds(frozenset(view.kind for view in _KIND_VIEWS if fast((view,)) is True))
            if SETTINGS.native_filters and decision.one_range:
                keep = decision
        elif SETTINGS.fast_filters and SETTINGS.native_filters:
            shape = native.native_shape(expr, variables[0], consts)
            if isinstance(shape, FilterCodes):
                decision = shape
            elif shape is not None and SETTINGS.code_predicates:
                decision = shape
                if isinstance(shape, IriIn):
                    keep = shape
    compared = None if fast is None else compiler.compared(expr, variables, derived)
    return Conjunct(expr, variables, fast, consts, ctx, decision, keep, tuple(derived), compared)


def analyze_expr(expr, block_vars, ctx, visible: dict) -> FilterPlan:
    """Route the conjuncts of a boolean expression over ``block_vars``;
    ``visible`` maps the context-bound variables the expression may see to
    their terms, every other non-block variable is unbound.

    A conjunct holding an EXISTS under another operator, with a MINUS in its
    body, is left to rdflib (``NotImplementedError``): it would be decided
    with only the conjunct's variables bound, where rdflib binds the whole
    row, which that MINUS then always shares."""
    block_set = set(block_vars)
    plan = FilterPlan([], {}, [], [])
    for conjunct_expr in exprs.flatten_and(expr, []):
        expr = conjunct_expr
        if exprs.is_impure(expr):
            raise NotImplementedError
        shape = exprs.exists_shape(expr)
        if shape is None and exprs.has_minus(expr):
            raise NotImplementedError
        referenced = exprs.expr_vars(expr)
        variables = tuple(v for v in referenced if v in block_set)
        consts = {v: visible[v] for v in referenced if v in visible and v not in block_set}
        conjunct = _compile_conjunct(expr, variables, consts, ctx)
        if shape is not None:
            plan.exists.append(ExistsConjunct(conjunct, *shape))
        elif not variables:
            plan.constant.append(conjunct)
        elif len(variables) == 1:
            plan.per_var.setdefault(variables[0], []).append(conjunct)
        else:
            plan.tuples.append(conjunct)
    return plan


def equated_variables(conjunct: Conjunct) -> tuple | None:
    """The two block variables a conjunct ``?a = ?b`` equates, as written —
    ``None`` for any other expression: a function of either side, another
    operator, a variable the context fixes (``consts``) or compared with
    itself."""
    expr = conjunct.expr
    if not (
        isinstance(expr, CompValue)
        and expr.name == "RelationalExpression"
        and nodes.field(expr, "op") == "="
    ):
        return None
    pair = (nodes.field(expr, "expr"), nodes.field(expr, "other"))
    if any(nodes.term_class(side) is not Variable for side in pair):
        return None
    if pair[0] == pair[1] or set(pair) != set(conjunct.vars):
        return None
    return pair


def specialize(conjunct: Conjunct, var, consts: dict) -> Conjunct | None:
    """``conjunct`` as a test of ``var`` alone, its other variables fixed to
    the terms ``consts`` gives them, compiled as any conjunct is
    (:func:`_compile_conjunct`) — or ``None`` when it takes neither a keep
    nor a ``filter_codes`` predicate. Its generic route is
    rdflib's evaluator over the same constants."""
    special = _compile_conjunct(conjunct.expr, (var,), consts, conjunct.ctx)
    if special.keep is not None or isinstance(special.decision, FilterCodes):
        return special
    return None


def evaluate_constant(conjunct: Conjunct) -> bool:
    """A conjunct without block variables, evaluated once."""
    return conjunct.decide(None if conjunct.fast is None else (), ())


def evaluate_column(store, conjuncts: list, codes) -> set:
    """The subset of ``codes`` (distinct codes of one variable) passing every
    conjunct — ``codes`` itself when it is a set and no conjunct runs.
    A conjunct's decision splits the codes still in play (term kinds decide
    each code by its kind, none decoded; an IRI equality or inequality, or a
    ``filter_codes`` predicate, is answered by vortex-rdf), only the codes it
    leaves undecided going on to its Python routes (:func:`_python_routes`);
    the conjuncts without a decision send every code there. Predicates that
    read the same codes are one step (:func:`_steps`)."""
    remaining = codes if isinstance(codes, set) else set(codes)
    views: dict = {}
    for members, decision in _steps(conjuncts):
        if not remaining:
            break
        passed: set = set()
        pending = remaining
        if decision is not None:
            passed, pending = decision.split(store, remaining)
        if pending:
            passed |= _python_routes(store, members, pending, views)
        remaining = passed
    return remaining


def _steps(conjuncts: list) -> list[tuple[list, Any]]:
    """``conjuncts`` as the steps :func:`evaluate_column` takes, in order:
    each a list of conjuncts and the decision that splits the codes for all
    of them. A conjunct is a step with its own decision, but the
    ``filter_codes`` predicates that read the same codes
    (:attr:`.native.FilterCodes.partition`), two or more, are one step at the
    first one's place, decided by one ``filter_codes_all`` call
    (:class:`.native.AllOf`). Moving a predicate up changes which codes it
    is sent, never which codes pass, as a code must pass every conjunct. A
    predicate vortex-rdf refuses (:func:`.native.term_predicate`) stays a
    step of its own."""
    groups: dict = {}
    if sum(isinstance(c.decision, FilterCodes) for c in conjuncts) > 1:
        for conjunct in conjuncts:
            if isinstance(conjunct.decision, FilterCodes):
                predicate = native.term_predicate(conjunct.decision)
                if predicate is not None:
                    group = groups.setdefault(conjunct.decision.partition, [])
                    group.append((conjunct, predicate))
    first: dict = {}  # a group's first conjunct -> the group's step
    later: set = set()  # the group's other conjuncts
    for group in groups.values():
        if len(group) > 1:
            members = [conjunct for conjunct, _ in group]
            decision = native.AllOf(
                tuple(conjunct.decision for conjunct in members),
                tuple(predicate for _, predicate in group),
            )
            first[id(members[0])] = (members, decision)
            later.update(id(conjunct) for conjunct in members[1:])
    return [
        first.get(id(conjunct), ([conjunct], conjunct.decision))
        for conjunct in conjuncts
        if id(conjunct) not in later
    ]


def _python_routes(store, conjuncts: list, codes, views: dict) -> set:
    """The codes of ``codes`` passing every conjunct of ``conjuncts`` by the
    Python routes, each conjunct over the codes the one before passed: its
    fast route over their term views (decoded once, in one batch, and parsed
    into ``views``), rdflib's evaluator for the codes that route leaves
    unknown or where there is none."""
    remaining = codes
    for conjunct in conjuncts:
        if not remaining:
            break
        fast = conjunct.fast
        passed: set = set()
        unknown: list = []
        if fast is None:
            unknown = list(remaining)
        else:
            decode_views(store, remaining, views)
            for code in remaining:
                r = fast((views[code],))
                if r is True:
                    passed.add(code)
                elif r is UNKNOWN:
                    unknown.append(code)
        if unknown:
            var = conjunct.vars[0]
            # One decode_many; the loop reads the terms it returns.
            terms = store._prime_decode_cache(unknown)
            for code in unknown:
                if conjunct.generic({var: terms[code]}):
                    passed.add(code)
        remaining = passed
    return remaining if isinstance(remaining, set) else set(remaining)


def _view_at(store, views: dict) -> Callable[[int], TermView]:
    """The term view of a code, parsed once, through ``views``: a dictionary
    code decoded, a negative one taken from the query's foreign terms, or,
    for a computed number, the view its code keeps, which holds its number
    (``ForeignTerms.views``, vortex-rdflib#111)."""

    def view_at(code):
        view = views.get(code)
        if view is None:
            if code < 0:
                foreign = store._terms().foreign
                view = foreign.views.get(code) or view_of(foreign[code])
                views[code] = view
            else:
                view = views[code] = parse_spelling(store._opened().codes.spelling(code))
        return view

    return view_at


def _code_views(store, views: dict) -> Callable[[tuple], tuple]:
    """The term views of a code tuple, for a fast route: each code parsed
    into a view once (:func:`_view_at`); an unbound ``None`` stays
    unbound."""
    view_at = _view_at(store, views)

    def views_of(key: tuple) -> tuple:
        return tuple(None if code is None else view_at(code) for code in key)

    return views_of


def _code_env(store, conjunct: Conjunct, views: dict) -> Callable[[tuple], tuple]:
    """The fast route's env for a tuple of codes: their term views
    (:func:`_view_at`, parsed into ``views``) and, past them, the value of
    each operand the conjunct compiled apart (``Conjunct.derived``). That
    value is read from the query's table of the operand's values by code
    (``QueryTerms.values``), which each conjunct and aggregate of the query
    that computes the operand fills: it is computed once per code
    (:func:`_value_at`). A variable only those operands read has no view in
    the env (``None``): a code whose values are all in the tables is not
    decoded."""
    derived = conjunct.derived
    if not derived:
        return _code_views(store, views)
    view_at = _view_at(store, views)
    unviewed = {d.index for d in derived if not d.viewed}
    wanted = tuple(index not in unviewed for index in range(len(conjunct.vars)))
    tables = store._terms().values
    columns = tuple(
        (d.index, tables.setdefault(d.key, {}), _value_at(store, d, view_at)) for d in derived
    )

    def env_of(key: tuple) -> tuple:
        env = tuple(
            view_at(code) if want and code is not None else None
            for want, code in zip(wanted, key, strict=True)
        )
        extra = []
        for index, table, value_at in columns:
            code = key[index]
            known = table.get(code)
            if known is None:
                known = table[code] = value_at(code)
            extra.append(known)
        return env + tuple(extra)

    return env_of


def _value_at(store, operand, view_at) -> Callable[[int | None], object]:
    """The value of ``operand``, an operand compiled apart
    (:class:`.compiler.Derived`), at one code (``None`` unbound), for a
    caller that meets the codes one at a time: read from the code's spelling
    where the operand's ``spelled`` reads it (vortex-rdflib#94), otherwise
    computed from the code's view (``view_at``)."""
    value, spelled = operand.value, operand.spelled
    if spelled is None:
        return lambda code: value((None if code is None else view_at(code),))
    spelling_of = store._opened().codes.spelling

    def at(code):
        if code is not None and code >= 0:
            known = spelled(spelling_of(code))
            if known is not None:
                return known
        return value((None if code is None else view_at(code),))

    return at


def operand_values(store, operand, codes, table: dict, views: dict) -> None:
    """Compute into ``table``, the query's values of ``operand`` by code
    (``QueryTerms.values``), its value at each code of ``codes`` (``None``
    unbound) the table lacks, as :func:`_value_at` computes it, the codes
    decoded in one batch: their spellings where the operand's ``spelled``
    reads them, so that no term view is parsed (vortex-rdflib#94), else their
    views, parsed into ``views``."""
    missing = [code for code in codes if code not in table]
    spelled = operand.spelled
    if spelled is not None:
        coded = [code for code in missing if code is not None and code >= 0]
        for code, spelling in zip(coded, store._opened().codes.spellings(coded), strict=True):
            known = spelled(spelling)
            if known is not None:
                table[code] = known
        missing = [code for code in missing if code not in table]
    decode_views(store, [code for code in missing if code is not None and code >= 0], views)
    view_at, value = _view_at(store, views), operand.value
    for code in missing:
        table[code] = value((None if code is None else view_at(code),))


def tuple_predicate(
    store, conjunct: Conjunct, positions: list, shared_views: dict | None = None
) -> Callable[[tuple], bool]:
    """A row predicate for a conjunct over several variables, memoized per
    distinct code tuple; ``positions`` are the variables' row indexes and
    ``shared_views`` a parsed-term cache shared with the caller."""
    memo: dict = {}
    env_of = None
    if conjunct.fast is not None:
        env_of = _code_env(store, conjunct, {} if shared_views is None else shared_views)
    decode = store._decode_term

    def predicate(row) -> bool:
        key = tuple(row[i] for i in positions)
        r = memo.get(key)
        if r is None:
            r = memo[key] = conjunct.decide(None if env_of is None else env_of(key), key, decode)
        return r

    return predicate


#: The relational operators over two numbers of one kind
#: (:data:`.values.BINARY_RANKS`), which Python compares as SPARQL compares
#: them once promoted: NaN is less than, equal to and greater than nothing.
_ORDER = {
    "=": operator.eq,
    "!=": operator.ne,
    "<": operator.lt,
    ">": operator.gt,
    "<=": operator.le,
    ">=": operator.ge,
}


def filter_rows(store, rows: list, conjuncts: list, positions: list, views: dict) -> list:
    """The rows every conjunct holds for, in order: ``positions`` are each
    conjunct's variables' row indexes and ``views`` a parsed-term cache
    shared with the caller. The conjuncts that read the fewest terms go
    first: those of one variable which its term's code decides
    (``Conjunct.decision``), over the distinct codes of its column
    (:func:`_decided_rows`), then those that are one comparison of two
    operands of one variable each (``Conjunct.compared``), by value where
    they can be (:func:`_compared_rows`). The others decide the rows left
    through their predicates (:func:`tuple_predicate`), over terms decoded
    in one batch (:func:`prime_tuple_views`)."""
    decided: dict[int, list] = {}  # a column -> the conjuncts its codes decide
    compared, rest = [], []
    for conjunct, indexes in zip(conjuncts, positions, strict=True):
        if conjunct.decision is not None:
            decided.setdefault(indexes[0], []).append(conjunct)
        elif conjunct.compared is not None:
            compared.append((conjunct, indexes))
        else:
            rest.append((conjunct, indexes))
    for index, members in decided.items():
        rows = _decided_rows(store, members, index, rows, views)
    for conjunct, indexes in compared:
        rows = _compared_rows(store, conjunct, indexes, rows, views)
    if rest and rows:
        prime_tuple_views(store, rows, [c for c, _ in rest], [i for _, i in rest], views)
        preds = [tuple_predicate(store, c, indexes, views) for c, indexes in rest]
        rows = [row for row in rows if all(pred(row) for pred in preds)]
    return rows


def _decided_rows(store, conjuncts: list, index: int, rows: list, views: dict) -> list:
    """The rows whose code at ``index`` passes ``conjuncts``, all of that
    column's variable: each distinct code of the dictionary is decided as a
    pattern's are (:func:`evaluate_column`), an unbound value and a term the
    query made, which vortex-rdf has no code for, by the conjuncts'
    predicates."""
    codes = {row[index] for row in rows}
    stored = {code for code in codes if code is not None and code >= 0}
    passed = evaluate_column(store, conjuncts, stored)
    others = codes - stored
    if others:
        preds = [tuple_predicate(store, conjunct, [0], views) for conjunct in conjuncts]
        passed = passed | {code for code in others if all(pred((code,)) for pred in preds)}
    return rows if len(passed) == len(codes) else [row for row in rows if row[index] in passed]


#: What the operand of a comparison is in a row (:func:`_operand_numbers`):
#: no number, an integer or a decimal, or a float or a double
#: (:data:`.values.BINARY_RANKS`).
_NO_NUMBER, _EXACT, _BINARY = range(3)
#: A validity byte, 0 or 1, as the kind of a binary number.
_BINARY_WHERE_VALID = bytes.maketrans(b"\1", bytes([_BINARY]))


def _compared_rows(store, conjunct: Conjunct, positions: list, rows: list, views: dict) -> list:
    """The rows a conjunct that is one comparison (``Conjunct.compared``)
    holds for, decided a column at a time. A row whose two operands are
    numbers of one kind, integers and decimals or floats and doubles, is
    decided by comparing their values, which promotion within a kind leaves
    as they are (:data:`.values.BINARY_RANKS`); where every row's are, by
    that comparison alone, with no step per row. The conjunct's predicate
    decides every other row: one whose operand is no number, an error or
    unbound, and an integer or a decimal against a float or a double, which
    promotion rounds."""
    compared = conjunct.compared
    assert compared is not None, "only a comparison is decided by value"
    op, left, right = compared
    order = _ORDER[op]
    i, j = positions[left.index], positions[right.index]
    lefts, left_kinds = _operand_numbers(store, left, [row[i] for row in rows], views)
    rights, right_kinds = _operand_numbers(store, right, [row[j] for row in rows], views)
    if left_kinds == right_kinds and _NO_NUMBER not in left_kinds:
        return list(compress(rows, map(order, lefts, rights)))
    predicate = tuple_predicate(store, conjunct, positions, views)
    return [
        row
        for row, a, b, x, y in zip(rows, lefts, rights, left_kinds, right_kinds, strict=True)
        if (order(a, b) if x == y != _NO_NUMBER else predicate(row))
    ]


def _operand_numbers(
    store, operand: compiler.Operand, codes: list, views: dict
) -> tuple[list, bytes]:
    """The number of ``operand`` in each row of a column of codes (the value
    :func:`.values.numeric_operand` reads, ``None`` where it is no number),
    and a byte a row, its kind: :data:`_EXACT` for an integer or a decimal,
    :data:`_BINARY` for a float or a double, :data:`_NO_NUMBER`.

    Those a value column of the dictionary holds are read there, none of
    their terms decoded (:func:`.columns.column_numbers`, vortex-rdflib#69),
    the others from the operand's terms, once a code
    (:func:`_term_numbers`)."""
    derived = operand.derived
    read = columns.NumberRead() if derived is None else derived.read
    found = None
    if read is not None:
        found = columns.column_numbers(store._opened().codes, read, code_column(codes))
    if found is None:
        numbers, kinds = _term_numbers(store, operand, set(codes), views)
        alike = bytes(set(kinds.values()))
        of_rows = alike * len(codes) if len(alike) == 1 else bytes(map(kinds.__getitem__, codes))
        return list(map(numbers.__getitem__, codes)), of_rows
    held, of_rows = found.to_list(), bytes(found.valid)
    if found.rank in values.BINARY_RANKS:
        of_rows = of_rows.translate(_BINARY_WHERE_VALID)
    if _NO_NUMBER not in of_rows:
        return held, of_rows
    others = {code for code, kind in zip(codes, of_rows, strict=True) if kind == _NO_NUMBER}
    numbers, kinds = _term_numbers(store, operand, others, views)
    rows = list(zip(codes, held, of_rows, strict=True))
    return (
        [numbers[code] if kind == _NO_NUMBER else number for code, number, kind in rows],
        bytes(kinds[code] if kind == _NO_NUMBER else kind for code, _, kind in rows),
    )


def _term_numbers(store, operand: compiler.Operand, codes: set, views: dict) -> tuple[dict, dict]:
    """The number of ``operand`` at each of ``codes`` and its kind, as
    :func:`_operand_numbers` gives them, read from the operand's terms: a
    variable's from its term's view, decoded in one batch
    (:func:`decode_views`), and a computed operand's from the query's table
    of its values by code (``QueryTerms.values``), which computes those it
    lacks in one batch (:func:`operand_values`). Nothing is kept per code
    but the two dictionaries' entries: as many tuples kept alive would set
    the collector walking the query's objects."""
    derived = operand.derived
    numbers: dict = dict.fromkeys(codes)
    kinds: dict = dict.fromkeys(codes, _NO_NUMBER)
    if derived is None:
        codes = codes - {None}
        decode_views(store, [code for code in codes if code >= 0], views)
        term_at = _view_at(store, views)
    else:
        table = store._terms().values.setdefault(derived.key, {})
        operand_values(store, derived, codes, table, views)
        term_at = table.__getitem__
    for code in codes:
        term = term_at(code)
        if term is ERROR or term is UNKNOWN:
            continue
        number = values.numeric_operand(term)
        if number is not None:
            rank, numbers[code] = number
            kinds[code] = _BINARY if rank in values.BINARY_RANKS else _EXACT
    return numbers, kinds


def constant_predicate(conjunct: Conjunct) -> Callable[[Any], bool]:
    """A single-variable conjunct as a test of a query constant (a VALUES
    table's term, as rdflib binds it), memoized per term: the fast route over
    the constant's view, rdflib's evaluator where that is unknown."""
    memo: dict = {}
    fast = conjunct.fast

    def predicate(term) -> bool:
        r = memo.get(term)
        if r is None:
            r = memo[term] = conjunct.decide(None if fast is None else (view_of(term),), (term,))
        return r

    return predicate


def solution_filter(store, node, ctx) -> Callable[[Any], bool]:
    """A ``Filter`` node's expression as a test of rdflib's own solutions —
    the rows of a pattern the pushdown handed back to rdflib — answered by
    the pushdown's FILTER semantics, so the FILTER does not depend on which
    route solved its pattern.

    Each solution is tested from its own terms, each read as a data term is
    (:func:`~vortex_rdflib.terms.view_of`): nothing is kept per solution, so the
    query's memory does not grow with the rows it filters. A typed literal
    rdflib normalized as it was decoded (``"042"^^xsd:integer`` reads
    ``"42"``) is read as rdflib wrote it. A conjunct holding an EXISTS is
    rdflib's, over the whole solution, as rdflib's ``evalFilter`` binds it.
    An expression the pushdown hands back whole (a random or fresh-node
    call) raises ``NotImplementedError``."""
    test, bindings = bindings_filter(store, node, ctx), solution_bindings(node, ctx)
    return lambda solution: test(bindings(solution))


def solution_bindings(node, ctx) -> Callable[[Any], Any]:
    """A ``Filter`` node's view of one of rdflib's solutions, the bindings
    rdflib's ``evalFilter`` evaluates its expression over: the solution with
    the context's bindings outside the node's ``_vars`` forgotten, or the
    solution itself where nothing is: the node keeps every binding (a filter
    directly inside an EXISTS body), or the context binds none."""
    if nodes.field(node, "no_isolated_scope") or not len(ctx.bindings):
        return lambda solution: solution
    kept = nodes.field(node, "_vars")
    return lambda solution: solution.forget(ctx, _except=kept)


def bindings_filter(store, node, ctx, exists: list | None = None) -> Callable[[Any], bool]:
    """A ``Filter`` node's expression as a test of a solution's bindings as
    the node sees them (:func:`solution_bindings`), conjunct by conjunct as
    :func:`solution_filter` describes. With ``exists``, a list, a conjunct
    that is one (NOT) EXISTS (:func:`exprs.exists_shape`) is not tested but
    appended to it, for the caller to decide over many solutions at once
    (:mod:`vortex_rdflib.pushdown.solution_filters`)."""
    tests: list[Callable[[Any], bool]] = []
    for conjunct_expr in exprs.flatten_and(nodes.field(node, "expr"), []):
        if exprs.is_impure(conjunct_expr):
            raise NotImplementedError
        if exprs.has_exists(conjunct_expr):
            if exists is not None and exprs.exists_shape(conjunct_expr) is not None:
                exists.append(conjunct_expr)
                continue
            tests.append(lambda bound, expr=conjunct_expr: rdflib_ebv(expr, bound))
            continue
        referenced = tuple(exprs.expr_vars(conjunct_expr))
        conjunct = _compile_conjunct(conjunct_expr, referenced, {}, ctx)
        if not referenced:
            passes = evaluate_constant(conjunct)
            tests.append(lambda bound, passes=passes: passes)
            continue
        tests.append(_solution_test(conjunct, referenced))
    return lambda bound: all(test(bound) for test in tests)


def _solution_test(conjunct: Conjunct, variables: tuple) -> Callable[[Any], bool]:
    """``conjunct`` as a test of one solution: its fast route over the views
    of the solution's terms, rdflib's evaluator where that route leaves it
    undecided."""
    fast = conjunct.fast

    def test(bound) -> bool:
        terms = [bound.get(var) for var in variables]
        views = None
        if fast is not None:
            views = tuple(None if t is None else view_of(t) for t in terms)
        return conjunct.decide(views, terms)

    return test


def tuple_fast_reject_predicate(
    store, conjunct: Conjunct, positions: list, shared_views: dict | None = None
) -> Callable[[tuple], bool]:
    """Keep rows unless the exact fast route proves a conjunct false.

    UNKNOWN remains visible to the normal final predicate, preserving the
    generic RDFLib fallback for values outside the fast path's domain.
    """
    fast = conjunct.fast
    if fast is None:
        raise ValueError("tuple_fast_reject_predicate requires a fast conjunct")
    memo: dict = {}
    env_of = _code_env(store, conjunct, {} if shared_views is None else shared_views)

    def predicate(row) -> bool:
        key = tuple(row[index] for index in positions)
        result = memo.get(key)
        if result is None:
            result = memo[key] = fast(env_of(key))
        return result is not False

    return predicate


def restriction_counts(conjuncts) -> dict:
    """The trace fields that say how a variable's conjuncts are decided: how
    many there are, and how many vortex-rdf decides (an IRI equality or
    inequality, or a ``filter_codes`` predicate), have a fast route, are
    decided by term kinds alone, or by rdflib's evaluator alone."""
    return {
        "predicate_count": len(conjuncts),
        "native_predicate_count": sum(
            isinstance(c.decision, (IriIn, IriNotIn, FilterCodes)) for c in conjuncts
        ),
        "fast_predicate_count": sum(c.fast is not None for c in conjuncts),
        "kind_only_predicate_count": sum(isinstance(c.decision, Kinds) for c in conjuncts),
        "generic_only_predicate_count": sum(c.fast is None for c in conjuncts),
    }


def decode_views(store, codes, views: dict) -> None:
    """Parse into ``views`` every dictionary code of ``codes`` it lacks,
    decoding them in one batch."""
    missing = [code for code in codes if code not in views]
    if not missing:
        return
    for code, spelling in zip(missing, store._opened().codes.spellings(missing), strict=True):
        views[code] = parse_spelling(spelling)


def prime_tuple_views(store, rows, conjuncts, positions, views: dict) -> None:
    """Decode, in one batch, the dictionary codes ``rows`` hold that the
    fast routes of ``conjuncts`` will parse and ``views`` lacks — for tuple
    predicates about to read every row, which would otherwise decode them
    one call at a time. ``positions`` are each conjunct's variables' row
    indexes. A variable a route reads only through operands compiled apart
    (``Conjunct.derived``) needs only the codes one of their tables lacks
    (:func:`_code_env`); an operand its codes' spellings answer has its
    table filled from them instead (:func:`operand_values`)."""
    tables = store._terms().values
    every: set = set()
    codes: set = set()
    for conjunct, indexes in zip(conjuncts, positions, strict=True):
        if conjunct.fast is None:
            continue
        apart: dict[int, list] = {}
        for d in conjunct.derived:
            if not d.viewed:
                apart.setdefault(d.index, []).append(d)
        for index, position in enumerate(indexes):
            derived = apart.get(index)
            if derived is None:
                every.add(position)
                continue
            column = {row[position] for row in rows}
            for d in derived:
                table = tables.setdefault(d.key, {})
                if d.spelled is None:
                    codes.update(code for code in column if code not in table)
                else:
                    operand_values(store, d, column, table, views)
    codes.update(row[position] for row in rows for position in every)
    codes.discard(None)
    decode_views(store, [code for code in codes if code >= 0], views)
