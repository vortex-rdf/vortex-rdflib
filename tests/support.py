"""What the test modules share: running a query both ways, reading the
query trace, spies over the native store and its dictionary, building
small stores, and FILTER expressions as rdflib's parser builds them."""

import json
import weakref

import vortex_rdf
from rdflib import Dataset, Graph, Variable
from rdflib.plugins.sparql.algebra import translateQuery
from rdflib.plugins.sparql.parser import parseQuery
from rdflib.plugins.sparql.sparql import QueryContext
from vortex_rdf import U64Column, serialize_rdf

from vortex_rdflib import (
    VortexRdflibStore,
    register_sparql_pushdown,
    trace,
    unregister_sparql_pushdown,
)
from vortex_rdflib.filters import native
from vortex_rdflib.open_file import Codes
from vortex_rdflib.terms import KindRanges

XSD = "http://www.w3.org/2001/XMLSchema#"


def row_key(row):
    # rdflib's term ordering is not total (NaN literals), so sort on the
    # N-Triples spellings, which is.
    return tuple("" if term is None else term.n3() for term in row)


def run(graph, sparql):
    """A query's answer in a comparable form: the ASK boolean, or the
    solution rows as a sorted multiset."""
    result = graph.query(sparql)
    if result.type == "ASK":
        return result.askAnswer
    return sorted((tuple(row) for row in result), key=row_key)


def run_ordered(graph, sparql):
    """The solution rows in the order the query produced them."""
    return [tuple(row) for row in graph.query(sparql)]


def both_ways(graph, sparql, runner=run):
    """The answer with the pushdown and under rdflib's default evaluator."""
    register_sparql_pushdown()
    with_pushdown = runner(graph, sparql)
    try:
        unregister_sparql_pushdown()
        without_pushdown = runner(graph, sparql)
    finally:
        register_sparql_pushdown()
    return with_pushdown, without_pushdown


def trace_events(text: str) -> list[dict]:
    """The query-trace events printed to ``text`` (captured stderr)."""
    prefix = trace.PREFIX
    return [
        json.loads(line[len(prefix) :]) for line in text.splitlines() if line.startswith(prefix)
    ]


def file_codes(store) -> Codes:
    """The term codes of the file ``store`` has open; it reads them."""
    codes = store._opened().codes
    assert codes is not None
    return codes


def spelled(graph, term):
    """A native call's pattern term as its N-Triples spelling: a code (the
    pushdown sends each bound position as one) decoded through the store's
    dictionary, a spelling or ``None`` as it is."""
    return file_codes(graph.store).spelling(term) if isinstance(term, int) else term


def kind_ranges(store) -> KindRanges:
    """The term kinds' code ranges of the file ``store`` has open."""
    return file_codes(store).kind_ranges


def is_graph_name_check(args) -> bool:
    """Whether a native count is the store's own question whether a bare
    Graph's blank-node label names a graph of the file
    (`VortexRdflibStore._blank_graph_n3`, once per query): bookkeeping, not
    what a query plan costs."""
    return (
        len(args) == 4
        and args[:3] == (None, None, None)
        and isinstance(args[3], str)
        and args[3].startswith("_:")
    )


class CountingTermDict:
    """A TermDict stand-in that counts the codes the pushdown decodes."""

    def __init__(self, inner):
        self._inner = inner
        self.decoded = 0

    def decode(self, code):
        self.decoded += 1
        return self._inner.decode(code)

    def decode_many(self, codes):
        codes = list(codes)
        self.decoded += len(codes)
        return self._inner.decode_many(codes)

    def __getattr__(self, name):
        return getattr(self._inner, name)


def counting_term_dict(graph) -> CountingTermDict:
    """Install the counter over the store's term dictionary."""
    graph.store._union_has_repeats()  # the file's one-time bookkeeping is not a query's cost
    counting = CountingTermDict(file_codes(graph.store).term_dict)
    file_codes(graph.store).term_dict = counting
    return counting


