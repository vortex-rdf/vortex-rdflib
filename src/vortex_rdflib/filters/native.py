"""FILTER predicates evaluated by vortex-rdf over the codes a query produced.

A single-variable conjunct with a native shape (:func:`native_shape`)
is answered by ``TermDict.filter_codes`` over the distinct codes its variable
actually takes — the codes of a matched column, of the join step that binds
the variable, or of the rows the probes reached — never over the whole
dictionary, and nothing is remembered between calls. vortex-rdf answers each
code passed, failed or undecided; the undecided ones go on to the Python
routes (:func:`filters.evaluate_column`).

Where the binding has ``TermDict.filter_codes_all`` (vortex-rdf 0.17), a
variable's ``filter_codes`` predicates that read the same codes
(:attr:`FilterCodes.partition`) are decided together, in one call that reads
each code once (:class:`AllOf`): a code passes when every predicate passes it,
fails when one fails it, and is otherwise left undecided, for every
predicate's Python routes. That is what the calls one after another answer.

Three kinds of decision never reach ``filter_codes``: a test of the term's
kind alone is decided by the kinds it holds for (:class:`Kinds`), each code
by its kind's range, and an IRI equality (``?v = <iri>``, ``sameTerm``,
``?v IN (<iri>, ...)``) and an IRI inequality (``?v != <iri>``,
``?v NOT IN (<iri>, ...)``) by the codes the dictionary gives their IRIs
(:class:`IriIn`, :class:`IriNotIn`). The first two are keeps on the native
match too — kinds whose codes run together are one code range —
(:func:`keep_of`, :func:`native_restriction`). A conjunct's decision splits
the codes a query produced into those it passes and those it leaves
undecided (``split``).

Each native kind reads some term kinds only, and rdflib's answer for the
others needs no native call: the literal predicates fail every IRI and blank
node (``!=`` passes them), the string functions fail them too unless their
text is ``STR(?v)``, which reads an IRI as its string — sent — and a blank
node as its label — left to the Python routes. Only the codes a predicate
reads are sent, sorted and unique as ``filter_codes`` requires. A code in
none of the term kinds' ranges (the empty graph name, a code past the
dictionary's end, a negative one) is no term: it is left undecided under every
shape.

Which conjuncts have a native shape is :func:`native_shape`; the keeps the
native match takes, :func:`native_restriction`.
"""

import re
from bisect import bisect_left
from collections.abc import Callable, Collection
from dataclasses import dataclass
from typing import ClassVar, NamedTuple

import vortex_rdf
from rdflib.plugins.sparql.parserutils import CompValue
from rdflib.term import Literal, URIRef
from vortex_rdf import U64Column

from .. import boundary, trace
from ..nodes import field, term_class, var_like
from ..terms import (
    BLANK,
    IRI,
    LITERAL,
    KindRanges,
    canonical_spelling,
    is_range,
    unparseable_iri,
    view_of,
)
from . import values
from .values import NUMERIC_TYPES, RDF_NIL

#: vortex-rdf's ``TermPredicate`` (0.17, vortex-rdf/vortex-rdf#227), which
#: ``TermDict.filter_codes_all`` takes; ``None`` on a binding without it, where
#: each predicate is its own ``filter_codes`` call.
TERM_PREDICATE = getattr(vortex_rdf, "TermPredicate", None)


