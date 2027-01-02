"""A chain of renames — ``Extend`` nodes whose expression is a variable, as
rdflib writes one for each projected aggregate and group key — applied by
the hook in one step (``renames._eval_renames``): every shape answers as it
does with the renames left to rdflib's ``evalExtend``, and as Oxigraph
does, and rdflib's ``evalExtend`` runs none of them."""

import pytest
from rdflib import Dataset, Literal, URIRef, Variable
from rdflib.plugins.sparql import evaluate
from rdflib.plugins.sparql.sparql import FrozenBindings, QueryContext
from tests import oracle
from tests.support import captured_trace
from vortex_rdf import serialize_rdf

from vortex_rdflib import VortexRdflibStore, register_sparql_pushdown
from vortex_rdflib.filters import compiler
from vortex_rdflib.pushdown import hook
from vortex_rdflib.pushdown.solutions import _Solution, _solution
from vortex_rdflib.settings import ALL_OPS, SETTINGS

EX = "http://ex/"
INT = "^^<http://www.w3.org/2001/XMLSchema#integer>"
DATA = f"""
<{EX}p1> <http://www.w3.org/1999/02/22-rdf-syntax-ns#type> <{EX}Product> .
<{EX}p1> <{EX}label> "one" .
<{EX}p2> <http://www.w3.org/1999/02/22-rdf-syntax-ns#type> <{EX}Product> .
<{EX}p2> <{EX}label> "two" .
<{EX}p3> <http://www.w3.org/1999/02/22-rdf-syntax-ns#type> <{EX}Product> .
<{EX}p3> <{EX}label> "three" .
<{EX}r1> <{EX}reviewFor> <{EX}p1> .
<{EX}r1> <{EX}rating> "4"{INT} .
<{EX}r1> <{EX}country> <{EX}de> .
<{EX}r2> <{EX}reviewFor> <{EX}p1> .
<{EX}r2> <{EX}rating> "5"{INT} .
<{EX}r2> <{EX}country> <{EX}fr> .
<{EX}r3> <{EX}reviewFor> <{EX}p2> .
<{EX}r3> <{EX}rating> "3"{INT} .
<{EX}r3> <{EX}country> <{EX}de> .
<{EX}r4> <{EX}reviewFor> <{EX}p2> .
<{EX}r4> <{EX}rating> "n/a" .
<{EX}r4> <{EX}country> <{EX}de> .
<{EX}r5> <{EX}reviewFor> <{EX}p3> .
<{EX}r5> <{EX}rating> "2"{INT} .
<{EX}r6> <{EX}reviewFor> <{EX}p1> <{EX}g1> .
<{EX}r6> <{EX}rating> "1"{INT} <{EX}g1> .
"""

PREFIX = f"PREFIX : <{EX}>\n"
REVIEWS = "?r :reviewFor ?product"

#: Shapes whose renames the hook applies, each chain in one step.
RENAMED = {
    "group-key-and-count": f"""SELECT ?product (COUNT(?r) AS ?n)
        WHERE {{ {REVIEWS} }} GROUP BY ?product""",
    "sum-that-errs": f"""SELECT ?product (SUM(?rating) AS ?total)
        WHERE {{ {REVIEWS} ; :rating ?rating }} GROUP BY ?product""",
    "optional-group-key": f"""SELECT ?country (COUNT(*) AS ?n)
        WHERE {{ {REVIEWS} OPTIONAL {{ ?r :country ?country }} }} GROUP BY ?country""",
    "missing-group-key": f"""SELECT ?missing (COUNT(*) AS ?n)
        WHERE {{ {REVIEWS} }} GROUP BY ?missing""",
    "having": f"""SELECT ?product (COUNT(?r) AS ?n)
        WHERE {{ {REVIEWS} }} GROUP BY ?product HAVING (COUNT(?r) > 1)""",
    "order-and-limit": f"""SELECT ?product (COUNT(?r) AS ?n)
        WHERE {{ {REVIEWS} }} GROUP BY ?product ORDER BY DESC(?n) ?product LIMIT 2""",
    "order-by-an-aggregate": f"""SELECT ?product (COUNT(?r) AS ?n)
        WHERE {{ {REVIEWS} }} GROUP BY ?product ORDER BY DESC(COUNT(?r)) ?product""",
    "distinct": f"""SELECT DISTINCT (COUNT(?r) AS ?n)
        WHERE {{ {REVIEWS} }} GROUP BY ?product""",
    "sub-select": f"""SELECT ?label ?n WHERE {{ ?product :label ?label
        {{ SELECT ?product (COUNT(?r) AS ?n) WHERE {{ {REVIEWS} }} GROUP BY ?product }} }}""",
    "aggregate-of-a-sub-select": f"""SELECT (MAX(?n) AS ?most) WHERE {{
        {{ SELECT ?product (COUNT(?r) AS ?n) WHERE {{ {REVIEWS} }} GROUP BY ?product }} }}""",
    "aliased-group-key": f"""SELECT (?product AS ?item) (COUNT(*) AS ?n)
        WHERE {{ {REVIEWS} }} GROUP BY ?product""",
    "alias-of-an-alias": f"""SELECT ?product (COUNT(*) AS ?n) (?n AS ?m)
        WHERE {{ {REVIEWS} }} GROUP BY ?product""",
    "over-nothing": """SELECT (COUNT(*) AS ?n) (SUM(?x) AS ?s) WHERE { ?a :nothing ?x }""",
    "named-graphs": f"""SELECT ?g ?product (COUNT(?r) AS ?n)
        WHERE {{ GRAPH ?g {{ {REVIEWS} }} }} GROUP BY ?g ?product""",
    "bind": """SELECT ?product ?name WHERE { ?product :label ?label BIND(?label AS ?name) }""",
}

