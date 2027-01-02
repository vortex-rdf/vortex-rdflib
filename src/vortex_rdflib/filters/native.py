"""FILTER predicates vortex-rdf decides over term codes, no term decoded.

A single-variable conjunct with a native shape (:func:`native_shape`) has a
*decision*, which splits the codes a query produced into those it passes and
those it leaves undecided (``split``), for the Python routes
(:func:`filters.evaluate_column`):

- a test of the term's kind alone holds for whole kinds, each one range of
  codes (:class:`Kinds`);
- an IRI equality (``?v = <iri>``, ``sameTerm``, ``?v IN (<iri>, ...)``) and
  an IRI inequality (``?v != <iri>``, ``?v NOT IN (<iri>, ...)``) go by the
  codes the dictionary gives their IRIs (:class:`IriIn`, :class:`IriNotIn`);
- any other is a predicate of ``TermDict.filter_codes`` (:class:`FilterCodes`)
  over the distinct codes its variable actually takes — the codes of a
  matched column, of the join step that binds the variable, or of the rows
  the probes reached — never over the whole dictionary, and nothing is
  remembered between calls.

Where the codes that pass are a few ranges, or the codes of a few IRIs, the
decision is a *keep* as well (:func:`as_keep`): it narrows the native match of
every pattern that binds the variable, so the rows that fail never reach
Python (:func:`native_restriction`). Codes rank the literals by type and then
by value, so that holds for a comparison with a number, a date or a dateTime,
a test of the datatype or the language, and a prefix of ``STR(?v)``: one
``TermDict.filter_ranges_all`` call gives the ranges of all a variable's
predicates. What vortex-rdf leaves undecided, an integer past 64 bits say,
the keep admits too, and the conjunct is then evaluated over the codes the
match brings.

A variable's predicates that read the same codes
(:attr:`FilterCodes.partition`) are decided together, by one
``TermDict.filter_codes_all`` call that reads each code once (:class:`AllOf`):
a code passes when every predicate passes it, fails when one fails it, and is
otherwise left undecided, for every predicate's Python routes. That is what
the calls one after another answer.

Each native kind reads some term kinds only, and rdflib's answer for the
others needs no native call: the literal predicates fail every IRI and blank
node (``!=`` passes them), the string functions fail them too unless their
text is ``STR(?v)``, which reads an IRI as its string — sent — and a blank
node as its label — left to the Python routes. Only the codes a predicate
reads are sent, sorted and unique as ``filter_codes`` requires. A code in
none of the term kinds' ranges (the empty graph name, a code past the
dictionary's end, a negative one) is no term: it is left undecided under every
shape.
"""

import re
from collections.abc import Collection
from dataclasses import dataclass
from typing import ClassVar, NamedTuple

from rdflib.plugins.sparql.parserutils import CompValue
from rdflib.term import Literal, URIRef
from vortex_rdf import TermPredicate, U64Column

from .. import boundary, keeps, trace
from ..nodes import field, term_class, var_like
from ..terms import (
    BLANK,
    IRI,
    LITERAL,
    KindRanges,
    canonical_spelling,
    unparseable_iri,
    view_of,
)
from . import regex, values
from .dates import XSD_DATE, XSD_DATETIME
from .numeric import NUMERIC_TYPES
from .values import RDF_NIL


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
        return self.as_str, self.kind.endswith("_ne")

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
    #: Each shape's predicate (:func:`term_predicate`), in order.
    predicates: tuple[TermPredicate, ...]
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


def term_predicate(shape: FilterCodes) -> TermPredicate | None:
    """``shape`` as vortex-rdf's ``TermPredicate``, or ``None`` where it
    refuses the shape's argument. It raises the ``ValueError`` that
    ``filter_codes`` would raise, so a shape it refuses is a call of its own,
    which leaves every candidate to the Python routes
    (:func:`_filter_codes`)."""
    try:
        return TermPredicate(
            shape.kind, shape.arg, flags=shape.flags, case=shape.case, as_str=shape.as_str
        )
    except ValueError:
        return None


