"""A query's cancel token.

``cancel_scope(token)`` gives the queries started inside it ``token``, a flag
any thread may set. A query keeps it in its scope (:mod:`.query_scope`), so
every step of its lazy result runs under it. The native boundary
(:mod:`.boundary`) checks it before each native call and before each pull of
an iterator one returned, and the loops between native calls check it per
step (:func:`check_cancelled`). A native call that has begun runs to its end.
"""

import contextlib
from collections.abc import Generator
from contextvars import ContextVar

from . import query_scope


class Cancelled(Exception):
    """What a query raises once its token is cancelled (:func:`cancel_scope`)."""

    def __init__(self, message: str = "cancelled through its CancelToken") -> None:
        super().__init__(message)


class CancelToken:
    """A flag that stops the queries run under it (:func:`cancel_scope`):
    ``cancel()``, from any thread, sets it for good, and ``cancelled`` tells
    whether it is set."""

    __slots__ = ("cancelled",)

    def __init__(self) -> None:
        self.cancelled = False

    def cancel(self) -> None:
        self.cancelled = True


#: The token :func:`cancel_scope` sets: a query started inside the block
#: keeps it in its scope (``QueryScope.cancel``), which every step of its
#: lazy result runs under; a call outside any query (``triples()``) reads it
#: here.
CANCEL_TOKEN: ContextVar[CancelToken | None] = ContextVar("vortex_rdflib_cancel", default=None)


@contextlib.contextmanager
def cancel_scope(token: CancelToken) -> Generator[CancelToken]:
    """Run the queries started inside the block under ``token``, which it
    yields.

    Such a query checks it before each call into vortex-rdf (a join's per-row
    probes are calls of their own), before each answer of a batch and each
    chunk of a match it pulls, and in the loops between calls: a streamed
    join's pieces, the rows rdflib finishes, and the slices and decode chunks
    of the rows it yields. So ``token.cancel()``, from any thread, stops the
    query with :class:`Cancelled` at the next of these, while it is planned
    or while its rows are read; a call that has begun runs to its end, and
    the rows already decoded, at most one decode chunk of 4,096, are
    delivered first. A query keeps the token it started with until its rows
    end, the rows read after the block included; a query started outside a
    block has none. A ``triples()`` iteration started inside the block checks
    the token too.
    """
    reset = CANCEL_TOKEN.set(token)
    try:
        yield token
    finally:
        CANCEL_TOKEN.reset(reset)


def check_cancelled() -> None:
    """Raise :class:`Cancelled` when the current query's cancel token — its
    scope's (:mod:`.query_scope`), or outside any query the one
    :func:`cancel_scope` set — is cancelled: the check made per step of a
    loop that makes no native call."""
    scope = query_scope.current()
    token = CANCEL_TOKEN.get() if scope is None else scope.cancel
    if token is not None and token.cancelled:
        raise Cancelled