class FilterCodes(NamedTuple):
    """A FILTER conjunct as a predicate of one variable that vortex-rdf
    decides over the codes a query produced:
    ``TermDict.filter_codes(kind, arg, codes, flags=, case=, as_str=)``."""

    kind: str
    #: A constant's spelling, a pattern, a tag, a range.
    arg: str
    #: REGEX flags: only ``i``, ``s`` and ``m``, which vortex-rdf reads as XPath does.
    flags: str = ""
    #: ``"lower"``/``"upper"`` for a text under ``LCASE``/``UCASE``.
    case: str | None = None
    #: The text is ``STR(?v)`` rather than ``?v`` itself.
    as_str: bool = False

    @property
    def partition(self) -> tuple[bool, bool]:
        """Which codes it reads and how it answers the others, as
        :func:`_partition` takes them: ``(as_str, passes_non_literals)``.
        Shapes with the same partition can be decided together
        (:class:`AllOf`)."""
        return self.as_str, self.kind == "num_ne"

    def split(self, store, codes: Collection[int]) -> tuple[set, list]:
        """The codes it passes and the codes it leaves undecided
        (:func:`evaluate`)."""
        return evaluate(store, self, codes)

    def answer(self, dictionary, column) -> tuple:
        """``filter_codes``' answer over ``column``: the codes passed and the
        codes left undecided."""
        return dictionary.filter_codes(
            self.kind, self.arg, column, flags=self.flags, case=self.case, as_str=self.as_str
        )

    def trace_fields(self) -> dict:
        """How its call is named in the query trace."""
        return {"kind": self.kind}


@dataclass(frozen=True, slots=True)
class AllOf:
    """``filter_codes`` predicates of one variable that read the same codes
    (:attr:`FilterCodes.partition`), decided together by one
    ``TermDict.filter_codes_all`` call: a code passes when every shape passes
    it, fails when one fails it, and is left undecided otherwise. vortex-rdf
    reads each code once for all of them, where each ``filter_codes`` call
    reads its codes again."""

    shapes: tuple[FilterCodes, ...]
    #: Each shape's ``TermPredicate`` (:func:`term_predicate`), in order.
    predicates: tuple
    #: Its name in the query trace.
    kind: ClassVar[str] = "all"

    @property
    def partition(self) -> tuple[bool, bool]:
        """The partition its shapes share."""
        return self.shapes[0].partition

    def split(self, store, codes: Collection[int]) -> tuple[set, list]:
        """The codes that pass every shape, and the codes left undecided,
        none failing it (:func:`evaluate`)."""
        return evaluate(store, self, codes)

    def answer(self, dictionary, column) -> tuple:
        """``filter_codes_all``'s answer over ``column``: the codes passed
        and the codes left undecided."""
        return dictionary.filter_codes_all(self.predicates, column)

    def trace_fields(self) -> dict:
        """How its call is named in the query trace: ``all``, and the kinds
        of its shapes."""
        return {"kind": self.kind, "kinds": [shape.kind for shape in self.shapes]}


def term_predicate(shape: FilterCodes):
    """``shape`` as vortex-rdf's ``TermPredicate``, or ``None`` where the
    binding has none or refuses its argument. ``TermPredicate`` raises the
    ``ValueError`` that ``filter_codes`` would raise, so a shape it refuses
    is a call of its own, which leaves every candidate to the Python routes
    (:func:`_filter_codes`)."""
    if TERM_PREDICATE is None:
        return None
    try:
        return TERM_PREDICATE(
            shape.kind, shape.arg, flags=shape.flags, case=shape.case, as_str=shape.as_str
        )
    except ValueError:
        return None


def decides_together(store) -> bool:
    """Whether the store's dictionary decides predicates together
    (``filter_codes_all``, :class:`AllOf`)."""
    return TERM_PREDICATE is not None and hasattr(boundary.term_dict(store), "filter_codes_all")


@dataclass(frozen=True, slots=True)
class IriIn:
    """IRI equality, a keep on the native match: true for exactly the IRIs
    ``spellings`` spell (``?v = <iri>``, ``sameTerm``, ``?v IN (<iri>, ...)``)."""

    spellings: tuple[str, ...]
    #: Its name in the query trace.
    kind: ClassVar[str] = "iri_in"

    def split(self, store, codes: Collection[int]) -> tuple[set, list]:
        """The codes it passes and the codes it leaves undecided
        (:func:`keep_decides`)."""
        return keep_decides(store, self, codes)


