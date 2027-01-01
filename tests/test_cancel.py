"""A query's cancel token (``cancel_scope``): a query started inside the
block checks it before every native call, before each answer of a batch and
each chunk of a match it pulls, and in the loops between calls — a streamed
join's pieces, the rows rdflib finishes, the slices and decode chunks of the
rows it yields — so ``token.cancel()``, from any thread, stops it with
``Cancelled`` at the next of these; a native call that has begun runs to its
end. The token is the query's own: its lazy results keep it after the block,
and a query started outside a block has none, whatever another query's token
did."""

import pickle
import threading
from collections.abc import Callable
from typing import Any

import pytest
from rdflib import Dataset, Graph, URIRef
from rdflib.graph import DATASET_DEFAULT_GRAPH_ID
from tests.support import native_spy, run, spelled, trace_events
from vortex_rdf import serialize_rdf

import vortex_rdflib.pushdown as pd
from vortex_rdflib import (
    Cancelled,
    CancelToken,
    VortexRdflibStore,
    cancel_scope,
    register_sparql_pushdown,
)
from vortex_rdflib.settings import SETTINGS

EX = "http://ex/"
_PREFIX = f"PREFIX : <{EX}> "

#: The subjects `s{i}`, each with one `p`, `q` and `u` object and `FANOUT`
#: `r` objects.
SUBJECTS = 120
FANOUT = 3

#: The anchor's two `link` rows, of 202: the step probes `link` per row of
#: the relation, each probe binding the subject.
PROBED = _PREFIX + 'SELECT ?a ?s WHERE { ?a :anchor "yes" . ?a :link ?s }'
#: The anchor's two linked subjects, then their `r` rows: 360 rows against
#: the relation's two, so the last step probes `r` once per row, binding the
#: subject.
PROBED_TWICE = _PREFIX + 'SELECT ?s ?z WHERE { ?a :anchor "yes" . ?a :link ?s . ?s :r ?z }'
#: `s0`'s `p` object against the 120 `p` rows: a probe would bind only the
#: object and scan the store, so the step keep-scans.
KEEP_SCANNED = _PREFIX + "SELECT ?x ?f WHERE { :s0 :p ?x . ?f :p ?x }"
#: One `q` row per `p` row: at a budget of 0 the step streams, the matched
#: `q` rows fed through the grouped `p` rows in slices.
PAIRED = _PREFIX + "SELECT ?s ?x ?y WHERE { ?s :p ?x . ?s :q ?y }"
#: `FANOUT` `r` rows per `p` row: at a budget of 0 the step streams the `r`
#: pattern from chunks of its match.
FANNED = _PREFIX + "SELECT ?s ?x ?z WHERE { ?s :p ?x . ?s :r ?z }"
#: Three patterns of one row per subject: at a budget of 0 no second step
#: fits, so rdflib finishes the last two per row of the first (tier 3).
TIERED = _PREFIX + "SELECT ?s ?x ?y ?v WHERE { ?s :p ?x . ?s :q ?y . ?s :u ?v }"
#: Three picked subjects, each probed for its `r` objects with a point
#: lookup: with every probe batched (`SETTINGS.batch_every_probe`), one
#: batch of matches.
OPTIONAL_PROBED = _PREFIX + "SELECT ?s ?z WHERE { :c1 :pick ?s OPTIONAL { ?s :r ?z } }"
#: Three picked `r` objects, each probed for the subjects that have it with
#: an existence count that scans the store: one batch of counts.
EXISTS_PROBED = _PREFIX + "SELECT ?z WHERE { :c0 :pick ?z FILTER EXISTS { ?f :r ?z } }"
#: One pattern's existence: a count capped at one row.
ASK = _PREFIX + "ASK { ?s :p ?x }"


def _statements() -> str:
    lines = []
    for i in range(SUBJECTS):
        lines.append(f"<{EX}s{i}> <{EX}p> <{EX}x{i}> .")
        lines.append(f"<{EX}s{i}> <{EX}q> <{EX}y{i}> .")
        lines.append(f"<{EX}s{i}> <{EX}u> <{EX}v{i}> .")
        lines += [f"<{EX}s{i}> <{EX}r> <{EX}z{i}-{j}> ." for j in range(FANOUT)]
    lines.append(f'<{EX}a0> <{EX}anchor> "yes" .')
    lines += [f"<{EX}a0> <{EX}link> <{EX}s{i}> ." for i in range(2)]
    lines += [f"<{EX}b{i}> <{EX}link> <{EX}s{i % SUBJECTS}> ." for i in range(200)]
    lines += [f"<{EX}c0> <{EX}pick> <{EX}z{i}-0> ." for i in range(3)]
    lines += [f"<{EX}c1> <{EX}pick> <{EX}s{i}> ." for i in range(3)]
    return "\n".join(lines) + "\n"


