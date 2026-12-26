"""A (NOT) EXISTS body is solved without the joins to an empty BGP rdflib
leaves around each of its groups (vortex-rdflib#120): rdflib's ``simplify``
never reaches an EXISTS body, so a FILTER, an OPTIONAL, a MINUS or a nested
group in it holds a ``Join(BGP(), …)``. One empty solution joins every
solution unchanged, so a body of patterns solved as columns stays columns —
no tuple per solution, crossed with ``()`` — and gives its keys from them
(vortex-rdflib#116). The answer is rdflib's either way."""

import pytest
from rdflib import Graph
from tests.support import both_ways, store_file

from vortex_rdflib import VortexRdflibStore
from vortex_rdflib.pushdown import relation

EX = "http://ex.org/"
RDF_TYPE = "http://www.w3.org/1999/02/22-rdf-syntax-ns#type"
PREFIX = f"PREFIX ex: <{EX}>\n"

#: BSBM BI Q7's NOT EXISTS as BI Q7 writes it: the products no vendor in the
#: US offers, the vendor's country tested by a body FILTER.
_NO_US_OFFER = """SELECT ?product WHERE {
  ?product a ex:Product .
  FILTER NOT EXISTS {
    ?offer ex:product ?product ; ex:vendor ?vendor .
    ?vendor ex:country ?country .
    FILTER(?country = ex:US)
  }
}"""


def _offers_graph(tmp_path, in_memory: bool) -> Graph:
    """300 products and 3,000 offers of them by 20 vendors, a fifth of them
    in the US: product ``p``'s ten offers are all by vendor ``7p mod 20``,
    in the US where ``p`` is a multiple of 4."""
    lines = [f"<{EX}p{p}> <{RDF_TYPE}> <{EX}Product> .\n" for p in range(300)]
    for v in range(20):
        lines.append(f"<{EX}v{v}> <{EX}country> <{EX}{'US' if v % 4 == 0 else 'DE'}> .\n")
    for k in range(3000):
        lines.append(f"<{EX}o{k}> <{EX}product> <{EX}p{k % 300}> .\n")
        lines.append(f"<{EX}o{k}> <{EX}vendor> <{EX}v{(7 * k) % 20}> .\n")
    path = store_file(tmp_path, lines, "offers")
    return Graph(store=VortexRdflibStore(path, in_memory=in_memory))


def _read_as_rows(monkeypatch) -> list:
    """The schema of each columnar relation read as rows, as it is read."""
    read: list = []
    original = relation._code_rows

    def spy(rel):
        if rel.cols is not None:
            read.append({str(v) for v in rel.schema})
        return original(rel)

    monkeypatch.setattr(relation, "_code_rows", spy)
    return read


@pytest.mark.parametrize("in_memory", [False, True], ids=["file", "mem"])
@pytest.mark.parametrize("kind, kept", [("NOT EXISTS", 225), ("EXISTS", 75)])
def test_an_exists_body_with_a_filter_stays_columns(tmp_path, monkeypatch, in_memory, kind, kept):
    """BSBM BI Q7's shape: the body (each offer by a US vendor) is its
    patterns' columns, its FILTER on the vendor's country pushed into their
    match, and its ``?product`` keys come from its column — none of its
    solutions is made a tuple to join the empty BGP. The products kept are
    rdflib's."""
    graph = _offers_graph(tmp_path, in_memory)
    sparql = PREFIX + _NO_US_OFFER.replace("NOT EXISTS", kind)
    read = _read_as_rows(monkeypatch)
    with_pushdown, without_pushdown = both_ways(graph, sparql)
    assert with_pushdown == without_pushdown
    assert len(with_pushdown) == kept
    assert not any("offer" in schema for schema in read)


_BODIES = {
    # The vendor's country as a constant: a group of patterns alone.
    "constant": (
        "?offer ex:product ?product ; ex:vendor ?vendor . ?vendor ex:country ex:US",
        225,
    ),
    # A FILTER on a body variable equal to the row's: a shared variable
    # (vortex-rdflib#72), the FILTER over the group rdflib leaves joined.
    "filter on the row's variable": (
        "?offer ex:product ?other ; ex:vendor ?vendor . ?vendor ex:country ex:US ."
        " FILTER(?other = ?product)",
        225,
    ),
    "optional": (
        "?offer ex:product ?product"
        " OPTIONAL { ?offer ex:vendor ?vendor . ?vendor ex:country ex:US }"
        " FILTER(BOUND(?vendor))",
        225,
    ),
    "minus": (
        "?offer ex:product ?product MINUS { ?offer ex:vendor ?vendor . ?vendor ex:country ex:DE }",
        225,
    ),
    "nested group": (
        "?offer ex:product ?product { ?offer ex:vendor ?vendor . ?vendor ex:country ex:US }",
        225,
    ),
    "nested sub-select": (
        "?offer ex:product ?product"
        " { SELECT ?offer WHERE { ?offer ex:vendor ?vendor . ?vendor ex:country ex:US } }",
        225,
    ),
    "nested empty group": ("?offer ex:product ?product ; ex:vendor ex:v4 {}", 285),
}


@pytest.mark.parametrize("in_memory", [False, True], ids=["file", "mem"])
@pytest.mark.parametrize("body", list(_BODIES))
def test_exists_bodies_holding_groups_answer_as_rdflib(tmp_path, in_memory, body):
    """Each body shape whose groups rdflib leaves joined to an empty BGP —
    under a FILTER, an OPTIONAL, a MINUS, a nested group or sub-SELECT, or
    beside an empty group — keeps the products rdflib keeps."""
    graph = _offers_graph(tmp_path, in_memory)
    group, kept = _BODIES[body]
    where = f"?product a ex:Product . FILTER NOT EXISTS {{ {group} }}"
    sparql = PREFIX + f"SELECT ?product WHERE {{ {where} }}"
    with_pushdown, without_pushdown = both_ways(graph, sparql)
    assert with_pushdown == without_pushdown
    assert len(with_pushdown) == kept
