"""An aggregate's answer, a column a variable (:class:`Answer`), and what is
made of it: rdflib's solutions, or the codes a sub-SELECT or a ``HAVING``
reads.
"""

from collections.abc import Iterator, Sequence
from dataclasses import dataclass, field

from rdflib.plugins.sparql.sparql import FrozenBindings
from rdflib.term import Literal, Variable

from ..filters import numeric
from ..terms import term_of, view_of
from . import blocks


@dataclass(slots=True)
class Answer:
    """An aggregate's ``size`` groups, answered: each column holds an entry a
    group, in order, by the variable it answers.

    ``counts`` holds each COUNT (``res``), an int a group; ``folded`` the
    term view of each other aggregate, ``None`` where it is unbound, whose
    rdflib term only :meth:`solutions` makes (vortex-rdflib#111). ``keys``
    holds the codes of each GROUP BY variable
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
        binds in each group, in order, ``None`` unbound: its term's
        (:class:`_TermCodes`). A SAMPLE of a key binds the key's code, and
        one of a variable the block does not bind the context's term. Only
        the aggregates of ``results`` are coded: a ``HAVING`` reads some
        (vortex-rdflib#117)."""
        coded = _TermCodes(store)
        sampled = {res: var for res, var in self.samples if res in results}
        columns: dict = {}
        for res in results:
            if res in self.counts:
                columns[res] = coded.numbers(self.counts[res])
            elif res in self.folded:
                columns[res] = coded.views(self.folded[res])
            elif sampled[res] in self.keys:
                columns[res] = self.keys[sampled[res]]
            else:
                term = ctx[sampled[res]]
                columns[res] = coded.views([None if term is None else view_of(term)]) * self.size
        return columns

    def solutions(self, ctx, store) -> Iterator[FrozenBindings]:
        """rdflib's solution of each group, binding its counts, its folded
        aggregates and the SAMPLEs of its keys. Each count and each folded
        value becomes an rdflib term before rdflib reads a solution: in one
        pass over the groups, the terms cost less than made one per solution,
        between rdflib's steps over it. Equal values share one term, as an
        aggregate folded once for two names binds (vortex-rdflib#117)."""
        counted = {n: Literal(n) for column in self.counts.values() for n in set(column)}
        views = {view for column in self.folded.values() for view in column}
        made = {view: None if view is None else term_of(view) for view in views}
        columns: dict[Variable, list] = {
            res: [counted[n] for n in column] for res, column in self.counts.items()
        }
        for res, var in self.samples:
            codes = self.keys.get(var)
            columns[res] = [ctx[var]] * self.size if codes is None else _key_terms(store, codes)
        folded = {res: [made[view] for view in column] for res, column in self.folded.items()}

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
    """The codes of an aggregate's values, each value's looked up once
    (``blocks._view_codes``): one the dictionary does not hold gets a negative
    code, without its rdflib term being made (vortex-rdflib#111)."""

    __slots__ = ("_store", "_codes", "_numbers")

    def __init__(self, store) -> None:
        self._store = store
        self._codes: dict = {None: None}
        self._numbers: dict[int, int] = {}

    def views(self, views: list) -> list:
        """The code of each of ``views``, ``None`` for ``None``."""
        codes = self._codes
        missing = [view for view in dict.fromkeys(views) if view not in codes]
        codes.update(zip(missing, blocks._view_codes(self._store, missing), strict=True))
        return [codes[view] for view in views]

    def numbers(self, counts: list[int]) -> list:
        """The code of each of ``counts``, as an ``xsd:integer``."""
        numbers = self._numbers
        missing = [n for n in dict.fromkeys(counts) if n not in numbers]
        views = [numeric.number_term((numeric.INTEGER_RANK, n)) for n in missing]
        numbers.update(zip(missing, blocks._view_codes(self._store, views), strict=True))
        return [numbers[n] for n in counts]