@dataclass(frozen=True, slots=True)
class IriNotIn:
    """IRI inequality: true for every term but the IRIs ``spellings`` spell
    (``?v != <iri>``, ``<iri> != ?v``, ``?v NOT IN (<iri>, ...)``), literals
    included, as RDFterm-equal is an error only between two literals. It is
    no keep on the native match: it admits all but a few codes, which neither
    a code set nor one code range holds."""

    spellings: tuple[str, ...]
    #: Its name in the query trace.
    kind: ClassVar[str] = "iri_not_in"

    def split(self, store, codes: Collection[int]) -> tuple[set, list]:
        """The codes it passes, every term's but its IRIs' (:func:`_iri_codes`),
        none decoded, and the codes of no term, left undecided
        (:func:`_not_terms`)."""
        if not codes:
            return set(), []
        undecided = _not_terms(codes, store._opened().codes.kind_ranges)
        return set(codes).difference(_iri_codes(store, self.spellings), undecided), undecided


#: The term kinds in the order their codes run (literals, IRIs, blank nodes:
#: their spellings start ``"``, ``<``, ``_:``).
KIND_ORDER = (LITERAL, IRI, BLANK)


@dataclass(frozen=True, slots=True)
class Kinds:
    """A test of a term's kind alone, decided by the kinds it holds for —
    ``""`` among them when it holds for no term, the codes in no kind's
    range (the empty graph name) — each code by the range it falls in, none
    decoded."""

    kinds: frozenset[str]
    #: Its name in the query trace, as a keep.
    kind: ClassVar[str] = "kind_range"

    @property
    def one_range(self) -> bool:
        """Whether the kinds are a run of :data:`KIND_ORDER`, so their codes
        are one range: a keep on the native match. Not for kinds apart, for
        none, or with ``""`` among them — the codes of no term, which no
        kind's range holds."""
        if not self.kinds or "" in self.kinds:
            return False
        positions = sorted(KIND_ORDER.index(kind) for kind in self.kinds)
        return positions[-1] - positions[0] + 1 == len(positions)

    def split(self, store, codes: Collection[int]) -> tuple[set, list]:
        """The codes of its kinds; none is left undecided."""
        kind_of = store._opened().codes.kind_ranges.kind_of
        return {code for code in codes if kind_of(code) in self.kinds}, []


#: The string functions; their text is ``?v`` under rdflib's ``string()``
#: (string literals only) or, with ``as_str``, ``STR(?v)``.
STRING_KINDS = frozenset({"regex", "contains", "strstarts", "strends"})


def keep_of(store, keep: IriIn | Kinds):
    """The keep a native match takes for ``keep``: the code range of its
    kinds (:attr:`Kinds.one_range`), or the ascending codes of its IRIs
    (:func:`boundary.codes_of`; an IRI the dictionary lacks or the native
    parser refuses has no code, as it can match no stored term)."""
    if isinstance(keep, Kinds):
        ranges = store._opened().codes.kind_ranges
        bounds = [ranges.range(kind) for kind in keep.kinds]
        return min(lo for lo, _ in bounds), max(hi for _, hi in bounds)
    return U64Column(sorted(_iri_codes(store, keep.spellings)))


def _iri_codes(store, spellings: tuple[str, ...]) -> set[int]:
    """The codes of the IRIs ``spellings`` spell, from one lookup
    (:func:`boundary.codes_of`): an IRI the dictionary lacks or the native
    parser refuses has none, as it can be no stored term."""
    found = boundary.codes_of(store, list(spellings)) if spellings else []
    return {code for code in found if code is not None}


def keep_decides(store, keep: IriIn, codes: Collection[int]) -> tuple[set, list]:
    """Of ``codes``, the set ``keep`` admits and the codes of no term (the
    empty graph name, a code past the dictionary's end, a negative one),
    left undecided for the Python routes; every other code fails."""
    if not codes:
        return set(), []
    member = keep_member(keep_of(store, keep))
    ranges = store._opened().codes.kind_ranges
    return {code for code in codes if member(code)}, _not_terms(codes, ranges)