class CountingNative:
    """A VortexRdfStore stand-in that counts the counts and matches the
    pushdown asks for — each probe of a batch call is one. ``count_calls``
    lists the pattern and limit of each plain ``count_quads`` call."""

    def __init__(self, inner):
        self._inner = inner
        self.counts = 0
        self.matches = 0
        self.batches = 0
        self.count_calls: list[tuple[tuple, int | None]] = []

    def count_quads(self, *args, **kwargs):
        if not is_graph_name_check(args):
            self.counts += 1
            self.count_calls.append((args, kwargs.get("limit")))
        return self._inner.count_quads(*args, **kwargs)

    def match_codes(self, *args, **kwargs):
        self.matches += 1
        return self._inner.match_codes(*args, **kwargs)

    def count_quads_many(self, probes, **options):
        self.counts += len(probes)
        self.batches += 1
        return self._inner.count_quads_many(probes, **options)

    def match_codes_many(self, probes, **options):
        self.matches += len(probes)
        self.batches += 1
        return self._inner.match_codes_many(probes, **options)

    def __getattr__(self, name):
        return getattr(self._inner, name)


def counting_native(graph) -> CountingNative:
    """Install the counter. The store's own graph-name check is not counted
    (`is_graph_name_check`): it is not what a query plan costs."""
    graph.store._union_has_repeats()  # the file's one-time bookkeeping is not a query's cost
    native = CountingNative(graph.store._opened().native)
    graph.store._opened().native = native
    return native


def store_file(tmp_path, lines, name="data", indexes=()) -> str:
    tmp_path.mkdir(parents=True, exist_ok=True)
    source = tmp_path / f"{name}.nt"
    source.write_text("".join(lines), encoding="utf-8")
    out = tmp_path / f"{name}.vortex"
    serialize_rdf(str(source), str(out), layout="dictionary", indexes=list(indexes))
    return str(out)


def products_file(tmp_path, n=200, indexes=()) -> str:
    """`n` products, each with an integer price, a label in English or
    French, and a type; product 0 is the reference the band queries use."""
    lines = []
    for i in range(n):
        s = f"<http://ex.org/p{i}>"
        lines.append(f'{s} <http://ex.org/price> "{(i * 37) % 1000}"^^<{XSD}integer> .\n')
        lines.append(f'{s} <http://ex.org/label> "product {i}"@{"en" if i % 2 else "fr"} .\n')
        lines.append(f"{s} <http://ex.org/type> <http://ex.org/Product> .\n")
    return store_file(tmp_path, lines, "products", indexes)


def captured_trace(capsys) -> list[dict]:
    return [
        json.loads(line[len(trace.PREFIX) :])
        for line in capsys.readouterr().err.splitlines()
        if line.startswith(trace.PREFIX)
    ]


def left_to_rdflib(trace: list[dict]) -> list[str]:
    """The nodes the hook leaves to rdflib, in order: those it hands back, and
    each ``AggregateJoin`` whose groups rdflib's aggregates fold."""
    return [
        "AggregateJoin" if event["event"] == "groups_over_rdflib_rows" else event["algebra_node"]
        for event in trace
        if event["event"] in ("eval_part_fallback", "groups_over_rdflib_rows")
    ]


def native_call_events(trace, operation) -> list[dict]:
    return [
        e for e in trace if e["event"] == "native_call_complete" and e["operation"] == operation
    ]


class _Chunks:
    """An iterator the spy handed out, counting in ``pulls[slot]`` the chunks
    pulled from it: those of ``match_code_chunks`` or of
    ``match_column_chunks``."""

    def __init__(self, inner, pulls: list[int]):
        self._inner = inner
        self._pulls = pulls
        self._slot = len(pulls)
        pulls.append(0)

    def __iter__(self):
        return self

    def __next__(self):
        chunk = next(self._inner)
        self._pulls[self._slot] += 1
        return chunk


class NativeSpy:
    """The native store with every call recorded by name. The chunk
    iterators ``match_code_chunks`` and ``match_column_chunks`` return count
    their pulls (``pulls``) and are watched by weak references (``feeds``),
    so a test sees whether they were released."""

    def __init__(self, inner):
        self._inner = inner
        self.calls: list[tuple[str, dict]] = []
        self.args: list[tuple] = []
        self.pulls: list[int] = []
        self.feeds: list[weakref.ref] = []

    def __len__(self):
        return len(self._inner)

    def __getattr__(self, name):
        attribute = getattr(self._inner, name)
        if not callable(attribute):
            return attribute

        def call(*args, **kwargs):
            if not (name == "count_quads" and is_graph_name_check(args)):
                self.calls.append((name, kwargs))
                self.args.append(args)
            result = attribute(*args, **kwargs)
            if name in ("match_code_chunks", "match_column_chunks") and result is not None:
                result = _Chunks(result, self.pulls)
                self.feeds.append(weakref.ref(result))
            return result

        return call

    def names(self) -> list[str]:
        return [name for name, _ in self.calls]