@dataclass(frozen=True, slots=True)
class IriIn:
    """IRI equality, a keep on the native match: true for exactly the IRIs
    ``spellings`` spell (``?v = <iri>``, ``sameTerm``, ``?v IN (<iri>, ...)``)."""

    spellings: tuple[str, ...]
    #: Its name in the query trace.
    kind: ClassVar[str] = "iri_in"

    def split(self, store, codes: Collection[int]) -> tuple[set, list]:
        """The codes of its IRIs (:func:`_iri_codes`), and the codes of no
        term, left undecided (:func:`_not_terms`)."""
        if not codes:
            return set(), []
        undecided = _not_terms(codes, store._opened().codes.kind_ranges)
        return _iri_codes(store, self.spellings).intersection(codes), undecided


@dataclass(frozen=True, slots=True)
class IriNotIn:
    """IRI inequality: true for every term but the IRIs ``spellings`` spell
    (``?v != <iri>``, ``<iri> != ?v``, ``?v NOT IN (<iri>, ...)``), literals
    included, as RDFterm-equal is an error only between two literals."""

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


@dataclass(frozen=True, slots=True)
class Kinds:
    """A test of a term's kind alone, decided by the kinds it holds for —
    ``""`` among them when it holds for no term, the codes in no kind's
    range (the empty graph name) — each code by the range it falls in, none
    decoded."""

    kinds: frozenset[str]
    #: Its name in the query trace, as a keep.
    kind: ClassVar[str] = "kind_range"

    def split(self, store, codes: Collection[int]) -> tuple[set, list]:
        """The codes of its kinds; none is left undecided."""
        kind_of = store._opened().codes.kind_ranges.kind_of
        return {code for code in codes if kind_of(code) in self.kinds}, []


def _iri_codes(store, spellings: tuple[str, ...]) -> set[int]:
    """The codes of the IRIs ``spellings`` spell, from one lookup
    (:func:`boundary.codes_of`): an IRI the dictionary lacks or the native
    parser refuses has none, as it can be no stored term."""
    found = boundary.codes_of(store, list(spellings)) if spellings else []
    return {code for code in found if code is not None}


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


#: The relational operators as vortex-rdf names its comparisons, and the
#: operator that reads the same comparison with its operands swapped.
_COMPARISONS = {"<": "lt", "<=": "le", ">": "gt", ">=": "ge", "=": "eq", "!=": "ne"}


_SWAPPED = {"<": ">", "<=": ">=", ">": "<", ">=": "<=", "=": "=", "!=": "!="}


