"""The rows of an aggregate, grouped and counted a column of codes at a time
by vortex-rdf's kernels (vortex-rdflib#69), whatever body its block has: a
join's columns, the rows of an OPTIONAL or a VALUES, a join's pieces."""

from array import array

import pyoxigraph
import pytest
from rdflib import Graph, Literal, URIRef
from rdflib.namespace import XSD
from tests.support import run, store_file, typed

from vortex_rdflib import VortexRdflibStore, register_sparql_pushdown
from vortex_rdflib.pushdown import grouping, relation
from vortex_rdflib.settings import SETTINGS

EX = "http://ex.org/"
PREFIXES = f"PREFIX xsd: <{XSD}> PREFIX ex: <{EX}> "


def _lines(things: int = 12) -> list[str]:
    """``things`` things, each in two of four groups (``ex:in``) and with
    four numbers of few (``ex:m``); every second one has a number
    (``ex:q``)."""
    lines = []
    for i in range(things):
        thing = f"<{EX}h{i}>"
        lines += [f"{thing} <{EX}in> <{EX}g{(i + j) % 4}> .\n" for j in range(2)]
        lines += [f"{thing} <{EX}m> {typed(str((i + j) % 7), 'integer')} .\n" for j in range(4)]
        if i % 2:
            lines.append(f"{thing} <{EX}q> {typed(str(i % 5), 'integer')} .\n")
    return lines


@pytest.fixture(scope="module")
def grouped(tmp_path_factory) -> tuple[Graph, pyoxigraph.Store]:
    """The same statements in a store of the plugin's and in Oxigraph's."""
    lines = _lines()
    graph = Graph(store=VortexRdflibStore(store_file(tmp_path_factory.mktemp("groups"), lines)))
    store = pyoxigraph.Store()
    store.load("".join(lines).encode(), pyoxigraph.RdfFormat.N_TRIPLES)
    return graph, store


def _term(term):
    """A term of either engine as the two compare: a number's datatype and
    value, any other term's string."""
    if term is None:
        return None
    if isinstance(term, Literal):
        return str(term.datatype), float(term)
    if isinstance(term, URIRef):
        return str(term)
    if isinstance(term, pyoxigraph.Literal):
        return term.datatype.value, float(term.value)
    return term.value


def _oxigraph(store: pyoxigraph.Store, sparql: str) -> list:
    solutions = store.query(PREFIXES + sparql)
    assert isinstance(solutions, pyoxigraph.QuerySolutions)
    names = [v.value for v in solutions.variables]
    return _sorted(tuple(_term(row[name]) for name in names) for row in solutions)


def _sorted(rows) -> list:
    return sorted(rows, key=repr)


#: Each body of a block, as the pattern and the settings that give it.
BODIES = {
    "columns": ("?h ex:m ?v ; ex:in ?g", {}),
    "rows": ("?h ex:in ?g OPTIONAL { ?h ex:q ?v }", {}),
    "pieces": ("?h ex:m ?v ; ex:in ?g", {"pair_budget": 0, "piece_rows": 5}),
}

#: What is read of each group.
READ = {
    "rows": "(COUNT(*) AS ?a)",
    "bound": "(COUNT(?v) AS ?a) (COUNT(?h) AS ?b)",
    "terms": "(COUNT(DISTINCT ?v) AS ?a) (COUNT(DISTINCT ?h) AS ?b)",
    "distinct rows": "(COUNT(DISTINCT *) AS ?a)",
    "folds": "(SUM(?v) AS ?a) (AVG(?v) AS ?b) (COUNT(*) AS ?c)",
    "distinct folds": "(SUM(DISTINCT ?v) AS ?a) (AVG(DISTINCT ?v) AS ?b)",
}


@pytest.mark.parametrize("read", list(READ))
@pytest.mark.parametrize("keys", ["", "?g", "?g ?h"], ids=["no key", "one key", "two keys"])
@pytest.mark.parametrize("body", list(BODIES))
def test_no_row_is_read_one_by_one(grouped, monkeypatch, body, keys, read):
    """Each group is Oxigraph's, and its rows were never Python's: they are
    grouped, counted and gathered as columns."""
    graph, store = grouped
    pattern, settings = BODIES[body]
    if body == "rows" and "folds" in read:
        # Over an unbound value the engines depart (docs/pushdown.md).
        pattern += " FILTER(BOUND(?v))"
    select = f"SELECT {keys} {READ[read]} WHERE {{ {pattern} }}"
    sparql = f"{select} GROUP BY {keys}" if keys else select
    register_sparql_pushdown()
    for name, value in settings.items():
        monkeypatch.setattr(SETTINGS, name, value)
    bodies: list = []
    original = grouping._aggregate_rows

    def watched(ctx, store, rel, *args):
        [held] = [kind for kind in ("rows", "cols", "pieces") if getattr(rel, kind) is not None]
        bodies.append("columns" if held == "cols" else held)
        with monkeypatch.context() as patched:
            patched.setattr(relation, "_code_rows", None)
            patched.setattr(relation, "_cols_to_rows", None)
            return original(ctx, store, rel, *args)

    monkeypatch.setattr(grouping, "_aggregate_rows", watched)
    rows = run(graph, PREFIXES + sparql)
    assert bodies == [body]
    assert _sorted(tuple(map(_term, row)) for row in rows) == _oxigraph(store, sparql)


#: Single-precision sums depend on the order: 2^24 + 1 is 2^24 there.
_FLOATS = ["16777216", "1", "1", "-16777216", "1", "0.25", "1", "3"]


def test_a_group_of_two_spellings_of_its_key_folds_its_rows_in_order(tmp_path):
    """``01`` and ``1`` are one term to rdflib, so their rows are one group
    (:mod:`vortex_rdflib.pushdown.aliasing`): its values fold in the order of
    the rows, as any group's do."""
    lines = []
    for i, value in enumerate(_FLOATS * 3):
        lines.append(f"<{EX}s{i:02}> <{EX}p> {typed(value, 'float')} .\n")
        lines.append(f"<{EX}s{i:02}> <{EX}k> {typed(('1', '01')[i % 2], 'integer')} .\n")
    graph = Graph(store=VortexRdflibStore(store_file(tmp_path, lines)))
    register_sparql_pushdown()
    held, first = array("f", [0.0]), None
    for _, value in graph.query(PREFIXES + "SELECT ?k ?v WHERE { ?s ex:p ?v ; ex:k ?k }"):
        held[0] += float(value)
        first = value if first is None else first
    sparql = "SELECT (SUM(?v) AS ?a) (SAMPLE(?v) AS ?b) WHERE { ?s ex:p ?v ; ex:k ?k } GROUP BY ?k"
    [(total, sampled)] = run(graph, PREFIXES + sparql)
    assert array("f", [float(total)]) == held
    assert sampled == first