def _not_terms(codes: Collection[int], ranges: KindRanges) -> list:
    """The codes that are no term's: the empty graph name (below the term
    kinds' ranges), a code past the dictionary's end, a negative one. The
    ranges are adjacent and in byte order (literals, IRIs, blank nodes), so
    the terms are the codes from the literals' first to the blank nodes'
    end, and ``min`` and ``max`` clear a collection of terms without a test
    per code."""
    low = ranges.range(LITERAL)[0]
    high = ranges.range(BLANK)[1]
    if min(codes) >= low and max(codes) < high:
        return []
    return [code for code in codes if not low <= code < high]


def evaluate(store, shape: FilterCodes | AllOf, codes: Collection[int]) -> tuple[set, list]:
    """Of ``codes`` — a collection of distinct codes of one variable, in any
    order — the set that passes ``shape`` and the codes left undecided, for
    the Python routes; every other code fails. A code that is no term's (the
    empty graph name, a code past the dictionary's end, a negative one) is
    undecided under every shape.

    The codes ``filter_codes`` reads (:func:`_partition`) go to it in one
    call, or, for shapes decided together (:class:`AllOf`), to
    ``filter_codes_all``. A numeric kind is that call alone: vortex-rdf
    compares numbers as SPARQL 1.1 does and leaves undecided what an engine
    may decide otherwise (vortex-rdf/vortex-rdf#141)."""
    if not codes:
        return set(), []
    passed, undecided, inside = _partition(store, codes, *shape.partition)
    if inside:
        passed.update(_filter_codes(store, shape, inside, U64Column(inside), undecided))
    return passed, undecided


def _partition(store, codes: Collection[int], as_str: bool, passes_non_literals: bool):
    """``(passed, undecided, inside)`` before any call: the codes no term has
    undecided, and ``inside`` the ones ``filter_codes`` reads, ascending —
    the literals, and under ``as_str`` (``STR(?v)``, which reads an IRI as
    its string) the IRIs too, a blank node then left undecided, as rdflib
    reads it as its label. Every IRI and blank node passes a kind that
    ``passes_non_literals`` (no literal, so ``!=`` a number, §17.4.1.7)."""
    ranges = store._opened().codes.kind_ranges
    undecided = _not_terms(codes, ranges)
    literal_lo, literal_hi = ranges.range(LITERAL)
    iri_lo, iri_hi = ranges.range(IRI)
    blank_lo, blank_hi = ranges.range(BLANK)
    passed: set = set()
    if as_str:
        undecided.extend(code for code in codes if blank_lo <= code < blank_hi)
        inside = sorted(
            code for code in codes if literal_lo <= code < literal_hi or iri_lo <= code < iri_hi
        )
    else:
        if passes_non_literals:
            passed.update(
                code for code in codes if iri_lo <= code < iri_hi or blank_lo <= code < blank_hi
            )
        inside = sorted(code for code in codes if literal_lo <= code < literal_hi)
    return passed, undecided, inside


def _filter_codes(store, shape: FilterCodes | AllOf, inside: list, column, undecided: list) -> list:
    """The codes of ``column`` (``inside``, as a list) the one
    ``filter_codes`` call passes (``filter_codes_all`` for shapes decided
    together); the codes it leaves undecided join ``undecided`` — every one,
    for an argument vortex-rdf refuses (a constant outside its value
    model)."""
    elapsed = trace.stopwatch()
    try:
        yes, maybe = shape.answer(boundary.term_dict(store), column)
    except ValueError:
        undecided.extend(inside)
        return []
    yes_codes = memoryview(yes).cast("Q").tolist()
    undecided.extend(memoryview(maybe).cast("Q").tolist())
    trace.event(
        "native_filter_complete",
        **shape.trace_fields(),
        candidate_codes=len(inside),
        passed_codes=len(yes),
        undecided_codes=len(maybe),
        elapsed_ns=elapsed(),
    )
    return yes_codes