@pytest.fixture(scope="module")
def cancel_vortex(tmp_path_factory):
    d = tmp_path_factory.mktemp("cancel")
    nt = d / "cancel.nt"
    nt.write_text(_statements(), encoding="utf-8")
    out = d / "cancel.vortex"
    serialize_rdf(str(nt), str(out), layout="dictionary")
    return out


@pytest.fixture(params=[False, True], ids=["file", "mem"])
def graph(cancel_vortex, request):
    return Graph(store=VortexRdflibStore(str(cancel_vortex), in_memory=request.param))


@pytest.fixture
def mem_graph(cancel_vortex):
    return Graph(store=VortexRdflibStore(str(cancel_vortex), in_memory=True))


def _store_calls(graph) -> None:
    """The store's own native calls: ``triples()`` over a pattern and over a
    ground triple, under the union and in the default graph, and a view's
    graphs and size."""
    store = graph.store
    p, s0, x0 = URIRef(f"{EX}p"), URIRef(f"{EX}s0"), URIRef(f"{EX}x0")
    default = Graph(store=store, identifier=DATASET_DEFAULT_GRAPH_ID)
    assert len(list(store.triples((None, p, None)))) == SUBJECTS
    assert len(list(store.triples((s0, p, x0)))) == 1
    assert len(list(store.triples((s0, p, x0), default))) == 1
    assert len(list(store.contexts())) == 1
    assert len(Graph(store=store, identifier=URIRef(f"{EX}g"))) == 0


def _call(name: str, *terms: str, **keywords) -> Callable[[str, tuple, dict], bool]:
    """A test of a native call: its name, the first terms of its pattern (as
    spelled, :func:`_spelled`), and keywords it carries with these values (any
    value for ``...``)."""

    def test(called: str, args: tuple, kwargs: dict) -> bool:
        return (
            called == name
            and args[: len(terms)] == terms
            and all(
                key in kwargs and (value is ... or kwargs[key] == value)
                for key, value in keywords.items()
            )
        )

    return test


#: Per shape: the query it runs (or the store calls), the settings it runs
#: under, and a test that only a native call the shape exists for passes: a
#: probe binding the anchor, a keyed match, a chunked match, rdflib's read of
#: the last pattern for a row, a batch of matches, a batch of counts that
#: scan, sent in two calls, and a ground triple's count in the default graph.
SHAPES = {
    "probe-join": (PROBED, {}, _call("match_codes", f"<{EX}a0>", f"<{EX}link>")),
    "keep-scan": (KEEP_SCANNED, {}, _call("match_codes", keep=...)),
    "stream": (FANNED, {"pair_budget": 0, "piece_rows": 50}, _call("match_code_chunks")),
    "tier3": (TIERED, {"pair_budget": 0}, _call("match_codes", f"<{EX}s0>", f"<{EX}u>")),
    "batched-matches": (OPTIONAL_PROBED, {"batch_every_probe": True}, _call("match_codes_many")),
    "batched-counts": (EXISTS_PROBED, {"scan_batch": 2}, _call("count_quads_many")),
    "store": (
        _store_calls,
        {"triples_chunk_rows": 50},
        _call("count_quads", f"<{EX}s0>", f"<{EX}p>", f"<{EX}x0>", ""),
    ),
}

#: The shapes only a file-backed store makes.
_FILE_ONLY = frozenset({"batched-matches"})


