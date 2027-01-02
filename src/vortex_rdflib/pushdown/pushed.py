"""What a FILTER hands down into a block (:class:`Pushed`): its conjuncts, into
the block it filters, or the codes of its rows, into the body of an EXISTS —
the contract between a FILTER and the scans, VALUES tables and joins below
it."""

from collections.abc import Mapping
from dataclasses import dataclass, replace
from types import MappingProxyType

from rdflib.term import Variable
from vortex_rdf import U64Column


@dataclass(frozen=True, slots=True, eq=False)
class Pushed:
    """What a FILTER hands down into a block: filter conjuncts and codes.

    ``per_var`` maps each variable to its single-variable conjuncts, for the
    scans and VALUES tables that bind it. ``tuples`` are the fast conjuncts
    over several variables, which a BGP that binds all of theirs may prune
    with mid-join (a pre-filter: the FILTER still applies them) or turn into
    restrictions of one pattern (:func:`.planner._specialize_tuple_conjuncts`): those
    every row the BGP yields passes, and its relation reports them
    (``Relation.applied``). ``views`` are the terms parsed for the tuple
    conjuncts, shared with the FILTER so none is decoded twice — the
    FILTER's own, held no longer than it runs.

    ``codes`` come from an EXISTS, into the block that is its body: the codes
    the rows it decides bind each variable the body shares with them to,
    ascending, where those rows are few (:func:`.blocks._apply_exists`). Each
    pattern below is matched for those codes alone, since a solution with
    another is looked up for none of the rows.

    They travel wherever the block solvers pass them — a group join's
    sides, an OPTIONAL's or a MINUS's left side, a GRAPH block — and never
    an OPTIONAL's or a MINUS's right side, where dropping a row would change
    the answer: a MINUS's gets :data:`NOTHING`, and an OPTIONAL's what of its
    own condition narrows a match.
    """

    per_var: Mapping = MappingProxyType({})
    tuples: tuple = ()
    views: dict | None = None
    codes: Mapping[Variable, U64Column] = MappingProxyType({})

    def without(self, applied: frozenset) -> "Pushed":
        """This, but without the tuple conjuncts ``applied`` holds: another
        block of the group has applied them already."""
        if not applied or not self.tuples:
            return self
        return replace(self, tuples=tuple(c for c in self.tuples if c not in applied))


#: Nothing pushed.
NOTHING = Pushed()
