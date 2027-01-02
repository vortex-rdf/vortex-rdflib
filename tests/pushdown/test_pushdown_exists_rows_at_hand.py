"""A (NOT) EXISTS body of several patterns is matched for the rows it decides
where those are all known and no more than a largest batch
(vortex-rdflib#131): the codes they bind a shared variable to narrow the
native match of each pattern of the body that binds it, so BSBM BI Q7's body
reads the offers of the products it decides, not every offer. Over more rows,
or a batch of rdflib's rows that more may follow, the body is solved whole,
once. The answer is rdflib's either way."""

import pytest
from rdflib import Graph
from tests.support import both_ways, run, store_file, trace_events

from vortex_rdflib import VortexRdflibStore, filters, register_sparql_pushdown
from vortex_rdflib.settings import SETTINGS

EX = "http://ex.org/"
RDF_TYPE = "http://www.w3.org/1999/02/22-rdf-syntax-ns#type"
PREFIX = f"PREFIX ex: <{EX}>\n"

#: The offers of each product, and those of every product by a US vendor:
#: what BI Q7's body makes for one of the products below, and solved whole.
OFFERS, US_OFFERS = 10, 750

#: BSBM BI Q7's body, the vendor's country tested by a FILTER of its own.
_US_OFFER = """?offer ex:product ?product ; ex:vendor ?vendor .
    ?vendor ex:country ?country . FILTER(?country = ex:US)"""


#: Each kind of store: its indexes, and whether it is loaded into memory.
STORES = {
    "file": ((), False),
    "mem": ((), True),
    "copy": (("secondary-by-copy",), False),
    "reference": (("secondary-by-reference",), False),
}


@pytest.fixture(scope="module")
def offers_files(tmp_path_factory) -> dict[tuple, str]:
    """A file per choice of indexes: 300 products, each with a maker, and
    3,000 offers of them by 20 vendors, a fourth of them in the US: product
    ``p``'s ten offers are all by vendor ``7p mod 20``, in the US where ``p``
    is a multiple of 4."""
    lines = []
    for p in range(300):
        lines.append(f"<{EX}p{p}> <{RDF_TYPE}> <{EX}Product> .\n")
        lines.append(f"<{EX}p{p}> <{EX}maker> <{EX}v{p % 20}> .\n")
        lines.append(f'<{EX}p{p}> <{EX}label> "product {p}" .\n')
    for v in range(20):
        lines.append(f"<{EX}v{v}> <{EX}country> <{EX}{'US' if v % 4 == 0 else 'DE'}> .\n")
    for k in range(3000):
        lines.append(f"<{EX}o{k}> <{EX}product> <{EX}p{k % 300}> .\n")
        lines.append(f"<{EX}o{k}> <{EX}vendor> <{EX}v{(7 * k) % 20}> .\n")
    return {
        indexes: store_file(tmp_path_factory.mktemp("rows-at-hand"), lines, "offers", indexes)
        for indexes, _ in STORES.values()
    }


@pytest.fixture(params=STORES)
def graph(offers_files, request) -> Graph:
    indexes, in_memory = STORES[request.param]
    return Graph(store=VortexRdflibStore(offers_files[indexes], in_memory=in_memory))


@pytest.fixture
def rdflib_calls(monkeypatch) -> list:
    """The expressions the pushdown hands rdflib's evaluator, one per call."""
    calls: list = []
    evaluate = filters.rdflib_ebv
    monkeypatch.setattr(
        filters, "rdflib_ebv", lambda expr, bound: calls.append(expr) or evaluate(expr, bound)
    )
    return calls


def _bodies(graph, monkeypatch, capsys, sparql, patterns: int = 3) -> tuple[list, list[int]]:
    """The pushdown's answer to ``sparql``, and the rows of each BGP of
    ``patterns`` patterns it solved, in order."""
    register_sparql_pushdown()
    monkeypatch.setenv("VORTEX_RDF_TRACE_QUERY", "1")
    capsys.readouterr()
    answer = run(graph, sparql)
    monkeypatch.delenv("VORTEX_RDF_TRACE_QUERY")
    events = trace_events(capsys.readouterr().err)
    solved = [e for e in events if e["event"] == "bgp_complete" and e["pattern_count"] == patterns]
    return answer, [event["output_rows"] for event in solved]


def _products(answer) -> set[int]:
    """The numbers of the products an answer's first column holds."""
    return {int(row[0].removeprefix(f"{EX}p")) for row in answer}