class _Steps:
    """The native store, each step it takes recorded in ``steps`` — a call,
    and a pull of an iterator one returned — and ``token`` cancelled once
    step ``last`` has ended, where there is one."""

    def __init__(self, inner, token: Any = None, last: int | None = None):
        self._inner = inner
        self._token = token
        self._last = last
        self.steps: list[tuple[str, tuple, dict]] = []

    def __len__(self):
        return len(self._inner)

    def _take(self, step, name: str, args: tuple = (), kwargs: dict | None = None):
        kwargs = kwargs or {}
        self.steps.append((name, args, kwargs))
        last = len(self.steps) == self._last
        try:
            return step(*args, **kwargs)
        finally:
            if last:
                self._token.cancel()

    def _pulls(self, name: str, iterator):
        while True:
            try:
                item = self._take(iterator.__next__, f"{name}.next")
            except StopIteration:
                return
            yield item

    def __getattr__(self, name):
        attribute = getattr(self._inner, name)
        if not callable(attribute):
            return attribute

        def call(*args, **kwargs):
            result = self._take(attribute, name, args, kwargs)
            return self._pulls(name, result) if hasattr(result, "__next__") else result

        return call


def _steps(graph, work, token=None, last=None) -> list[tuple[str, tuple, dict]]:
    """The native steps of a shape's work (:class:`_Steps`), run to its end,
    or under ``token`` to the ``Cancelled`` it raises."""
    opened = graph.store._opened()
    inner = opened.native
    watched = opened.native = _Steps(inner, token, last)
    try:
        if token is None:
            work(graph)
        else:
            with cancel_scope(token), pytest.raises(Cancelled):
                work(graph)
    finally:
        opened.native = inner
    return watched.steps


def _spelled(graph, step: tuple[str, tuple, dict]) -> tuple[str, tuple, dict]:
    """A one-shot call with the codes of its pattern spelled (the pushdown
    sends each bound term as its code), for a shape's test to read; a batch
    call and a pull as they are."""
    name, args, kwargs = step
    if name in ("count_quads_many", "match_codes_many"):
        return step
    return name, tuple(spelled(graph, term) for term in args), kwargs


