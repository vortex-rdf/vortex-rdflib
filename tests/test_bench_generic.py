"""The checks of ``bench/generic`` are sound: the graphs, the random patterns
and the random expressions are the same at every run, and the forms of a
question or an expression mean the same by an engine that passes the W3C
SPARQL test suite (Oxigraph)."""

import functools
from collections import Counter

import pyoxigraph as ox
import pytest
from bench.generic import expressions, patterns
from bench.generic.graphs import GRAPHS, statements
from bench.generic.questions import questions
from bench.generic.run import Timing, agree, limited, ratio

XSD = "http://www.w3.org/2001/XMLSchema#"
NUMBERS = {XSD + name for name in ("integer", "decimal", "double", "float", "int")}
QUESTIONS = questions()


def _value(term) -> str | None:
    """A term as two forms compare by it: a number by its value, as two ways
    to compute one may round or spell it differently."""
    if isinstance(term, ox.Literal) and term.datatype.value in NUMBERS:
        return f"{float(term.value):.9g}"
    return None if term is None else str(term)


@functools.cache
def _loaded(graph: str) -> ox.Store:
    store = ox.Store()
    text = "".join(" ".join(statement) + " .\n" for statement in statements(graph, 0.5))
    store.load(text.encode(), format=ox.RdfFormat.N_QUADS)
    return store


def _answer(store: ox.Store, text: str) -> Counter:
    solutions = store.query(text)
    assert isinstance(solutions, ox.QuerySolutions)
    names = [variable.value for variable in solutions.variables]
    return Counter(tuple(_value(row[name]) for name in names) for row in solutions)


@pytest.mark.parametrize("graph", GRAPHS)
def test_a_graph_is_the_same_at_every_run(graph):
    first = list(statements(graph, 0.5))
    assert first == list(statements(graph, 0.5))
    assert len(first) < len(list(statements(graph, 1)))


def test_every_graph_has_questions():
    assert QUESTIONS.keys() == GRAPHS.keys()


@pytest.mark.parametrize(
    ("graph", "question"),
    [(graph, question) for graph in QUESTIONS for question in QUESTIONS[graph]],
)
def test_the_forms_of_a_question_have_one_answer(graph, question):
    answers = {
        form: _answer(_loaded(graph), text) for form, text in QUESTIONS[graph][question].items()
    }
    first = next(iter(answers.values()))
    assert first, "a question that finds nothing checks nothing"
    assert answers == dict.fromkeys(answers, first)


def test_random_patterns_are_the_same_at_every_run(tmp_path):
    patterns.write_data(tmp_path)
    found = list(patterns.answered(1, 200, tmp_path, paths=True))
    assert found == list(patterns.answered(1, 200, tmp_path, paths=True))
    assert {record["data"] for record in found} == {"patterns.nt", "patterns.nq"}
    assert sum(bool(record["rows"]) for record in found) > len(found) / 2


@functools.cache
def _terms() -> ox.Store:
    store = ox.Store()
    store.load("".join(expressions.statements()).encode(), format=ox.RdfFormat.N_TRIPLES)
    return store


@pytest.mark.parametrize("seed", range(1, 101))
def test_the_forms_of_an_expression_have_one_answer(seed):
    assert expressions.forms(seed) == expressions.forms(seed)
    for forms in expressions.forms(seed):
        answers = {}
        for form, text in forms.items():
            solutions = _terms().query(text)
            assert isinstance(solutions, ox.QuerySolutions)
            names = [variable.value for variable in solutions.variables]
            answers[form] = Counter(tuple(str(row[name]) for name in names) for row in solutions)
        assert answers == dict.fromkeys(answers, next(iter(answers.values())))


def test_a_form_over_the_limit_counts_as_the_limit():
    forms = {"fast": Timing(0.5, 3, "a"), "late": Timing(None)}
    assert ratio(forms, limit=12.0) == 24.0
    assert agree(forms)
    assert not agree(forms | {"wrong": Timing(1.0, 2, "b")})


def test_only_a_query_that_can_take_a_limit_gets_one():
    forms = {
        "plain": "SELECT ?a { ?a ?b ?c }",
        "table": "SELECT ?a { ?a ?b ?c } VALUES (?a ?b) { (1 2) }",
        "table inside": "SELECT ?a { ?a ?b ?c VALUES ?a { 1 } }",
        "page": "SELECT ?a { ?a ?b ?c } LIMIT 3",
    }
    assert limited(forms, 10) == {
        "plain": "SELECT ?a { ?a ?b ?c } LIMIT 10",
        "table inside": "SELECT ?a { ?a ?b ?c VALUES ?a { 1 } } LIMIT 10",
    }