def native_spy(graph) -> NativeSpy:
    graph.store._union_has_repeats()  # the file's one-time bookkeeping is not a query's cost
    spy = NativeSpy(graph.store._opened().native)
    graph.store._opened().native = spy
    return spy


V = Variable("v")


W = Variable("w")


def typed(lexical: str, datatype: str) -> str:
    return f'"{lexical}"^^<{XSD}{datatype}>'


PREFIXES = (
    f"PREFIX xsd: <{XSD}> PREFIX rdf: <http://www.w3.org/1999/02/22-rdf-syntax-ns#> "
    "PREFIX ex: <http://ex.org/> "
)


def filter_expr(sparql_expr: str):
    query = translateQuery(
        parseQuery(f"{PREFIXES}SELECT * WHERE {{ ?s ?p ?v FILTER({sparql_expr}) }}")
    )
    node = query.algebra.p.p
    assert node.name == "Filter"
    return node.expr


# rdflib's own contexts always carry an initBindings mapping; an unbound
# variable is looked up there last (Graph.query defaults it to {}).
CTX = QueryContext(graph=Graph(), initBindings={})


class StandInPredicate:
    """vortex-rdf's ``TermPredicate`` on a binding without one (0.16): its
    arguments, readable as the binding's are, for a :class:`RecordingTermDict`
    to answer ``filter_codes_all`` with (:func:`conjunction`). It checks
    nothing: a predicate vortex-rdf refuses fails the call, not its
    construction, and the whole call is then left to the Python routes."""

    __slots__ = ("arg", "as_str", "case", "flags", "kind")

    def __init__(self, kind, arg, *, flags="", case=None, as_str=False):
        self.kind, self.arg, self.flags, self.case, self.as_str = kind, arg, flags, case, as_str


def predicates_together(monkeypatch) -> None:
    """Decide a variable's ``filter_codes`` predicates together
    (``filters.native.AllOf``): with vortex-rdf's ``TermPredicate`` where the
    binding has ``filter_codes_all`` (0.17), else with a
    :class:`StandInPredicate`, which a :class:`RecordingTermDict` answers
    (:func:`filter_spy`)."""
    binding = getattr(vortex_rdf, "TermPredicate", None)
    monkeypatch.setattr(native, "TERM_PREDICATE", binding or StandInPredicate)


def predicates_one_by_one(monkeypatch) -> None:
    """Decide each ``filter_codes`` predicate in a call of its own, as on a
    binding without ``filter_codes_all`` (vortex-rdf 0.16)."""
    monkeypatch.setattr(native, "TERM_PREDICATE", None)


def _predicate_call(predicate) -> tuple:
    """A ``TermPredicate`` as a recorded call: ``(kind, arg, options)``."""
    options = {"flags": predicate.flags, "case": predicate.case, "as_str": predicate.as_str}
    return predicate.kind, predicate.arg, options


def conjunction(dictionary, predicates, codes) -> tuple:
    """``filter_codes_all``'s answer from one ``filter_codes`` call per
    predicate: the codes every predicate passes, and the codes that none
    fails and one leaves undecided, each a ``U64Column``."""
    every = set(memoryview(codes).cast("Q").tolist())
    passed, failed = set(every), set()
    for kind, arg, options in map(_predicate_call, predicates):
        yes, maybe = dictionary.filter_codes(kind, arg, codes, **options)
        yes = set(memoryview(yes).cast("Q").tolist())
        passed &= yes
        failed |= every - yes - set(memoryview(maybe).cast("Q").tolist())
    return U64Column(sorted(passed)), U64Column(sorted(every - passed - failed))


