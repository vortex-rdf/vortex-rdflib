"""An aggregate's answer, a column a variable (:class:`Answer`), and what is
made of it: rdflib's solutions, or the codes a sub-SELECT or a ``HAVING``
reads.
"""

from collections.abc import Iterator, Sequence
from dataclasses import dataclass, field

from rdflib.plugins.sparql.sparql import FrozenBindings
from rdflib.term import Literal, Variable

from ..terms import LITERAL, TermView
from . import blocks, folding


@dataclass(slots=True)
class Answer:
    """An aggregate's ``size`` groups, answered: each column holds an entry a
    group, in order, by the variable it answers.

    ``counts`` holds each COUNT (``res``), an int a group; ``folded`` each
    other aggregate's term, ``None`` where it is unbound, a SUM's or an AVG's
    the number's term view, whose literal only :meth:`solutions` makes
    (vortex-rdflib#111). ``keys`` holds the codes of each GROUP BY variable
    the rows bind, those of the group's first row, ``None`` unbound, and
    ``samples`` names each ``SAMPLE`` of a GROUP BY variable as ``(res,
    var)``: rdflib carries a key into a group's solution so."""

    size: int
    counts: dict[Variable, list[int]] = field(default_factory=dict)
    folded: dict[Variable, list] = field(default_factory=dict)
    keys: dict[Variable, list] = field(default_factory=dict)
    samples: list[tuple[Variable, Variable]] = field(default_factory=list)

    def picked(self, picks: Sequence[int]) -> "Answer":
        """The answer of the groups at ``picks``, in order."""

        def pick(columns: dict) -> dict:
            return {var: [column[i] for i in picks] for var, column in columns.items()}

        counts, folded, keys = pick(self.counts), pick(self.folded), pick(self.keys)
        return Answer(len(picks), counts, folded, keys, self.samples)

    def codes(self, ctx, store, results) -> dict:
        """Per variable of ``results``, an aggregate's ``res``, the code it
        binds in each group, in order, ``None`` unbound: the code its term
        has once encoded again, as a sub-SELECT's solutions were encoded
        (:class:`_TermCodes`). A SAMPLE of a key binds the key's code, as
        decoding and encoding it again leaves it (:func:`_encoded_again`),
        and one of a variable the block does not bind the context's term.
        Only the aggregates of ``results`` are coded: a ``HAVING`` reads
        some (vortex-rdflib#117). ``NotImplementedError`` where a term's code
        would not be the one rdflib carries."""
        coded = _TermCodes(store)
        sampled = {res: var for res, var in self.samples if res in results}
        read = {var for var in sampled.values() if var in self.keys}
        moved = _encoded_again(store, {code for var in read for code in self.keys[var]})
        columns: dict = {}
        for res in results:
            if res in self.counts:
                columns[res] = coded.numbers(self.counts[res])
            elif res in self.folded:
                columns[res] = coded.terms(self.folded[res])
            elif sampled[res] in self.keys:
                columns[res] = [moved.get(code, code) for code in self.keys[sampled[res]]]
            else:
                columns[res] = coded.terms([ctx[sampled[res]]]) * self.size
        return columns

    def solutions(self, ctx, store) -> Iterator[FrozenBindings]:
        """rdflib's solution of each group, binding its counts, its folded
        aggregates and the SAMPLEs of its keys. Each count and each computed
        number becomes the literal rdflib makes of it before rdflib reads a
        solution: in one pass over the groups, the literals cost less than
        made one per solution, between rdflib's steps over it. Equal numbers
        share one literal, as an aggregate folded once for two names binds
        (vortex-rdflib#117)."""
        counted = {n: Literal(n) for column in self.counts.values() for n in set(column)}
        numbers = [t for column in self.folded.values() for t in column if isinstance(t, TermView)]
        made = {number: folding._number_literal(number) for number in dict.fromkeys(numbers)}
        columns = {res: [counted[n] for n in column] for res, column in self.counts.items()}
        for res, var in self.samples:
            codes = self.keys.get(var)
            columns[res] = [ctx[var]] * self.size if codes is None else _key_terms(store, codes)
        folded = {
            res: [made[term] if isinstance(term, TermView) else term for term in column]
            for res, column in self.folded.items()
        }

        def solutions() -> Iterator[FrozenBindings]:
            for i in range(self.size):
                row = {res: column[i] for res, column in columns.items()}
                for res, column in folded.items():
                    if column[i] is not None:
                        row[res] = column[i]
                yield FrozenBindings(ctx, row)

        return solutions()


def _key_terms(store, codes: list) -> list:
    """The term of each of ``codes``, a group key's, ``None`` for ``None``."""
    cached = store._prime_decode_cache([c for c in codes if c is not None and c >= 0])
    foreign = store._terms().foreign
    return [None if c is None else cached[c] if c >= 0 else foreign[c] for c in codes]


class _TermCodes:
    """The codes of an aggregate's terms, each term's looked up once
    (``blocks._constant_codes``): a term the dictionary does not hold gets a
    negative code, and one rdflib would not carry as the dictionary's term
    refuses (``NotImplementedError``). A computed number, a SUM's or an
    AVG's term view, is looked up by its literal's spelling without the
    literal being made (``blocks._number_codes``, vortex-rdflib#111)."""

    __slots__ = ("_store", "_codes", "_numbers")

    def __init__(self, store) -> None:
        self._store = store
        self._codes: dict = {}
        self._numbers: dict[int, int] = {}

    def terms(self, terms: list) -> list:
        """The code of each of ``terms``, ``None`` for ``None``."""
        codes = self._codes
        missing = [t for t in dict.fromkeys(terms) if t is not None and t not in codes]
        if missing:
            numbers = [t for t in missing if isinstance(t, TermView)]
            others = [t for t in missing if not isinstance(t, TermView)]
            store = self._store
            codes.update(zip(numbers, blocks._number_codes(store, numbers), strict=True))
            codes.update(zip(others, blocks._constant_codes(store, others), strict=True))
        return [None if t is None else codes[t] for t in terms]

    def numbers(self, counts: list[int]) -> list:
        """The code of each of ``counts``, as an ``xsd:integer``."""
        numbers = self._numbers
        missing = [n for n in dict.fromkeys(counts) if n not in numbers]
        if missing:
            found = blocks._constant_codes(self._store, [Literal(n) for n in missing])
            numbers.update(zip(missing, found, strict=True))
        return [numbers[n] for n in counts]


def _encoded_again(store, codes: set) -> dict:
    """The code each of ``codes`` that a decode and an encode may move has
    once its term is encoded again (``blocks._constant_codes``): a
    literal's, whose lexical form rdflib normalizes as it decodes it
    (``"01"^^xsd:integer`` reads as ``"1"``), and a negative one's, whose
    term the dictionary may hold. An IRI's and a blank node's are their
    own: the dictionary holds each spelling once, as the term spells it."""
    low, high = store._opened().codes.kind_ranges.range(LITERAL)
    moved = [c for c in codes if c is not None and (c < 0 or low <= c < high)]
    if not moved:
        return {}
    cached = store._prime_decode_cache([c for c in moved if c >= 0])
    foreign = store._terms().foreign
    terms = [cached[c] if c >= 0 else foreign[c] for c in moved]
    return dict(zip(moved, blocks._constant_codes(store, terms), strict=True))