@pytest.mark.parametrize("kind, kept", [("NOT EXISTS", {1, 2, 3}), ("EXISTS", {0, 4})])
def test_a_body_is_matched_for_the_rows_of_its_block(
    graph, monkeypatch, capsys, rdflib_calls, kind, kept
):
    """Five products of 300, two of them offered in the US: the body makes
    the ten offers of each of the two, not the 750 of every product."""
    sparql = f"""{PREFIX}SELECT ?product WHERE {{
        VALUES ?product {{ ex:p0 ex:p1 ex:p2 ex:p3 ex:p4 }}
        ?product a ex:Product . FILTER {kind} {{ {_US_OFFER} }} }}"""
    answer, made = _bodies(graph, monkeypatch, capsys, sparql)
    assert _products(answer) == kept
    assert made == [2 * OFFERS]
    assert rdflib_calls == []
    assert both_ways(graph, sparql)[1] == answer


def _ranked(limit: str = "") -> str:
    """A sub-SELECT of the products, in the order of their labels."""
    return f"{{ SELECT ?product WHERE {{ ?product ex:label ?label }} ORDER BY ?label {limit} }}"


@pytest.mark.parametrize(
    "rows, products",
    [
        (_ranked("LIMIT 8"), sorted(range(300), key=str)[:8]),
        (_ranked("LIMIT 200"), sorted(range(300), key=str)[:200]),
        (
            "{ SELECT ?product WHERE { ?product ex:maker ex:v4 } ORDER BY ?product }",
            range(4, 300, 20),
        ),
    ],
    ids=["first-batch", "limit", "no-limit"],
)
def test_a_body_is_matched_for_the_rows_of_a_sub_select(
    graph, monkeypatch, capsys, rdflib_calls, rows, products
):
    """BSBM BI Q7's shape: a sub-SELECT's rows are decided in one batch, by
    the body matched for them alone, none by rdflib — where its LIMIT keeps
    them within a largest batch, and where they end within the first."""
    sparql = f"{PREFIX}SELECT ?product WHERE {{ {rows} FILTER NOT EXISTS {{ {_US_OFFER} }} }}"
    answer, made = _bodies(graph, monkeypatch, capsys, sparql)
    offered = {p for p in products if p % 4 == 0}
    assert _products(answer) == set(products) - offered
    assert made == [len(offered) * OFFERS]
    assert rdflib_calls == []
    assert both_ways(graph, sparql)[1] == answer


@pytest.mark.parametrize("limit", ["", "LIMIT 200"], ids=["no-limit", "limit"])
def test_a_body_is_solved_whole_once_for_rows_that_more_may_follow(
    graph, monkeypatch, capsys, rdflib_calls, limit
):
    """A first batch that more rows may follow has the body solved whole, and
    its keys serve every batch after: matched for each, the body would cost
    more than once whole. So it is with a LIMIT of more than a largest batch."""
    monkeypatch.setattr(SETTINGS, "chunk_start", 8)
    monkeypatch.setattr(SETTINGS, "chunk_max", 32)
    sparql = (
        f"{PREFIX}SELECT ?product WHERE {{ {_ranked(limit)} FILTER NOT EXISTS {{ {_US_OFFER} }} }}"
    )
    answer, made = _bodies(graph, monkeypatch, capsys, sparql)
    ranked = sorted(range(300), key=str)[: 200 if limit else 300]
    assert _products(answer) == {p for p in ranked if p % 4}
    assert made == [US_OFFERS]
    assert rdflib_calls == []
    assert both_ways(graph, sparql)[1] == answer


def test_a_block_of_more_rows_than_a_largest_batch_solves_the_body_whole(
    graph, monkeypatch, capsys
):
    """A block's rows are all known: past a largest batch of them, the body
    is solved whole."""
    monkeypatch.setattr(SETTINGS, "chunk_max", 32)
    sparql = f"""{PREFIX}SELECT ?product WHERE {{
        ?product a ex:Product . FILTER NOT EXISTS {{ {_US_OFFER} }} }}"""
    answer, made = _bodies(graph, monkeypatch, capsys, sparql)
    assert _products(answer) == {p for p in range(300) if p % 4}
    assert made == [US_OFFERS]
    assert both_ways(graph, sparql)[1] == answer