class RecordingTermDict:
    """A TermDict that records every filter_codes call as ``(kind, arg,
    options, candidate codes)`` and every filter_codes_all call in
    ``batches``, as ``(predicates, candidate codes)``, each predicate
    ``(kind, arg, options)`` (or refuses every argument, with ``refuse``). On
    a binding without filter_codes_all (vortex-rdf 0.16) it answers one as
    the calls one by one do (:func:`conjunction`)."""

    def __init__(self, inner, refuse: bool = False):
        self._inner = inner
        self.refuse = refuse
        self.calls: list[tuple] = []
        self.batches: list[tuple] = []

    @property
    def sent(self) -> list[list[int]]:
        """The candidate codes of each filter_codes call."""
        return [codes for _, _, _, codes in self.calls]

    def filter_codes(self, kind, arg, codes, **options):
        self.calls.append((kind, arg, options, memoryview(codes).cast("Q").tolist()))
        if self.refuse:
            raise ValueError(f"refused: {kind} {arg}")
        return self._inner.filter_codes(kind, arg, codes, **options)

    def filter_codes_all(self, predicates, codes):
        predicates = list(predicates)
        calls = [_predicate_call(predicate) for predicate in predicates]
        self.batches.append((calls, memoryview(codes).cast("Q").tolist()))
        if self.refuse:
            raise ValueError(f"refused: {calls}")
        answer = getattr(self._inner, "filter_codes_all", None)
        if answer is None:
            return conjunction(self._inner, predicates, codes)
        return answer(predicates, codes)

    def __getattr__(self, name):
        return getattr(self._inner, name)


def outcome(graph, sparql):
    """The answer, or the exception rdflib raises — a NaN double against a
    decimal raises `decimal.InvalidOperation` in rdflib's own comparator,
    and the pushdown, which leaves that value to rdflib, raises it too."""
    try:
        return run(graph, sparql)
    except Exception as error:  # noqa: BLE001 - the exception is the answer
        return type(error)


def predicate_calls(spy: RecordingTermDict) -> list[tuple]:
    """The ``filter_codes`` calls that evaluate a predicate, without the two
    checks a numeric one makes around its call (``filters.native.evaluate``):
    the lookup of the xsd:float codes before it, which go to the Python routes,
    and, after an ordering, ``num_ne`` (and ``num_eq``) over the codes it
    passed, which keep only the numbers."""
    calls: list[tuple] = []
    for call in spy.calls:
        kind, arg = call[0], call[1]
        if kind == "datatype" and arg == XSD + "float":
            continue
        ordering = calls and calls[-1][0] in ("num_lt", "num_le", "num_gt", "num_ge")
        if ordering and kind in ("num_ne", "num_eq") and arg == calls[-1][1]:
            continue
        calls.append(call)
    return calls


def filter_spy(graph) -> RecordingTermDict:
    """Record every ``filter_codes`` and ``filter_codes_all`` call the
    store's dictionary receives."""
    spy = RecordingTermDict(file_codes(graph.store).term_dict)
    file_codes(graph.store).term_dict = spy
    return spy


def three_predicate_graph(
    tmp_path, q_subject: str, q_value, n: int = 50, r_per_subject: int = 2, graph_name=None
) -> Graph:
    """`n` subjects `s{i}` with an integer `p` of `i` and `r_per_subject`
    `r` values each (`r{j}` for every `j` congruent to `i` mod `n`), plus `n`
    integer `q` values `q_value(i)` on subjects `{q_subject}{i}`. `r` is
    counted above `p` and `q`, so the planner joins it last. With
    `graph_name` every statement is in that named graph, over a Dataset."""
    end = " .\n" if graph_name is None else f" <{graph_name}> .\n"
    lines = []
    for i in range(n):
        q = f'"{q_value(i)}"^^<{XSD}integer>'
        lines.append(f'<http://ex.org/s{i}> <http://ex.org/p> "{i}"^^<{XSD}integer>{end}')
        lines.append(f"<http://ex.org/{q_subject}{i}> <http://ex.org/q> {q}{end}")
    for j in range(r_per_subject * n):
        lines.append(f'<http://ex.org/s{j % n}> <http://ex.org/r> "r{j}"{end}')
    source = tmp_path / ("data.nt" if graph_name is None else "data.nq")
    source.write_text("".join(lines), encoding="utf-8")
    out = tmp_path / "data.vortex"
    if graph_name is None:
        serialize_rdf(str(source), str(out), layout="dictionary")
        return Graph(store=VortexRdflibStore(str(out)))
    serialize_rdf(str(source), str(out), layout="dictionary", format="nquads")
    return Dataset(store=VortexRdflibStore(str(out)), default_union=True)
