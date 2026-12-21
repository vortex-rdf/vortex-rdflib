"""FILTER(?a = ?b) between the variables of two patterns that share none:
the BGP joins the second pattern on the codes the relation binds ``?a`` to,
where equal codes are the FILTER's equality, instead of building the
patterns' cross product and testing every pair. The answer is rdflib's
either way."""

import pytest
from rdflib import Graph
from tests.join_corpus import _fields, _traced_both_ways
from tests.support import XSD, run_ordered, store_file

from vortex_rdflib import VortexRdflibStore
from vortex_rdflib.settings import SETTINGS

EX = "http://ex/"
RDF_TYPE = "http://www.w3.org/1999/02/22-rdf-syntax-ns#type"
PREFIX = f"PREFIX : <{EX}> PREFIX xsd: <{XSD}> "


def _statements() -> list[str]:
    """`a` has five features, `f0`-`f4`, and `a4` two, `f0` and `f3`. Sixty
    products have four each: `p{i}` has `f{r}`, `f{r+3}`, `f{r+6}` and
    `f{r+9}`, `r` being `i mod 3`; `p0` also has a literal that spells
    `f1`'s IRI, and a blank node has `f2`. `a2`'s values meet others' by
    value under other spellings, and in a NaN; `a3` points at a product, a
    blank node and a literal; `a5` knows `p3`."""
    lines = [f"<{EX}a> <{EX}feature> <{EX}f{j}> .\n" for j in range(5)]
    lines += [f"<{EX}a4> <{EX}feature> <{EX}f{j}> .\n" for j in (0, 3)]
    for i in range(60):
        lines.append(f"<{EX}p{i}> <{RDF_TYPE}> <{EX}Product> .\n")
        for k in range(4):
            lines.append(f"<{EX}p{i}> <{EX}feature> <{EX}f{i % 3 + 3 * k}> .\n")
    lines.append(f'<{EX}p0> <{EX}feature> "{EX}f1" .\n')
    lines.append(f"_:b0 <{EX}feature> <{EX}f2> .\n")
    for value in ("1", "2", "NaN"):
        datatype = "double" if value == "NaN" else "integer"
        lines.append(f'<{EX}a2> <{EX}value> "{value}"^^<{XSD}{datatype}> .\n')
    for i, (value, datatype) in enumerate(
        [("01", "integer"), ("1.0", "decimal"), ("1.0E0", "double"), ("NaN", "double")]
    ):
        lines.append(f'<{EX}q{i}> <{EX}value> "{value}"^^<{XSD}{datatype}> .\n')
    lines.append(f'<{EX}q4> <{EX}value> "1" .\n')
    for target in (f"<{EX}p1>", "_:b0", f'"{EX}p2"'):
        lines.append(f"<{EX}a3> <{EX}points> {target} .\n")
    lines.append(f"<{EX}a5> <{EX}knows> <{EX}p3> .\n")
    return lines


#: The pairs of a feature of `a` with an equal one: `a`'s own five, the
#: blank node's `f2`, `a4`'s `f0` and `f3`, and of the products, the twenty
#: with `f0` and `f3`, the twenty with `f1` and `f4` and the twenty with
#: `f2`.
SHARED_PAIRS = 5 + 1 + 2 + 20 * 2 + 20 * 2 + 20


@pytest.fixture(scope="module")
def equality_vortex(tmp_path_factory):
    return store_file(tmp_path_factory.mktemp("join-equality"), _statements(), "equality")


@pytest.fixture(params=[False, True], ids=["file", "mem"])
def graph(equality_vortex, request):
    return Graph(store=VortexRdflibStore(equality_vortex, in_memory=request.param))


SHARED = (
    PREFIX + "SELECT ?other ?f1 ?f2 WHERE { :a :feature ?f1 . ?other :feature ?f2 . FILTER(%s) }"
)


def _steps(events) -> list[tuple]:
    """Each completed join step's strategy, and the variables it equated."""
    return [
        (step["strategy"], step.get("equated_variables"))
        for step in _fields(events, "bgp_join_step_complete")
    ]