#: The relational operators as native numeric predicates, and the operator
#: that reads the same comparison with its operands swapped.
_NUM_KINDS = {
    "<": "num_lt",
    "<=": "num_le",
    ">": "num_gt",
    ">=": "num_ge",
    "=": "num_eq",
    "!=": "num_ne",
}


_SWAPPED = {"<": ">", "<=": ">=", ">": "<", ">=": "<=", "=": "=", "!=": "!="}


#: Language ranges the native basic filtering (RFC 4647 §3.3.1) decides as
#: SPARQL's langMatches does: `*`, or ASCII alphanumeric subtags.
_LANG_RANGE = re.compile(r"\*|[A-Za-z0-9]+(?:-[A-Za-z0-9]+)*")


def _call_on(node, name: str, var) -> bool:
    """Whether ``node`` is the builtin ``name`` applied to ``var`` itself."""
    return isinstance(node, CompValue) and node.name == name and field(node, "arg") == var


#: The string functions with a native kind, by rdflib's builtin name.
_STRING_FUNCTIONS = {
    "Builtin_CONTAINS": "contains",
    "Builtin_STRSTARTS": "strstarts",
    "Builtin_STRENDS": "strends",
}


#: The case wrappers a native string kind takes as its ``case``.
_CASE_WRAPPERS = {"Builtin_LCASE": "lower", "Builtin_UCASE": "upper"}


def _text_shape(node, var) -> tuple[str | None, bool] | None:
    """How a string function's text reads ``var``: ``(case, as_str)`` for
    ``var``, ``STR(var)`` and ``LCASE``/``UCASE`` of either — ``None`` for
    anything else."""
    case = None
    if isinstance(node, CompValue) and node.name in _CASE_WRAPPERS:
        case, node = _CASE_WRAPPERS[node.name], field(node, "arg")
    if var_like(node) and node == var:
        return case, False
    if _call_on(node, "Builtin_STR", var):
        return case, True
    return None


def _string_function_shape(expr, var, consts) -> FilterCodes | None:
    """CONTAINS, STRSTARTS or STRENDS of ``var``'s text and a string constant.

    rdflib's ``_compatibleStrings`` makes a tagged constant demand the text's
    own tag, compared as written: ``STR()`` text has none (an error for every
    value) and a stored tag is lower-case, so a tag that is not lower-case
    never matches either. Both stay with the Python routes."""
    text = _text_shape(field(expr, "arg1"), var)
    constant = _constant_term(field(expr, "arg2"), consts)
    if text is None or constant is None or not values.string_like(view_of(constant)):
        return None
    case, as_str = text
    language = constant.language
    if language is not None and (as_str or language != language.lower()):
        return None
    kind = _STRING_FUNCTIONS[expr.name]
    return FilterCodes(kind, canonical_spelling(constant), case=case, as_str=as_str)


def _regex_shape(expr, var, consts) -> FilterCodes | None:
    """REGEX of ``var``'s text with a pattern and flags read once, as the
    fast route reads them (:func:`values.regex_spec`). A pattern or flags
    every call errs on, a pattern only rdflib can compile, and XPath's ``x``
    and ``q``, which vortex-rdf does not read, stay with the Python
    routes."""
    text = _text_shape(field(expr, "text"), var)
    if text is None:
        return None
    spec = values.regex_spec(expr, consts)
    if not isinstance(spec, values.RegexSpec) or "x" in spec.flags or "q" in spec.flags:
        return None
    case, as_str = text
    return FilterCodes("regex", spec.pattern, flags=spec.flags, case=case, as_str=as_str)


def _iri_spelling(node, consts) -> str | None:
    """The spelling of the IRI an operand without block variables evaluates
    to, or ``None`` when it is not an IRI of the form the native parser takes
    (:func:`~vortex_rdflib.terms.unparseable_iri`)."""
    iri = _constant_term(node, consts)
    if term_class(iri) is not URIRef or unparseable_iri(iri):
        return None
    return canonical_spelling(iri)


