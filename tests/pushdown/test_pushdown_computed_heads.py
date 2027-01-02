"""Computed values in the head (``head._eval_head``): a ``BIND`` or a
``SELECT`` expression, and an ``ORDER BY`` on an expression, over a block —
the shape of BSBM BI Q3, Q4 and Q8, a ratio
of two sub-SELECTs' aggregates ranked under a ``LIMIT``. Each shape answers
as Oxigraph does, in order; rdflib's ``evalExtend`` and ``evalOrderBy`` run
for none of them, and only the rows the ``LIMIT`` keeps have their values
made into terms."""

import pyoxigraph
import pytest
from rdflib import Dataset, Literal
from rdflib.plugins.sparql import evaluate
from tests.support import terms_made, typed
from vortex_rdf import serialize_rdf

from vortex_rdflib import VortexRdflibStore, register_sparql_pushdown
from vortex_rdflib.settings import ALL_OPS, SETTINGS

EX = "http://ex/"
XSD = "http://www.w3.org/2001/XMLSchema#"
USD = f"{EX}USD"


def _links(predicate: str, counts: dict) -> str:
    return "".join(
        f"<{EX}{predicate}-{product}-{i}> <{EX}{predicate}> <{EX}{product}> .\n"
        for product, n in counts.items()
        for i in range(n)
    )


#: Reviews this month (``:now``) and the month before (``:before``) per
#: product, as BI Q3 counts them: p1 and p6 tie at 3/2, p5 has none before.
DATA = (
    _links("now", {"p1": 3, "p2": 2, "p3": 5, "p4": 1, "p5": 2, "p6": 3})
    + _links("before", {"p1": 2, "p2": 3, "p3": 2, "p4": 3, "p6": 2})
    + "".join(
        f'<{EX}{s}> <{EX}v> "{v}"^^<{XSD}integer> .\n'
        for s, v in (("a", 2), ("b", 0), ("c", 4), ("d", 3))
    )
    + f'<{EX}e> <{EX}v> "x" .\n'
    + "".join(
        f'<{EX}o{i}> <{EX}price> "{price}"^^<{USD}> .\n'
        for i, price in enumerate(["103.82", "9.5", "12", "9.50", "1e2"])
    )
)

PREFIX = f"PREFIX : <{EX}> PREFIX xsd: <{XSD}>\n"

RATIO = """SELECT ?product (xsd:float(?nowCount) / ?beforeCount AS ?ratio) {
    { SELECT ?product (COUNT(?r) AS ?nowCount) { ?r :now ?product } GROUP BY ?product }
    { SELECT ?product (COUNT(?r) AS ?beforeCount) { ?r :before ?product }
      GROUP BY ?product HAVING (COUNT(?r) > 0) }
  }
  ORDER BY DESC(xsd:float(?nowCount) / ?beforeCount) ?product"""

#: Heads the hook answers whole, its computed numbers on the value layer.
TAKEN = {
    "ratio-top-three": RATIO + " LIMIT 3",
    "ratio-all": RATIO,
    "ratio-offset": RATIO + " LIMIT 2 OFFSET 2",
    "ascending-with-an-error": "SELECT ?s WHERE { ?s :v ?v } ORDER BY (1 / ?v) ?s",
    "descending-with-an-error": "SELECT ?s WHERE { ?s :v ?v } ORDER BY DESC(1 / ?v) ?s",
    "bind-ordered-by-its-variable": """SELECT ?s ?twice
        WHERE { ?s :v ?v BIND(?v * 2 AS ?twice) } ORDER BY DESC(?twice) ?s LIMIT 2""",
    "bind-of-a-bind": """SELECT ?s ?more
        WHERE { ?s :v ?v BIND(?v * 2 AS ?twice) BIND(?twice + 1 AS ?more) } ORDER BY ?more ?s""",
    "price-as-a-double": """SELECT DISTINCT ?o ?price WHERE { ?o :price ?price }
        ORDER BY xsd:double(str(?price)) ?o LIMIT 3""",
    "distinct-sorted-column": """SELECT DISTINCT ?half
        WHERE { ?s :v ?v BIND(?v / 2 AS ?half) } ORDER BY DESC(?half) LIMIT 3""",
    "sorted-by-an-unprojected-bind": """SELECT ?s
        WHERE { ?s :v ?v BIND(?v * 2 AS ?t) } ORDER BY DESC(?t) ?s""",
    "no-order": "SELECT ?s (?v * 2 AS ?d) WHERE { ?s :v ?v }",
    "distinct-value": "SELECT DISTINCT (?v * 0 AS ?z) WHERE { ?s :v ?v }",
}


@pytest.fixture(scope="module")
def store_path(tmp_path_factory) -> str:
    directory = tmp_path_factory.mktemp("computed-heads")
    source = directory / "data.nt"
    source.write_text(DATA, encoding="utf-8")
    path = directory / "data.vortex"
    serialize_rdf(str(source), str(path), layout="dictionary")
    return str(path)


def _dataset(path: str, in_memory: bool = False) -> Dataset:
    register_sparql_pushdown()
    return Dataset(store=VortexRdflibStore(path, in_memory=in_memory))


def _rows(dataset: Dataset, sparql: str, **bindings) -> list[tuple]:
    """The solutions as N-Triples spellings, ``""`` for unbound: in the
    query's order where it has an ORDER BY, sorted otherwise."""
    rows = [
        tuple("" if term is None else term.n3() for term in row)
        for row in dataset.query(PREFIX + sparql, initBindings=bindings or None)
    ]
    return rows if "ORDER BY" in sparql else sorted(rows)