#: The family of native comparisons for a constant of each datatype.
_FAMILIES = dict.fromkeys(NUMERIC_TYPES, "num") | {XSD_DATE: "date", XSD_DATETIME: "datetime"}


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
    fast route reads them (:func:`regex.regex_spec`). A pattern or flags
    every call errs on, a pattern only rdflib can compile, and XPath's ``x``
    and ``q``, which vortex-rdf does not read, stay with the Python
    routes."""
    text = _text_shape(field(expr, "text"), var)
    if text is None:
        return None
    spec = regex.regex_spec(expr, consts)
    if not isinstance(spec, regex.RegexSpec) or "x" in spec.flags or "q" in spec.flags:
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
    variable seen only through ``consts`` — an IRI equality (:class:`IriIn`),
    an IRI inequality (:class:`IriNotIn`), a predicate ``filter_codes``
    decides (:class:`FilterCodes`), or ``None``. A test of the term's kind is
    none of these: its kinds are read off the compiled predicate
    (``filters._compile_conjunct``).

    The shapes: ``datatype(var) = <iri>`` and ``lang(var) = "tag"`` (either way round);
    ``langMatches(lang(var), "range")``; ``strstarts(str(var), "prefix")``;
    ``REGEX``, ``CONTAINS``, ``STRSTARTS`` and ``STRENDS`` of ``var`` or
    ``STR(var)``, either under ``LCASE``/``UCASE``, with a constant pattern or
    string; ``var = <iri>``, ``<iri> = var``, ``sameTerm`` of ``var`` and an
    IRI, and ``var IN (<iri>, ...)``; ``var != <iri>``, ``<iri> != var`` and
    ``var NOT IN (<iri>, ...)``; and ``var`` compared with a well-typed
    number, date or dateTime by any of ``< <= > >= = !=`` (either way round).
    vortex-rdf answers each as SPARQL 1.1 does wherever it gives a definite
    answer (``tests/test_native_filters.py`` pins that) and leaves every
    other code undecided.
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
    if var_like(left) and left == var:
        constant = _constant_term(right, consts)
    elif var_like(right) and right == var:
        constant, op = _constant_term(left, consts), _SWAPPED[op]
    else:
        return None
    # A well-typed constant: vortex-rdf compares numbers as XPath does, an
    # xsd:float at single precision, and dates in XML Schema's partial order.
    family = None if term_class(constant) is not Literal else _FAMILIES.get(str(constant.datatype))
    if family is None or values.literal_value(view_of(constant)) is None:
        return None
    return FilterCodes(f"{family}_{_COMPARISONS[op]}", canonical_spelling(constant))


#: The ``filter_codes`` kinds the order of the codes decides: the codes that
#: pass are a few ranges, found without reading a term per candidate.
_ORDERED_KINDS = frozenset({"datatype", "lang", "lang_matches", "str_prefix"}) | {
    f"{family}_{comparison}"
    for family in set(_FAMILIES.values())
    for comparison in _COMPARISONS.values()
    if comparison != "ne"
}


def as_keep(
    decision: Kinds | IriIn | IriNotIn | FilterCodes | None,
) -> Kinds | IriIn | TermPredicate | None:
    """What a conjunct's decision narrows a native match by: the kinds or the
    IRIs it holds for, or the predicate whose ranges vortex-rdf finds by the
    order of the codes. ``None`` for the others: ``!=`` admits nearly every
    code, ``REGEX`` and the string functions read each candidate's text, and
    an argument vortex-rdf refuses leaves its conjunct to the Python
    routes."""
    if isinstance(decision, FilterCodes):
        return term_predicate(decision) if decision.kind in _ORDERED_KINDS else None
    return None if isinstance(decision, IriNotIn) else decision


def native_restriction(
    store, conjuncts: list, standing: keeps.CodeRange
) -> tuple[keeps.Keep | None, list]:
    """``(keep, residual)`` for the conjuncts of one variable, which takes the
    codes of ``standing``, those of the terms that can stand at its positions
    (``KindRanges.standing_at``).

    ``keep`` admits every code that passes all the conjuncts and no code that
    fails one with a keep (``Conjunct.keep``); it is ``None`` where it would
    admit all of ``standing``. ``residual`` are the conjuncts still to be
    evaluated over the codes the match then brings
    (:func:`filters.evaluate_column`): those without a keep and, where the
    keep admits a code vortex-rdf leaves undecided, those it gave ranges
    for."""
    parts: list[keeps.Keep] = [standing]
    parts += [_admitted(store, c.keep) for c in conjuncts if isinstance(c.keep, Kinds | IriIn)]
    predicates = [c.keep for c in conjuncts if isinstance(c.keep, TermPredicate)]
    settled = True
    if predicates:
        passed, undecided = boundary.term_dict(store).filter_ranges_all(predicates)
        settled = keeps.is_empty(keeps.intersect([keeps.of_ranges(undecided), *parts]))
        parts.append(keeps.of_ranges([*passed, *undecided]))
    keep = keeps.intersect(parts)
    residual = [
        conjunct
        for conjunct in conjuncts
        if conjunct.keep is None or not settled and isinstance(conjunct.keep, TermPredicate)
    ]
    return None if keep == standing else keep, residual


def _admitted(store, keep: Kinds | IriIn) -> keeps.Keep:
    """The codes of the kinds or of the IRIs ``keep`` holds for. An IRI the
    dictionary lacks or the native parser refuses has none (:func:`_iri_codes`),
    and neither has ``""``, as no variable takes the empty graph name."""
    if isinstance(keep, IriIn):
        return U64Column(sorted(_iri_codes(store, keep.spellings)))
    ranges = store._opened().codes.kind_ranges
    return keeps.of_ranges(ranges.range(kind) for kind in keep.kinds if kind)