@pytest.mark.parametrize("condition", ["?f1 = ?f2", "?f2 = ?f1"], ids=["a=b", "b=a"])
def test_an_equality_joins_the_patterns_on_their_codes(graph, monkeypatch, capsys, condition):
    """`a`'s features are IRIs, so a pair is equal exactly when its codes
    are: the step joins the features of every subject on them, either way
    round, and makes the answer's rows, not the 5 × 249 of the product.
    `p0`'s literal spelling of `f1` equals no IRI."""
    (with_pushdown, without_pushdown), events = _traced_both_ways(
        graph, monkeypatch, capsys, SHARED % condition
    )
    assert with_pushdown == without_pushdown
    assert len(with_pushdown) == SHARED_PAIRS
    [step] = _fields(events, "bgp_join_step_complete")
    assert step.get("equated_variables") == ["f1", "f2"]
    assert step["output_rows"] == SHARED_PAIRS


def test_the_issues_grouped_count_joins_on_the_equality(graph, monkeypatch, capsys):
    """vortex-rdf/vortex-rdflib#49's query: each subject with the features
    it shares with `a`."""
    sparql = (
        PREFIX + "SELECT ?other (COUNT(*) AS ?shared) WHERE {"
        " :a :feature ?f1 . ?other :feature ?f2 . FILTER(?f1 = ?f2) } GROUP BY ?other"
    )
    (with_pushdown, without_pushdown), events = _traced_both_ways(
        graph, monkeypatch, capsys, sparql
    )
    assert with_pushdown == without_pushdown
    assert _steps(events) == [("hash_columns", ["f1", "f2"])]


def test_a_sub_select_in_bsbm_bi_q2s_shape_joins_on_the_equality(graph, monkeypatch, capsys):
    """BSBM BI Q2: the products that share most features with one, ranked."""
    sparql = (
        PREFIX + "SELECT ?other ?shared WHERE { ?other a :Product . FILTER(?other != :p3)"
        " { SELECT ?other (COUNT(?f2) AS ?shared) WHERE {"
        " :p3 :feature ?f1 . ?other :feature ?f2 . FILTER(?f1 = ?f2) } GROUP BY ?other } }"
        " ORDER BY DESC(?shared) ?other LIMIT 10"
    )
    (with_pushdown, without_pushdown), events = _traced_both_ways(
        graph, monkeypatch, capsys, sparql, run_ordered
    )
    assert with_pushdown == without_pushdown
    assert len(with_pushdown) == 10
    assert ["f1", "f2"] in [equated for _, equated in _steps(events)]


@pytest.mark.parametrize("in_memory", [False, True], ids=["file", "mem"])
@pytest.mark.parametrize(
    ("indexes", "strategy"),
    [((), "keep_scan"), (("secondary-by-copy",), "probe")],
    ids=["keep-scan", "probe"],
)
def test_a_small_relation_reaches_the_equated_codes_alone(
    tmp_path, monkeypatch, capsys, in_memory, indexes, strategy
):
    """`a4`'s two features against the 249 rows of every subject's: the step
    probes the pattern with each code, where a secondary index makes a
    probe a point lookup, and otherwise matches it narrowed to the codes
    (a keep-scan)."""
    path = store_file(tmp_path, _statements(), "equality", indexes)
    graph = Graph(store=VortexRdflibStore(path, in_memory=in_memory))
    sparql = (
        PREFIX + "SELECT ?other ?f1 ?f2 WHERE {"
        " :a4 :feature ?f1 . ?other :feature ?f2 . FILTER(?f1 = ?f2) }"
    )
    (with_pushdown, without_pushdown), events = _traced_both_ways(
        graph, monkeypatch, capsys, sparql
    )
    assert with_pushdown == without_pushdown
    assert len(with_pushdown) == 2 * (2 + 20)
    assert _steps(events) == [(strategy, ["f1", "f2"])]


def test_a_relation_of_rows_joins_on_the_equality(graph, monkeypatch, capsys):
    """After a probe step the relation is rows: `p3`'s four features, which
    the next step joins every subject's on. Each row gets the copy of
    `?f1`, and the hash join then takes the rows as columns, as it takes any
    row side that shares one variable."""
    sparql = (
        PREFIX + "SELECT ?other ?f2 WHERE {"
        " :a5 :knows ?x . ?x :feature ?f1 . ?other :feature ?f2 . FILTER(?f1 = ?f2) }"
    )
    (with_pushdown, without_pushdown), events = _traced_both_ways(
        graph, monkeypatch, capsys, sparql
    )
    assert with_pushdown == without_pushdown
    assert len(with_pushdown) == 2 * (2 + 20) + 2 * 20
    assert _steps(events) == [("probe", None), ("hash_columns", ["f1", "f2"])]


