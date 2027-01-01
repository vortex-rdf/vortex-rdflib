"""What a query learns about terms, kept for that query alone.

Evaluating a query over a :class:`~vortex_rdflib.store.VortexRdflibStore`
decodes term codes to rdflib terms, classifies typed literals for term
aliasing, gives the query's constants outside the dictionary negative codes,
and asks whether a blank node names a graph of the file. Each answer is
reused for the rest of the query and dropped with it, so a long-running
process does not grow with the number of queries it answers.

The scope is a :class:`~contextvars.ContextVar`. The pushdown hook opens one
at the top of every query — the query node rdflib offers it first, see
``pushdown.hook._eval_scoped`` — and makes it current around every step of a lazy
result, so it covers the iteration too; it is cleared once the last solution
is produced or the result is closed. A query run while another is evaluated
(an application's SPARQL function can run one) gets a scope of its own: the
scope keeps the blank-node map that rdflib's contexts of one query
evaluation share (``QueryContext.bnodes``), and a node offered with another
map opens another scope (vortex-rdflib#108). A call outside any query
(rdflib's ``Store.triples()`` API, ``len()``) gets fresh state for that call
alone.
"""

from collections.abc import Callable, MutableMapping
from contextvars import ContextVar, Token
from typing import TYPE_CHECKING

from rdflib.term import Literal, Node

if TYPE_CHECKING:
    from .cancel import CancelToken
    from .terms import TermView
    from .trace import QueryTrace


class ForeignTerms(dict):
    """The term of each negative code of a query (``QueryTerms.foreign``),
    which stands for a term the dictionary lacks. A computed number given
    its code by its value (``store._number_code``) keeps, in ``views``, the
    term view of the literal rdflib makes of it
    (``filters.values.written_number``), which a FILTER reads; that literal
    is made the first time something reads the code's term, and only then
    (vortex-rdflib#111)."""

    __slots__ = ("views",)

    def __init__(self) -> None:
        super().__init__()
        self.views: dict[int, TermView] = {}

    def __missing__(self, code: int) -> Literal:
        view = self.views[code]
        term = self[code] = Literal(view.lex, datatype=view.dt)
        return term


class QueryTerms:
    """One query's term state over one store.

    ``decode`` maps codes to the rdflib terms they decode to, and ``encode``
    the spellings of the query's pattern terms to their codes (``None`` for
    one no quad holds, ``pushdown.matching._coded``); ``alias_*`` are
    the literal codes classified for term aliasing (``pushdown.aliasing._alias_codes``):
    every code looked at, the code representing each typed term built, and
    the codes whose term another code represents; ``foreign`` maps the
    negative codes of the terms the dictionary lacks, query constants and
    computed numbers, to their terms (:class:`ForeignTerms`), and
    ``foreign_codes`` and ``foreign_numbers`` map them back: a literal a
    computed number can be, typed ``xsd:integer``, ``xsd:decimal``,
    ``xsd:float`` or ``xsd:double``, by its lexical form and datatype, so
    that it has one code whether the query met it as a term or computed it,
    and every other term by itself; ``blank_graphs`` says, per
    blank-node spelling, whether the file holds a graph by that name;
    ``values`` holds, per expression of one variable the fast route computes
    (by ``filters.exprs.value_key``), its value at each code it was
    computed for, which every FILTER operand and aggregate argument of that
    expression reads (``filters._code_env``, ``pushdown.aggregate._arguments``);
    ``numbers`` holds, per such expression that casts its variable's string
    to a float or a double, its number at each code whose string is a plain
    numeral, read in one batch with no term view (``filters.operand_numbers``),
    which a FILTER over rows and a SUM or AVG read in place of its value.
    """

    __slots__ = (
        "decode",
        "encode",
        "alias_classified",
        "alias_firsts",
        "alias_reps",
        "foreign",
        "foreign_codes",
        "foreign_numbers",
        "blank_graphs",
        "values",
        "numbers",
    )

    def __init__(self) -> None:
        self.decode: dict[int, Node] = {}
        self.encode: dict[str, int | None] = {}
        self.alias_classified: set[int] = set()
        self.alias_firsts: dict[Node, int] = {}
        self.alias_reps: dict[int, int] = {}
        self.foreign = ForeignTerms()
        self.foreign_codes: dict[Node, int] = {}
        self.foreign_numbers: dict[tuple[str, str], int] = {}
        self.blank_graphs: dict[str, bool] = {}
        self.values: dict[tuple, dict] = {}
        self.numbers: dict[tuple, dict] = {}

    def foreign_count(self) -> int:
        """How many negative codes the query has given: each stands for one
        key of ``foreign_codes`` or of ``foreign_numbers``. ``foreign`` holds
        no literal of a computed number until something reads it."""
        return len(self.foreign_codes) + len(self.foreign_numbers)

    def next_foreign_code(self) -> int:
        """The negative code a term the dictionary lacks gets next."""
        return -1 - self.foreign_count()


class QueryScope:
    """The term state of one query, per store it reads (one, in practice);
    the blank-node map of its evaluation's contexts, which tells it from a
    query run while it is evaluated; the query's cancel token
    (``cancel.cancel_scope``), ``None`` for a query started outside a block;
    its trace (:mod:`vortex_rdflib.trace`), ``None`` for a query not traced;
    the solutions of its sub-SELECTs, each solved once per active graph
    (``pushdown.subselect._eval_multiset``), and listed per query evaluation
    and active graph for a sub-SELECT alike to take
    (``pushdown.subselect._Solved.share``); the tables of those that are
    leaves of a block, each made once per active graph
    (``pushdown.blocks._solve_subselect``); and the plans of its computed
    numbers, each made once (``pushdown.computed.plan``)."""

    __slots__ = (
        "_by_store",
        "bnodes",
        "cancel",
        "trace",
        "subselects",
        "twins",
        "tables",
        "plans",
        "__weakref__",
    )

    def __init__(self) -> None:
        self._by_store: dict[int, tuple[object, QueryTerms]] = {}
        self.bnodes: MutableMapping | None = None
        self.cancel: CancelToken | None = None
        self.trace: QueryTrace | None = None
        self.subselects: dict[tuple, object] = {}
        self.twins: dict[tuple, tuple] = {}
        self.tables: dict[tuple, object] = {}
        self.plans: dict[int, tuple] = {}

    def terms(self, store) -> QueryTerms:
        entry = self._by_store.get(id(store))
        if entry is None or entry[0] is not store:
            entry = self._by_store[id(store)] = (store, QueryTerms())
        return entry[1]

    def clear(self) -> None:
        """Drop everything the query learned, its blank-node map, its cancel
        token and its trace."""
        self._by_store.clear()
        self.bnodes = None
        self.subselects.clear()
        self.twins.clear()
        self.tables.clear()
        self.plans.clear()
        self.cancel = None
        self.trace = None


_CURRENT: ContextVar[QueryScope | None] = ContextVar("vortex_rdflib_query_scope", default=None)


# The scope of the query being evaluated, or ``None`` outside one (``current``);
# make ``scope`` the current query's, answering the token that ``leave`` takes
# to restore the previous one (``enter``). The context variable's own
# methods, so a native call or a loop that reads, enters or leaves per row
# pays no Python frame for any of them.
current: Callable[[], QueryScope | None] = _CURRENT.get
enter: Callable[[QueryScope], Token] = _CURRENT.set
leave: Callable[[Token], None] = _CURRENT.reset


def terms_for(store) -> QueryTerms:
    """``store``'s term state in the current query, or fresh state for a
    call outside any query."""
    scope = _CURRENT.get()
    return QueryTerms() if scope is None else scope.terms(store)