def test_a_body_of_one_filtered_pattern_is_matched_for_the_rows(graph, monkeypatch, capsys):
    """A body of one pattern under a FILTER of its own is matched for the
    rows too: the offers of the five products, not all 3,000."""
    sparql = f"""{PREFIX}SELECT ?product WHERE {{
        VALUES ?product {{ ex:p0 ex:p1 ex:p2 ex:p3 ex:p4 }}
        FILTER EXISTS {{ ?offer ex:product ?product . FILTER(?offer != ex:o299) }} }}"""
    answer, made = _bodies(graph, monkeypatch, capsys, sparql, patterns=1)
    assert _products(answer) == {0, 1, 2, 3, 4}
    assert made == [5 * OFFERS]
    assert both_ways(graph, sparql)[1] == answer


def test_rows_the_dictionary_lacks_meet_no_body_solution(graph, monkeypatch, capsys):
    """A product the file does not hold has a code of the query's own, which
    narrows nothing: alone, no row of the body can join it, and the body
    makes none."""
    sparql = f"""{PREFIX}SELECT ?product WHERE {{
        VALUES ?product {{ ex:unknown }} FILTER NOT EXISTS {{ {_US_OFFER} }} }}"""
    answer, made = _bodies(graph, monkeypatch, capsys, sparql)
    assert [str(row[0]) for row in answer] == [f"{EX}unknown"]
    assert made == [0]
    assert both_ways(graph, sparql)[1] == answer


@pytest.mark.parametrize(
    "body",
    [
        "?offer ex:product ?product OPTIONAL { ?offer ex:vendor ?vendor . ?vendor ex:country ?c }",
        "?offer ex:vendor ?vendor OPTIONAL { ?offer ex:product ?product . ?product a ex:Product }",
        "?offer ex:product ?product ; ex:vendor ?vendor MINUS { ?product ex:maker ex:v1 }",
        "?offer ex:product ?product ; ex:vendor ?vendor MINUS { ?vendor ex:country ex:US }",
        "?offer ex:product ?product ; ex:vendor ?vendor . { ?vendor ex:country ex:US }",
        "{ ?o ex:product ?product ; ex:vendor ex:v0 } UNION { ?product ex:maker ex:v1 ; ?p ?x }",
        "?o ex:product ?product ; ex:vendor ?v FILTER NOT EXISTS { ?v ex:country ex:US ; ?p ?x }",
    ],
    ids=["optional", "optional-alone", "minus", "minus-apart", "join", "union", "nested"],
)
@pytest.mark.parametrize("kind", ["EXISTS", "NOT EXISTS"])
@pytest.mark.parametrize("source", ["{}", "{{ SELECT ?product WHERE {{ {} }} LIMIT 9 }}"])
def test_any_body_answers_as_rdflib_does(graph, source, kind, body):
    """Only solutions that join none of the rows are left out of a body: an
    OPTIONAL's and a MINUS's right sides are solved as they were, for a row
    missing there would change the answer."""
    rows = source.format("VALUES ?product { ex:p0 ex:p1 ex:p2 ex:p3 ex:p4 ex:unknown }")
    sparql = f"{PREFIX}SELECT ?product WHERE {{ {rows} FILTER {kind} {{ {body} }} }}"
    pushed, plain = both_ways(graph, sparql)
    assert pushed == plain


@pytest.mark.parametrize(
    "body",
    [
        "?product ex:maker ?maker . ?offer ex:product ?offered . FILTER(?offered = ?product)",
        "?offer ex:product ?product . ?made ex:maker ex:v1 . FILTER(?made = ?product)",
    ],
    ids=["from-the-rows", "to-the-rows"],
)
def test_patterns_an_equality_links_are_still_joined_on_it(graph, monkeypatch, capsys, body):
    """A step joins two patterns an equality links on their codes only where
    nothing restricts the linked variable on its own, or it makes their
    product: the rows' codes of that variable narrow neither."""
    sparql = f"""{PREFIX}SELECT ?product WHERE {{
        VALUES ?product {{ ex:p0 ex:p1 ex:p21 }} FILTER EXISTS {{ {body} }} }}"""
    register_sparql_pushdown()
    monkeypatch.setenv("VORTEX_RDF_TRACE_QUERY", "1")
    capsys.readouterr()
    answer = run(graph, sparql)
    monkeypatch.delenv("VORTEX_RDF_TRACE_QUERY")
    (step,) = [
        event
        for event in trace_events(capsys.readouterr().err)
        if event["event"] == "bgp_join_step_complete"
    ]
    assert step["equated_variables"] is not None
    assert both_ways(graph, sparql)[1] == answer
    assert len(answer) >= 2