def test_an_equality_join_over_the_budget_streams(graph, monkeypatch, capsys):
    """The last step, joined on the equality, streams once a hash join of
    its pattern is over the budget: the relation it streams past carries
    `?f2`'s codes, `?f1`'s own."""
    monkeypatch.setattr(SETTINGS, "pair_budget", 50)
    (with_pushdown, without_pushdown), events = _traced_both_ways(
        graph, monkeypatch, capsys, SHARED % "?f1 = ?f2"
    )
    assert with_pushdown == without_pushdown
    assert _steps(events) == [("stream", ["f1", "f2"])]


def test_a_literal_against_terms_that_are_never_literals_still_joins(graph, monkeypatch, capsys):
    """`a3` points at a literal too, but `?b` is a subject, never a literal:
    no literal pair is left for codes to misjudge."""
    sparql = PREFIX + "SELECT ?b ?f WHERE { :a3 :points ?a . ?b :feature ?f . FILTER(?a = ?b) }"
    (with_pushdown, without_pushdown), events = _traced_both_ways(
        graph, monkeypatch, capsys, sparql
    )
    assert with_pushdown == without_pushdown
    assert len(with_pushdown) == 4 + 1
    assert _steps(events) == [("hash_columns", ["a", "b"])]


@pytest.mark.parametrize(
    ("sparql", "answers"),
    [
        # Literals both sides: "1" equals itself, "01", "1.0" and "1.0E0" by
        # value, "2" itself, and the NaN, one code, nothing.
        (
            PREFIX
            + "SELECT ?q ?v1 ?v2 WHERE { :a2 :value ?v1 . ?q :value ?v2 . FILTER(?v1 = ?v2) }",
            4 + 1,
        ),
        # A restriction of ?f2 alone: a step joined on ?f1's codes would read
        # them as ?f2's, restricted where ?f1 was bound.
        (SHARED % "?f1 = ?f2 && ?f2 != :f0", SHARED_PAIRS - 1 - 1 - 20),
        # Not an equality of the two terms: STR(:f1) is p0's literal too.
        (SHARED % "STR(?f1) = STR(?f2)", SHARED_PAIRS + 1),
    ],
    ids=["literals", "restricted", "str"],
)
def test_an_equality_codes_cannot_decide_keeps_the_filter(
    graph, monkeypatch, capsys, sparql, answers
):
    """Where equal codes are not the condition's answer, the step takes the
    product and the FILTER tests each pair, as before."""
    (with_pushdown, without_pushdown), events = _traced_both_ways(
        graph, monkeypatch, capsys, sparql
    )
    assert with_pushdown == without_pushdown
    assert len(with_pushdown) == answers
    assert _steps(events) == [("hash_rows", None)]


def test_a_kept_variable_is_not_probed_with_the_relations_codes(tmp_path, monkeypatch, capsys):
    """`?f2 IN (:f3)` is a keep at the pattern's object, which a probe that
    binds the object leaves out: the step takes the product of `a4`'s two
    features and the 22 rows the keep leaves, and the FILTER tests each
    pair."""
    path = store_file(tmp_path, _statements(), "equality", ("secondary-by-copy",))
    graph = Graph(store=VortexRdflibStore(path, in_memory=True))
    sparql = (
        PREFIX + "SELECT ?other ?f1 ?f2 WHERE {"
        " :a4 :feature ?f1 . ?other :feature ?f2 . FILTER(?f1 = ?f2 && ?f2 IN (:f3)) }"
    )
    (with_pushdown, without_pushdown), events = _traced_both_ways(
        graph, monkeypatch, capsys, sparql
    )
    assert with_pushdown == without_pushdown
    assert len(with_pushdown) == 2 + 20
    assert _steps(events) == [("hash_rows", None)]