XSD = "PREFIX xsd: <http://www.w3.org/2001/XMLSchema#>\n"

#: Shapes whose computed values the hook evaluates too, in the same step as
#: the renames around them. An error leaves the variable unbound.
COMPUTED = {
    "computed-alias": f"""SELECT ?product (COUNT(?r) + 1 AS ?m) (COUNT(?r) AS ?n)
        WHERE {{ {REVIEWS} }} GROUP BY ?product""",
    "ratio-of-aggregates": f"""SELECT ?product (SUM(?rating) / COUNT(?r) AS ?mean)
        WHERE {{ {REVIEWS} ; :rating ?rating }} GROUP BY ?product""",
    "float-ratio": f"""{XSD}SELECT ?product (xsd:float(COUNT(?r)) / 3 AS ?third)
        WHERE {{ {REVIEWS} }} GROUP BY ?product""",
    "float-over-zero": f"""{XSD}SELECT ?product (xsd:float(COUNT(?r)) / 0 AS ?inf)
        WHERE {{ {REVIEWS} }} GROUP BY ?product""",
    "integer-over-zero": f"""SELECT ?product (COUNT(?r) / 0 AS ?none)
        WHERE {{ {REVIEWS} }} GROUP BY ?product""",
    "bind-over-a-pattern": """SELECT ?r ?twice
        WHERE { ?r :rating ?rating BIND(?rating * 2 AS ?twice) }""",
    "bind-of-a-bind": """SELECT ?r ?twice ?more
        WHERE { ?r :rating ?rating BIND(?rating * 2 AS ?twice) BIND(?twice + 1 AS ?more) }""",
    "string-function": """SELECT ?product ?name
        WHERE { ?product :label ?label BIND(UCASE(?label) AS ?name) }""",
    "string-value": f"""SELECT ?product (STR(COUNT(?r)) AS ?n)
        WHERE {{ {REVIEWS} }} GROUP BY ?product""",
}

#: Computed shapes where rdflib's arithmetic is not SPARQL's
#: (docs/pushdown.md, "SPARQL semantics"): a product of integers and a
#: float quotient are decimals, and a float divided by zero an error.
NOT_RDFLIB = {"float-ratio", "float-over-zero", "bind-over-a-pattern", "bind-of-a-bind"}

#: Shapes where rdflib evaluates the ``Extend`` nodes named, outermost
#: first: a variable the ``Extend``'s pattern does not bind, a pattern
#: matched per solution, and a call that draws anew for each; the hook
#: applies the renames around them.
KEPT = {
    "bind-of-an-unbound-variable": (
        """SELECT ?product ?name WHERE { ?product :label ?label BIND(?nothing AS ?name) }""",
        ["name"],
    ),
    "exists": (
        """SELECT ?product ?first
        WHERE { ?product :label ?label BIND(EXISTS { ?product :label "one" } AS ?first) }""",
        ["first"],
    ),
    "drawn": (
        f"""SELECT ?product (COUNT(?r) AS ?n) (RAND() < 2 AS ?drawn)
        WHERE {{ {REVIEWS} }} GROUP BY ?product""",
        ["drawn"],
    ),
}