def _oxigraph_rows(sparql: str) -> list[tuple]:
    """Oxigraph's solutions as :func:`_rows` gives them, without those that
    bind none of the projected variables: rdflib's ``Result`` skips an empty
    binding, whoever evaluates the query (``rdflib/query.py``)."""
    store = pyoxigraph.Store()
    store.load(DATA.encode(), pyoxigraph.RdfFormat.N_TRIPLES)
    solutions = store.query(PREFIX + sparql)
    assert isinstance(solutions, pyoxigraph.QuerySolutions)
    names = [variable.value for variable in solutions.variables]
    rows = [
        tuple("" if solution[name] is None else str(solution[name]) for name in names)
        for solution in solutions
    ]
    rows = [row for row in rows if any(row)]
    return rows if "ORDER BY" in sparql else sorted(rows)


@pytest.fixture
def rdflib_steps(monkeypatch) -> list:
    """The ``Extend`` and ``OrderBy`` nodes rdflib's own evaluator runs."""
    calls: list = []
    for name in ("evalExtend", "evalOrderBy"):
        plain = getattr(evaluate, name)
        monkeypatch.setattr(
            evaluate,
            name,
            lambda ctx, part, plain=plain: calls.append(part.name) or plain(ctx, part),
        )
    return calls


@pytest.mark.parametrize("in_memory", [False, True], ids=["file", "mem"])
@pytest.mark.parametrize("name", list(TAKEN))
def test_answers_as_sparql_does(store_path, in_memory, name):
    assert _rows(_dataset(store_path, in_memory), TAKEN[name]) == _oxigraph_rows(TAKEN[name])


@pytest.mark.parametrize("name", list(TAKEN))
def test_rdflib_evaluates_no_extend_and_no_order(store_path, rdflib_steps, name):
    _rows(_dataset(store_path), TAKEN[name])
    assert rdflib_steps == []


def test_only_the_rows_kept_make_their_numbers_terms(store_path, monkeypatch):
    """The ``LIMIT`` keeps p3 (5/2) and the tie p1, p6 (3/2): the ratio is
    ranked on the value layer, and made into a literal for those two values
    alone, once each."""
    made = terms_made(monkeypatch)
    rows = _rows(_dataset(store_path), TAKEN["ratio-top-three"])
    assert [row[0] for row in rows] == [f"<{EX}p3>", f"<{EX}p1>", f"<{EX}p6>"]
    assert sorted(term.n3() for term in made) == [typed(n, "float") for n in ("1.5", "2.5")]


def test_a_column_only_the_sort_reads_makes_no_literal(store_path, monkeypatch):
    """``?t`` is ranked as its number, and no solution carries it."""
    made = terms_made(monkeypatch)
    _rows(_dataset(store_path), TAKEN["sorted-by-an-unprojected-bind"])
    assert made == []


def test_an_expression_that_is_no_number_is_a_key_too(store_path, rdflib_steps):
    sparql = "SELECT ?s (UCASE(STR(?v)) AS ?x) WHERE { ?s :v ?v } ORDER BY STR(?v) ?s"
    assert _rows(_dataset(store_path), sparql) == _oxigraph_rows(sparql)
    assert rdflib_steps == []


def test_a_key_that_draws_anew_is_rdflibs(store_path, rdflib_steps):
    """A number for each solution, not one for each value."""
    sparql = "SELECT ?s WHERE { ?s :v ?v } ORDER BY RAND()"
    assert len(_rows(_dataset(store_path), sparql)) > 1
    assert rdflib_steps == ["OrderBy"]


@pytest.mark.parametrize(
    "bindings",
    [{"k": Literal(10)}, {"v": Literal(2), "k": Literal(1)}],
    ids=["an-expression-variable", "a-pattern-variable"],
)
def test_init_bindings_answer_as_with_rdflib(store_path, monkeypatch, bindings):
    """An expression reads a variable the block does not bind from the
    query's ``initBindings``, as rdflib's ``evalExtend`` does, a variable of
    the pattern among them."""
    dataset = _dataset(store_path)
    sparql = "SELECT ?s ?w WHERE { ?s :v ?v BIND(?v + ?k AS ?w) } ORDER BY DESC(?v + ?k) ?s"
    answer = _rows(dataset, sparql, **bindings)
    monkeypatch.setattr(SETTINGS, "enabled_ops", ALL_OPS - {"Extend", "OrderBy"})
    assert _rows(dataset, sparql, **bindings) == answer


def test_a_bind_of_a_variable_the_context_binds_is_rdflibs(store_path, monkeypatch, rdflib_steps):
    """Where the context binds the ``BIND``'s own variable, rdflib's
    ``merge`` rebinds it, and a solution whose expression errs (``"x" +
    10``) keeps the binding: the head leaves the sort to rdflib, and the
    ``BIND`` to the chain over its solutions."""
    dataset = _dataset(store_path)
    sparql = "SELECT ?s ?w WHERE { ?s :v ?v BIND(?v + ?k AS ?w) } ORDER BY ?s"
    bindings = {"k": Literal(10), "w": Literal(5)}
    answer = _rows(dataset, sparql, **bindings)
    assert (f"<{EX}e>", Literal(5).n3()) in answer
    assert rdflib_steps == ["OrderBy"]
    monkeypatch.setattr(SETTINGS, "enabled_ops", ALL_OPS - {"Extend", "OrderBy"})
    assert _rows(dataset, sparql, **bindings) == answer