def _iri_equality(left, right, var, consts) -> IriIn | None:
    """The IRI of ``var = <iri>`` or ``<iri> = var`` (``=``, ``sameTerm`` and
    ``!=`` alike): ``=`` is true for exactly that IRI — rdflib's ``eq`` and
    ``==`` are term equality for an IRI, and no literal or blank node equals
    one — and ``!=`` for every other term."""
    for side, other in ((left, right), (right, left)):
        if var_like(side) and side == var:
            spelling = _iri_spelling(other, consts)
            return None if spelling is None else IriIn((spelling,))
    return None


def _iri_list(left, right, var, consts) -> IriIn | None:
    """The IRIs of ``var IN (<iri>, ...)``, true for exactly those IRIs, or of
    ``var NOT IN (...)``, its negation. rdflib's parser spells an empty list
    as rdf:nil, which its evaluator reads back as the empty list."""
    if not (var_like(left) and left == var):
        return None
    if not isinstance(right, list):
        return IriIn(()) if right == RDF_NIL else None
    spellings = []
    for node in right:
        spelling = _iri_spelling(node, consts)
        if spelling is None:
            return None
        spellings.append(spelling)
    return IriIn(tuple(dict.fromkeys(spellings)))


def _constant_term(node, consts: dict):
    """The rdflib term an operand without block variables evaluates to
    (:func:`values.fold`), or ``None`` — for an error too."""
    term = values.fold(node, consts)
    return term if term_class(term) in (Literal, URIRef) else None


def native_shape(expr, var, consts: dict) -> IriIn | IriNotIn | FilterCodes | None:
    """The native decision ``expr`` is as a test of ``var`` alone — any other
    variable seen only through ``consts`` — an IRI equality as a keep on the
    native match (:class:`IriIn`), an IRI inequality decided by its IRIs'
    codes (:class:`IriNotIn`), a predicate ``filter_codes`` decides
    (:class:`FilterCodes`), or ``None``. A test of the term's kind is
    neither: its kinds are read off the compiled predicate
    (``filters._compile_conjunct``).

    The shapes: ``datatype(var) = <iri>`` and ``lang(var) = "tag"`` (either way round);
    ``langMatches(lang(var), "range")``; ``strstarts(str(var), "prefix")``;
    ``REGEX``, ``CONTAINS``, ``STRSTARTS`` and ``STRENDS`` of ``var`` or
    ``STR(var)``, either under ``LCASE``/``UCASE``, with a constant pattern or
    string; ``var = <iri>``, ``<iri> = var``, ``sameTerm`` of ``var`` and an
    IRI, and ``var IN (<iri>, ...)``; ``var != <iri>``, ``<iri> != var`` and
    ``var NOT IN (<iri>, ...)``; and ``var`` compared with a well-formed
    numeric literal by any of ``< <= > >= = !=`` (either way round). vortex-rdf
    answers each over the codes a query produced with rdflib's own rules
    wherever it gives a definite answer (``tests/test_native_filters.py`` pins
    that against rdflib's evaluator) and leaves every other code undecided.
    """
    if not isinstance(expr, CompValue):
        return None
    name = expr.name
    if name == "Builtin_LANGMATCHES":
        if not _call_on(field(expr, "arg1"), "Builtin_LANG", var):
            return None
        # A range is a simple literal (§17.4.3.12); any other is an error
        # for every value, which the Python routes answer.
        rng = _constant_term(field(expr, "arg2"), consts)
        if rng is None or not values.simple_literal(view_of(rng)):
            return None
        return FilterCodes("lang_matches", str(rng)) if _LANG_RANGE.fullmatch(str(rng)) else None
    if name == "Builtin_STRSTARTS" and _call_on(field(expr, "arg1"), "Builtin_STR", var):
        prefix = _constant_term(field(expr, "arg2"), consts)
        if prefix is not None and values.simple_literal(view_of(prefix)):
            return FilterCodes("str_prefix", str(prefix), as_str=True)
    if name in _STRING_FUNCTIONS:
        return _string_function_shape(expr, var, consts)
    if name == "Builtin_REGEX":
        return _regex_shape(expr, var, consts)
    if name == "Builtin_sameTerm":
        return _iri_equality(field(expr, "arg1"), field(expr, "arg2"), var, consts)
    right = field(expr, "other") if name == "RelationalExpression" else None
    if right is None:
        return None
    op, left = field(expr, "op"), field(expr, "expr")
    if op == "IN":
        return _iri_list(left, right, var, consts)
    if op == "NOT IN":
        listed = _iri_list(left, right, var, consts)
        return None if listed is None else IriNotIn(listed.spellings)
    if isinstance(right, list):
        return None
    if op == "=":
        for call, other in ((left, right), (right, left)):
            if _call_on(call, "Builtin_DATATYPE", var):
                datatype = _constant_term(other, consts)
                if term_class(datatype) is not URIRef:
                    return None
                return FilterCodes("datatype", str(datatype))
            if _call_on(call, "Builtin_LANG", var):
                tag = _constant_term(other, consts)
                if tag is None or not values.simple_literal(view_of(tag)):
                    return None
                return FilterCodes("lang", str(tag))
        iri = _iri_equality(left, right, var, consts)
        if iri is not None:
            return iri
    if op == "!=":
        iri = _iri_equality(left, right, var, consts)
        if iri is not None:
            return IriNotIn(iri.spellings)
    kind = _NUM_KINDS.get(op)
    if kind is None:
        return None
    if var_like(left) and left == var:
        constant = _constant_term(right, consts)
    elif var_like(right) and right == var:
        constant = _constant_term(left, consts)
        kind = _NUM_KINDS[_SWAPPED[op]]
    else:
        return None
    # A well-typed number: vortex-rdf compares it as XPath does, an xsd:float
    # at single precision.
    if (
        term_class(constant) is not Literal
        or str(constant.datatype) not in NUMERIC_TYPES
        or values.numeric_value(view_of(constant)) is None
    ):
        return None
    return FilterCodes(kind, canonical_spelling(constant))