SHAPES = RENAMED | COMPUTED | {name: sparql for name, (sparql, _) in KEPT.items()}

#: Shapes where rdflib's translation is not SPARQL's: ``?n`` in ``(?n AS
#: ?m)`` is a SAMPLE over the group's rows, which never bind it.
NOT_SPARQL = {"alias-of-an-alias"}


@pytest.fixture(scope="module")
def quads_file(tmp_path_factory):
    directory = tmp_path_factory.mktemp("renames")
    source = directory / "data.nq"
    source.write_text(DATA, encoding="utf-8")
    path = directory / "data.vortex"
    serialize_rdf(str(source), str(path), layout="dictionary")
    return str(path)


@pytest.fixture
def rdflib_extends(monkeypatch) -> list:
    """The variables of the ``Extend`` nodes rdflib's own ``evalExtend``
    evaluates, in the order it is called."""
    calls: list = []
    plain = evaluate.evalExtend
    monkeypatch.setattr(
        evaluate, "evalExtend", lambda ctx, part: calls.append(str(part.var)) or plain(ctx, part)
    )
    return calls


def _dataset(path: str, in_memory: bool = False) -> Dataset:
    register_sparql_pushdown()
    return Dataset(store=VortexRdflibStore(path, in_memory=in_memory), default_union=False)


def _rows(dataset: Dataset, sparql: str, **bindings) -> list[tuple]:
    """The solutions as N-Triples spellings, ``""`` for unbound: in the
    query's order where it has an ORDER BY, sorted otherwise."""
    rows = [
        tuple("" if term is None else term.n3() for term in row)
        for row in dataset.query(PREFIX + sparql, initBindings=bindings or None)
    ]
    return rows if "ORDER BY" in sparql else sorted(rows)


@pytest.mark.parametrize("in_memory", [False, True], ids=["file", "mem"])
@pytest.mark.parametrize("name", [name for name in SHAPES if name not in NOT_RDFLIB])
def test_answers_as_with_rdflib_renaming(quads_file, monkeypatch, in_memory, name):
    dataset = _dataset(quads_file, in_memory)
    answer = _rows(dataset, SHAPES[name])
    monkeypatch.setattr(SETTINGS, "enabled_ops", ALL_OPS - {"Extend"})
    assert _rows(dataset, SHAPES[name]) == answer


@pytest.mark.parametrize("in_memory", [False, True], ids=["file", "mem"])
@pytest.mark.parametrize("name", [name for name in SHAPES if name not in NOT_SPARQL])
def test_answers_as_sparql_does(quads_file, in_memory, name):
    rows = _rows(_dataset(quads_file, in_memory), SHAPES[name])
    assert sorted(rows) == oracle.query_rows(DATA, PREFIX + SHAPES[name])


@pytest.mark.parametrize("name", list(RENAMED) + list(COMPUTED))
def test_rdflib_extends_nothing(quads_file, rdflib_extends, name):
    _rows(_dataset(quads_file), (RENAMED | COMPUTED)[name])
    assert rdflib_extends == []


@pytest.mark.parametrize("name", list(KEPT))
def test_rdflib_evaluates_only_what_is_no_rename(quads_file, rdflib_extends, name):
    sparql, evaluated = KEPT[name]
    _rows(_dataset(quads_file), sparql)
    assert rdflib_extends == evaluated


def test_a_number_that_draws_anew_is_drawn_per_solution(quads_file, rdflib_extends):
    """``RAND()`` draws a new number for each solution: rdflib evaluates the
    ``Extend``."""
    sparql = "SELECT ?r ?x WHERE { ?r :rating ?rating BIND(RAND() + 1 AS ?x) }"
    rows = _rows(_dataset(quads_file), sparql)
    assert len({x for _, x in rows}) == len(rows) > 1
    assert rdflib_extends == ["x"]


def test_computed_numbers_follow_the_fast_route_switch(quads_file, rdflib_extends, monkeypatch):
    """With the fast route switched off (``VORTEX_RDF_FILTER_FAST=0``),
    rdflib evaluates a computed value."""
    monkeypatch.setattr(SETTINGS, "fast_filters", False)
    _rows(_dataset(quads_file), COMPUTED["bind-over-a-pattern"])
    assert rdflib_extends == ["twice"]


