"""What a query learns about terms, kept for that query alone.

Evaluating a query over a :class:`~vortex_rdflib.store.VortexRdflibStore`
decodes term codes to rdflib terms, gives the query's constants outside the
dictionary negative codes, and asks whether a blank node names a graph of the
file. Each answer is reused for the rest of the query and dropped with it, so
a long-running process does not grow with the number of queries it answers.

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
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from rdflib.term import Node

from .terms import TermView, term_of

if TYPE_CHECKING:
    from .cancel import CancelToken
    from .trace import QueryTrace


class ForeignTerms(dict):
    """The terms of a query that the dictionary lacks, a constant of its own
    or a value it computed, by the negative code that stands for each
    (``QueryTerms.foreign``). A term has one code whether the query met it
    written or computed it: ``codes`` gives a term view's, and ``views`` is
    its inverse. The rdflib term itself is made the first time something
    reads it, and only then (vortex-rdflib#111)."""

    __slots__ = ("codes", "views")

    def __init__(self) -> None:
        super().__init__()
        self.codes: dict[TermView, int] = {}
        self.views: dict[int, TermView] = {}

    def __missing__(self, code: int) -> Node:
        term = self[code] = term_of(self.views[code])
        return term

    def code(self, view: TermView) -> int:
        """The code of the term of ``view``, a new one for a new term."""
        code = self.codes.get(view)
        if code is None:
            code = self.codes[view] = -1 - len(self.codes)
            self.views[code] = view
        return code


class QueryTerms:
    """One query's term state over one store.

    ``decode`` maps codes to the rdflib terms they decode to, and ``encode``
    the spellings of the query's pattern terms to their codes (``None`` for
    one no quad holds, ``pushdown.matching._coded``); ``foreign`` maps the
    negative codes of the terms the dictionary lacks, query constants and
    computed values, to their terms, and back (:class:`ForeignTerms`);
    ``blank_graphs`` says, per
    blank-node spelling, whether the file holds a graph by that name;
    ``values`` holds, per expression of one variable the fast route computes
    (by ``filters.exprs.value_key``), its value at each code it was
    computed for, which every FILTER operand and aggregate argument of that
    expression reads (``filters._code_env``, ``pushdown.folding._arguments``).
    """

    __slots__ = (
        "decode",
        "encode",
        "foreign",
        "blank_graphs",
        "values",
    )

    def __init__(self) -> None:
        self.decode: dict[int, Node] = {}
        self.encode: dict[str, int | None] = {}
        self.foreign = ForeignTerms()
        self.blank_graphs: dict[str, bool] = {}
        self.values: dict[tuple, dict] = {}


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
    (``pushdown.blocks._solve_subselect``); the plans of its computed
    values, each made once (``pushdown.computed.plan``); and the time it runs
    at (:func:`now`), ``None`` until something asks for it."""

    __slots__ = (
        "_by_store",
        "bnodes",
        "cancel",
        "trace",
        "subselects",
        "twins",
        "tables",
        "plans",
        "now",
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
        self.now: datetime | None = None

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
        self.now = None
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


def now() -> datetime:
    """The time of the current query, in UTC: one for all of it, whenever it
    is asked for (§17.4.5.1); of the call itself outside any query."""
    scope = _CURRENT.get()
    if scope is None:
        return datetime.now(UTC)
    if scope.now is None:
        scope.now = datetime.now(UTC)
    return scope.now