def _sorted_contains(view, code: int) -> bool:
    index = bisect_left(view, code)
    return index < len(view) and view[index] == code


def native_restriction(store, conjuncts: list) -> tuple:
    """``(keep, residual)`` for one variable's conjuncts. ``keep`` admits
    exactly the codes passing every conjunct with a keep
    (``Conjunct.keep``, :func:`keep_of`) — ``None`` when there is none — and
    ``residual`` are the other conjuncts, evaluated over the codes the query
    produces (:func:`evaluate_column`)."""
    keeps, residual = [], []
    for conjunct in conjuncts:
        if conjunct.keep is None:
            residual.append(conjunct)
        else:
            keeps.append(keep_of(store, conjunct.keep))
    return (intersect_keeps(keeps) if keeps else None), residual


def intersect_keeps(keeps: list):
    """The intersection of native keeps: ranges intersect as ranges, code
    columns (ascending, unique) through the native merge join, and a range
    over a column slices it."""
    ranges = [keep for keep in keeps if is_range(keep)]
    columns = sorted((keep for keep in keeps if not is_range(keep)), key=len)
    if ranges:
        lo = max(lo for lo, _ in ranges)
        hi = max(lo, min(hi for _, hi in ranges))
    if not columns:
        return (lo, hi)
    result = columns[0]
    for other in columns[1:]:
        if not len(result):
            break
        left, _ = result.join_indices(other)
        result = result.take(left)
    if ranges:
        view = memoryview(result).cast("Q")
        start, stop = bisect_left(view, lo), bisect_left(view, hi)
        if (start, stop) != (0, len(view)):
            result = U64Column(view[start:stop])
    return result


def keep_member(keep) -> Callable[[int], bool]:
    """A native keep as a test of one code, for rows that did not come
    through a keep-narrowed native match."""
    if is_range(keep):
        lo, hi = keep
        return lambda code: lo <= code < hi
    view = memoryview(keep).cast("Q")
    return lambda code: _sorted_contains(view, code)