def test_a_number_rdflib_extends_per_row_is_compiled_once(quads_file, monkeypatch):
    """rdflib evaluates a ``FILTER EXISTS`` pattern once per row, offering
    its ``Extend`` to the hook each time: the computed value is compiled
    once for the query, not once per row."""
    offered, compiled = [], []
    handle, compile_value = hook._HANDLERS["Extend"], compiler.compile_value
    monkeypatch.setitem(
        hook._HANDLERS,
        "Extend",
        lambda ctx, store, part: offered.append(part) or handle(ctx, store, part),
    )
    monkeypatch.setattr(
        compiler,
        "compile_value",
        lambda expr, *rest: compiled.append(expr) or compile_value(expr, *rest),
    )
    sparql = """SELECT ?r WHERE { ?r :rating ?rating
        FILTER EXISTS { ?r :rating ?v BIND(?v + 1 AS ?y) FILTER(?y > 3) } }"""
    assert _rows(_dataset(quads_file), sparql) == [(f"<{EX}r{i}>",) for i in (1, 2, 3)]
    assert len(offered) == 5
    assert len(compiled) == 1


def test_each_chain_is_one_step(quads_file, monkeypatch, capsys):
    """The trace reports each chain once, with its renames, its computed
    values and the solutions it extended: the group key and the count of
    each of the three products, with the ``+ 1`` or the ``STR`` among them;
    below rdflib's ``RAND()``, the two under it."""
    monkeypatch.setenv("VORTEX_RDF_TRACE_QUERY", "1")
    dataset = _dataset(quads_file)
    for sparql, expected in (
        (RENAMED["group-key-and-count"], [(2, 0, 3)]),
        (COMPUTED["computed-alias"], [(2, 1, 3)]),
        (COMPUTED["string-value"], [(1, 1, 3)]),
        (KEPT["drawn"][0], [(2, 0, 3)]),
    ):
        capsys.readouterr()
        _rows(dataset, sparql)
        events = [e for e in captured_trace(capsys) if e["event"] == "renames_complete"]
        assert [(e["renames"], e["computed"], e["rows"]) for e in events] == expected


@pytest.mark.parametrize(
    "bindings",
    [{"__agg_1__": Literal(7)}, {"total": Literal(9)}, {"product": URIRef(f"{EX}p2")}],
    ids=["a-rename-source", "a-rename-target", "a-group-key"],
)
def test_init_bindings_answer_as_with_rdflib_renaming(quads_file, monkeypatch, bindings):
    """rdflib reads a rename's source from the query's ``initBindings``
    where the solution does not bind it: ``SUM`` errs over ``p2``'s ratings,
    so ``__agg_1__`` reads 7 there."""
    dataset = _dataset(quads_file)
    sparql = RENAMED["sum-that-errs"]
    answer = _rows(dataset, sparql, **bindings)
    monkeypatch.setattr(SETTINGS, "enabled_ops", ALL_OPS - {"Extend"})
    assert _rows(dataset, sparql, **bindings) == answer


@pytest.mark.parametrize(
    "bindings",
    [{"k": Literal(10)}, {"__agg_1__": Literal(7)}, {"product": URIRef(f"{EX}p2")}],
    ids=["an-expression-variable", "an-aggregate", "a-group-key"],
)
def test_a_computed_number_reads_init_bindings_as_rdflib_does(quads_file, monkeypatch, bindings):
    """rdflib's ``evalExtend`` reads a variable the solution does not bind
    from the query's ``initBindings``: ``?k`` only there."""
    dataset = _dataset(quads_file)
    sparql = f"""SELECT ?product (COUNT(?r) + ?k AS ?m) WHERE {{ {REVIEWS} }} GROUP BY ?product"""
    answer = _rows(dataset, sparql, **bindings)
    monkeypatch.setattr(SETTINGS, "enabled_ops", ALL_OPS - {"Extend"})
    assert _rows(dataset, sparql, **bindings) == answer


def test_a_solution_projects_its_own_bindings():
    """``project`` keeps the projected variables' own bindings, ``None``
    included, as ``FrozenBindings.project`` does, and nothing from
    ``initBindings``; the projection is a :class:`_Solution` too."""
    x, y, z, w = (Variable(name) for name in "xyzw")
    ctx = QueryContext(initBindings={w: Literal("init")})
    bindings = {x: Literal(1), y: None, z: URIRef(f"{EX}z")}
    projected = _solution(ctx, dict(bindings)).project({x, y, w})
    expected = FrozenBindings(ctx, bindings).project({x, y, w})
    assert isinstance(projected, _Solution)
    assert list(projected._d.items()) == list(expected._d.items())
    assert projected.ctx is ctx