@pytest.mark.parametrize("shape", list(SHAPES))
def test_a_cancel_stops_before_the_next_native_step(graph, monkeypatch, shape):
    """Every native call is a check point, and so is every pull of a batch's
    answers or a match's chunks, whatever the store's residency: cancelled
    while one runs, which runs to its end, the query raises ``Cancelled``
    before the next. No call is given the token."""
    sparql, settings, own = SHAPES[shape]
    if shape in _FILE_ONLY and graph.store.in_memory:
        pytest.skip("in memory no point lookup is batched")
    for name, value in settings.items():
        monkeypatch.setattr(SETTINGS, name, value)
    monkeypatch.setattr(pd.probes, "_disk_reads", lambda: 0)  # every run sends the same calls
    register_sparql_pushdown()
    work = sparql if callable(sparql) else lambda graph: run(graph, sparql)
    work(graph)  # what the store keeps of a file is read once: its graphs, its repeats
    steps = _steps(graph, work)
    of_shape = [n for n, step in enumerate(steps, 1) if own(*_spelled(graph, step))]
    assert of_shape, steps
    assert not [step for step in steps if "cancel" in step[2]]
    names = [name for name, _, _ in steps]
    tried = {1, 2, len(steps) // 2, len(steps) - 1, *of_shape[:2]} - {len(steps)}
    for last in sorted(tried):
        taken = _steps(graph, work, CancelToken(), last)
        assert [name for name, _, _ in taken] == names[:last]


def test_a_token_stays_cancelled():
    token = CancelToken()
    assert token.cancelled is False
    token.cancel()
    token.cancel()
    assert token.cancelled is True


def test_cancelled_reaches_another_process():
    """A pool of processes hands the exception of a query it runs back
    pickled."""
    raised = pickle.loads(pickle.dumps(Cancelled()))
    assert type(raised) is Cancelled and str(raised) == str(Cancelled()) != ""


@pytest.mark.parametrize("in_memory", [False, True], ids=["file", "mem"])
@pytest.mark.parametrize(
    ("sparql", "node"), [(TIERED, "Project"), (ASK, "AskQuery")], ids=["batch", "count"]
)
def test_a_cancelled_token_stops_the_query_at_its_first_call(
    cancel_vortex, monkeypatch, capsys, in_memory, sparql, node
):
    """A token cancelled before the query starts stops it before its first
    native call: the three-pattern block's planning counts, one batch, or
    ASK's count. ``Cancelled`` reaches the caller, the node being planned
    traces ``eval_part_cancelled``, and rdflib is not handed the node."""
    store = VortexRdflibStore(str(cancel_vortex), in_memory=in_memory)
    graph = Dataset(store=store, default_union=True)
    register_sparql_pushdown()
    spy = native_spy(graph)
    token = CancelToken()
    token.cancel()
    monkeypatch.setenv("VORTEX_RDF_TRACE_QUERY", "1")
    capsys.readouterr()
    with cancel_scope(token), pytest.raises(Cancelled):
        graph.query(sparql)
    events = trace_events(capsys.readouterr().err)
    assert spy.calls == []
    assert [(e["event"], e["algebra_node"]) for e in events if "algebra_node" in e] == [
        ("eval_part_start", node),
        ("eval_part_cancelled", node),
    ]


def _one_row_pieces(monkeypatch) -> None:
    """Tier 1 with a piece per row, the first decoded alone: a budget of 0,
    slices and chunks of one row, and a first decode chunk of one row, so a
    pull past the first row asks for the next piece."""
    monkeypatch.setattr(SETTINGS, "pair_budget", 0)
    monkeypatch.setattr(SETTINGS, "piece_rows", 1)
    monkeypatch.setattr(SETTINGS, "chunk_start", 1)


class _Groups:
    """A ``CodeGroups`` whose gathers are recorded in ``gathers``; the first
    one calls ``during`` before it gathers."""

    def __init__(self, inner, gathers: list, during):
        self._inner = inner
        self._gathers = gathers
        self._during = during

    def __len__(self):
        return len(self._inner)

    def count(self, column):
        return self._inner.count(column)

    def gather(self, column, left_columns, right_columns):
        self._gathers.append(len(column))
        if self._during is not None and len(self._gathers) == 1:
            self._during()
        return self._inner.gather(column, left_columns, right_columns)


def _watch_gathers(monkeypatch, during=None) -> list:
    """The gathers of every streamed join step, recorded as they are made
    (see :class:`_Groups`)."""
    gathers: list = []
    gather_pieces = pd.streaming._gather_pieces

    def watched(groups, fed, key, grouped, order):
        groups = _Groups(groups, gathers, during)
        return gather_pieces(groups, fed, key, grouped, order)  # ty: ignore[invalid-argument-type]

    monkeypatch.setattr(pd.streaming, "_gather_pieces", watched)
    return gathers


@pytest.mark.parametrize("sparql", [PAIRED, FANNED], ids=["slices", "chunks"])
def test_cancel_from_another_thread_stops_a_stream(mem_graph, monkeypatch, sparql):
    """A streamed join, its token cancelled from another thread once the
    first row is read, raises ``Cancelled`` at the next pull, before the
    next piece is gathered: the slices' piece loop checks the token, and so
    does a chunk pull."""
    _one_row_pieces(monkeypatch)
    gathers = _watch_gathers(monkeypatch)
    register_sparql_pushdown()
    token = CancelToken()
    with cancel_scope(token):
        rows = iter(mem_graph.query(sparql))
        assert next(rows)
        canceller = threading.Thread(target=token.cancel)
        canceller.start()
        canceller.join()
        with pytest.raises(Cancelled):
            next(rows)
    assert gathers == [1]


@pytest.mark.parametrize("sparql", [PAIRED, FANNED], ids=["slices", "chunks"])
def test_a_cancel_during_a_gather_stops_at_the_next_piece(mem_graph, monkeypatch, sparql):
    """A cancel that lands inside a gather lets that gather finish, and its
    row is read; the stream stops before the next piece, and no other
    gather is made."""
    token = CancelToken()
    _one_row_pieces(monkeypatch)
    gathers = _watch_gathers(monkeypatch, during=token.cancel)
    register_sparql_pushdown()
    with cancel_scope(token):
        rows = iter(mem_graph.query(sparql))
        assert next(rows)
        assert token.cancelled
        with pytest.raises(Cancelled):
            next(rows)
    assert gathers == [1]


#: Per case: the query, its pair budget (the default for ``None``), whether
#: the token is cancelled once the first row is read or while the first
#: piece of a streamed join is gathered, the rows read before ``Cancelled``,
#: and the rows of each piece gathered.
_WITHIN_A_CHUNK = {
    "probed-rows": (PROBED_TWICE, None, "read", 2, []),
    "piece": (PAIRED, 60, "read", 2, [60]),
    "piece-slice": (PAIRED + " OFFSET 1", 60, "gather", 0, [60]),
}


@pytest.mark.parametrize("case", list(_WITHIN_A_CHUNK))
def test_a_cancel_stops_the_rows_within_one_decode_chunk(mem_graph, monkeypatch, case):
    """Rows are decoded two, then eight at a time, and a columnar body is
    read in slices of those sizes. A probe join's six rows, and a streamed
    join's two pieces of 60 rows (a budget of 60 halves its 120 pairs), are
    read one row at a time: cancelled once the first row is read, the query
    delivers the rest of that decode chunk and stops before the next one,
    inside the first piece. Past an ``OFFSET 1`` the first decode chunk ends
    inside the first piece's second slice: cancelled while that piece is
    gathered, the query stops at the end of the piece's first slice, before
    any row."""
    sparql, budget, when, read_before, gathered = _WITHIN_A_CHUNK[case]
    if budget is not None:
        monkeypatch.setattr(SETTINGS, "pair_budget", budget)
    monkeypatch.setattr(SETTINGS, "chunk_start", 2)
    monkeypatch.setattr(SETTINGS, "chunk_max", 8)
    token = CancelToken()
    gathers = _watch_gathers(monkeypatch, during=token.cancel if when == "gather" else None)
    register_sparql_pushdown()
    read = 0
    with cancel_scope(token):
        rows = iter(mem_graph.query(sparql))
        with pytest.raises(Cancelled):
            for _ in rows:
                read += 1
                if when == "read":
                    token.cancel()
    assert read == read_before
    assert gathers == gathered


def test_the_token_is_the_query_s_own(graph, monkeypatch):
    """Query A, started inside ``cancel_scope``, keeps its token for the rows
    read after the block. Query B, run on the same thread while A is half
    read and once A's token is cancelled, has no token outside a block and
    its own fresh one inside one, and completes both times; A's next pull
    stops."""
    _one_row_pieces(monkeypatch)
    register_sparql_pushdown()
    token = CancelToken()
    with cancel_scope(token):
        rows = iter(graph.query(PAIRED))
    assert next(rows)
    token.cancel()
    assert len(run(graph, PAIRED)) == SUBJECTS
    with cancel_scope(CancelToken()):
        assert len(run(graph, PAIRED)) == SUBJECTS
    with pytest.raises(Cancelled):
        next(rows)


def test_tier3_rows_stop_on_cancel(mem_graph, monkeypatch):
    """rdflib finishes the last two patterns per row of the first (tier 3 at
    a budget of 0), each row making one solution. Cancelled once the first
    solution is read, the query stops at the next row of the relation,
    which rdflib never extends."""
    monkeypatch.setattr(SETTINGS, "pair_budget", 0)
    extended = []
    eval_bgp = pd.solutions.evalBGP

    def watched(ctx, bgp):
        extended.append(len(bgp))
        return eval_bgp(ctx, bgp)

    monkeypatch.setattr(pd.solutions, "evalBGP", watched)
    register_sparql_pushdown()
    token = CancelToken()
    with cancel_scope(token):
        rows = iter(mem_graph.query(TIERED))
        assert next(rows)
        token.cancel()
        with pytest.raises(Cancelled):
            next(rows)
    assert extended == [2]


class _CancelAfter:
    """The native store, recording in ``selected`` each call ``when`` selects
    as it is made, and cancelling ``token`` once the first has returned: a
    cancel that lands while a call runs lets it finish."""

    def __init__(self, inner, token, when):
        self._inner = inner
        self._token = token
        self._when = when
        self.selected: list[tuple] = []

    def __getattr__(self, name):
        attribute = getattr(self._inner, name)
        if not callable(attribute):
            return attribute

        def call(*args, **kwargs):
            selected = self._when(name, args)
            if selected:
                self.selected.append(args)
            result = attribute(*args, **kwargs)
            if selected:
                self._token.cancel()
            return result

        return call


def test_probes_stop_on_cancel(mem_graph):
    """A probe step whose token is cancelled during its first probe makes no
    other: the next probe checks the token before its call, and
    ``Cancelled`` ends the planning."""
    register_sparql_pushdown()
    token = CancelToken()
    native = _CancelAfter(
        mem_graph.store._opened().native,
        token,
        lambda name, args: (
            name == "match_codes"
            and args[0] is not None
            and spelled(mem_graph, args[1]) == f"<{EX}r>"
        ),
    )
    mem_graph.store._union_has_repeats()  # the file's one-time bookkeeping is not a query's cost
    mem_graph.store._opened().native = native
    with cancel_scope(token), pytest.raises(Cancelled):
        mem_graph.query(PROBED_TWICE)
    assert len(native.selected) == 1


def test_a_cancel_stops_a_chunked_triples_read_at_its_next_pull(graph, monkeypatch):
    """A pattern read in chunks keeps the token it started with: once the
    token is cancelled, after the block too, the read yields the rest of the
    chunk it holds and raises ``Cancelled`` at its next pull."""
    monkeypatch.setattr(SETTINGS, "triples_chunk_rows", 7)
    token = CancelToken()
    with cancel_scope(token):
        rows = graph.store.triples((None, URIRef(f"{EX}p"), None))
        next(rows)
    token.cancel()
    read = 1
    with pytest.raises(Cancelled):
        for _ in rows:
            read += 1
    assert read <= 7 < SUBJECTS  # one chunk's rows, not the pattern's


S0, P, X0 = URIRef(f"{EX}s0"), URIRef(f"{EX}p"), URIRef(f"{EX}x0")


@pytest.mark.parametrize(
    ("pattern", "in_default_graph", "call"),
    [
        ((None, P, None), False, "match_codes"),
        ((S0, P, X0), False, "match_codes"),
        ((S0, P, X0), True, "count_quads"),
        ((S0, None, None), False, "match_codes"),
    ],
    ids=["scan", "ground", "ground-in-one-graph", "subject-bound"],
)
def test_a_read_of_triples_checks_the_token(graph, pattern, in_default_graph, call):
    """A ``triples()`` read started inside ``cancel_scope`` goes through
    while the token stands, and once it is cancelled raises ``Cancelled``
    before any native call."""
    store = graph.store
    context = Graph(store=store, identifier=DATASET_DEFAULT_GRAPH_ID) if in_default_graph else None
    spy = native_spy(graph)
    token = CancelToken()
    with cancel_scope(token):
        assert list(store.triples(pattern, context))
        token.cancel()
        with pytest.raises(Cancelled):
            list(store.triples(pattern, context))
    assert spy.names() == [call]


@pytest.fixture(scope="module")
def default_vortex(tmp_path_factory):
    """This module's statements in the Default layout: with no dictionary the
    store reads through ``match_column_chunks``."""
    d = tmp_path_factory.mktemp("cancel-default")
    nt = d / "cancel.nt"
    nt.write_text(_statements(), encoding="utf-8")
    out = d / "cancel-default.vortex"
    serialize_rdf(str(nt), str(out), layout="default")
    return out


@pytest.mark.parametrize("in_memory", [False, True], ids=["file", "mem"])
@pytest.mark.parametrize(
    "read",
    [
        lambda store: list(store.triples((None, P, None))),
        lambda store: list(store.triples((S0, P, X0))),
        lambda store: list(store.contexts((None, P, None))),
    ],
    ids=["pattern", "ground", "contexts"],
)
def test_the_string_fallback_checks_the_token(default_vortex, in_memory, read):
    """A store without the code path reads through ``match_column_chunks``:
    inside ``cancel_scope`` a read goes through, and once the token is
    cancelled the next raises ``Cancelled`` before the native call."""
    graph = Graph(store=VortexRdflibStore(str(default_vortex), in_memory=in_memory))
    spy = native_spy(graph)
    token = CancelToken()
    with cancel_scope(token):
        assert read(graph.store)
        token.cancel()
        with pytest.raises(Cancelled):
            read(graph.store)
    assert spy.names() == ["match_column_chunks"]


@pytest.mark.parametrize("in_memory", [False, True], ids=["file", "mem"])
def test_a_query_over_the_string_fallback_stops_on_cancel(default_vortex, in_memory):
    """Without the code path rdflib evaluates the query, reading the second
    pattern once per row of the first through ``triples()``. Cancelled once
    the first row is read, the query stops at the next read."""
    graph = Graph(store=VortexRdflibStore(str(default_vortex), in_memory=in_memory))
    register_sparql_pushdown()
    token = CancelToken()
    with cancel_scope(token):
        rows = iter(graph.query(_PREFIX + "SELECT ?s ?x WHERE { ?s :p ?o . ?x :p ?o }"))
        assert next(rows)
        token.cancel()
        with pytest.raises(Cancelled):
            next(rows)
